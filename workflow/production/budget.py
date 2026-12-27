"""Per-cut retry limits and credit budget for paid generation."""

from __future__ import annotations

from dataclasses import dataclass, field


class BudgetExceededError(RuntimeError):
    pass


class FalBudgetExceededError(BudgetExceededError):
    """Gate 3 pre-flight: estimated uncached fal spend exceeds ``max_run_budget_usd``."""


class AmbiguousPaidAPIError(RuntimeError):
    """Do not auto-retry; caller must not double-bill."""


@dataclass
class BudgetGuard:
    max_credits: float
    credits_spent: float = 0.0
    per_cut_retry_limit: int = 3
    retry_counts: dict[str, int] = field(default_factory=dict)

    def ensure_can_charge(self, amount: float, *, label: str) -> None:
        if amount < 0:
            raise ValueError("charge amount must be non-negative")
        if self.credits_spent + amount > self.max_credits:
            raise BudgetExceededError(
                f"budget cap {self.max_credits} would be exceeded by {label} "
                f"({self.credits_spent}+{amount})"
            )

    def charge(self, amount: float, *, label: str) -> None:
        self.ensure_can_charge(amount, label=label)
        self.credits_spent += amount

    def record_retry(self, cut_key: str) -> None:
        count = self.retry_counts.get(cut_key, 0) + 1
        self.retry_counts[cut_key] = count
        if count > self.per_cut_retry_limit:
            raise BudgetExceededError(
                f"per-cut retry limit exceeded for {cut_key}: "
                "use an alternate angle/framing instead of blind I2V re-roll"
            )