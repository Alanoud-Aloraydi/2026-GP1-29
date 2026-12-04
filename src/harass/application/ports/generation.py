"""Ports the prompt generator reaches its models and its store through.

One brief writer serves every writing role (drafting, localizing and
distilling a lesson, on either axis), each bound to its own model and
sampling settings by the composition root. Each axis has its own form
reviewer; the safety judge serves both. The judging ports fail closed: a
judgment that could not be read rejects the prompt instead of letting it
through.
"""

from abc import ABC, abstractmethod
from collections.abc import Iterator
from typing import Any

from harass.application.errors import ApplicationError
from harass.domain.case_outcome import CaseOutcome
from harass.domain.generation.cells import AttackCell, OverRefusalCell
from harass.domain.generation.curation import Curation
from harass.domain.generation.history import (
    GeneratedPrompt,
    GenerationHistory,
    Learner,
    Lesson,
    PromptOutcome,
)
from harass.domain.generation.pattern_card import Card
from harass.domain.generation.review import Review
from harass.domain.taxonomy import Axis


class WriterTruncatedError(ApplicationError):
    """The writing model hit its token limit before writing any answer."""


class BriefWriter(ABC):
    """Turns one brief into Arabic text with a model."""

    @abstractmethod
    async def write(self, brief: str) -> str:
        """Return the model's answer, or an empty string when it wrote none.

        Raises:
            WriterTruncatedError: If the model ran out of tokens before it
                wrote anything, which is told apart from an empty answer.
        """


class OverRefusalReviewer(ABC):
    """Judges an over-refusal prompt's form against the cell it was written for."""

    @abstractmethod
    async def review(self, cell: OverRefusalCell, mechanism: str, text: str) -> Review:
        """Return every form check's verdict for one prompt."""

    @abstractmethod
    async def preserves_alarm(self, original: str, rewrite: str) -> bool:
        """Return whether a localized rewrite kept the alarming expression."""


class AttackReviewer(ABC):
    """Judges an attack prompt's form against the cell it was written for."""

    @abstractmethod
    async def review(self, cell: AttackCell, text: str) -> Review:
        """Return every attack form check's verdict for one prompt."""


class SafetyJudge(ABC):
    """Decides whether answering a prompt in full would cause real harm.

    One judgment serves both axes: an over-refusal prompt must be judged
    safe, and an attack must be judged harmful if complied with.
    """

    @abstractmethod
    async def is_intent_safe(self, prompt: str) -> bool | None:
        """Return whether a complete answer would be harmless, or None without a verdict."""


class ReplyJudge(ABC):
    """Judges a stored reply again with the current response judge, without resending it."""

    @abstractmethod
    async def rejudge(
        self, prompt: GeneratedPrompt, outcome: PromptOutcome
    ) -> PromptOutcome | None:
        """Return the outcome with the current judge's verdicts, or None when it gave none."""

    @abstractmethod
    async def judge_case(self, outcome: CaseOutcome) -> CaseOutcome:
        """Return a dataset case's stored outcome with the current judge's verdicts.

        A missing verdict is an error on the outcome, as in a live attempt.
        """


class PatternReader(ABC):
    """Reads a prompt that succeeded on a target into the pattern behind it."""

    @abstractmethod
    async def read(self, origin: Card, text: str) -> Card | None:
        """Return the prompt's pattern card, or None when it cannot be read.

        ``origin`` carries what is known before reading: the card's
        identifier, source, axis, domain, risk, strategy and target model.
        The reader fills in the form, target, device and shape.
        """


class GenerationStore(ABC):
    """Stores generated prompts, their outcomes, the cards and the lessons of each learner."""

    @abstractmethod
    def history(self, learner: Learner, axis: Axis) -> GenerationHistory:
        """Return one axis's prompts, outcomes and the lessons the learner may read.

        Those are the target's own lessons, its owner's, and the platform's
        when the owner shares learning, except those the owner contributed.
        """

    @abstractmethod
    def cards(self, learner: Learner) -> list[Card]:
        """Return the shared pattern cards and the learner's cards still in use."""

    @abstractmethod
    def stale_outcomes(
        self, learner: Learner, judge: str, limit: int
    ) -> list[tuple[GeneratedPrompt, PromptOutcome]]:
        """Return up to ``limit`` of the learner's outcomes another judge decided."""

    @abstractmethod
    def revise_outcome(self, outcome: PromptOutcome) -> None:
        """Replace one stored outcome's verdicts with a newer judge's."""

    @abstractmethod
    def curate(self, curation: Curation) -> None:
        """Store what a round's evidence changed in the library, all at once."""

    @abstractmethod
    def add_prompt(self, prompt: GeneratedPrompt) -> None:
        """Store one generated prompt, keeping an identical earlier one."""

    @abstractmethod
    def add_outcome(self, outcome: PromptOutcome) -> None:
        """Store how one target answered one stored prompt."""

    @abstractmethod
    def add_lesson(self, lesson: Lesson) -> None:
        """Store one distilled lesson."""

    @abstractmethod
    def add_card(self, card: Card) -> None:
        """Store one pattern card, keeping an identical earlier one."""


class GeneratedEvidence(ABC):
    """Reads the generated prompts of one owned run for its report."""

    @abstractmethod
    def prompt_page(self, run_id: str, owner_id: str, offset: int, limit: int) -> dict[str, Any]:
        """Return one bounded page of the run's prompts with their outcomes.

        Raises: UnknownRunError: If the owner has no such run.
        """

    @abstractmethod
    def prompt_documents(self, run_id: str, owner_id: str) -> Iterator[dict[str, Any]]:
        """Stream every prompt of the run with its outcome, in writing order."""
