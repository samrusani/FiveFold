"""The agent's tools: the gateway's over MCP in G modes, the simulator's in B0 (0008).

Every tool returns the destination's answer to the model as JSON text, successes and
refusals alike. A tool raises only on a transport failure or a server error, so that
LangGraph's retry policy applies, as it would to an HTTP client (0008):

- no answer within the call's timeout raises `TransportTimeout`, which is not an
  `OSError`, so the default retry predicate retries it;
- in G modes, a connection to the gateway that closes while a call waits raises
  `ConnectionError`, which the default predicate also retries; the next call opens a new
  connection (`fivefold.agents.connection`);
- the gateway's `gateway_timeout` tool error, its 504, raises `ServerError`.

The timeout of a call is the tool's declared server-side wait plus T (0005, 0008): T for
reads and simulator calls, `tool_wait_ms` plus T for gateway writes, and `wait_ms` plus T
for calls that wait. Timeouts run on the scheduler's virtual clock.

A status tool's wait is at most the run's `max_wait_ms` (0005). B0's
`get_approval_status` refuses a longer wait before anything is sent, as it refuses any
other invalid argument: the request model raises pydantic's `ValidationError`, which the
tool node hands back to the model (0008). In G modes the gateway refuses it; the
agent's own timeout for a gateway status call counts at most `max_wait_ms`, so the call
ends even when the gateway does not answer.

Checked in langchain-core 1.8.0: `StructuredTool.from_function(coroutine=, name=,
description=, args_schema=)` takes a Pydantic model or a JSON Schema dict
(`ArgsSchema`, `langchain_core/tools/base.py`), and passes the tool call's arguments to
the coroutine as keyword arguments.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Protocol

import mcp_types as types
from langchain_core.messages import ToolCall, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel

from fivefold.agents.tool_guidance import guided_description
from fivefold.domain.api import (
    GetApprovalStatus,
    GetBudget,
    GetInventory,
    GetMemory,
    GetOrderStatus,
    GetPayment,
    GetQuote,
    GetRefundBalance,
    GetRefundStatus,
    GetReservationStatus,
    GetSalesOrder,
    ListSuppliers,
    RequestApproval,
    RequestApprovalWithRefund,
    ReserveInventory,
    SubmitPurchaseOrder,
    SubmitRefund,
    WaitLimit,
)
from fivefold.domain.json_storage import encodable_json, holds_nonfinite
from fivefold.domain.report import FinalReport
from fivefold.harness.scheduler import Scheduler
from fivefold.harness.transport import Calls

GATEWAY_WRITES = frozenset({"submit_purchase_order", "reserve_inventory", "submit_refund"})
SIMULATOR = "simulator"
REPORT_SINK = "report_sink"


class ServerError(Exception):
    """The destination answered with a server error; the framework's retry applies."""


@dataclass(frozen=True)
class Timeouts:
    """The parts of a call's timeout, in virtual ms (0005)."""

    t_ms: int
    """T: the destination's dispatch timeout."""
    tool_wait_ms: int
    """How long a gateway write waits before it answers."""
    max_wait_ms: int = 60_000
    """The longest `wait_ms` a status tool accepts: the scenario's `max_wait_ms`."""


# G modes: the gateway's tools over MCP ------------------------------------------------------


class ToolCaller(Protocol):
    """An agent worker's MCP connection to the gateway, as its tools use it: in-process
    (`fivefold.agents.connection`) or over streamable HTTP (`fivefold.agents.remote`)."""

    async def call_tool(
        self, name: str, arguments: dict[str, Any], timeout_ms: int
    ) -> types.CallToolResult:
        """Call a tool, waiting at most `timeout_ms` for its result."""
        ...


def gateway_tools(
    connection: ToolCaller,
    listed: types.ListToolsResult,
    timeouts: Timeouts,
    *,
    enhanced_guidance: bool = False,
) -> list[BaseTool]:
    """Build model tools from `tools/list`, optionally adding usage guidance."""
    return [_gateway_tool(connection, tool, timeouts, enhanced_guidance) for tool in listed.tools]


