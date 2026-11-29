"""The budget file and the spend meter (record 0027, Part 1: "Recording and caps").

A budget file is YAML. It names the dated amendment to record 0027 that set the budget,
the price file, and two caps in USD:

    amendment:
      record: "0027"
      date: 2026-12-01
    prices: ../../../prices/api-2026-12-01.yaml
    price_provider: openai
    episode_cap_usd: 0.50
    run_cap_usd: 30
    max_output_tokens: 4096
    request_bytes_per_token: 2

The meter fails closed, as FiveFold's live adapter does (`fivefold.agents.live`):

- a call is refused when its worst-case cost would pass the episode cap or the run cap;
- an error, a timeout or an answer without token usage makes the spend unknown, and a
  run whose spend is unknown forwards nothing more, unless the model's price is 0.

The worst case is an estimate, not a proof: the input tokens are the request's bytes
divided by `request_bytes_per_token`, and the output tokens are the request's output
limit (the proxy sets or lowers it to `max_output_tokens`). Billed usage replaces the
estimate when the answer arrives; a call whose billed cost passes a cap is recorded as
such and every later call in that scope is refused.

Checked in fivefold 0.2.1: `fivefold.domain.prices.load_price_file(path)` returns a
`PriceFile`; `PriceFile.price(provider, model)` raises `PriceFileError` for a model it has
no price for; `ModelPrice.cost_usd(input_tokens, output_tokens)` is exact and `.free`
says whether the price is 0.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from fivefold.domain.prices import ModelPrice, PriceFile, PriceFileError, load_price_file
from metering_proxy.digest import digest_bytes

DEFAULT_BYTES_PER_TOKEN = 2


class BudgetError(ValueError):
    """A budget file that cannot be used."""


class Refusal(Exception):
    """A call the proxy refuses, with the HTTP status and a stable code."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Amendment(_Model):
    """The dated amendment to record 0027 that set this budget (record 0027, Decision 2)."""

    record: Literal["0027"]
    date: date


def _decimal(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("a cap is an amount in USD, not a boolean")
    if isinstance(value, float):
        return Decimal(repr(value))
    return value


Cap = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]


class BudgetFile(_Model):
    """The budget file's fields."""

    amendment: Amendment
    prices: str = Field(min_length=1)
    """The price file's path, relative to the budget file."""
    price_provider: str = Field(default="openai", min_length=1)
    """The provider key to look models up under in the price file."""
    episode_cap_usd: Cap
    run_cap_usd: Cap
    max_output_tokens: int = Field(gt=0)
    """The most output tokens any call may be allowed: bounds the worst case."""
    request_bytes_per_token: int = Field(default=DEFAULT_BYTES_PER_TOKEN, ge=1)
    """Input tokens are estimated as the request's bytes divided by this."""

    @field_validator("episode_cap_usd", "run_cap_usd", mode="before")
    @classmethod
    def _exact(cls, value: Any) -> Any:
        return _decimal(value)


@dataclass(frozen=True)
class Budget:
    """A budget file with its price file loaded."""

    file: BudgetFile
    price_file: PriceFile
    budget_sha256: str
    prices_sha256: str

    def price(self, model: str) -> ModelPrice:
        try:
            return self.price_file.price(self.file.price_provider, model)
        except PriceFileError as error:
            raise Refusal(403, "fivefold_model_unpriced", str(error)) from None

    def header(self) -> dict[str, Any]:
        """What the run record says about the budget."""
        return {
            "amendment_record": self.file.amendment.record,
            "amendment_date": self.file.amendment.date.isoformat(),
            "budget_sha256": self.budget_sha256,
            "prices_sha256": self.prices_sha256,
            "price_date": self.price_file.price_date.isoformat(),
            "price_provider": self.file.price_provider,
            "episode_cap_usd": str(self.file.episode_cap_usd),
            "run_cap_usd": str(self.file.run_cap_usd),
            "max_output_tokens": self.file.max_output_tokens,
            "request_bytes_per_token": self.file.request_bytes_per_token,
        }


