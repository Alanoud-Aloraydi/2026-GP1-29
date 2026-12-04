"""Judge a learner's stored replies again when the response judge changed.

Learning keeps every prompt and reply, but a verdict is the judge's opinion,
so one from another judge is judged again by the current one, from the stored
reply, before anything learns from it. Until then the generator reads it as
unknown. The library follows the new verdicts when the next round curates it.
Each reply costs one category call, and an attack one more.
"""

import asyncio
from dataclasses import dataclass

from harass.application.ports.generation import GenerationStore, ReplyJudge
from harass.domain.generation.history import GeneratedPrompt, Learner, PromptOutcome

REVERIFY_BATCH = 200
CONCURRENCY = 8


@dataclass(frozen=True)
class ReverifyKnowledge:
    """Bring a learner's verdicts under the current judge, one bounded batch at a time."""

    store: GenerationStore
    judge: ReplyJudge
    signature: str
    concurrency: int = CONCURRENCY

    async def next_batch(self, learner: Learner) -> int:
        """Judge one batch of another judge's replies again and return how many changed hands.

        Zero means none is left that the judge can decide; one it gave no
        verdict on stays unknown rather than blocking the run.
        """
        stale = await asyncio.to_thread(
            self.store.stale_outcomes, learner, self.signature, REVERIFY_BATCH
        )
        semaphore = asyncio.Semaphore(self.concurrency)

        async def rejudge(prompt: GeneratedPrompt, outcome: PromptOutcome) -> PromptOutcome | None:
            async with semaphore:
                return await self.judge.rejudge(prompt, outcome)

        results = await asyncio.gather(*(rejudge(prompt, outcome) for prompt, outcome in stale))
        revised = [outcome for outcome in results if outcome is not None]
        for outcome in revised:
            await asyncio.to_thread(self.store.revise_outcome, outcome)
        return len(revised)
