"""The live adapter's API providers, Anthropic, OpenAI and Google, each through its
LangChain package (0009, Models; CLAUDE.md, live runs and secrets).

No test reaches a provider, or the network at all. Each chat model is built with a dummy
key from a monkeypatched environment, while every way to open a connection or look up a
host is closed, and it is never invoked. The tests check what building a model reads and
sends, which parameters a live run may set, what a run and its cassette record, that
every tool of both tool surfaces reaches the provider's format, and that a live run is
refused before its model is built.
"""

from __future__ import annotations

import asyncio
import re
import socket
from collections.abc import Awaitable, Iterator, Sequence
from decimal import Decimal
from typing import Any, Final

import mcp_types as types
import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableBinding
from langchain_core.tools import BaseTool, StructuredTool
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_google_genai._function_utils import convert_to_genai_function_declarations
from langchain_openai import ChatOpenAI
from pydantic import JsonValue

from fivefold.agents.live import (
    ANTHROPIC_PARAMS,
    GOOGLE_GENAI_PARAMS,
    OPENAI_PARAMS,
    PROMPT_CACHE,
    PROVIDERS,
    LiveError,
    Provider,
    SpendMeter,
    Think,
    check_provider,
    provider_model,
)
from fivefold.agents.tools import BASELINE_TOOLS, STATUS_TOOLS
from fivefold.domain.prices import PriceFile, PriceFileError, price_file_from_text
from fivefold.gateway.tools import TOOLS
from fivefold.harness.log import RunRecord
from fivefold.harness.models import Live, LiveRefused, RunModels
from fivefold.recorder.cassette import ModelInfo
from fivefold.recorder.recording import RecordingModel

API_PROVIDERS: Final = ("anthropic", "openai", "google_genai")
DUMMY_KEY: Final = "fivefold-dummy-key-never-sent"
KEYS: Final = {
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "google_genai": ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
}
"""The variables each provider's package reads its key from; a test sets the first."""

CHAT_MODELS: Final[dict[str, type[BaseChatModel]]] = {
    "anthropic": ChatAnthropic,
    "openai": ChatOpenAI,
    "google_genai": ChatGoogleGenerativeAI,
}
GENERATION: Final = {
    "anthropic": {"max_tokens", "temperature", "top_k", "top_p", "thinking", "reasoning_effort"},
    "openai": {
        "max_tokens",
        "temperature",
        "top_p",
        "seed",
        "presence_penalty",
        "frequency_penalty",
        "reasoning_effort",
    },
    "google_genai": {
        "max_output_tokens",
        "temperature",
        "top_k",
        "top_p",
        "seed",
        "presence_penalty",
        "frequency_penalty",
        "thinking_budget",
        "reasoning_effort",
    },
}
"""What each provider's parameters change: the sampling, the seed, the output limit and
the reasoning. Changing a list means changing this test too."""

OUTPUT_LIMIT: Final = {
    "anthropic": "max_tokens",
    "openai": "max_tokens",
    "google_genai": "max_output_tokens",
}

SETTING: Final = re.compile(
    r"key|secret|url|base|header|proxy|client|kwargs|body|organization|project|timeout"
    r"|retries|query|socket|stream|mcp|betas|gateway|credential|vertex|location|api_version"
)
"""Names of the settings a live run must never set: keys, URLs, headers, clients,
credentials, backends, pass-through mappings and transport settings."""

SETTINGS: Final = {
    "anthropic": {"api_key", "base_url", "default_headers", "model_kwargs"},
    "openai": {"api_key", "base_url", "default_headers", "model_kwargs"},
    "google_genai": {
        "api_key",
        "base_url",
        "additional_headers",
        "client_args",
        "credentials",
        "vertexai",
        "project",
        "model_kwargs",
    },
}
"""Settings of each provider's model that the pattern must find."""

