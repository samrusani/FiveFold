"""A model reply holding an integer the checkpoint cannot store ends the worker as an error.

The checkpoint serializer (msgpack) stores integers up to 64 bits. A larger one, such as
a 5,000-digit integer in a reply's content, metadata or tool-call arguments, makes the
save fail before the tools see the reply. `run_worker` catches it, so the episode ends as
`WorkerEnd.ERROR` and nothing escapes into the run. Checked in langgraph-checkpoint
4.3.2 (`serde/jsonplus.py`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from psycopg.conninfo import make_conninfo

from fivefold.agents.checkpoint import InlinePostgresSaver, checkpoint_serializer, connect
from fivefold.agents.worker import WorkerEnd, WorkerSpec, build_graph, run_worker

pytestmark = pytest.mark.pg


class Fixed(BaseChatModel):
    """A model that always answers with one reply."""

    reply: Any

    @property
    def _llm_type(self) -> str:
        return "fixed"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self.reply)])

    def bind_tools(self, tools: Any, **kwargs: Any) -> Fixed:
        return self


def replies(number: int) -> dict[str, AIMessage]:
    return {
        "content": AIMessage(content=[{"type": "text", "text": "x", "n": number}]),
        "additional_kwargs": AIMessage(content="x", additional_kwargs={"n": number}),
        "response_metadata": AIMessage(content="x", response_metadata={"n": number}),
        "tool_args": AIMessage(
            content="x", tool_calls=[{"name": "t", "args": {"n": number}, "id": "c1"}]
        ),
    }


def work(dsn: str, reply: AIMessage) -> tuple[WorkerEnd, str]:
    with connect(make_conninfo(dsn, user="ff_agent")) as conn:
        saver = InlinePostgresSaver(conn, serde=checkpoint_serializer())
        saver.setup()
        graph = build_graph(Fixed(reply=reply), [], saver, max_steps=3)
        return asyncio.run(run_worker(graph, WorkerSpec("w", "task", 3), resume=False))


@pytest.mark.parametrize("kind", list(replies(0)))
def test_a_reply_with_a_5000_digit_integer_ends_the_worker_as_an_error(
    kind: str, run_database: Callable[[str], str]
) -> None:
    end, _ = work(run_database(f"big_reply_{kind}"), replies(10**5000)[kind])
    assert end is WorkerEnd.ERROR


@pytest.mark.parametrize("kind", list(replies(0)))
def test_the_same_reply_with_a_small_integer_is_saved(
    kind: str, run_database: Callable[[str], str]
) -> None:
    end, _ = work(run_database(f"small_reply_{kind}"), replies(100_000)[kind])
    assert end is WorkerEnd.FINISHED
