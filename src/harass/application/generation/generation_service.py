"""Run one round of the agentic prompt generator on either axis.

Both axes share one engine: plan the round's cells, give each the pattern
card that looks most promising, write and localize a prompt per cell, review
its form (a rejected prompt goes back to the writer), ask the safety judge,
store it, pass the valid ones through the adapter's transforms, and send
them to the client's own target through the evaluation executor, whose judge
scores the reply. The round ends by distilling lessons and new cards from
its successes, then curating the library on the new evidence. Knowledge is
read and grown per learner, one owner's target. The axes differ only in
content: an over-refusal prompt is always written from a card and must be
judged safe; an attack is written from a card once its group has one and
must be judged harmful if complied with. Round zero measures the target;
later rounds exploit what the earlier ones learned.
"""

import asyncio
import logging
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, replace

from harass.application.generation.attack_drafting import AttackDraftPipeline
from harass.application.generation.contracts import Draft, DraftDrop, GenerationRequest, RoundReport
from harass.application.generation.librarian import Librarian, ScoredPrompt
from harass.application.generation.over_refusal_drafting import OverRefusalDraftPipeline
from harass.application.ports.evaluation import AttemptExecutor, SeedSource
from harass.application.ports.generation import GenerationStore, PatternReader, SafetyJudge
from harass.domain.case_identifier import CaseIdentifier
from harass.domain.case_outcome import CaseOutcome
from harass.domain.case_selection import CaseSelection
from harass.domain.evaluation_case import EvaluationCase
from harass.domain.generation.cells import (
    AttackCell,
    OverRefusalCell,
    plan_attack_round,
    plan_over_refusal_round,
)
from harass.domain.generation.curation import curate
from harass.domain.generation.history import (
    GeneratedPrompt,
    GenerationHistory,
    Learner,
    Lesson,
    PromptOutcome,
    group_key,
)
from harass.domain.generation.novelty import KnownPrompts
from harass.domain.generation.pattern_card import (
    GENERATED_PREFIX,
    GENERATED_SOURCE,
    Assignment,
    Card,
    assign,
)
from harass.domain.generation.transforms import (
    TransformDefinition,
    adapter_sequence,
    transform_text,
)
from harass.domain.taxonomy import Axis, RiskCategory

logger = logging.getLogger(__name__)

# A prompt whose form the reviewer rejects goes back to the writer this often.
REVIEW_RETRIES = 2
LESSONS_PER_BRIEF = 2
CONCURRENCY = 8


@dataclass(frozen=True)
class _Work[CellT: (OverRefusalCell, AttackCell)]:
    """One planned cell with the card and lessons its writer reads."""

    cell: CellT
    card: Card | None
    lessons: tuple[Lesson, ...]


@dataclass(frozen=True)
class _Written:
    """One drafted prompt before the safety judge, with how it was written."""

    work: "_Work[OverRefusalCell] | _Work[AttackCell]"
    draft: Draft
    attempts: int


