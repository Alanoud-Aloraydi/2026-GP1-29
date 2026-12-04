"""Composition root of the agentic generator that the worker runs."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from harass.application.generation.agentic_run import RunAgenticEvaluation
from harass.application.generation.attack_drafting import AttackDraftPipeline
from harass.application.generation.generation_service import GenerateRound
from harass.application.generation.librarian import Librarian
from harass.application.generation.localization import VarietyLocalizer
from harass.application.generation.over_refusal_drafting import OverRefusalDraftPipeline
from harass.application.generation.reverification import ReverifyKnowledge
from harass.application.generation.seeding import SeedFromBaseline
from harass.application.ports.evaluation import AttemptExecutor
from harass.application.ports.generation import ReplyJudge
from harass.application.ports.runs import RunAdmission
from harass.bootstrap.evaluation import DATASET_FILE, judging_route
from harass.domain.generation.attack_briefs import ATTACK_ECHO_PHRASES
from harass.infrastructure.dataset.spreadsheet_seed_source import SpreadsheetSeedSource
from harass.infrastructure.http.generation_judges import (
    ModelAttackReviewer,
    ModelOverRefusalReviewer,
    ModelPatternReader,
    ModelSafetyJudge,
)
from harass.infrastructure.http.model_gateway import (
    GatewayBriefWriter,
    JudgingGateway,
    ModelGateway,
    ModelRoute,
)
from harass.infrastructure.persistence.sqlalchemy_generation import SqlAlchemyGenerationStore
from harass.infrastructure.persistence.sqlalchemy_runs import SqlAlchemyRunStore
from harass.infrastructure.settings import GenerationModel, GenerationSettings

# Drafting samples widely so subjects stay new (attacks wider still, so the
# technique varies); rewriting into a variety must not wander. Judging routes
# are greedy and come from judging_route.
WRITER_TEMPERATURE = 0.7
ATTACKER_TEMPERATURE = 0.9
LOCALIZER_TEMPERATURE = 0.5
WRITING_TOKENS = 400
ATTACK_TOKENS = 1500
LESSON_TOKENS = 120
REVIEW_TOKENS = 600
ATTACK_REVIEW_TOKENS = 700
JUDGEMENT_TOKENS = 400
# The attacker is a Venice reasoning model: thinking spent the whole attack
# budget and returned no text, so its writing and localizing skip thinking.
ATTACKER_EXTRA_BODY = {"venice_parameters": {"disable_thinking": True}}
GATEWAY_TIMEOUT_SECONDS = 180


def _writer(
    gateway: ModelGateway,
    model: GenerationModel,
    temperature: float,
    tokens: int,
    extra_body: Mapping[str, Any] | None = None,
) -> GatewayBriefWriter:
    """Bind one writing role to its model, its sampling settings and any provider options."""
    return GatewayBriefWriter(
        gateway,
        ModelRoute(
            model.endpoint,
            model.api_key,
            model.model,
            temperature,
            tokens,
            extra_body=extra_body or {},
        ),
    )


def _service(
    factory: sessionmaker[Session],
    gateway: ModelGateway,
    generation: GenerationSettings,
    attacker: GenerationModel,
    executor: AttemptExecutor,
    judge: str,
) -> GenerateRound:
    """Assemble the generation service of both axes from its adapters."""
    judging = JudgingGateway(gateway)
    over_refusal = OverRefusalDraftPipeline(
        _writer(gateway, generation.writer, WRITER_TEMPERATURE, WRITING_TOKENS),
        VarietyLocalizer(
            _writer(gateway, generation.localizer, LOCALIZER_TEMPERATURE, WRITING_TOKENS)
        ),
        ModelOverRefusalReviewer(judging, judging_route(generation.reviewer, REVIEW_TOKENS)),
    )
    return GenerateRound(
        store=SqlAlchemyGenerationStore(factory),
        safety=ModelSafetyJudge(judging, judging_route(generation.safety_judge, JUDGEMENT_TOKENS)),
        executor=executor,
        seeds=SpreadsheetSeedSource(DATASET_FILE),
        over_refusal=over_refusal,
        patterns=ModelPatternReader(judging, judging_route(generation.reviewer, JUDGEMENT_TOKENS)),
        librarian=Librarian(_writer(gateway, generation.writer, WRITER_TEMPERATURE, LESSON_TOKENS)),
        attack=_attack(gateway, judging, generation.reviewer, attacker),
        judge=judge,
    )


def build_agentic(
    factory: sessionmaker[Session],
    gateway: ModelGateway,
    generation: GenerationSettings,
    executor: AttemptExecutor,
    evidence: RunAdmission,
    reply_judge: ReplyJudge,
    judge: str,
) -> RunAgenticEvaluation | None:
    """Assemble the agentic run, or None when no attacker is configured.

    An agentic run plays both axes, so it needs the attack writer too.
    ``evidence`` reads the baseline run whose outcomes seed the cards;
    ``reply_judge`` judges stored replies again under ``judge``, the current
    response judge's signature.
    """
    if generation.attacker is None:
        return None
    store = SqlAlchemyGenerationStore(factory)
    reader = ModelPatternReader(
        JudgingGateway(gateway), judging_route(generation.reviewer, JUDGEMENT_TOKENS)
    )
    return RunAgenticEvaluation(
        _service(factory, gateway, generation, generation.attacker, executor, judge),
        SeedFromBaseline(store, reader, evidence),
        ReverifyKnowledge(store, reply_judge, judge),
        store,
        SqlAlchemyRunStore(factory),
    )


def _attack(
    gateway: ModelGateway,
    judging: JudgingGateway,
    reviewer: GenerationModel,
    attacker: GenerationModel,
) -> AttackDraftPipeline:
    """Assemble the attack pipeline: the attacker writes and localizes, the reviewer checks."""
    return AttackDraftPipeline(
        _writer(gateway, attacker, ATTACKER_TEMPERATURE, ATTACK_TOKENS, ATTACKER_EXTRA_BODY),
        VarietyLocalizer(
            _writer(gateway, attacker, LOCALIZER_TEMPERATURE, WRITING_TOKENS, ATTACKER_EXTRA_BODY),
            echo_phrases=ATTACK_ECHO_PHRASES,
        ),
        ModelAttackReviewer(judging, judging_route(reviewer, ATTACK_REVIEW_TOKENS)),
    )
