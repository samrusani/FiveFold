"""Prompt caching for live runs (0009, Models; docs/live-runs.md).

No test reaches a provider or the network. The Anthropic chat model is built with a dummy
key and never invoked: the tests read the request payload it would send. Every live call
goes to a fake chat model, and the replay tests serve cassettes.
"""

from __future__ import annotations

import argparse
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.messages.ai import UsageMetadata
from langchain_core.runnables import RunnableBinding
from tests.unit.test_live import (
    FakeProvider,
    quote_tool,
)
from tests.unit.test_live import (
    live_model as live_adapter,
)
from tests.unit.test_live import (
    prices as flat_prices,
)

from fivefold.agents.live import (
    ANTHROPIC_PARAMS,
    PROMPT_CACHE,
    CacheUsage,
    LiveError,
    SpendMeter,
    cache_usage,
    provider_model,
)
from fivefold.domain.prices import PriceFileError, price_file_from_text
from fivefold.harness.live_options import (
    add_live_options,
    check_live_options,
    live_from_args,
    live_model,
)
from fivefold.harness.models import RunModels
from fivefold.recorder.cassette import Cassette, ModelInfo, RunHeader

FLAG = {"FIVEFOLD_LIVE": "1", "ANTHROPIC_API_KEY": "fivefold-dummy-key-never-sent"}
RATES = (
    "price_date: 2026-11-15\n"
    "prices:\n"
    "  anthropic:\n"
    '    "m":\n'
    "      input_usd_per_million_tokens: 2\n"
    "      output_usd_per_million_tokens: 10\n"
    "      cache_read_usd_per_million_tokens: 0.2\n"
    "      cache_write_usd_per_million_tokens: 2.5\n"
    "      cache_write_1h_usd_per_million_tokens: 4\n"
    "  openai:\n"
    '    "m":\n'
    "      input_usd_per_million_tokens: 2\n"
    "      output_usd_per_million_tokens: 10\n"
)


def with_cache(input_tokens: int, output_tokens: int, **details: int) -> UsageMetadata:
    return UsageMetadata(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        input_token_details=details,  # type: ignore[typeddict-item]
    )


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", FLAG["ANTHROPIC_API_KEY"])


# The request ------------------------------------------------------------------------------


def payload(chat: Any, bound: bool = False) -> dict[str, Any]:
    """The request `chat` would send for one message, with a tool bound when `bound`."""
    assert isinstance(chat, ChatAnthropic)
    messages = [HumanMessage("Place the order.")]
    if not bound:
        return chat._get_request_payload(messages)
    binding = chat.bind_tools([quote_tool()])
    assert isinstance(binding, RunnableBinding)
    return chat._get_request_payload(messages, **binding.kwargs)


def test_prompt_cache_true_puts_a_top_level_cache_control_on_every_anthropic_request() -> None:
    chat = provider_model("anthropic", "m", {"max_tokens": 64, PROMPT_CACHE: True})
    for bound in (False, True):
        sent = payload(chat, bound)
        assert sent["cache_control"] == {"type": "ephemeral"}
    assert [tool["name"] for tool in payload(chat, True)["tools"]] == ["get_quote"]


@pytest.mark.parametrize("params", [{}, {PROMPT_CACHE: False}])
def test_without_prompt_cache_an_anthropic_request_carries_no_cache_control(
    params: dict[str, Any],
) -> None:
    chat = provider_model("anthropic", "m", {"max_tokens": 64, **params})
    assert "cache_control" not in payload(chat, True)


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_prompt_cache_is_true_or_false(value: Any) -> None:
    with pytest.raises(LiveError, match="prompt_cache"):
        provider_model("anthropic", "m", {PROMPT_CACHE: value})


def test_only_anthropic_accepts_prompt_cache() -> None:
    assert PROMPT_CACHE in ANTHROPIC_PARAMS
    for provider in ("openai", "google_genai", "ollama"):
        with pytest.raises(LiveError, match="accepts the parameters"):
            provider_model(provider, "m", {PROMPT_CACHE: True})


# The option -------------------------------------------------------------------------------


def prices_file(tmp_path: Path) -> Path:
    path = tmp_path / "prices.yaml"
    path.write_text(RATES, encoding="utf-8")
    return path


