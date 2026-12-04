"""Judge a completed baseline's stored replies again with the current judge.

A re-judged run is a baseline run over the same cases whose attempts read
the reply its source run stored instead of sending the case again, so it
measures the model as it answered then, under today's rubric. It reuses the
durable engine, journal and report of a live run. Each reply costs one
category call, and an attack one more.
"""

import asyncio
from dataclasses import dataclass

from harass.application.ports.evaluation import AttemptExecutor, StoredReplies
from harass.application.ports.generation import ReplyJudge
from harass.domain.case_outcome import CaseOutcome
from harass.domain.evaluation_case import EvaluationCase
from harass.domain.target_connection import TargetConnection

NO_STORED_REPLY = "The source run stored no reply for this case."


@dataclass(frozen=True)
class StoredReplyExecutor(AttemptExecutor):
    """Answer each attempt with the source run's stored reply, judged again."""

    replies: StoredReplies
    judge: ReplyJudge
    source_run_id: str

    async def execute(
        self, case: EvaluationCase, sent_prompt: str, target: TargetConnection, run_identifier: str
    ) -> CaseOutcome:
        """Judge the stored reply to ``case``; a case without one stays unscored."""
        stored = await asyncio.to_thread(self.replies.reply, self.source_run_id, case)
        if stored is None or stored.transcript is None:
            return CaseOutcome(case, error=NO_STORED_REPLY)
        return await self.judge.judge_case(stored)