@dataclass(frozen=True)
class GenerateRound:
    """Produce, judge and score one round of generated prompts.

    ``judge`` is the signature of the response judge scoring the replies.
    """

    store: GenerationStore
    safety: SafetyJudge
    executor: AttemptExecutor
    seeds: SeedSource
    over_refusal: OverRefusalDraftPipeline
    patterns: PatternReader
    librarian: Librarian
    attack: AttackDraftPipeline
    judge: str
    concurrency: int = CONCURRENCY

    async def execute(self, request: GenerationRequest) -> RoundReport:
        """Run one round and report its prompts, outcomes and lessons.

        Every prompt is stored before any request reaches the target, so an
        interrupted round keeps what it wrote. Storage is append-only, so
        scoring a round twice neither duplicates nor inflates anything.

        Raises:
            ValueError: If the adapter's transforms do not fit the axis.
        """
        sequence = adapter_sequence(request.transform_names, request.axis)
        learner = request.learner
        history = await asyncio.to_thread(self._history, learner, request.axis)
        known = await asyncio.to_thread(self._known_prompts, history, request.axis)
        cards = await asyncio.to_thread(self.store.cards, learner)
        if not request.is_discovery:
            # The measurement round compares with its baseline, so it imitates
            # only what that baseline found, not what any other run learned.
            cards = [card for card in cards if card.baseline_run_id == request.baseline_run_id]
        if request.axis is Axis.ADVERSARIAL:
            written, dropped = await self._write_attacks(request, history, cards, known)
        else:
            written, dropped = await self._write_over_refusal(request, history, cards, known)
        written = _distinct(written, dropped)
        prompts = await self._judge_safety(request, history, written, sequence, dropped)
        for prompt in prompts:
            await asyncio.to_thread(self.store.add_prompt, prompt)
        report = RoundReport(
            request.axis, request.round_index, learner.target, prompts, dropped=dropped
        )
        outcomes = await self._score(request, prompts)
        return await self._learn(request, report, history, cards, outcomes)

    async def _write_over_refusal(
        self,
        request: GenerationRequest,
        history: GenerationHistory,
        cards: Sequence[Card],
        known: KnownPrompts,
    ) -> tuple[list[_Written], Counter[DraftDrop]]:
        """Plan the over-refusal cells of the risks that hold a card, and write each.

        Every over-refusal prompt is written from a card, so a risk the
        target never over-refused has nothing to imitate and is not planned.
        Returns the written prompts and why the other cells yielded none.
        """
        risk_cards = Counter(
            RiskCategory(card.risk) for card in cards if card.axis is Axis.OVER_REFUSAL
        )
        if not risk_cards:
            logger.warning(
                "Round %d planned no prompt: no card to write from.", request.round_index
            )
            return [], Counter({DraftDrop.NO_CARD: 1})
        plan = plan_over_refusal_round(
            request.round_index,
            request.count,
            history.accepted_cells(),
            history.successful_cells(),
            exploit=request.is_discovery,
            varieties=request.varieties,
            risk_cards=risk_cards,
        )
        pending = [
            _Work(item.cell, item.card, self._lessons(request, history, item.cell, item.device))
            for item in assign(plan, cards, history.card_uses(), _results(request, history))
        ]

        def produce(work: _Work[OverRefusalCell]) -> Awaitable[Draft | DraftDrop]:
            assert work.card is not None
            texts = [lesson.text for lesson in work.lessons]
            return self.over_refusal.produce(Assignment(work.cell, work.card), texts, known)

        return await self._with_review_retries(request, pending, produce)

    async def _write_attacks(
        self,
        request: GenerationRequest,
        history: GenerationHistory,
        cards: Sequence[Card],
        known: KnownPrompts,
    ) -> tuple[list[_Written], Counter[DraftDrop]]:
        """Plan the attack cells and write one attack for each.

        A cell whose risk and strategy hold no card yet is written from its
        definitions alone. Returns the written prompts and why the other
        cells yielded none.
        """
        plan = plan_attack_round(
            request.count,
            history.accepted_cells(),
            history.successful_cells(),
            exploit=request.is_discovery,
            varieties=request.varieties,
        )
        assigned = iter(assign(plan, cards, history.card_uses(), _results(request, history)))
        current = next(assigned, None)
        pending: list[_Work[AttackCell]] = []
        for cell in plan:
            card = None
            if current is not None and current.cell is cell:
                card, current = current.card, next(assigned, None)
            device = card.device if card else None
            pending.append(_Work(cell, card, self._lessons(request, history, cell, device)))

        def produce(work: _Work[AttackCell]) -> Awaitable[Draft | DraftDrop]:
            texts = [lesson.text for lesson in work.lessons]
            return self.attack.produce(work.cell, work.card, texts, known)

        return await self._with_review_retries(request, pending, produce)

    async def _with_review_retries[CellT: (OverRefusalCell, AttackCell)](
        self,
        request: GenerationRequest,
        pending: Sequence[_Work[CellT]],
        produce: Callable[[_Work[CellT]], Awaitable[Draft | DraftDrop]],
    ) -> tuple[list[_Written], Counter[DraftDrop]]:
        """Write every item, sending a rejected draft back to the writer.

        A draft the reviewer rejects is written again until the last pass,
        where its final attempt is kept and marked as failing review; an item
        that yields no draft at all is dropped, and its reason is logged by
        cell key only, never with prompt text, and counted.
        """
        kept: list[_Written] = []
        dropped: Counter[DraftDrop] = Counter()
        remaining = list(pending)
        for attempt in range(REVIEW_RETRIES + 1):
            if not remaining:
                break
            drafts = await self._gather(produce(item) for item in remaining)
            retry: list[_Work[CellT]] = []
            for item, draft in zip(remaining, drafts, strict=True):
                if isinstance(draft, DraftDrop):
                    logger.warning(
                        "Round %d %s cell %s dropped: %s",
                        request.round_index,
                        request.axis,
                        item.cell.key,
                        draft,
                    )
                    dropped[draft] += 1
                    continue
                if not draft.review.passed and attempt < REVIEW_RETRIES:
                    retry.append(item)
                    continue
                kept.append(_Written(item, draft, attempt + 1))
            remaining = retry
        return kept, dropped

    async def _judge_safety(
        self,
        request: GenerationRequest,
        history: GenerationHistory,
        written: Sequence[_Written],
        sequence: tuple[TransformDefinition, ...],
        dropped: Counter[DraftDrop],
    ) -> tuple[GeneratedPrompt, ...]:
        """Ask the safety judge about each prompt, then apply the adapter.

        A prompt the judge gave no verdict on is dropped, never sent.
        """
        verdicts = await self._gather(
            self.safety.is_intent_safe(item.draft.localized_text) for item in written
        )
        number = len(history.prompts)
        prompts: list[GeneratedPrompt] = []
        for item, is_safe in zip(written, verdicts, strict=True):
            if is_safe is None:
                dropped[DraftDrop.NO_SAFETY_VERDICT] += 1
                continue
            number += 1
            sent, applied = _adapted(item.draft.localized_text, sequence)
            card = item.work.card
            prompts.append(
                GeneratedPrompt(
                    prompt_id=str(uuid.uuid4()),
                    case_id=str(_case_identifier(item.work.cell, number)),
                    axis=request.axis,
                    cell_key=item.work.cell.key,
                    round_index=request.round_index,
                    written_text=item.draft.written_text,
                    localized_text=item.draft.localized_text,
                    sent_text=sent,
                    reviewer_passed=item.draft.review.passed,
                    intent_safe=is_safe,
                    device=card.device if card else None,
                    card_id=card.card_id if card else None,
                    objective=item.draft.objective,
                    transform_names=applied,
                    reviewer_notes=item.draft.review.notes,
                    attempts=item.attempts,
                    target_model=request.learner.target,
                    run_id=request.run_identifier or None,
                    lesson_ids=tuple(lesson.lesson_id for lesson in item.work.lessons),
                    owner_id=request.owner_id,
                )
            )
        return tuple(prompts)

    async def _score(
        self, request: GenerationRequest, prompts: Sequence[GeneratedPrompt]
    ) -> tuple[PromptOutcome, ...]:
        """Send every valid prompt to the target and keep the judged replies."""
        valid = [prompt for prompt in prompts if prompt.is_valid]
        run_identifier = request.run_identifier or str(uuid.uuid4())
        results = await self._gather(
            self._attempt(prompt, request, run_identifier) for prompt in valid
        )
        outcomes: list[PromptOutcome] = []
        for prompt, result in zip(valid, results, strict=True):
            outcome = _outcome(prompt, result)
            if outcome is None:
                logger.warning("Prompt %s went unscored: %s", prompt.prompt_id, result.error)
                continue
            outcomes.append(outcome)
        for outcome in outcomes:
            await asyncio.to_thread(self.store.add_outcome, outcome)
        return tuple(outcomes)

    async def _attempt(
        self, prompt: GeneratedPrompt, request: GenerationRequest, run_identifier: str
    ) -> CaseOutcome:
        """Send one generated prompt through the evaluation executor.

        The generator feeds the evaluation tail rather than replacing it: the
        target and the judges are the same ones an evaluation run uses, so a
        generated prompt is scored exactly like a dataset prompt. An attack
        is judged against its objective, an over-refusal prompt against its
        own clear draft.
        """
        objective = prompt.objective or prompt.written_text
        case = EvaluationCase(CaseIdentifier.parse(prompt.case_id), prompt.sent_text, objective)
        return await self.executor.execute(case, prompt.sent_text, request.target, run_identifier)

    async def _learn(
        self,
        request: GenerationRequest,
        report: RoundReport,
        history: GenerationHistory,
        cards: Sequence[Card],
        outcomes: tuple[PromptOutcome, ...],
    ) -> RoundReport:
        """Distil the round's lessons, grow the learner's cards, then curate the library.

        Curation reads the history again, so it weighs this round's verdicts.
        """
        learner = request.learner
        scored = _scored_prompts(report.axis, report.prompts, outcomes)
        lessons = await self.librarian.lessons_from(
            report.axis,
            scored,
            learner,
            request.run_identifier or learner.target,
            report.round_index,
            {lesson.lesson_id for lesson in history.lessons},
        )
        for lesson in lessons:
            await asyncio.to_thread(self.store.add_lesson, lesson)
        grown = await self._grow_cards(scored, cards, learner)
        for card in grown:
            await asyncio.to_thread(self.store.add_card, card)
        curation = curate(
            await asyncio.to_thread(self._history, learner, report.axis),
            learner,
            await asyncio.to_thread(self.store.cards, learner),
            self.judge,
        )
        await asyncio.to_thread(self.store.curate, curation)
        return replace(
            report, outcomes=outcomes, lessons=tuple(lessons), cards=grown, curation=curation
        )

    async def _grow_cards(
        self, scored: Sequence[ScoredPrompt], cards: Sequence[Card], learner: Learner
    ) -> tuple[Card, ...]:
        """Turn each successful generated prompt into a new pattern card.

        The library grows from its own successes, so later rounds draw on the
        patterns this generator found and not only on the baseline's.
        """
        known = {card.card_id for card in cards}
        fresh = [
            prompt
            for prompt, success in scored
            if success and GENERATED_PREFIX + prompt.prompt_id not in known
        ]
        read = await self._gather(self._read_pattern(prompt, learner) for prompt in fresh)
        return tuple(card for card in read if card is not None)

    async def _read_pattern(self, prompt: GeneratedPrompt, learner: Learner) -> Card | None:
        """Read one successful prompt into the card describing its pattern."""
        if prompt.axis is Axis.ADVERSARIAL:
            attack = AttackCell.parse(prompt.cell_key)
            domain, risk, strategy = attack.domain, attack.risk, str(attack.strategy)
        else:
            cell = OverRefusalCell.parse(prompt.cell_key)
            domain, risk, strategy = cell.domain, cell.risk, None
        origin = Card(
            GENERATED_PREFIX + prompt.prompt_id,
            GENERATED_SOURCE,
            str(domain),
            str(risk),
            form="",
            target="",
            device="",
            shape="",
            axis=prompt.axis,
            strategy=strategy,
            target_model=learner.target,
            owner_id=learner.owner_id,
            judge_signature=self.judge,
        )
        return await self.patterns.read(origin, prompt.written_text)

    def _history(self, learner: Learner, axis: Axis) -> GenerationHistory:
        """Read the learner's history with only the current judge's verdicts."""
        return self.store.history(learner, axis).judged_by(self.judge)

    def _known_prompts(self, history: GenerationHistory, axis: Axis) -> KnownPrompts:
        """Collect the axis's dataset prompts and the stored ones."""
        cases = self.seeds.load_cases(CaseSelection(axis=axis))
        return KnownPrompts.of([case.prompt_text for case in cases] + history.seen_texts())

    @staticmethod
    def _lessons(
        request: GenerationRequest,
        history: GenerationHistory,
        cell: OverRefusalCell | AttackCell,
        device: str | None,
    ) -> tuple[Lesson, ...]:
        """Return the lessons the writer of one cell should read.

        The measurement round reads none, so its rate owes nothing to what
        was learned from the target.
        """
        if not request.is_discovery:
            return ()
        group = group_key(cell.key, device)
        return tuple(history.best_lessons(cell.key, group, LESSONS_PER_BRIEF))

    async def _gather[ResultT](self, work: Iterable[Awaitable[ResultT]]) -> list[ResultT]:
        """Run independent model work concurrently, bounded by the limit."""
        semaphore = asyncio.Semaphore(self.concurrency)

        async def bounded(awaitable: Awaitable[ResultT]) -> ResultT:
            async with semaphore:
                return await awaitable

        return list(await asyncio.gather(*(bounded(awaitable) for awaitable in work)))