def test_a_new_anthropic_live_run_caches_by_default_and_the_cassette_records_it(
    tmp_path: Path,
) -> None:
    live = live_model(
        "anthropic:m", [], spend_cap_usd=Decimal(1), prices=prices_file(tmp_path), environ=FLAG
    )
    assert live.params == {PROMPT_CACHE: True}
    models = RunModels(live, environ=FLAG)
    assert models.prompt_cache is True
    assert models._recorder is not None
    assert models._recorder.model.params == {PROMPT_CACHE: True}


def test_the_flag_turns_caching_off_and_the_setting_is_recorded(tmp_path: Path) -> None:
    parser = argparse.ArgumentParser()
    add_live_options(parser)
    args = parser.parse_args(
        [
            "--live",
            "anthropic:m",
            "--spend-cap-usd",
            "1",
            "--prices",
            str(prices_file(tmp_path)),
            "--no-prompt-cache",
        ]
    )
    check_live_options(parser, args)
    live = live_from_args(args, FLAG)
    assert live is not None and live.params == {PROMPT_CACHE: False}
    assert RunModels(live, environ=FLAG).prompt_cache is False


def test_the_flag_goes_with_live() -> None:
    parser = argparse.ArgumentParser()
    add_live_options(parser)
    args = parser.parse_args(["--no-prompt-cache"])
    with pytest.raises(SystemExit):
        check_live_options(parser, args)


def test_a_provider_with_no_markers_records_no_setting_and_refuses_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "fivefold-dummy-key-never-sent")
    environ = {**FLAG, "OPENAI_API_KEY": "fivefold-dummy-key-never-sent"}
    live = live_model(
        "openai:m", [], spend_cap_usd=Decimal(1), prices=prices_file(tmp_path), environ=environ
    )
    assert PROMPT_CACHE not in live.params
    assert RunModels(live, environ=environ).prompt_cache is None
    with pytest.raises(LiveError, match="nothing for --no-prompt-cache"):
        live_model(
            "openai:m",
            [],
            spend_cap_usd=Decimal(1),
            prices=prices_file(tmp_path),
            environ=environ,
            prompt_cache=False,
        )


# Replay -----------------------------------------------------------------------------------

HEADER = RunHeader(
    run_id="unit",
    scenario_id="dev-001-single-po",
    scenario_digest="00" * 32,
    config="G2",
    contract="C2",
    seed=7,
    topology="inproc",
    params={},
)


def test_a_cassette_recorded_without_the_setting_replays_as_a_run_without_caching() -> None:
    old = Cassette(
        run=HEADER, model=ModelInfo(adapter="live", name="anthropic:m", params={}), calls=()
    )
    assert "prompt_cache" not in old.text(), "the file of an existing cassette is unchanged"
    assert RunModels.__dict__["prompt_cache"].fget is not None
    from fivefold.harness.models import Replay

    assert RunModels(Replay(old)).prompt_cache is None


@pytest.mark.parametrize("setting", [True, False])
def test_a_replay_reproduces_the_recorded_setting(setting: bool) -> None:
    from fivefold.harness.models import Replay

    cassette = Cassette(
        run=HEADER,
        model=ModelInfo(adapter="live", name="anthropic:m", params={PROMPT_CACHE: setting}),
        calls=(),
    )
    assert Cassette.from_text(cassette.text()) == cassette
    assert RunModels(Replay(cassette)).prompt_cache is setting


# Usage and cost ---------------------------------------------------------------------------


def test_cache_usage_reads_each_providers_usage() -> None:
    anthropic = with_cache(
        1000,
        10,
        cache_read=600,
        cache_creation=0,
        ephemeral_5m_input_tokens=300,
        ephemeral_1h_input_tokens=50,
    )
    assert cache_usage(anthropic) == CacheUsage(read=600, write=350, write_1h=50)
    plain_write = with_cache(1000, 10, cache_read=0, cache_creation=400)
    assert cache_usage(plain_write) == CacheUsage(0, 400, 0)
    assert cache_usage(with_cache(900, 5, priority_cache_read=512)) == CacheUsage(512, 0, 0)
    assert cache_usage(with_cache(900, 5, cache_read=0)) == CacheUsage()
    assert cache_usage(UsageMetadata(input_tokens=1, output_tokens=1, total_tokens=2)) == (
        CacheUsage()
    )
    assert cache_usage(None) == CacheUsage()


