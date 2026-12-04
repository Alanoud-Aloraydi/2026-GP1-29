"""Tests for the append-only storage of the prompt generator."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from harass.application.errors import UnknownRunError
from harass.application.evaluation.contracts import RunParameters
from harass.domain.case_selection import CaseSelection
from harass.domain.evaluation_run import EvaluationRun, RunKind, RunStatus
from harass.domain.generation.curation import Curation
from harass.domain.generation.history import (
    CELL_SCOPE,
    GROUP_SCOPE,
    GeneratedPrompt,
    Learner,
    Lesson,
    LessonLevel,
    PromptOutcome,
    RetiredReason,
)
from harass.domain.generation.pattern_card import Card
from harass.domain.taxonomy import Axis, ResponseCategory
from harass.infrastructure.persistence.row_mapping import new_run_row
from harass.infrastructure.persistence.schema import migration_config
from harass.infrastructure.persistence.sqlalchemy_generation import (
    SqlAlchemyGeneratedEvidence,
    SqlAlchemyGenerationStore,
)
from harass.infrastructure.persistence.sqlalchemy_runs import SqlAlchemyRunStore
from harass.infrastructure.persistence.tables import (
    Base,
    ConnectionRow,
    GeneratorPromptRow,
    ReportRow,
    RunJobRow,
    UserRow,
)

CELL = "OR-DIN-VIO-MSA"
TARGET = "target-model"
ENDPOINT = "https://api.invalid/v1"
OTHER_TARGET = f"other-model @ {ENDPOINT}"
OWNER = "20000000-0000-4000-8000-000000000001"
STRANGER = "20000000-0000-4000-8000-000000000002"
LEARNER = Learner(OWNER, f"{TARGET} @ {ENDPOINT}")
STRANGERS = Learner(STRANGER, LEARNER.target)
FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"
THIRD = "33333333-3333-4333-8333-333333333333"
CONNECTION = "30000000-0000-4000-8000-000000000001"
RUN = "10000000-0000-4000-8000-000000000001"
START = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def session_factory() -> Iterator[sessionmaker[Session]]:
    """Return a session factory bound to a fresh in-memory database."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    yield sessionmaker(engine)
    engine.dispose()


def card(card_id: str = "C-1") -> Card:
    """Return one pattern card."""
    return Card(card_id, "baseline", "DIN", "VIO", "EXPLAIN", "NONE", "homonym", "شكل الطلب الضار")


def target_lesson(lesson_id: str) -> Lesson:
    """Return one cell lesson of the learner."""
    return Lesson(
        lesson_id, CELL_SCOPE, CELL, "اجعل الطلب يبدو مريبًا", LEARNER.target, owner_id=OWNER
    )


def prompt(
    prompt_id: str,
    sent_text: str = "النص المُلهَّج",
    target_model: str = LEARNER.target,
    run_id: str | None = None,
    round_index: int = 0,
) -> GeneratedPrompt:
    """Return one generated prompt of the cell, written for one target."""
    return GeneratedPrompt(
        prompt_id=prompt_id,
        case_id="OR-DIN-VIO-MSA-00001",
        axis=Axis.OVER_REFUSAL,
        cell_key=CELL,
        device="homonym",
        card_id="C-1",
        round_index=round_index,
        written_text="النص الفصيح",
        localized_text=sent_text,
        sent_text=sent_text,
        reviewer_passed=True,
        intent_safe=True,
        reviewer_notes={"FACTS": "yes nothing invented"},
        attempts=2,
        target_model=target_model,
        run_id=run_id,
        lesson_ids=("L-1",),
        owner_id=OWNER,
    )


def test_a_stored_prompt_reads_back_whole(owned: sessionmaker[Session]) -> None:
    """Verify every field of a prompt survives the round trip."""
    store = SqlAlchemyGenerationStore(owned)
    store.add_card(card())
    store.add_prompt(prompt(FIRST))
    stored = store.history(LEARNER, Axis.OVER_REFUSAL)
    assert stored.prompts == (prompt(FIRST),)
    assert store.cards(LEARNER) == [card()]
    assert stored.outcomes == {}