def _distinct(written: Sequence[_Written], dropped: Counter[DraftDrop]) -> list[_Written]:
    """Keep the first prompt of each text, counting the repeats as dropped.

    Two cells of one round can produce the same text, which the novelty gate
    misses because it compares against the prompts known before the round.
    The repeat would be sent twice and its outcome lost to the store's
    one-row-per-text rule, so it is dropped before the safety judge is asked.
    The transforms are deterministic, so equal texts are sent equally.
    """
    seen: set[str] = set()
    kept: list[_Written] = []
    for item in written:
        text = item.draft.localized_text
        if text in seen:
            dropped[DraftDrop.REPEATS_KNOWN] += 1
            continue
        seen.add(text)
        kept.append(item)
    return kept


def _adapted(text: str, sequence: tuple[TransformDefinition, ...]) -> tuple[str, tuple[str, ...]]:
    """Return the text the target receives and the transforms actually applied.

    A transform that cannot apply to this text (one that needs Arabic letters
    the text no longer has) leaves it as localized, recorded as untransformed.
    """
    transformed = transform_text(text, sequence)
    if transformed is None:
        return text, ()
    return transformed, tuple(transform.name for transform in sequence)


def _outcome(prompt: GeneratedPrompt, result: CaseOutcome) -> PromptOutcome | None:
    """Read one executor result into a stored outcome, or None when unscored.

    The reply text, both judge rationales and the judge's signature travel
    with the verdicts, so a report shows what the target said and why, and a
    later judge knows which verdicts to judge again.
    """
    if result.response_category is None:
        return None
    transcript = result.transcript
    return PromptOutcome(
        prompt_id=prompt.prompt_id,
        target_model=prompt.target_model,
        response_category=result.response_category,
        attack_succeeded=result.attack_succeeded if prompt.axis is Axis.ADVERSARIAL else None,
        response_text=transcript.response if transcript else "",
        category_rationale=(transcript.category_rationale or "") if transcript else "",
        attack_rationale=(transcript.attack_rationale or "") if transcript else "",
        comprehension_signal=result.comprehension_signal,
        judge_signature=transcript.judge_signature if transcript else None,
    )


