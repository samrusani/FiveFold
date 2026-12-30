"""Spend controls use a temporary ledger and price file. No calls to providers."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import pytest

from fivefold.agents.study_budget import (
    PART_TWO_MODELS,
    StudyBudget,
    generation_limit,
    initialize_budget,
    load_budget,
)
from fivefold.agents.study_budget import main as budget_main
from fivefold.domain.prices import ModelPrice, load_price_file
from fivefold.harness.study import main

D = Decimal
PRICE = ModelPrice(input_usd_per_million_tokens=D(1), output_usd_per_million_tokens=D(2))
# (4096 framing + 704 request bytes + 100 output tokens at twice the rate) / 1M.
COST = D("0.005")


def budget(path: Path, *, episode: str = "0.01", model: str = "0.02") -> StudyBudget:
    return StudyBudget(path, "fake:m", D(model), D(episode), 100)


def test_model_and_episode_caps_are_shared_across_restarts(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    StudyBudget.initialize_ledger(path)
    for cell in ("calibration", "measured"):
        b = budget(path)
        b.begin_episode(cell)
        for _ in range(2):
            assert b.reserve("fake:m", PRICE, 704, D(1))
            b.settle(COST, 100)
        fresh = budget(path)
        fresh.begin_episode(cell)
        assert not fresh.reserve("fake:m", PRICE, 704, D(1))
        assert fresh.stopped == (cell == "measured")
    another = budget(path)
    another.begin_episode("last")
    assert not another.reserve("fake:m", PRICE, 704, D(1))
    assert another.stopped


def test_partial_balance_refuses_early_and_only_resets_the_episode(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    StudyBudget.initialize_ledger(path)
    b = budget(path, episode="0.007")
    b.begin_episode("one")
    assert b.reserve("fake:m", PRICE, 704, D("0.009"))
    b.settle(D("0.003"), 50)
    assert not b.reserve("fake:m", PRICE, 704, D("0.009"))
    assert not b.stopped and b.episode_stopped
    b.begin_episode("two")
    assert b.reserve("fake:m", PRICE, 704, D("0.009"))
    b.settle(D("0.003"), 50)
    b.begin_episode("three")
    assert not b.reserve("fake:m", PRICE, 704, D("0.009"))
    assert b.stopped


def test_no_overlapping_holds_or_silent_restart_after_a_crash(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    StudyBudget.initialize_ledger(path)
    owner, second = budget(path), budget(path)
    owner.begin_episode("one")
    second.begin_episode("two")
    assert owner.reserve("fake:m", PRICE, 704, D(1))
    with pytest.raises(ValueError, match="unknown spend"):
        second.reserve("fake:m", PRICE, 704, D(1))
    with pytest.raises(ValueError, match="unknown spend"):
        budget(path)
    owner.settle(COST, 100)
    assert second.reserve("fake:m", PRICE, 704, D(1))
    second.settle(COST, 100)


@pytest.mark.parametrize("charge,tokens", [("0.005001", 100), ("NaN", 1), ("0.001", 101)])
def test_out_of_bounds_usage_keeps_the_hold(tmp_path: Path, charge: str, tokens: int) -> None:
    path = tmp_path / "ledger"
    StudyBudget.initialize_ledger(path)
    b = budget(path)
    b.begin_episode("one")
    assert b.reserve("fake:m", PRICE, 704, D(1))
    with pytest.raises(ValueError, match="outside"):
        b.settle(D(charge), tokens)
    with pytest.raises(ValueError, match="unknown spend"):
        budget(path)


def test_highest_cache_rate_is_reserved(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    StudyBudget.initialize_ledger(path)
    b = budget(path, episode="0.009")
    b.begin_episode("one")
    cached = PRICE.model_copy(update={"cache_write_1h_usd_per_million_tokens": D(2)})
    assert not b.reserve("fake:m", cached, 704, D(1))
    assert b.episode_stopped


@pytest.mark.parametrize("model", sorted(PART_TWO_MODELS))
def test_no_hosted_study_without_its_allocation(
    model: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit, match="2"):
        main(
            ["--live", model, "--spend-cap-usd", "1", "--prices", "absent", "--out", str(tmp_path)]
        )
    assert "--part-2-budget" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def make_policy(tmp_path: Path) -> dict[str, object]:
    prices = tmp_path / "prices.yaml"
    prices.write_text(
        "price_date: 2026-11-29\nprices:\n  fake:\n    m:\n"
        "      input_usd_per_million_tokens: 1\n      output_usd_per_million_tokens: 2\n"
    )
    return dict(
        record="0027",
        amendment_date="2026-12-26",
        prices_sha256=hashlib.sha256(prices.read_bytes()).hexdigest(),
        part_cap_usd=1,
        episode_cap_usd="0.01",
        model_caps_usd={"fake:m": 1},
    )


def read_policy(tmp_path: Path, limit: object = 100) -> StudyBudget:
    prices = tmp_path / "prices.yaml"
    return load_budget(
        tmp_path / "policy.json",
        model="fake:m",
        prices_path=prices,
        prices=load_price_file(prices),
        params={"max_tokens": limit},
        command_cap=D(1),
    )


@pytest.mark.parametrize(
    "change",
    [
        {"record": "0000"},
        {"amendment_date": "not a date"},
        {"prices_sha256": "0" * 64},
        {"part_cap_usd": 401},
        {"part_cap_usd": 400, "model_caps_usd": {"fake:m": 1, "openai:gpt-6-luna": 6}},
        {"episode_cap_usd": -1},
        {"episode_cap_usd": 2},
        {"episode_cap_usd": "NaN"},
        {"model_caps_usd": {"fake:m": 1, "fake:other": 1}},
        {"model_caps_usd": {"fake:m": 0.5}},
        {"model_caps_usd": {"fake:other": 1}},
        {"model_caps_usd": {}},
        {"extra": True},
    ],
)
def test_bad_policy_is_rejected_before_opening_a_ledger(
    tmp_path: Path, change: dict[str, object]
) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(make_policy(tmp_path) | change))
    with pytest.raises(ValueError):
        read_policy(tmp_path)
    assert not list(tmp_path.glob("*.sqlite3"))


@pytest.mark.parametrize("limit", [True, 0, -1, None, "100", 1.5])
def test_output_limit_is_mandatory(tmp_path: Path, limit: object) -> None:
    (tmp_path / "policy.json").write_text(json.dumps(make_policy(tmp_path)))
    with pytest.raises(ValueError, match="output token limit"):
        read_policy(tmp_path, limit)


@pytest.mark.parametrize("model", sorted(PART_TWO_MODELS))
def test_registered_output_limit_uses_the_provider_parameter(model: str) -> None:
    params = {"max_tokens": 400, "max_output_tokens": 500}
    assert generation_limit(model, params) == (500 if model.startswith("google_genai:") else 400)


def test_policy_is_pinned_and_duplicate_keys_are_rejected(tmp_path: Path) -> None:
    p = tmp_path / "policy.json"
    d = make_policy(tmp_path)
    p.write_text(json.dumps(d))
    initialize_budget(p)
    read_policy(tmp_path)
    p.write_text(json.dumps(d | {"episode_cap_usd": "0.02"}))
    with pytest.raises(ValueError, match="budget changed"):
        read_policy(tmp_path)
    p.write_text('{"record":"0027",' + json.dumps(d)[1:])
    with pytest.raises(ValueError, match="duplicate"):
        read_policy(tmp_path)


def test_missing_ledger_requires_offline_initialization_and_is_never_recreated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(make_policy(tmp_path)))
    ledger = path.with_suffix(".json.sqlite3")
    with pytest.raises(ValueError, match="ledger is missing"):
        read_policy(tmp_path)
    assert not ledger.exists()

    argv = ["init", "--budget", str(path)]
    assert budget_main(argv) == 0
    assert str(ledger) in capsys.readouterr().out

    guard = read_policy(tmp_path)
    guard.begin_episode("first")
    assert guard.reserve("fake:m", PRICE, 704, D(1))
    guard.settle(COST, 100)
    saved = ledger.read_bytes()
    with pytest.raises(SystemExit, match="2"):
        budget_main(argv)
    assert "ledger already exists" in capsys.readouterr().err
    assert ledger.read_bytes() == saved

    ledger.unlink()
    with pytest.raises(ValueError, match="ledger is missing"):
        read_policy(tmp_path)
    with pytest.raises(ValueError, match="could not verify or update"):
        guard.reserve("fake:m", PRICE, 704, D(1))
    assert not ledger.exists()


@pytest.mark.parametrize("data", [b"", b"not a SQLite database"])
def test_malformed_ledger_is_refused_and_preserved(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(make_policy(tmp_path)))
    ledger = path.with_suffix(".json.sqlite3")
    ledger.write_bytes(data)
    with pytest.raises(ValueError, match="could not verify or update"):
        read_policy(tmp_path)
    with pytest.raises(ValueError, match="ledger already exists"):
        initialize_budget(path)
    assert ledger.read_bytes() == data


def test_a_ledger_without_its_pin_is_not_repaired(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(make_policy(tmp_path)))
    ledger = initialize_budget(path)
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("DELETE FROM policy")
    with pytest.raises(ValueError, match="ledger has no pinned allocation"):
        read_policy(tmp_path)
    with closing(sqlite3.connect(ledger)) as db:
        assert db.execute("SELECT digest FROM policy").fetchall() == []


def test_a_legacy_ledger_keeps_its_charges(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(make_policy(tmp_path)))
    ledger = path.with_suffix(".json.sqlite3")
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("CREATE TABLE policy (id INTEGER PRIMARY KEY, digest TEXT)")
        db.execute(
            "INSERT INTO policy VALUES(1, ?)", (hashlib.sha256(path.read_bytes()).hexdigest(),)
        )
        db.execute(
            "CREATE TABLE calls (id INTEGER PRIMARY KEY, model TEXT NOT NULL,"
            " episode TEXT NOT NULL, reserved TEXT NOT NULL, charged TEXT)"
        )
        db.execute(
            "INSERT INTO calls(model, episode, reserved, charged) VALUES(?, ?, ?, ?)",
            ("fake:m", "first", "0.01", "0.009"),
        )
    guard = read_policy(tmp_path)
    guard.begin_episode("first")
    assert not guard.reserve("fake:m", PRICE, 704, D(1))


@pytest.mark.parametrize("charged", ["0.006", "-0.001", "NaN", "invalid"])
def test_an_existing_invalid_charge_blocks_reopen(tmp_path: Path, charged: str) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(make_policy(tmp_path)))
    ledger = initialize_budget(path)
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute(
            "INSERT INTO calls(model, episode, reserved, charged) VALUES(?, ?, ?, ?)",
            ("fake:m", "first", "0.005", charged),
        )
    with pytest.raises(ValueError, match="study spend ledger has"):
        read_policy(tmp_path)
    with closing(sqlite3.connect(ledger)) as db:
        assert db.execute("SELECT charged FROM calls").fetchall() == [(charged,)]


@pytest.mark.parametrize("in_flight", [False, True])
def test_an_open_budget_rechecks_the_pin_before_reserving_or_settling(
    tmp_path: Path, in_flight: bool
) -> None:
    path = tmp_path / "policy.json"
    policy = make_policy(tmp_path)
    path.write_text(json.dumps(policy))
    ledger = initialize_budget(path)
    guard = read_policy(tmp_path)
    guard.begin_episode("first")
    if in_flight:
        assert guard.reserve("fake:m", PRICE, 704, D(1))

    original = ledger.rename(ledger.with_suffix(".backup"))
    path.write_text(json.dumps(policy | {"episode_cap_usd": "0.02"}))
    initialize_budget(path)
    with pytest.raises(ValueError, match="budget changed"):
        if in_flight:
            guard.settle(COST, 100)
        else:
            guard.reserve("fake:m", PRICE, 704, D(1))
    with closing(sqlite3.connect(ledger)) as db:
        assert db.execute("SELECT charged FROM calls").fetchall() == []
    with closing(sqlite3.connect(original)) as db:
        assert db.execute("SELECT charged FROM calls").fetchall() == (
            [(None,)] if in_flight else []
        )