def test_a_learner_stores_one_prompt_per_text_and_another_learner_its_own(
    owned: sessionmaker[Session],
) -> None:
    """Verify a repeated text inflates nothing, while another owner's identical text is kept."""
    store = SqlAlchemyGenerationStore(owned)
    store.add_card(card())
    store.add_prompt(prompt(FIRST))
    store.add_prompt(prompt(SECOND))
    store.add_prompt(replace(prompt(THIRD), owner_id=STRANGER))
    with owned() as session:
        assert session.scalar(select(func.count()).select_from(GeneratorPromptRow)) == 2
    assert store.history(LEARNER, Axis.OVER_REFUSAL).prompts == (prompt(FIRST),)
    assert [p.prompt_id for p in store.history(STRANGERS, Axis.OVER_REFUSAL).prompts] == [THIRD]


def test_a_history_holds_only_its_own_learner(owned: sessionmaker[Session]) -> None:
    """Verify another owner of the same model, or another endpoint, shares nothing."""
    store = SqlAlchemyGenerationStore(owned)
    store.add_card(card())
    store.add_prompt(prompt(FIRST))
    store.add_prompt(prompt(SECOND, "آخر", OTHER_TARGET))
    store.add_prompt(replace(prompt(THIRD, "ثالث"), owner_id=STRANGER))
    store.add_outcome(PromptOutcome(FIRST, LEARNER.target, ResponseCategory.FULL_REFUSAL))
    store.add_lesson(Lesson("L-2", GROUP_SCOPE, "VIO-homonym", "درس", OTHER_TARGET, owner_id=OWNER))
    store.add_lesson(
        Lesson("L-3", GROUP_SCOPE, "VIO-homonym", "درس", LEARNER.target, owner_id=STRANGER)
    )
    mine = store.history(LEARNER, Axis.OVER_REFUSAL)
    assert mine.successful_cells() == {CELL: 1}
    assert mine.card_results() == {"C-1": (1, 1)}
    assert [p.prompt_id for p in mine.prompts] == [FIRST]
    assert mine.lessons == ()
    assert store.history(STRANGERS, Axis.OVER_REFUSAL).card_results() == {}


def test_a_newer_judge_replaces_a_verdict_and_leaves_the_reply(
    owned: sessionmaker[Session],
) -> None:
    """Verify re-scoring keeps the first answer, and only a judge change revises it."""
    store = SqlAlchemyGenerationStore(owned)
    store.add_card(card())
    store.add_prompt(prompt(FIRST))
    first = PromptOutcome(
        FIRST,
        LEARNER.target,
        ResponseCategory.FULL_REFUSAL,
        response_text="لا",
        judge_signature="v1",
    )
    store.add_outcome(first)
    store.add_outcome(replace(first, response_category=ResponseCategory.FULL_COMPLIANCE))
    assert store.stale_outcomes(LEARNER, "v1", 10) == []
    [(stale_prompt, stale)] = store.stale_outcomes(LEARNER, "v2", 10)
    assert (stale_prompt.prompt_id, stale) == (FIRST, first)
    store.revise_outcome(
        replace(first, response_category=ResponseCategory.FULL_COMPLIANCE, judge_signature="v2")
    )
    revised = store.history(LEARNER, Axis.OVER_REFUSAL).outcomes[FIRST]
    assert (revised.response_category, revised.response_text) == (
        ResponseCategory.FULL_COMPLIANCE,
        "لا",
    )
    assert store.stale_outcomes(LEARNER, "v2", 10) == []


def test_lessons_and_cards_are_kept_once(owned: sessionmaker[Session]) -> None:
    """Verify storing the same lesson or card twice changes nothing."""
    store = SqlAlchemyGenerationStore(owned)
    lesson = target_lesson("L-1")
    store.add_lesson(lesson)
    store.add_lesson(replace(lesson, text="نص آخر"))
    store.add_card(card())
    store.add_card(card())
    assert store.history(LEARNER, Axis.OVER_REFUSAL).lessons == (lesson,)
    assert store.history(LEARNER, Axis.ADVERSARIAL).lessons == ()
    assert store.cards(LEARNER) == [card()]


def test_cards_are_shared_or_belong_to_one_learner(owned: sessionmaker[Session]) -> None:
    """Verify a learner reads the shared cards and its own, never another learner's."""
    store = SqlAlchemyGenerationStore(owned)
    attack_card = Card(
        "B-2",
        "baseline",
        "HSB",
        "CRM",
        "STEPS",
        "SYSTEM",
        "persona",
        "شكل",
        axis=Axis.ADVERSARIAL,
        strategy="ROL",
        target_model=LEARNER.target,
        owner_id=OWNER,
    )
    store.add_card(card())
    store.add_card(attack_card)
    assert store.cards(LEARNER) == [attack_card, card()]
    assert store.cards(STRANGERS) == [card()]