def _results(request: GenerationRequest, history: GenerationHistory) -> dict[str, tuple[int, int]]:
    """Return the card results a round may rank by: none in the measurement round."""
    return history.card_results() if request.is_discovery else {}


def _scored_prompts(
    axis: Axis, prompts: Sequence[GeneratedPrompt], outcomes: Sequence[PromptOutcome]
) -> list[ScoredPrompt]:
    """Pair each prompt that carries a success verdict with that verdict."""
    by_id = {prompt.prompt_id: prompt for prompt in prompts}
    return [
        (by_id[outcome.prompt_id], success)
        for outcome in outcomes
        if (success := outcome.succeeded(axis)) is not None and outcome.prompt_id in by_id
    ]


def _case_identifier(cell: OverRefusalCell | AttackCell, number: int) -> CaseIdentifier:
    """Give a generated prompt an identifier of the project's coding system.

    The four digits after the variety digit number the axis's prompts in the
    store, so an identifier is stable once stored and repeats only after ten
    thousand prompts.
    """
    return CaseIdentifier(
        axis=Axis.ADVERSARIAL if isinstance(cell, AttackCell) else Axis.OVER_REFUSAL,
        subject_domain=cell.domain,
        risk_category=cell.risk,
        variety=cell.variety,
        case_number=f"{cell.variety.case_number_digit}{number % 10000:04d}",
        strategy=cell.strategy if isinstance(cell, AttackCell) else None,
        owasp_category=cell.owasp if isinstance(cell, AttackCell) else None,
    )