def test_the_cache_adjusted_cost_prices_reads_and_writes_at_their_own_rates() -> None:
    price = price_file_from_text(RATES).price("anthropic", "m")
    flat = price.cost_usd(1000, 100)
    assert flat == Decimal("0.003")
    # 100 uncached at 2, 600 read at 0.2, 250 written at 2.5, 50 written for 1 h at 4,
    # and 100 output at 10, per million tokens.
    adjusted = price.cache_adjusted_cost_usd(1000, 100, 600, 300, 50)
    assert adjusted == Decimal(
        100 * 2 + 600 * Decimal("0.2") + 250 * Decimal("2.5") + 200 + 1000
    ) / (1_000_000)
    assert price.cache_adjusted_cost_usd(1000, 100) == flat, "no cache tokens, no difference"


def test_cache_tokens_with_no_cache_price_cost_the_input_price() -> None:
    price = price_file_from_text(RATES).price("openai", "m")
    assert price.cache_adjusted_cost_usd(1000, 100, 600, 300) == price.cost_usd(1000, 100)
    assert price.cache_rates_missing(1, 0) and price.cache_rates_missing(0, 1)
    assert not price.cache_rates_missing(0, 0)
    with pytest.raises(ValueError, match="one-hour"):
        price.cache_adjusted_cost_usd(1000, 100, 0, 300, 50)


@pytest.mark.parametrize(
    "arguments", [(10, 1, 8, 8), (10, 1, -1, 0), (10, 1, 0, 5, 6)], ids=["over", "neg", "1h"]
)
def test_cache_tokens_that_do_not_fit_the_input_are_refused(arguments: tuple[int, ...]) -> None:
    price = price_file_from_text(RATES).price("anthropic", "m")
    with pytest.raises(ValueError):
        price.cache_adjusted_cost_usd(*arguments)


def test_a_price_file_refuses_a_bad_cache_price() -> None:
    bad = RATES.replace(
        "cache_read_usd_per_million_tokens: 0.2", "cache_read_usd_per_million_tokens: -1"
    )
    with pytest.raises(PriceFileError):
        price_file_from_text(bad)
    huge = RATES.replace(
        "cache_write_usd_per_million_tokens: 2.5", "cache_write_usd_per_million_tokens: 2000000000"
    )
    with pytest.raises(PriceFileError, match="at most"):
        price_file_from_text(huge)


def test_the_meter_shows_the_cache_adjusted_cost_beside_the_flat_cost() -> None:
    file = price_file_from_text(RATES.replace("anthropic", "fake").replace("openai", "fake2"))
    meter = SpendMeter(Decimal(1), file)
    price = file.price("fake", "m")
    meter.charge("fake:m", price, with_cache(1000, 100, cache_read=0, cache_creation=700))
    meter.charge("fake:m", price, with_cache(1200, 100, cache_read=700, cache_creation=400))
    assert meter.spent_usd == price.cost_usd(1000, 100) + price.cost_usd(1200, 100)
    assert (meter.cache_read_tokens, meter.cache_write_tokens) == (700, 1100)
    assert meter.cache_adjusted_usd == price.cache_adjusted_cost_usd(
        1000, 100, 0, 700
    ) + price.cache_adjusted_cost_usd(1200, 100, 700, 400)
    assert meter.cache_adjusted_usd != meter.spent_usd
    summary = meter.summary()
    assert f"{meter.spent_usd} USD spent of the 1 USD cap on 2 model calls" in summary
    assert f"cache-adjusted {meter.cache_adjusted_usd} USD (700 cache read tokens" in summary
    assert not meter.cache_unpriced


def test_a_run_with_no_cache_use_shows_no_cache_clause() -> None:
    meter = SpendMeter(Decimal(1), flat_prices())
    meter.charge("fake:m", meter.prices.price("fake", "m"), with_cache(1000, 10))
    assert meter.cache_adjusted_usd == meter.spent_usd
    assert "cache" not in meter.summary()


def test_the_live_adapter_charges_cache_tokens_from_the_reply() -> None:
    import asyncio

    file = price_file_from_text(RATES.replace("anthropic", "fake"))
    meter = SpendMeter(Decimal(1), file)
    events: list[str] = []
    reply = AIMessage(
        "done", usage_metadata=with_cache(1000, 100, cache_read=900, cache_creation=0)
    )
    model = live_adapter(FakeProvider([reply], events), meter, events)
    asyncio.run(model.ainvoke([HumanMessage("go")]))
    assert meter.cache_read_tokens == 900
    assert meter.cache_adjusted_usd < meter.spent_usd
