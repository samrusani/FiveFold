"""The budget file: its format and its refusals."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from metering_proxy.budget import BudgetError, Meter, Refusal, load_budget
from tests.conftest import write_budget


def test_a_budget_file_is_read_with_its_price_file(tmp_path: Path) -> None:
    budget = load_budget(write_budget(tmp_path, episode="0.5", run="30"))
    assert budget.file.episode_cap_usd == Decimal("0.5")
    assert budget.file.run_cap_usd == Decimal(30)
    assert budget.file.price_provider == "openai"
    assert budget.price("gpt-test").cost_usd(1_000_000, 1_000_000) == Decimal(12)
    assert len(budget.budget_sha256) == len(budget.prices_sha256) == 64
    assert budget.header()["amendment_date"] == "2026-12-01"


def test_a_float_cap_keeps_the_digits_it_was_written_with(tmp_path: Path) -> None:
    budget = load_budget(write_budget(tmp_path, episode="0.1"))
    assert budget.file.episode_cap_usd == Decimal("0.1")


@pytest.mark.parametrize(
    "amendment",
    [
        "record: '0026'\n  date: 2026-12-01",
        "record: '0027'",
        "date: 2026-12-01",
    ],
)
def test_the_amendment_must_name_record_0027_and_a_date(tmp_path: Path, amendment: str) -> None:
    with pytest.raises(BudgetError, match="not a budget file"):
        load_budget(write_budget(tmp_path, amendment=amendment))


@pytest.mark.parametrize("field", ["episode", "run"])
@pytest.mark.parametrize("value", ["0", "-1", "true"])
def test_a_cap_must_be_an_amount_above_zero(tmp_path: Path, field: str, value: str) -> None:
    with pytest.raises(BudgetError):
        load_budget(write_budget(tmp_path, **{field: value}))  # type: ignore[arg-type]


def test_unknown_fields_and_a_missing_price_file_are_refused(tmp_path: Path) -> None:
    path = write_budget(tmp_path)
    path.write_text(path.read_text() + "extra: 1\n")
    with pytest.raises(BudgetError, match="not a budget file"):
        load_budget(path)
    path = write_budget(tmp_path)
    (tmp_path / "prices.yaml").unlink()
    with pytest.raises(BudgetError, match="price file"):
        load_budget(path)


def test_a_model_without_a_price_is_refused(tmp_path: Path) -> None:
    budget = load_budget(write_budget(tmp_path))
    with pytest.raises(Refusal) as refused:
        budget.price("gpt-unlisted")
    assert refused.value.code == "fivefold_model_unpriced"


def test_held_cost_counts_against_both_caps(tmp_path: Path) -> None:
    budget = load_budget(write_budget(tmp_path))
    price = budget.price("gpt-test")
    meter = Meter(Decimal("0.5"), Decimal(1))
    first = meter.reserve("a", price, Decimal("0.4"))
    with pytest.raises(Refusal, match="episode cap"):
        meter.reserve("a", price, Decimal("0.2"))
    meter.reserve("b", price, Decimal("0.4"))
    with pytest.raises(Refusal, match="run cap"):
        meter.reserve("c", price, Decimal("0.3"))
    meter.settle(first, (1000, 500), "x")
    assert meter.spent_run == Decimal("0.007")
    assert meter.reserved_run == Decimal("0.4")
