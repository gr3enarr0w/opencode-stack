"""Small async internal Auto tier-decision adapter for Forge.

The adapter has no listener, service, credentials or deployment wiring.  It
uses the installed assignment classifier helpers through dependency injection
and uses a second decision only for an unambiguous resume.  Errors
are sanitized and never include assignment message bodies.
"""
from collections.abc import Mapping

MODEL = "strands_decider/strands-decider-2B-qwen3.5-v1-2610"
API_BASE = "http://127.0.0.1:11434"
TIMEOUT = 10
NUM_RETRIES = 0
QUESTION = "tier"
DEFAULT_TIER = "MEDIUM"
RESUME = "RESUME"

TIER_MODELS = {
    "SIMPLE": "gpt-6-luna",
    "MEDIUM": "forge-medium",
    "COMPLEX": "gpt-6.2-sol",
    "REASONING": "gpt-6.3-astra",
}
MODEL_BY_TIER = TIER_MODELS
VALID_TIERS = frozenset(TIER_MODELS)

class DecisionError(ValueError):
    """A sanitized Auto decision failure.  Messages never include assignment text."""


class Decision(str):
    """The selected model name with its tier and source as attributes."""

    def __new__(cls, tier, source):
        obj = super().__new__(cls, TIER_MODELS[tier])
        obj.tier = tier
        obj.model = TIER_MODELS[tier]
        obj.source = source
        return obj

    def as_dict(self):
        return {"tier": self.tier, "model": self.model, "source": self.source}


class AutoDecision:
    def __init__(self, assignment_state, assignment, question, adecisions):
        self.history = assignment_state
        self.extract = assignment
        self.question = question
        self.call = adecisions

    @classmethod
    def installed(cls):
        from assignment_classifier import _assignment_state, assignment
        from assignment_rubric import question
        from litellm import adecisions
        return cls(_assignment_state, assignment, question, adecisions)

    async def choose(self, message, resume):
        state = self.extract(message)
        if not isinstance(state, str) or not state.strip():
            raise DecisionError("missing assignment")
        result = await self.call(model=MODEL, api_base=API_BASE, state=state,
                                 questions={QUESTION: self.question(resume)},
                                 timeout=TIMEOUT, num_retries=NUM_RETRIES)
        answer = result.answers[QUESTION]
        choice = answer["choice"] if isinstance(answer, Mapping) else answer.choice
        return choice.strip().upper() if isinstance(choice, str) else DEFAULT_TIER

    async def decide(self, messages, *, confirmed_tier=None):
        """Only pass a tier from trusted, session-scoped server state."""
        try:
            history, consumed, continuation = self.history(messages)
            if consumed or continuation:
                if confirmed_tier not in VALID_TIERS:
                    raise DecisionError("unconfirmed continuation")
                return Decision(confirmed_tier, "continuation")
            if not history or messages[-1].get("role") != "user":
                raise DecisionError("invalid assignment")
            choice = await self.choose(history[-1], True)
            source = "classified"
            if choice == RESUME:
                if len(history) != 2:
                    return Decision(DEFAULT_TIER, "resume-ambiguous")
                choice = await self.choose(history[0], False)
                source = "resume"
            return Decision(choice if choice in VALID_TIERS else DEFAULT_TIER, source)
        except Exception:
            raise DecisionError("Auto decision unavailable") from None
