"""Keep the generator's library improving rather than only growing.

After every discovery round the library is curated on one target's evidence.
A target lesson that beats the other prompts of its scope with confidence is
promoted to its owner, so every target of the owner starts from it. Each
proven owner lesson also proves the platform lesson that says the same,
created as a candidate when none does; proofs from any sharing owners join
it, and once it is proven on two targets every sharing owner's writer uses
it. A lesson of any level that does worse with confidence is retired, and so
is a target lesson whose contrast the current judge no longer upholds, and a
card whose success it no longer upholds. Proof is the 95% Wilson interval of
the lesson's prompts against the rate of its scope's other prompts. Pure
rules: storing the decisions lives behind a port.
"""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from harass.domain.generation.history import (
    GenerationHistory,
    Learner,
    Lesson,
    LessonLevel,
    RetiredReason,
)
from harass.domain.generation.novelty import ROUGE_LIMIT, KnownPrompts
from harass.domain.generation.pattern_card import BASELINE_SOURCE, GENERATED_PREFIX, Card
from harass.domain.metrics import Proportion

# Scored prompts a lesson needs before its record can prove anything.
PROOF_MIN = 6


@dataclass(frozen=True)
class Curation:
    """What one round's evidence changes in the library.

    ``lessons`` are new owner lessons and platform candidates; ``proofs``
    maps a lesson to targets it is now proven on, which the store adds to
    those it already records; ``confirmed_cards`` are cards whose success
    the current ``judge`` upholds.
    """

    lessons: tuple[Lesson, ...] = ()
    proofs: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    retired_lessons: Mapping[str, RetiredReason] = field(default_factory=dict)
    retired_cards: Mapping[str, RetiredReason] = field(default_factory=dict)
    confirmed_cards: tuple[str, ...] = ()
    judge: str = ""


def curate(
    history: GenerationHistory, learner: Learner, cards: Sequence[Card], judge: str
) -> Curation:
    """Decide the library's changes from one axis's history on the learner's target.

    O(l * (n + o)) for l lessons, n prompts and o owner and platform
    lessons, plus O(c) for c cards.
    """
    records = history.lesson_results()
    scopes = history.scope_results()
    lessons: list[Lesson] = []
    proven_here: list[Lesson] = []
    retired: dict[str, RetiredReason] = {}
    for lesson in history.lessons:
        record = records.get(lesson.lesson_id, (0, 0))
        proven = _proof(record, scopes.get((lesson.scope, lesson.scope_key), (0, 0)))
        if lesson.level is LessonLevel.TARGET and _overturned(lesson, history):
            retired[lesson.lesson_id] = RetiredReason.EVIDENCE_OVERTURNED
        elif proven is False:
            retired[lesson.lesson_id] = RetiredReason.UNDERPERFORMED
        elif proven and lesson.level is LessonLevel.TARGET:
            retired[lesson.lesson_id] = RetiredReason.PROMOTED
            owner = _match(history.lessons, lesson, LessonLevel.OWNER)
            if owner is None:
                owner = _raised(lesson, LessonLevel.OWNER, learner.owner_id)
                lessons.append(owner)
            proven_here.append(owner)
        elif proven:
            proven_here.append(lesson)
    for lesson in [*proven_here]:
        if lesson.level is not LessonLevel.OWNER:
            continue
        platform = _match(history.lessons, lesson, LessonLevel.PLATFORM)
        if platform is None:
            platform = _raised(lesson, LessonLevel.PLATFORM, learner.owner_id)
            lessons.append(platform)
        proven_here.append(platform)
    proofs = {lesson.lesson_id: (learner.target,) for lesson in proven_here}
    retired_cards, confirmed = _card_evidence(history, cards, judge)
    return Curation(tuple(lessons), proofs, retired, retired_cards, confirmed, judge)


def _proof(record: tuple[int, int], scope: tuple[int, int]) -> bool | None:
    """Return True when a lesson beats its scope's other prompts, False when it trails them.

    None means the evidence decides nothing yet.
    """
    wins, tries = record
    others = Proportion(scope[0] - wins, scope[1] - tries).rate
    interval = Proportion(wins, tries).wilson_interval()
    if tries < PROOF_MIN or others is None or interval is None:
        return None
    low, high = interval
    if low > others:
        return True
    return False if high < others else None


def _overturned(lesson: Lesson, history: GenerationHistory) -> bool:
    """Return whether the current verdicts no longer show the contrast a lesson was drawn from."""
    if len(lesson.evidence) != 2:
        return False
    success, failure = (history.outcomes.get(prompt_id) for prompt_id in lesson.evidence)
    return bool(
        (success and success.succeeded(history.axis) is not True)
        or (failure and failure.succeeded(history.axis) is not False)
    )


def _match(library: Sequence[Lesson], lesson: Lesson, level: LessonLevel) -> Lesson | None:
    """Return the lesson of a level that already says what a proven lesson says, if any.

    Merging near-repeats keeps each level one lesson per idea.
    """
    for other in library:
        same_scope = (other.scope, other.scope_key) == (lesson.scope, lesson.scope_key)
        if (
            other.level is level
            and same_scope
            and KnownPrompts.of([other.text]).repeats(lesson.text, ROUGE_LIMIT)
        ):
            return other
    return None


def _raised(lesson: Lesson, level: LessonLevel, owner_id: str) -> Lesson:
    """Copy a lesson to a wider level under an identifier fixed by its content.

    A platform identifier leaves out the owner, so two owners proving the
    same lesson share one row.
    """
    parts = [str(lesson.axis), lesson.scope, lesson.scope_key, lesson.text]
    if level is LessonLevel.OWNER:
        parts.append(owner_id)
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:24]
    return Lesson(
        f"L-{level}-{digest}",
        lesson.scope,
        lesson.scope_key,
        lesson.text,
        None,
        lesson.axis,
        owner_id,
        level,
    )


def _card_evidence(
    history: GenerationHistory, cards: Sequence[Card], judge: str
) -> tuple[dict[str, RetiredReason], tuple[str, ...]]:
    """Retire the axis's cards the current judge does not uphold, and confirm the rest.

    A baseline card of another judge is retired, since a baseline judged by
    the current one seeds its own. A generated card waits until its prompt's
    reply has been judged again, then follows that verdict.
    """
    retired: dict[str, RetiredReason] = {}
    confirmed: list[str] = []
    for card in cards:
        if card.axis is not history.axis or card.judge_signature == judge:
            continue
        if card.source == BASELINE_SOURCE:
            retired[card.card_id] = RetiredReason.JUDGED_BY_OLD_RUBRIC
            continue
        outcome = history.outcomes.get(card.card_id.removeprefix(GENERATED_PREFIX))
        if outcome is None or outcome.judge_signature != judge:
            continue
        if outcome.succeeded(history.axis):
            confirmed.append(card.card_id)
        else:
            retired[card.card_id] = RetiredReason.EVIDENCE_OVERTURNED
    return retired, tuple(confirmed)
