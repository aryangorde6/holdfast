from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ..config import SafetyConfig


class BudgetStop(RuntimeError):
    recorded = False


@dataclass(frozen=True)
class ModelResult:
    value: Any
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class ModelCall:
    model: str
    input_token_bound: int
    max_output_tokens: int
    invoke: Callable[[int], Awaitable[ModelResult]]
    mock: bool = False
    fixture: str | None = None


class Budget:
    def __init__(self, config: SafetyConfig):
        self.config = config
        self.steps = Counter()
        self.calls = Counter()
        self.total_calls = 0
        self.cost = Decimal(0)

    def step(self, email: str):
        if email:
            if self.steps[email] >= self.config.max_steps_per_email:
                raise BudgetStop("Email step limit reached")
            self.steps[email] += 1

    def price(self, inputs: int, outputs: int, mock: bool) -> Decimal:
        if any(type(count) is not int or count < 0 for count in (inputs, outputs)):
            raise ValueError("Invalid token count")
        if mock:
            return Decimal(0)
        return (inputs * self.config.input_usd_per_million
                + outputs * self.config.output_usd_per_million) / 1_000_000

    def reserve(self, email: str, call: ModelCall) -> Decimal:
        if self.total_calls >= self.config.max_llm_calls_per_run or self.calls[email] >= 2:
            raise BudgetStop("Model call limit reached")
        projected = self.price(call.input_token_bound, call.max_output_tokens, call.mock)
        if self.cost + projected > self.config.max_run_cost_usd:
            raise BudgetStop("Projected cost exceeds run budget")
        self.cost += projected  # A timed-out provider may still bill the request.
        self.total_calls += 1
        self.calls[email] += 1
        return projected

    def settle(self, call: ModelCall, reserved: Decimal, result: ModelResult):
        actual = self.price(result.input_tokens, result.output_tokens, call.mock)
        self.cost += actual - reserved
        if result.input_tokens > call.input_token_bound or result.output_tokens > call.max_output_tokens:
            raise BudgetStop("Provider exceeded its token reservation")