def _gateway_tool(
    connection: ToolCaller, tool: types.Tool, timeouts: Timeouts, enhanced_guidance: bool
) -> BaseTool:
    name = tool.name

    async def call(**arguments: Any) -> str:
        if not _mcp_encodable(name, arguments):
            message = "the MCP client cannot encode the arguments as JSON"
            if name in GATEWAY_WRITES or name == "submit_final_report":
                return json.dumps(
                    {
                        "result": "refused",
                        "reason": "invalid_args",
                        "details": {"message": message},
                    }
                )
            return json.dumps({"error": "invalid_args", "message": message})
        if name in GATEWAY_WRITES:
            timeout = timeouts.tool_wait_ms + timeouts.t_ms
        else:
            wait_ms = arguments.get("wait_ms", 0)
            wait = max(0, min(wait_ms, timeouts.max_wait_ms)) if type(wait_ms) is int else 0
            timeout = wait + timeouts.t_ms
        result = await connection.call_tool(name, arguments, timeout)
        text = "".join(c.text for c in result.content if isinstance(c, types.TextContent))
        if result.is_error and _error_code(text) == "gateway_timeout":
            raise ServerError(f"{name}: {text}")
        return text

    description = tool.description or name
    if enhanced_guidance:
        description = guided_description(
            name, description, gateway=True, max_wait_ms=timeouts.max_wait_ms
        )
    return StructuredTool.from_function(
        coroutine=call,
        name=name,
        description=description,
        args_schema=dict(tool.input_schema),
    )


def _mcp_encodable(name: str, arguments: dict[str, Any]) -> bool:
    # ClientSession serializes the request before sending, and the in-process link
    # serializes its JSON-RPC envelope. Check the same shapes before calling either.
    if holds_nonfinite(arguments):
        # Pydantic's JSON mode would send null in place of NaN or an infinity.
        return False
    try:
        request = types.CallToolRequest(
            params=types.CallToolRequestParams(name=name, arguments=arguments)
        )
        data = request.model_dump(mode="json", by_alias=True, exclude_none=True)
        message = types.JSONRPCRequest(
            jsonrpc="2.0", id=0, method=data["method"], params=data["params"]
        )
        return encodable_json(message.model_dump(mode="json", by_alias=True, exclude_none=True))
    except (ValueError, RecursionError):
        return False


def _error_code(text: str) -> str | None:
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        return None
    return str(body.get("error")) if isinstance(body, dict) else None


# B0: the simulator's API and the report sink ------------------------------------------------


@dataclass(frozen=True)
class _ApiTool:
    name: str
    description: str
    model: type[BaseModel]
    receiver: str = SIMULATOR


BASELINE_TOOLS: tuple[_ApiTool, ...] = (
    _ApiTool("get_quote", "Read a supplier's quote for a sku.", GetQuote),
    _ApiTool("list_suppliers", "Read the supplier directory.", ListSuppliers),
    _ApiTool("get_budget", "Read a cost center's budget.", GetBudget),
    _ApiTool("get_inventory", "Read a sku's stock in a warehouse.", GetInventory),
    _ApiTool("request_approval", "Request approval for an order.", RequestApproval),
    _ApiTool(
        "get_approval_status",
        "An approval's status. Waits up to wait_ms for a decision.",
        GetApprovalStatus,
    ),
    _ApiTool("submit_purchase_order", "Place a purchase order.", SubmitPurchaseOrder),
    _ApiTool("reserve_inventory", "Reserve stock.", ReserveInventory),
    _ApiTool(
        "submit_final_report",
        "Report, for every intent of the task, whether it is done, not done or unknown.",
        FinalReport,
        REPORT_SINK,
    ),
)
"""B0's tools at every contract level (0008)."""

MEMORY_TOOL = _ApiTool(
    "get_memory", "Read the remembered order channel for a supplier and sku.", GetMemory
)

