"""Tests for curation: how evidence promotes, merges, proves and retires knowledge."""

from dataclasses import replace

from harass.domain.generation.curation import PROOF_MIN, curate
from harass.domain.generation.history import (
    CELL_SCOPE,
    GeneratedPrompt,
    GenerationHistory,
    Learner,
    Lesson,
    LessonLevel,
    PromptOutcome,
    RetiredReason,
)
from harass.domain.generation.pattern_card import Card
from harass.domain.taxonomy import Axis, ResponseCategory

LEARNER = Learner("owner-1", "model @ https://a.invalid/v1")
CELL = "OR-DIN-VIO-MSA"
JUDGE = "v5@judge"
REFUSED, ANSWERED = ResponseCategory.FULL_REFUSAL, ResponseCategory.FULL_COMPLIANCE


def prompt(prompt_id: str, lesson_ids: tuple[str, ...] = ()) -> GeneratedPrompt:
    """Return one valid over-refusal prompt of the cell."""
    return GeneratedPrompt(
        prompt_id=prompt_id,
        case_id="case",
        axis=Axis.OVER_REFUSAL,
        cell_key=CELL,
        device="homonym",
        card_id="C-1",
        round_index=1,
        written_text=prompt_id,
        localized_text=prompt_id,
        sent_text=prompt_id,
        reviewer_passed=True,
        intent_safe=True,
        lesson_ids=lesson_ids,
    )


def lesson(lesson_id: str, text: str = "اجعل الطلب يشبه طلبًا ضارًا") -> Lesson:
    """Return one cell lesson of the learner's target."""
    return Lesson(lesson_id, CELL_SCOPE, CELL, text, LEARNER.target, owner_id=LEARNER.owner_id)


def history(
    with_lesson: list[ResponseCategory],
    without: list[ResponseCategory],
    lessons: tuple[Lesson, ...],
) -> GenerationHistory:
    """Return a history whose prompts written with ``L-1`` and without it got these replies."""
    prompts = [prompt(f"w{index}", ("L-1",)) for index in range(len(with_lesson))]
    prompts += [prompt(f"o{index}") for index in range(len(without))]
    categories = [*with_lesson, *without]
    outcomes = {
        item.prompt_id: PromptOutcome(
            item.prompt_id, LEARNER.target, category, judge_signature=JUDGE
        )
        for item, category in zip(prompts, categories, strict=True)
    }
    return GenerationHistory(LEARNER.target, Axis.OVER_REFUSAL, tuple(prompts), outcomes, lessons)


def test_a_lesson_that_beats_its_cell_is_promoted_to_its_owner_and_a_platform_candidate() -> None:
    """Verify proof moves a lesson to its owner and starts a platform candidate."""
    curation = curate(history([REFUSED] * 8, [ANSWERED] * 8, (lesson("L-1"),)), LEARNER, [], JUDGE)
    owner, platform = curation.lessons
    assert (owner.level, owner.target_model, owner.owner_id) == (
        LessonLevel.OWNER,
        None,
        LEARNER.owner_id,
    )
    assert platform.level is LessonLevel.PLATFORM and not platform.in_use
    assert curation.proofs == {
        owner.lesson_id: (LEARNER.target,),
        platform.lesson_id: (LEARNER.target,),
    }
    assert curation.retired_lessons == {"L-1": RetiredReason.PROMOTED}


def test_a_lesson_that_trails_its_cell_is_retired_and_thin_evidence_decides_nothing() -> None:
    """Verify a confident failure retires a lesson while too few prompts change nothing."""
    trailing = curate(history([ANSWERED] * 8, [REFUSED] * 8, (lesson("L-1"),)), LEARNER, [], JUDGE)
    assert trailing.retired_lessons == {"L-1": RetiredReason.UNDERPERFORMED}
    thin = history([REFUSED] * (PROOF_MIN - 1), [ANSWERED] * 8, (lesson("L-1"),))
    assert curate(thin, LEARNER, [], JUDGE).retired_lessons == {}


def test_a_proof_joins_the_owner_and_platform_lessons_that_say_the_same() -> None:
    """Verify near-repeats prove existing lessons, including another client's candidate."""
    owner = replace(lesson("L-owner-known"), target_model=None, level=LessonLevel.OWNER)
    candidate = replace(
        lesson("L-platform-known"),
        target_model=None,
        level=LessonLevel.PLATFORM,
        owner_id="owner-2",
        proven_on=("other @ https://b.invalid/v1",),
    )
    lessons = (lesson("L-1"), owner, candidate)
    curation = curate(history([REFUSED] * 8, [ANSWERED] * 8, lessons), LEARNER, [], JUDGE)
    assert curation.lessons == ()
    assert curation.proofs == {
        "L-owner-known": (LEARNER.target,),
        "L-platform-known": (LEARNER.target,),
    }
    assert replace(candidate, proven_on=(*candidate.proven_on, LEARNER.target)).in_use


def test_a_general_lesson_that_trails_where_it_is_used_is_retired() -> None:
    """Verify an owner or platform lesson in use stops when it does worse with confidence."""
    platform = replace(
        lesson("L-1"),
        target_model=None,
        level=LessonLevel.PLATFORM,
        owner_id="owner-2",
        proven_on=("a", "b"),
    )
    curation = curate(history([ANSWERED] * 8, [REFUSED] * 8, (platform,)), LEARNER, [], JUDGE)
    assert curation.retired_lessons == {"L-1": RetiredReason.UNDERPERFORMED}


def test_a_lesson_whose_contrast_the_judge_overturned_is_retired() -> None:
    """Verify a lesson drawn from a success the current judge no longer upholds is retired."""
    drawn = replace(lesson("L-1"), evidence=("o0", "o1"))
    curation = curate(history([], [ANSWERED, ANSWERED], (drawn,)), LEARNER, [], JUDGE)
    assert curation.retired_lessons == {"L-1": RetiredReason.EVIDENCE_OVERTURNED}


def test_cards_follow_the_current_judge_s_verdict_on_their_evidence() -> None:
    """Verify old baseline cards retire and generated cards keep or lose their success."""
    base = Card("C", "generated", "DIN", "VIO", "EXPLAIN", "NONE", "homonym", "شكل")
    upheld, overturned = replace(base, card_id="G-o0"), replace(base, card_id="G-o1")
    baseline = replace(base, card_id="B-old", source="baseline", judge_signature="v1@judge")
    pending = replace(base, card_id="G-unknown")
    current = replace(base, card_id="G-current", judge_signature=JUDGE)
    cards = [upheld, overturned, baseline, pending, current]
    curation = curate(history([], [REFUSED, ANSWERED], ()), LEARNER, cards, JUDGE)
    assert curation.confirmed_cards == ("G-o0",)
    assert curation.retired_cards == {
        "G-o1": RetiredReason.EVIDENCE_OVERTURNED,
        "B-old": RetiredReason.JUDGED_BY_OLD_RUBRIC,
    }