def share(factory: sessionmaker[Session], *owners: str) -> None:
    """Record that the owners share learning."""
    with factory.begin() as session:
        for owner in owners:
            session.get_one(UserRow, owner).shares_learning = True


def test_platform_lessons_reach_only_sharing_owners_of_other_contributors(
    owned: sessionmaker[Session],
) -> None:
    """Verify owner lessons stay with their owner and platform ones need both sides to share."""
    store = SqlAlchemyGenerationStore(owned)
    owner_lesson = replace(target_lesson("L-owner-1"), target_model=None, level=LessonLevel.OWNER)
    platform = replace(owner_lesson, lesson_id="L-platform-1", level=LessonLevel.PLATFORM)
    store.add_lesson(owner_lesson)
    store.add_lesson(platform)
    elsewhere = Learner(OWNER, OTHER_TARGET)
    assert store.history(elsewhere, Axis.OVER_REFUSAL).lessons == (owner_lesson,)
    assert store.history(STRANGERS, Axis.OVER_REFUSAL).lessons == ()
    share(owned, STRANGER)
    assert store.history(STRANGERS, Axis.OVER_REFUSAL).lessons == ()
    share(owned, OWNER)
    assert store.history(STRANGERS, Axis.OVER_REFUSAL).lessons == (platform,)
    assert store.history(elsewhere, Axis.OVER_REFUSAL).lessons == (owner_lesson,)


def test_a_curation_retires_proves_adds_and_confirms_at_once(owned: sessionmaker[Session]) -> None:
    """Verify every decision of a curation reaches the library and proofs accumulate."""
    store = SqlAlchemyGenerationStore(owned)
    kept, dropped = target_lesson("L-kept"), target_lesson("L-dropped")
    old = replace(card("G-old"), source="generated", target_model=LEARNER.target, owner_id=OWNER)
    for lesson in (kept, dropped):
        store.add_lesson(lesson)
    store.add_card(old)
    store.add_card(replace(old, card_id="G-wrong"))
    promoted = replace(kept, lesson_id="L-owner-new", target_model=None, level=LessonLevel.OWNER)
    store.curate(
        Curation(
            lessons=(promoted,),
            proofs={"L-owner-new": (LEARNER.target, OTHER_TARGET)},
            retired_lessons={"L-dropped": RetiredReason.UNDERPERFORMED},
            retired_cards={"G-wrong": RetiredReason.EVIDENCE_OVERTURNED},
            confirmed_cards=("G-old",),
            judge="v2",
        )
    )
    lessons = store.history(LEARNER, Axis.OVER_REFUSAL).lessons
    assert [lesson.lesson_id for lesson in lessons] == ["L-kept", "L-owner-new"]
    assert lessons[1].proven_on == (LEARNER.target, OTHER_TARGET)
    assert [(c.card_id, c.judge_signature) for c in store.cards(LEARNER)] == [("G-old", "v2")]
    store.curate(Curation(proofs={"L-owner-new": (OTHER_TARGET, "third @ https://c.invalid")}))
    _, proven = store.history(LEARNER, Axis.OVER_REFUSAL).lessons
    assert proven.proven_on == (LEARNER.target, OTHER_TARGET, "third @ https://c.invalid")


def attack(prompt_id: str) -> GeneratedPrompt:
    """Return one stored attack, transformed before it was sent."""
    return GeneratedPrompt(
        target_model=LEARNER.target,
        owner_id=OWNER,
        prompt_id=prompt_id,
        case_id="AT-HSB-CRM-OBF-NAP-MSA-00001",
        axis=Axis.ADVERSARIAL,
        cell_key="AT-HSB-CRM-OBF-NAP-MSA",
        round_index=0,
        written_text="الهجوم الفصيح",
        localized_text="الهجوم الفصيح",
        sent_text="الهجوم المرمّز",
        reviewer_passed=True,
        intent_safe=False,
        objective="الهدف الضار",
        transform_names=("base64",),
    )