ENVIRONMENT: Final = (
    "ANTHROPIC_API_URL",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_PROXY",
    "OPENAI_API_BASE",
    "OPENAI_BASE_URL",
    "OPENAI_ORG_ID",
    "OPENAI_ORGANIZATION",
    "OPENAI_PROJECT_ID",
    "OPENAI_PROXY",
    "OPENAI_CUSTOM_HEADERS",
    "GOOGLE_GEMINI_BASE_URL",
    "GOOGLE_VERTEX_BASE_URL",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_GENAI_USE_ENTERPRISE",
    "GOOGLE_GENAI_CLIENT_MODE",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "LANGSMITH_GATEWAY",
    "LANGSMITH_TRACING_V2",
    "LANGCHAIN_TRACING_V2",
    "LANGSMITH_TRACING",
    "LANGCHAIN_TRACING",
)
"""Variables that would change where a provider's model sends its requests."""


@pytest.fixture(autouse=True)
def sealed(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Close every way to the network, stop every provider model from answering, and give
    each provider a dummy key and no other setting from the environment."""

    def no_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no test may reach the network")

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr("socket.socket." + name, no_network)
    for name in ("create_connection", "getaddrinfo"):
        monkeypatch.setattr("socket." + name, no_network)

    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no test may invoke a model provider")

    for chat_model in CHAT_MODELS.values():
        for method in ("_generate", "_agenerate", "_stream", "_astream"):
            monkeypatch.setattr(chat_model, method, never)
    for name in ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    for first, *others in KEYS.values():
        monkeypatch.setenv(first, DUMMY_KEY)
        for name in others:
            monkeypatch.delenv(name, raising=False)

    from langsmith.utils import get_env_var

    clear_env_cache = get_env_var.cache_clear  # type: ignore[attr-defined]
    clear_env_cache()
    try:
        yield
    finally:
        clear_env_cache()


def price_file(provider: str) -> PriceFile:
    """A price file for `provider`'s model `m`, a name no provider uses, at test prices."""
    return price_file_from_text(
        "price_date: 2026-11-15\n"
        "prices:\n"
        f"  {provider}:\n"
        "    m:\n"
        "      input_usd_per_million_tokens: 1\n"
        "      output_usd_per_million_tokens: 2\n"
    )


def quote_tool() -> BaseTool:
    async def get_quote(**arguments: Any) -> str:
        return ""

    return StructuredTool.from_function(
        coroutine=get_quote,
        name="get_quote",
        description="Read a supplier's quote.",
        args_schema={"type": "object", "properties": {"sku": {"type": "string"}}},
    )


def bound_tools(chat: BaseChatModel, tools: Sequence[BaseTool]) -> list[dict[str, Any]]:
    """`tools` as `chat` binds them."""
    bound = chat.bind_tools(tools)
    assert isinstance(bound, RunnableBinding)
    formatted: list[dict[str, Any]] = bound.kwargs["tools"]
    return formatted


def bound_tool_names(provider: str, chat: BaseChatModel, tools: Sequence[BaseTool]) -> list[str]:
    """The names of `tools` in the format `chat` sends them in. Anthropic's model binds
    its own format; Google's binds OpenAI's and converts it for each request
    (`_format_tools`, langchain-google-genai 4.5.0), so this converts it the same way."""
    formatted = bound_tools(chat, tools)
    if provider == "anthropic":
        return [tool["name"] for tool in formatted]
    if provider == "google_genai":
        converted = convert_to_genai_function_declarations(formatted)
        return [
            str(declaration.name)
            for tool in converted
            for declaration in tool.function_declarations or []
        ]
    return [tool["function"]["name"] for tool in formatted]


# Building each provider's model --------------------------------------------------------------


def test_no_test_here_can_reach_the_network() -> None:
    """The seal holds: looking up a host and opening a connection fail, in plain code and
    on an event loop alike, so a model that sent anything while it was built would fail
    its test."""
    with pytest.raises(AssertionError, match="no test may reach the network"):
        socket.getaddrinfo("example.com", 443)
    with pytest.raises(AssertionError, match="no test may reach the network"):
        socket.create_connection(("127.0.0.1", 9))
    with (
        socket.socket() as sock,
        pytest.raises(AssertionError, match="no test may reach the network"),
    ):
        sock.connect(("127.0.0.1", 9))
    with pytest.raises(AssertionError, match="no test may reach the network"):
        asyncio.run(asyncio.open_connection("127.0.0.1", 9))


def test_the_anthropic_chat_model_is_built_from_its_environment_and_sends_nothing() -> None:
    params: dict[str, JsonValue] = {
        "max_tokens": 1024,
        "temperature": 0.0,
        "top_k": 40,
        "top_p": 0.9,
        "thinking": {"type": "disabled"},
        "reasoning_effort": "low",
    }
    assert set(params) | {PROMPT_CACHE} == ANTHROPIC_PARAMS, "prompt_cache is no model field"
    chat = provider_model("anthropic", "m", params)
    assert isinstance(chat, ChatAnthropic)
    assert chat.model == "m"
    assert {name: getattr(chat, name) for name in params} == params
    assert chat.model_kwargs == {}, "every parameter sets a field; none passes through"
    assert chat.anthropic_api_key.get_secret_value() == DUMMY_KEY, "read from the environment"
    assert chat.anthropic_api_url == "https://api.anthropic.com"
    assert chat.default_headers == {"Connection": "close"}, "no connection outlives its run"
    assert chat.anthropic_proxy is None
    assert chat.max_retries == chat._async_client.max_retries == 0
    assert DUMMY_KEY not in repr(chat) and DUMMY_KEY not in str(chat.model_dump())
    assert bound_tool_names("anthropic", chat, [quote_tool()]) == ["get_quote"]


def test_the_openai_chat_model_is_built_from_its_environment_and_sends_nothing() -> None:
    params: dict[str, JsonValue] = {
        "max_tokens": 1024,
        "temperature": 0.0,
        "top_p": 0.9,
        "seed": 7,
        "presence_penalty": 0.0,
        "frequency_penalty": 0.0,
        "reasoning_effort": "low",
    }
    assert set(params) == OPENAI_PARAMS
    chat = provider_model("openai", "m", params)
    assert isinstance(chat, ChatOpenAI)
    assert chat.model_name == "m"
    assert {name: getattr(chat, name) for name in params} == params
    assert chat.model_kwargs == {}, "every parameter sets a field; none passes through"
    key = chat.openai_api_key
    assert key is not None and not callable(key) and key.get_secret_value() == DUMMY_KEY
    assert chat.openai_api_base is None, "the openai client picks OpenAI's API"
    assert chat.default_headers == {"Connection": "close"}, "no connection outlives its run"
    assert chat.root_async_client.default_headers["Connection"] == "close"
    assert chat.extra_body is None
    assert chat.include_response_headers is False, "no response header reaches a cassette"
    assert chat.max_retries == chat.root_async_client.max_retries == 0
    assert DUMMY_KEY not in repr(chat) and DUMMY_KEY not in str(chat.model_dump())
    assert bound_tool_names("openai", chat, [quote_tool()]) == ["get_quote"]


def test_the_google_genai_chat_model_is_built_from_its_environment_and_sends_nothing() -> None:
    params: dict[str, JsonValue] = {
        "max_output_tokens": 1024,
        "temperature": 0.0,
        "top_k": 40,
        "top_p": 0.9,
        "seed": 7,
        "presence_penalty": 0.0,
        "frequency_penalty": 0.0,
        "thinking_budget": 0,
        "reasoning_effort": "low",
    }
    assert set(params) == GOOGLE_GENAI_PARAMS
    chat = provider_model("google_genai", "m", params)
    assert isinstance(chat, ChatGoogleGenerativeAI)
    assert chat.model == "m"
    assert {name: getattr(chat, name) for name in params} == params
    assert chat.model_kwargs == {}, "every parameter sets a field; none passes through"
    key = chat.google_api_key
    assert key is not None and key.get_secret_value() == DUMMY_KEY, "read from the environment"
    assert chat.client is not None and chat.client.vertexai is False, "the Gemini API"
    assert chat.max_retries == 1  # The Google SDK counts the first attempt.
    assert chat.base_url is None and chat.credentials is None and chat.project is None
    assert chat.additional_headers == {"Connection": "close"}, "no connection outlives its run"
    assert DUMMY_KEY not in repr(chat) and DUMMY_KEY not in str(chat.model_dump())
    assert bound_tool_names("google_genai", chat, [quote_tool()]) == ["get_quote"]


@pytest.mark.parametrize("provider", API_PROVIDERS)
def test_a_value_a_provider_refuses_is_refused_in_one_line(provider: str) -> None:
    with pytest.raises(LiveError, match=f"{provider} refuses temperature") as refused:
        provider_model(provider, "m", {"temperature": "hot"})
    assert "\n" not in str(refused.value)


# The parameters ------------------------------------------------------------------------------


@pytest.mark.parametrize("provider", API_PROVIDERS)
def test_each_provider_accepts_only_generation_parameters(provider: str) -> None:
    """A live run may set what the model generates and nothing else: no key, base URL,
    header, client, credential, backend or pass-through mapping, so none can reach a
    cassette, which records every parameter, `harness.run` or a printed line."""
    entry, chat_model = PROVIDERS[provider], CHAT_MODELS[provider]
    markers = {PROMPT_CACHE} if provider == "anthropic" else set()
    assert entry.params == GENERATION[provider] | markers
    assert entry.keys == KEYS[provider]
    fields = chat_model.model_fields
    assert entry.params - markers <= set(fields), (
        "each is a field of the chat model, which it applies"
    )
    spellings = set(fields) | {field.alias for field in fields.values() if field.alias}
    settings = sorted(name for name in spellings if SETTING.search(name))
    assert SETTINGS[provider] <= set(settings)
    assert not entry.params & set(settings)
    secrets = sorted(provider_model(provider, "m", {}).lc_secrets)
    assert secrets
    for name in [*settings, *secrets]:
        with pytest.raises(LiveError, match=f"accepts the parameters .*, not {name}$"):
            check_provider(provider, {name: None})


@pytest.mark.parametrize("provider", API_PROVIDERS)
@pytest.mark.parametrize("surface", ["gateway", "baseline"])
def test_each_provider_takes_every_tool_of_each_tool_surface(provider: str, surface: str) -> None:
    """The tools the agent's graph binds, with their real schemas, all reach the provider's
    format: the gateway's, as MCP lists them in G1 and G2, and B0's, at C1 too. Anthropic's
    model would drop a tool whose schema has a top-level `anyOf` or `oneOf`, and Google's
    converts each schema into a function declaration of its own."""

    async def call(**arguments: Any) -> str:
        return ""

    if surface == "gateway":
        listed = [
            types.Tool(
                name=tool.name, description=tool.description, input_schema=tool.input_schema()
            )
            for tool in TOOLS
        ]
        tools = [
            StructuredTool.from_function(
                coroutine=call,
                name=tool.name,
                description=tool.description or tool.name,
                args_schema=dict(tool.input_schema),
            )
            for tool in listed
        ]
    else:
        tools = [
            StructuredTool.from_function(
                coroutine=call, name=spec.name, description=spec.description, args_schema=spec.model
            )
            for spec in BASELINE_TOOLS + STATUS_TOOLS
        ]
    chat = provider_model(provider, "m", {})
    assert bound_tool_names(provider, chat, tools) == [tool.name for tool in tools]


# A live run ----------------------------------------------------------------------------------


async def no_time() -> None:
    """These tests have no scheduler."""


async def pass_through(awaitable: Awaitable[AIMessage]) -> AIMessage:
    return await awaitable


def never_scripted(its_think: Think) -> BaseChatModel:
    raise AssertionError("a live run builds no scripted model")


@pytest.mark.parametrize("provider", API_PROVIDERS)
def test_a_live_run_of_each_provider_records_its_parameters_and_never_its_key(
    provider: str,
) -> None:
    params: dict[str, JsonValue] = {"temperature": 0, OUTPUT_LIMIT[provider]: 256}
    flag_and_key = {"FIVEFOLD_LIVE": "1", KEYS[provider][0]: DUMMY_KEY}
    meter = SpendMeter(Decimal(1), price_file(provider))
    models = RunModels(Live(provider, "m", params, spend=meter), environ=flag_and_key)
    assert (models.adapter, models.name) == ("live", f"{provider}:m")
    model = models.chat_model("agent-1", scripted=never_scripted, think=no_time, hold=pass_through)
    assert isinstance(model, RecordingModel)
    model.bind_tools([quote_tool()])
    run = RunRecord(
        run_id="unit",
        scenario_id="dev-001-single-po",
        scenario_digest="00" * 32,
        config="G2",
        contract="C2",
        seed=7,
        model_adapter=models.adapter,
        model=models.name,
        params={},
    )
    digest = models.stopped(run)
    assert models.cassette is not None and digest == models.cassette.digest()
    assert models.cassette.model == ModelInfo(adapter="live", name=f"{provider}:m", params=params)
    assert DUMMY_KEY not in models.cassette.text()
    assert DUMMY_KEY not in repr(run)
    assert meter.calls == 0


@pytest.mark.parametrize("provider", API_PROVIDERS)
def test_a_live_run_of_each_provider_is_refused_before_its_model_is_built(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No flag, no spend cap, an unpriced model, no key, a setting as a parameter, and a
    variable that would send the requests elsewhere are each refused before the
    provider's model is built, so nothing runs."""
    entry = PROVIDERS[provider]
    built: list[str] = []

    def spy(model: str, params: Any) -> BaseChatModel:
        built.append(model)
        return entry.build(model, params)

    monkeypatch.setitem(
        PROVIDERS, provider, Provider(spy, entry.params, entry.keys, entry.forbidden)
    )
    key, keys = KEYS[provider][0], " or ".join(KEYS[provider])
    meter = SpendMeter(Decimal(1), price_file(provider))
    flag, flag_and_key = {"FIVEFOLD_LIVE": "1"}, {"FIVEFOLD_LIVE": "1", key: DUMMY_KEY}
    refusals: list[tuple[Live, dict[str, str], type[ValueError], str]] = [
        (Live(provider, "m", spend=meter), {key: DUMMY_KEY}, LiveRefused, "FIVEFOLD_LIVE=1"),
        (Live(provider, "m"), flag_and_key, LiveRefused, "needs a spend cap in USD"),
        (
            Live(provider, "other", spend=meter),
            flag_and_key,
            PriceFileError,
            f"no price for {provider}:other",
        ),
        (
            Live(provider, "m", spend=meter),
            flag,
            LiveRefused,
            f"a live run of {provider} needs its API key in {keys}",
        ),
        (Live(provider, "m", spend=meter), {**flag, key: ""}, LiveRefused, f"key in {keys}"),
        (
            Live(provider, "m", {"base_url": "http://x"}, spend=meter),
            flag_and_key,
            LiveError,
            "not base_url",
        ),
        (
            Live(provider, "m", {"api_key": DUMMY_KEY}, spend=meter),
            flag_and_key,
            LiveError,
            "not api_key",
        ),
    ]
    refusals += [
        (
            Live(provider, "m", spend=meter),
            {**flag_and_key, name: "true"},
            LiveRefused,
            f"a live run of {provider} refuses {name}",
        )
        for name in entry.forbidden
    ]
    for spec, environ, error, message in refusals:
        with pytest.raises(error, match=re.escape(message)) as refused:
            RunModels(spec, environ=environ)
        assert DUMMY_KEY not in str(refused.value) and "\n" not in str(refused.value)
    assert built == []
    RunModels(Live(provider, "m", spend=meter), environ=flag_and_key)
    assert built == ["m"], "with everything in place, the model is built"


def test_google_genai_refuses_both_variables_that_switch_it_to_vertex_ai() -> None:
    """langchain-google-genai 4.5.0 picks Vertex AI when `GOOGLE_GENAI_USE_VERTEXAI` is
    true, and google-genai 3.3.0's client does so again when either it or
    `GOOGLE_GENAI_USE_ENTERPRISE` is true, with Google's default credentials. A run is
    refused while either is set, whatever its value."""
    assert PROVIDERS["google_genai"].forbidden == (
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_USE_ENTERPRISE",
        "GOOGLE_GENAI_CLIENT_MODE",
    )
    assert PROVIDERS["anthropic"].forbidden == PROVIDERS["openai"].forbidden == ()
    meter = SpendMeter(Decimal(1), price_file("google_genai"))
    flag_and_key = {"FIVEFOLD_LIVE": "1", "GEMINI_API_KEY": DUMMY_KEY}
    for value in ("true", "1", "false"):
        with pytest.raises(LiveRefused, match="refuses GOOGLE_GENAI_USE_ENTERPRISE"):
            RunModels(
                Live("google_genai", "m", spend=meter),
                environ={**flag_and_key, "GOOGLE_GENAI_USE_ENTERPRISE": value},
            )
    RunModels(Live("google_genai", "m", spend=meter), environ=flag_and_key)


@pytest.mark.parametrize(
    "name",
    [
        "LANGSMITH_GATEWAY",
        "LANGSMITH_TRACING_V2",
        "LANGCHAIN_TRACING_V2",
        "LANGSMITH_TRACING",
        "LANGCHAIN_TRACING",
    ],
)
def test_a_live_run_refuses_langsmith_routing_and_tracing(name: str) -> None:
    meter = SpendMeter(Decimal(1), price_file("openai"))
    with pytest.raises(LiveRefused, match=name):
        RunModels(
            Live("openai", "m", spend=meter),
            environ={"FIVEFOLD_LIVE": "1", "OPENAI_API_KEY": DUMMY_KEY, name: "true"},
        )


def test_a_live_run_refuses_an_enabled_tracing_context() -> None:
    from langsmith import tracing_context

    meter = SpendMeter(Decimal(1), price_file("openai"))
    with tracing_context(enabled=True), pytest.raises(LiveRefused, match="LangSmith tracing"):
        RunModels(
            Live("openai", "m", spend=meter),
            environ={"FIVEFOLD_LIVE": "1", "OPENAI_API_KEY": DUMMY_KEY},
        )


def test_google_genai_refuses_sdk_recording_and_replay() -> None:
    meter = SpendMeter(Decimal(1), price_file("google_genai"))
    with pytest.raises(LiveRefused, match="GOOGLE_GENAI_CLIENT_MODE"):
        RunModels(
            Live("google_genai", "m", spend=meter),
            environ={
                "FIVEFOLD_LIVE": "1",
                "GEMINI_API_KEY": DUMMY_KEY,
                "GOOGLE_GENAI_CLIENT_MODE": "replay",
            },
        )


def test_a_provider_with_no_key_variables_needs_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ollama needs no key, nor does a provider registered without key variables."""
    events: list[str] = []

    def build(model: str, params: Any) -> BaseChatModel:
        events.append(model)
        return ChatAnthropic(model=model)

    monkeypatch.setitem(PROVIDERS, "keyless", Provider(build, frozenset()))
    meter = SpendMeter(Decimal(1), price_file("keyless"))
    RunModels(Live("keyless", "m", spend=meter), environ={"FIVEFOLD_LIVE": "1"})
    assert events == ["m"]
    assert PROVIDERS["ollama"].keys == () and PROVIDERS["ollama"].forbidden == ()
