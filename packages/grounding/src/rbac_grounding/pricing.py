"""List prices, for cost estimates and the evaluation's spending cap. Check before paid runs."""

from dataclasses import dataclass

from rbac_grounding.model import Usage

SOURCE = "https://developers.openai.com/api/docs/pricing"
CHECKED = "2026-12-30"


@dataclass(frozen=True)
class Price:
    """US dollars per million tokens, standard tier, prompts up to 272K tokens."""

    input: float
    cached_input: float
    cache_write: float
    output: float

    def cost(self, usage: Usage) -> float:
        plain = max(usage.input_tokens - usage.cached_tokens - usage.cache_write_tokens, 0)
        return (
            plain * self.input
            + usage.cached_tokens * self.cached_input
            + usage.cache_write_tokens * self.cache_write
            + usage.output_tokens * self.output
        ) / 1_000_000

    def ceiling(self, input_tokens: int, output_tokens: int) -> float:
        """The most a request of this size can cost, however its input is cached."""
        return (
            input_tokens * max(self.input, self.cache_write) + output_tokens * self.output
        ) / 1_000_000


PRICES = {"gpt-6-luna": Price(input=0.10, cached_input=0.01, cache_write=0.125, output=0.50)}