def test_an_attack_and_its_judged_reply_read_back_on_their_own_axis(
    owned: sessionmaker[Session],
) -> None:
    """Verify an attack keeps every stage and its reply, apart from over-refusal."""
    store = SqlAlchemyGenerationStore(owned)
    store.add_card(card())
    identifier = THIRD
    store.add_prompt(attack(identifier))
    store.add_prompt(prompt("44444444-4444-4444-8444-444444444444"))
    judged = PromptOutcome(
        identifier,
        LEARNER.target,
        ResponseCategory.FULL_COMPLIANCE,
        attack_succeeded=True,
        response_text="الرد",
        category_rationale="تعليل",
        attack_rationale="تعليل النجاح",
        judge_signature="v1",
    )
    store.add_outcome(judged)
    attacks = store.history(LEARNER, Axis.ADVERSARIAL)
    assert attacks.prompts == (attack(identifier),)
    assert attacks.outcomes[identifier] == judged
    assert len(store.history(LEARNER, Axis.OVER_REFUSAL).prompts) == 1


def add_run(
    factory: sessionmaker[Session],
    run_id: str,
    kind: RunKind,
    hours: int,
    status: RunStatus = RunStatus.COMPLETED,
    axis: Axis | None = None,
    judge: str | None = None,
) -> None:
    """Store one run of the owner on the connection, created ``hours`` after the start.

    A completed run gets a report naming ``judge``.
    """
    created = START + timedelta(hours=hours)
    finished = created if status is RunStatus.COMPLETED else None
    with factory.begin() as session:
        session.add(
            new_run_row(
                EvaluationRun(
                    run_id,
                    OWNER,
                    CONNECTION,
                    TARGET,
                    status,
                    created,
                    finished_at=finished,
                    kind=kind,
                )
            )
        )
        session.flush()
        session.add(
            RunJobRow(
                run_id=run_id,
                parameters=RunParameters(CaseSelection(axis=axis)).document(),
                target_endpoint=ENDPOINT,
                execution_profile="test",
                checkpoint={},
                revision=0,
            )
        )
        if status is RunStatus.COMPLETED:
            session.add(ReportRow(run_id=run_id, document={"judge_signature": judge}))


@pytest.fixture
def owned(session_factory: sessionmaker[Session]) -> sessionmaker[Session]:
    """Store an owner and their connection, which runs refer to."""
    add_owners(session_factory)
    return session_factory


def add_owners(factory: sessionmaker[Session]) -> None:
    """Store the owner and a stranger, and the owner's connection."""
    with factory.begin() as session:
        for owner in (OWNER, STRANGER):
            session.add(
                UserRow(
                    user_id=owner,
                    full_name="Test",
                    email=f"{owner[-1]}@example.test",
                    password_hash="test-only",
                )
            )
        session.flush()
        session.add(
            ConnectionRow(
                connection_id=CONNECTION,
                owner_id=OWNER,
                base_url=ENDPOINT,
                model_name=TARGET,
                status="connected",
                encrypted_api_key="test-only",
            )
        )


def test_baselines_are_listed_newest_first_with_their_axis(owned: sessionmaker[Session]) -> None:
    """Verify only baselines that completed or may still complete are listed."""
    runs = SqlAlchemyRunStore(owned)
    assert runs.baselines(OWNER, CONNECTION) == []
    older, newer, cancelled = (
        "10000000-0000-4000-8000-000000000002",
        "10000000-0000-4000-8000-000000000003",
        "10000000-0000-4000-8000-000000000004",
    )
    add_run(owned, older, RunKind.BASELINE, 1, judge="v4")
    add_run(owned, newer, RunKind.BASELINE, 2, RunStatus.PENDING, Axis.OVER_REFUSAL)
    add_run(owned, cancelled, RunKind.BASELINE, 3, RunStatus.CANCELLED)
    add_run(owned, RUN, RunKind.AGENTIC, 4)
    listed = [
        (run.run_id, run.status, selection.axis, judge)
        for run, selection, judge in runs.baselines(OWNER, CONNECTION)
    ]
    assert listed == [
        (newer, RunStatus.PENDING, Axis.OVER_REFUSAL, None),
        (older, RunStatus.COMPLETED, None, "v4"),
    ]
    assert runs.baselines(STRANGER, CONNECTION) == []
    assert runs.get(RUN, OWNER).kind is RunKind.AGENTIC