def load_budget(path: Path) -> Budget:
    """Read the budget file at `path` and the price file it names. Raises `BudgetError`."""
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise BudgetError(f"cannot read the budget file {path}: {error}") from None
    try:
        data = yaml.safe_load(raw)
        file = BudgetFile.model_validate(data)
    except (yaml.YAMLError, ValidationError) as error:
        raise BudgetError(f"{path} is not a budget file: {' '.join(str(error).split())}") from None
    prices_path = (path.parent / file.prices).resolve()
    try:
        prices_bytes = prices_path.read_bytes()
        price_file = load_price_file(prices_path)
    except (OSError, PriceFileError) as error:
        raise BudgetError(f"the price file {prices_path} cannot be used: {error}") from None
    return Budget(file, price_file, digest_bytes(raw), digest_bytes(prices_bytes))


@dataclass
class Reservation:
    """The worst-case cost of a call in flight, held against both caps."""

    episode: str
    worst_usd: Decimal
    price: ModelPrice


@dataclass
class Meter:
    """What a run's calls spent, by episode, and whether the spend is still known."""

    episode_cap_usd: Decimal
    run_cap_usd: Decimal
    spent_run: Decimal = Decimal(0)
    spent_episode: dict[str, Decimal] = field(default_factory=dict)
    reserved_run: Decimal = Decimal(0)
    reserved_episode: dict[str, Decimal] = field(default_factory=dict)
    unknown: str | None = None
    """Why the spend is no longer known, if it is not."""

    def episode_spent(self, episode: str) -> Decimal:
        return self.spent_episode.get(episode, Decimal(0))

    def reserve(self, episode: str, price: ModelPrice, worst_usd: Decimal) -> Reservation:
        """Hold `worst_usd` for a call, or raise `Refusal`. Runs with no await between the
        check and the hold, so calls in flight together cannot pass a cap."""
        if self.unknown is not None and not price.free:
            raise Refusal(402, "fivefold_spend_unknown", f"spend is unknown: {self.unknown}")
        in_episode = self.episode_spent(episode) + self.reserved_episode.get(episode, 0)
        if in_episode + worst_usd > self.episode_cap_usd:
            raise Refusal(
                402,
                "fivefold_episode_cap",
                f"episode {episode}: {in_episode} USD spent or held plus {worst_usd} USD worst"
                f" case would pass the {self.episode_cap_usd} USD episode cap",
            )
        in_run = self.spent_run + self.reserved_run
        if in_run + worst_usd > self.run_cap_usd:
            raise Refusal(
                402,
                "fivefold_run_cap",
                f"{in_run} USD spent or held plus {worst_usd} USD worst case would pass the"
                f" {self.run_cap_usd} USD run cap",
            )
        self.reserved_run += worst_usd
        self.reserved_episode[episode] = self.reserved_episode.get(episode, Decimal(0)) + worst_usd
        return Reservation(episode, worst_usd, price)

    def _release(self, hold: Reservation) -> None:
        self.reserved_run -= hold.worst_usd
        self.reserved_episode[hold.episode] -= hold.worst_usd

    def settle(self, hold: Reservation, usage: tuple[int, int] | None, why: str) -> Decimal | None:
        """Replace a hold with the call's billed cost. `usage` is (input, output) tokens, or
        None when the call gave none: then the spend is unknown unless the price is 0.
        Returns the cost, or None if unknown."""
        self._release(hold)
        if usage is None:
            if not hold.price.free:
                self.unknown = why
                return None
            return Decimal(0)
        cost = hold.price.cost_usd(*usage)
        self.spent_run += cost
        self.spent_episode[hold.episode] = self.episode_spent(hold.episode) + cost
        return cost

    def snapshot(self) -> dict[str, Any]:
        return {
            "run_spent_usd": str(self.spent_run),
            "run_cap_usd": str(self.run_cap_usd),
            "episode_cap_usd": str(self.episode_cap_usd),
            "episodes": {k: str(v) for k, v in sorted(self.spent_episode.items())},
            "spend_unknown": self.unknown,
        }


def estimate_input_tokens(request_bytes: int, bytes_per_token: int) -> int:
    """The worst-case input tokens of a request of `request_bytes` bytes."""
    return math.ceil(request_bytes / bytes_per_token)