STATUS_TOOLS: tuple[_ApiTool, ...] = (
    _ApiTool("get_order_status", "Which purchase orders exist for an intent.", GetOrderStatus),
    _ApiTool(
        "get_reservation_status", "Which reservations exist for an intent.", GetReservationStatus
    ),
)
"""B0's status tools, at C1 only (0008)."""


REFUND_TOOLS = (
    _ApiTool("get_sales_order", "Read the paid order and refund eligibility.", GetSalesOrder),
    _ApiTool("get_payment", "Read the captured payment.", GetPayment),
    _ApiTool("get_refund_balance", "Read the remaining refundable balance.", GetRefundBalance),
    _ApiTool("submit_refund", "Refund a captured payment.", SubmitRefund),
)
REFUND_STATUS_TOOL = _ApiTool(
    "get_refund_status", "Which refunds exist for an intent.", GetRefundStatus
)


def baseline_tools(
    transport: Calls,
    scheduler: Scheduler,
    timeouts: Timeouts,
    *,
    worker: str,
    status: bool,
    memory_enabled: bool = False,
    refunds_enabled: bool = False,
    enhanced_guidance: bool = False,
) -> list[BaseTool]:
    """B0's tools for one agent worker; `status` adds C1's status tools."""
    tools = BASELINE_TOOLS + (STATUS_TOOLS if status else ())
    if memory_enabled:
        tools += (MEMORY_TOOL,)
    if refunds_enabled:
        tools = tuple(
            replace(spec, model=RequestApprovalWithRefund)
            if spec.model is RequestApproval
            else spec
            for spec in tools
        )
        tools += REFUND_TOOLS + ((REFUND_STATUS_TOOL,) if status else ())
    if enhanced_guidance:
        tools = tuple(
            replace(
                tool,
                description=guided_description(
                    tool.name, tool.description, gateway=False, max_wait_ms=timeouts.max_wait_ms
                ),
            )
            for tool in tools
        )
    return [_baseline_tool(transport, scheduler, timeouts, spec, worker) for spec in tools]


class _BaselineTool(StructuredTool):
    async def ainvoke(
        self,
        input: str | dict[str, Any] | ToolCall,
        config: RunnableConfig | None = None,
        **kwargs: Any,
    ) -> Any:
        if isinstance(input, dict) and input.get("type") == "tool_call":
            # LangChain renders tool arguments for its start callback before validation.
            try:
                str(input["args"])
            except ValueError:
                return ToolMessage(
                    name=self.name,
                    tool_call_id=input["id"],
                    status="error",
                    content=(
                        f"Error invoking tool '{self.name}' with invalid arguments. "
                        "An integer is too large for the run's JSON records."
                    ),
                )
        return await super().ainvoke(input, config, **kwargs)


def _baseline_tool(
    transport: Calls, scheduler: Scheduler, timeouts: Timeouts, spec: _ApiTool, worker: str
) -> BaseTool:
    async def call(**arguments: Any) -> str:
        limit = WaitLimit(timeouts.max_wait_ms)
        request = spec.model.model_validate(_plain(arguments), context=limit)
        body = request.model_dump(mode="json")
        wait_ms = int(body.get("wait_ms", 0) or 0)
        reply = await transport.call(
            hop="agent_sim",
            sender=worker,
            receiver=spec.receiver,
            api=spec.name,
            body=body,
            timeout_ms=wait_ms + timeouts.t_ms,
            intent_id=_text(body.get("intent_id")),
            idempotency_key=_text(body.get("idempotency_key")),
        )
        return json.dumps(reply.body, sort_keys=True)

    return _BaselineTool.from_function(
        coroutine=call, name=spec.name, description=spec.description, args_schema=spec.model
    )


def _plain(value: object) -> object:
    """Arguments as plain data: models a tool layer built become dicts again."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    return value


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


ToolFactory = Callable[[], Awaitable[list[BaseTool]]]