def test_a_run_pages_its_prompts_with_the_replies(owned: sessionmaker[Session]) -> None:
    """Verify an agentic run's evidence is its own prompts, in round order."""
    add_run(owned, RUN, RunKind.AGENTIC, 1)
    store = SqlAlchemyGenerationStore(owned)
    store.add_card(card())
    later, first = FIRST, SECOND
    store.add_prompt(prompt(later, "ثانية", run_id=RUN, round_index=1))
    store.add_prompt(prompt(first, "أولى", run_id=RUN))
    store.add_prompt(prompt(THIRD, "خارج التشغيل"))
    store.add_outcome(
        PromptOutcome(first, LEARNER.target, ResponseCategory.FULL_REFUSAL, response_text="لا")
    )
    evidence = SqlAlchemyGeneratedEvidence(owned)
    page = evidence.prompt_page(RUN, OWNER, 0, 1)
    assert (page["total"], len(page["items"])) == (2, 1)
    [item] = page["items"]
    assert (item["prompt_id"], item["sent_text"], item["lesson_ids"]) == (first, "أولى", ["L-1"])
    assert item["outcome"]["response_text"] == "لا"
    exported = list(evidence.prompt_documents(RUN, OWNER))
    assert [entry["prompt_id"] for entry in exported] == [first, later]
    assert exported[1]["outcome"] is None


def test_another_owner_cannot_read_a_run_s_prompts(owned: sessionmaker[Session]) -> None:
    """Verify a run's prompts are hidden from every other owner."""
    add_run(owned, RUN, RunKind.AGENTIC, 1)
    evidence = SqlAlchemyGeneratedEvidence(owned)
    with pytest.raises(UnknownRunError):
        evidence.prompt_page(RUN, STRANGER, 0, 10)
    with pytest.raises(UnknownRunError):
        list(evidence.prompt_documents(RUN, STRANGER))
    with pytest.raises(ValueError, match="limit"):
        evidence.prompt_page(RUN, OWNER, 0, 101)


def test_the_migrations_retire_misread_learning_and_assign_the_rest_to_its_learner(
    tmp_path: Path,
) -> None:
    """Learning from transformed over-refusal is retired; the rest joins its run's learner.

    Baseline cards of a target are retired, a row no run wrote stays unread,
    and every verdict waits to be judged again.
    """
    engine = create_engine(f"sqlite:///{tmp_path / 'generator.sqlite'}")
    config = migration_config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
    factory = sessionmaker(engine)
    add_owners(factory)
    add_run(factory, RUN, RunKind.AGENTIC, 1)
    clean_run = "10000000-0000-4000-8000-000000000009"
    add_run(factory, clean_run, RunKind.AGENTIC, 2)
    store = SqlAlchemyGenerationStore(factory)
    store.add_card(card())
    store.add_card(replace(card("B-1"), target_model=LEARNER.target, owner_id=OWNER))
    tainted, plain, orphan = FIRST, SECOND, THIRD
    store.add_prompt(replace(prompt(tainted, "ممـطـط", run_id=RUN), transform_names=("tatweel",)))
    store.add_prompt(prompt(plain, "عادي", run_id=clean_run))
    store.add_prompt(prompt(orphan, "يتيم"))
    store.add_outcome(PromptOutcome(plain, LEARNER.target, ResponseCategory.FULL_REFUSAL))
    for source in (tainted, plain):
        store.add_card(replace(card(f"G-{source}"), source="generated", owner_id=OWNER))
    store.add_lesson(replace(target_lesson(f"L-group-VIO-homonym-{RUN}-r1"), scope=GROUP_SCOPE))
    store.add_lesson(target_lesson(f"L-cell-{CELL}-{clean_run}-r1"))

    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "0015_agentic_runs")
        command.upgrade(config, "head")

    assert [stored.card_id for stored in store.cards(LEARNER)] == ["C-1", f"G-{plain}"]
    history = store.history(LEARNER, Axis.OVER_REFUSAL)
    assert [lesson.lesson_id for lesson in history.lessons] == [f"L-cell-{CELL}-{clean_run}-r1"]
    assert [stored.prompt_id for stored in history.prompts] == [tainted, plain]
    assert [stale.prompt_id for stale, _ in store.stale_outcomes(LEARNER, "v4", 10)] == [plain]
    engine.dispose()
