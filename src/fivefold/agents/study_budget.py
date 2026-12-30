"""Pre-call holds for paid model studies (0027). No provider calls or credentials here.

The scheduler serializes calls. A committed, unsettled hold blocks every new request,
including one from another process or a restarted command. No database lock is held
while the provider answers. Reconcile an interrupted call before resuming.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from fivefold.domain.prices import MILLION, ModelPrice, PriceFile, price_file_from_text

Amount = Annotated[Decimal, Field(gt=0, allow_inf_nan=False, max_digits=12, decimal_places=8)]

# Maximum proposals in record 0027. These values never authorize a call.
PART_TWO_MODELS: Final = {
    "openai:gpt-6.2-astra": 150,
    "openai:gpt-6-luna": 5,
    "anthropic:claude-fable-5-2": 150,
    "anthropic:claude-haiku-5-5": 5,
    "google_genai:gemini-4-carbon": 80,
    "google_genai:gemini-3.5-flash-lite": 10,
}


class BudgetFile(BaseModel):
    """The approved allocation. Calibration and measurement use the same file."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    record: Literal["0027"]
    amendment_date: date
    prices_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    part_cap_usd: Amount
    episode_cap_usd: Amount
    model_caps_usd: dict[str, Amount] = Field(min_length=1)


def _unique(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate key in the study budget")
    return result


def _read_budget(path: Path) -> tuple[Path, BudgetFile, str]:
    path = path.resolve(strict=True)
    raw = path.read_bytes()
    budget = BudgetFile.model_validate(
        json.loads(raw, object_pairs_hook=_unique, parse_float=Decimal)
    )
    if budget.episode_cap_usd > 1 or budget.part_cap_usd > 400:
        raise ValueError("budget exceeds the Part 2 proposal in record 0027")
    if sum(budget.model_caps_usd.values()) > budget.part_cap_usd:
        raise ValueError("model allocations exceed the Part 2 cap")
    for name, allocation in budget.model_caps_usd.items():
        if name in PART_TWO_MODELS and allocation > PART_TWO_MODELS[name]:
            raise ValueError(f"{name} exceeds its model cap in record 0027")
    ledger = path.with_name(path.name + ".sqlite3")
    return ledger, budget, hashlib.sha256(raw).hexdigest()


def initialize_budget(path: Path) -> Path:
    """Create the ledger for a new allocation offline and pin its exact contents."""
    ledger, _, policy = _read_budget(path)
    StudyBudget.initialize_ledger(ledger, policy)
    return ledger


def load_budget(
    path: Path,
    *,
    model: str,
    prices_path: Path,
    prices: PriceFile,
    params: Mapping[str, object],
    command_cap: Decimal,
) -> StudyBudget:
    """Bind the on-disk allocation to this command and its actual generation limit."""
    ledger, budget, policy = _read_budget(path)
    if model not in budget.model_caps_usd:
        raise ValueError(f"{model} has no approved model cap")
    limit = budget.model_caps_usd[model]
    if command_cap > limit:
        raise ValueError("--spend-cap-usd exceeds the approved model cap")
    output_limit = generation_limit(model, params)
    if type(output_limit) is not int or output_limit < 1:
        raise ValueError("a paid study needs an explicit positive integer output token limit")
    data = prices_path.read_bytes()
    if hashlib.sha256(data).hexdigest() != budget.prices_sha256 or prices != price_file_from_text(
        data.decode("utf-8")
    ):
        raise ValueError("the rate sheet differs from the study budget")
    price = prices.price(*model.split(":", 1))
    if not price.input_usd_per_million_tokens or not price.output_usd_per_million_tokens:
        raise ValueError("a paid study needs positive input and output rates")
    return StudyBudget(
        ledger,
        model,
        limit,
        budget.episode_cap_usd,
        output_limit,
        policy=policy,
        generation_bytes=len(json.dumps(dict(params), ensure_ascii=False).encode("utf-8")),
    )


def generation_limit(model: str, params: Mapping[str, object]) -> object:
    key = "max_output_tokens" if model.startswith("google_genai:") else "max_tokens"
    return params.get(key)


def _connect_ledger(ledger: Path) -> sqlite3.Connection:
    """Open an existing ledger read-write, with creation disabled."""
    return sqlite3.connect(f"{ledger.absolute().as_uri()}?mode=rw", uri=True)


def _ledger_amount(raw: object) -> Decimal:
    if not isinstance(raw, str):
        raise ValueError("the study spend ledger has an invalid amount")
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        raise ValueError("the study spend ledger has an invalid amount") from None
    if not amount.is_finite() or amount < 0:
        raise ValueError("the study spend ledger has an invalid amount")
    return amount


def _recorded_charge(reserved: object, charged: object) -> Decimal:
    amount = _ledger_amount(charged)
    if amount > _ledger_amount(reserved):
        raise ValueError("the study spend ledger has a charge outside its reservation")
    return amount


class StudyBudget:
    """One ledger shared by all episodes, workers and invocations using an allocation."""

    @staticmethod
    def initialize_ledger(ledger: Path, policy: str = "") -> None:
        """Publish a complete new ledger without replacing any existing path."""
        try:
            with TemporaryDirectory(prefix=".fivefold-study-budget-", dir=ledger.parent) as temp:
                scratch = Path(temp) / "ledger.sqlite3"
                scratch.touch(mode=0o600, exist_ok=False)
                with closing(_connect_ledger(scratch)) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("CREATE TABLE policy (id INTEGER PRIMARY KEY, digest TEXT)")
                    db.execute("INSERT INTO policy VALUES(1, ?)", (policy,))
                    db.execute(
                        "CREATE TABLE calls (id INTEGER PRIMARY KEY, model TEXT NOT NULL,"
                        " episode TEXT NOT NULL, reserved TEXT NOT NULL, charged TEXT)"
                    )
                ledger.hardlink_to(scratch)
        except FileExistsError:
            raise ValueError("the study spend ledger already exists") from None
        except sqlite3.Error as error:
            raise ValueError("could not initialize the study spend ledger") from error

    def __init__(
        self,
        ledger: Path,
        model: str,
        model_cap: Decimal,
        episode_cap: Decimal,
        output_limit: int,
        *,
        policy: str = "",
        generation_bytes: int = 0,
    ) -> None:
        self.ledger = ledger.absolute()
        self.model = model
        self.model_cap = model_cap
        self.episode_cap = episode_cap
        self.output_limit = output_limit
        self.generation_bytes = generation_bytes
        self._policy = policy
        self.episode = ""
        self.stopped = False
        self.episode_stopped = False
        self.command_spent = Decimal(0)
        self._hold: tuple[int, Decimal] | None = None
        if not self.ledger.is_file():
            raise ValueError("the study spend ledger is missing or not a file")
        with self._transaction() as db:
            self._check_pending(db)
            for number, name, episode, reserved, charged in db.execute(
                "SELECT id, model, episode, reserved, charged FROM calls"
            ):
                if (
                    not isinstance(number, int)
                    or not isinstance(name, str)
                    or not isinstance(episode, str)
                ):
                    raise ValueError("the study spend ledger has an invalid call")
                _recorded_charge(reserved, charged)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(_connect_ledger(self.ledger)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                pinned = db.execute("SELECT digest FROM policy WHERE id=1").fetchone()
                if pinned is None:
                    raise ValueError("the study spend ledger has no pinned allocation")
                if pinned[0] != self._policy:
                    raise ValueError("the budget changed since the allocation was pinned")
                yield db
        except sqlite3.Error as error:
            raise ValueError("could not verify or update the study spend ledger") from error

    @staticmethod
    def _check_pending(db: sqlite3.Connection) -> None:
        if db.execute("SELECT 1 FROM calls WHERE charged IS NULL LIMIT 1").fetchone():
            raise ValueError("unknown spend: reconcile the unsettled study call before continuing")

    def begin_episode(self, episode: str) -> None:
        if self._hold is not None:
            raise ValueError("unknown spend at the episode boundary")
        self.episode = episode
        self.episode_stopped = False

    def reserve(
        self, model: str, price: ModelPrice, request_bytes: int, command_cap: Decimal
    ) -> bool:
        """Reserve conservatively for a text request and the entire output allowance.

        Count one token per canonical UTF-8 byte including tools plus 4096 tokens for
        provider framing. This is an estimate, not the provider's tokenizer. Hold at
        the highest input or cache rate and stop on usage outside the reservation.
        """
        if self.stopped or self.episode_stopped:
            return False
        if not self.episode or model != self.model or request_bytes < 0:
            raise ValueError("a paid call needs a matching model, episode and request")
        rate = max(
            price.input_usd_per_million_tokens,
            price.cache_read_usd_per_million_tokens or 0,
            price.cache_write_usd_per_million_tokens or 0,
            price.cache_write_1h_usd_per_million_tokens or 0,
        )
        reserved = (
            (request_bytes + self.generation_bytes + 4096) * rate
            + self.output_limit * price.output_usd_per_million_tokens
        ) / MILLION
        with self._transaction() as db:
            self._check_pending(db)
            total = here = Decimal(0)
            for episode, reserved_amount, charged in db.execute(
                "SELECT episode, reserved, charged FROM calls WHERE model=?", (model,)
            ):
                value = _recorded_charge(reserved_amount, charged)
                total += value
                if episode == self.episode:
                    here += value
            if total + reserved > self.model_cap or self.command_spent + reserved > command_cap:
                self.stopped = True
                return False
            if here + reserved > self.episode_cap:
                self.episode_stopped = True
                return False
            row = db.execute(
                "INSERT INTO calls(model, episode, reserved) VALUES(?,?,?)",
                (model, self.episode, str(reserved)),
            )
            assert row.lastrowid is not None
            self._hold = (row.lastrowid, reserved)
        return True

    def settle(self, charged: Decimal, output_tokens: int) -> None:
        """Keep the hold on any inconsistency. Only a known charge frees the next call."""
        if self._hold is None:
            raise ValueError("no open study call")
        row, reserved = self._hold
        if (
            not charged.is_finite()
            or not 0 <= charged <= reserved
            or not 0 <= output_tokens <= self.output_limit
        ):
            raise ValueError("provider usage outside the study reservation")
        with self._transaction() as db:
            updated = db.execute(
                "UPDATE calls SET charged=? WHERE id=? AND charged IS NULL",
                (str(charged), row),
            )
            if updated.rowcount != 1:
                raise ValueError("study reservation was not found")
        self._hold = None
        self.command_spent += charged


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fivefold.agents.study_budget",
        description="Initialize a new paid study allocation offline.",
    )
    parser.add_argument("command", choices=["init"])
    parser.add_argument("--budget", type=Path, required=True, help="approved allocation JSON file")
    args = parser.parse_args(argv)
    try:
        ledger = initialize_budget(args.budget)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(f"Initialized study spend ledger at {ledger}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
