"""Study guidance changes only the model-facing descriptions."""

import asyncio
from unittest.mock import create_autospec

import mcp_types as types
import pytest
from langchain_core.utils.function_calling import convert_to_openai_tool

from fivefold.agents.tools import (
    BASELINE_TOOLS,
    Timeouts,
    ToolCaller,
    baseline_tools,
    gateway_tools,
)
from fivefold.gateway.server import _tool_list
from fivefold.harness.scheduler import Scheduler
from fivefold.harness.transport import Transport
from fivefold.recorder.cassette import tool_schemas


@pytest.mark.parametrize("max_wait_ms", [0, 73])
def test_gateway_guidance_keeps_the_advertised_tools_and_their_calls(max_wait_ms: int) -> None:
    listed = _tool_list(memory_enabled=True, refunds_enabled=True)
    caller = create_autospec(ToolCaller, instance=True)
    caller.call_tool.return_value = types.CallToolResult(
        content=[types.TextContent(text='{"state":"outcome_unknown"}')]
    )
    timeouts = Timeouts(10, 20, max_wait_ms)
    legacy = gateway_tools(caller, listed, timeouts)
    guided = gateway_tools(caller, listed, timeouts, enhanced_guidance=True)

    assert [tool.description for tool in legacy] == [tool.description for tool in listed.tools]
    assert [tool.name for tool in legacy] == [tool.name for tool in guided]
    for before, after in zip(legacy, guided, strict=True):
        assert before.args_schema == after.args_schema
    assert tool_schemas(legacy) != tool_schemas(guided)
    assert tool_schemas(guided) == tool_schemas(
        gateway_tools(caller, listed, timeouts, enhanced_guidance=True)
    )

    by_name = {tool.name: tool for tool in guided}
    assert "list_suppliers first" in by_name["get_quote"].description
    order = by_name["submit_purchase_order"].description
    assert "read_id" in order and "based_on" in order and "cost center's budget" in order
    assert "Never submit again while an earlier attempt may have committed" in order
    assert "intent_done" in order and "refresh the required facts" in order
    status = by_name["get_action_status"]
    assert "outcome_unknown" in status.description and "intent_busy" in status.description
    assert "at most three checks" in status.description
    assert ("wait_ms up to 73" if max_wait_ms else "only wait_ms 0") in status.description
    assert "refund" in by_name["submit_refund"].description
    assert "actual effect_ids" in by_name["submit_final_report"].description
    args = {"action_id": "A-0001", "wait_ms": max_wait_ms}
    assert asyncio.run(status.ainvoke(args)) == '{"state":"outcome_unknown"}'
    caller.call_tool.assert_awaited_once_with("get_action_status", args, 10 + max_wait_ms)


@pytest.mark.parametrize("status", [False, True])
def test_direct_guidance_uses_direct_approval_and_fact_versions(status: bool) -> None:
    transport = create_autospec(Transport, instance=True)
    scheduler = Scheduler()
    timeouts = Timeouts(10, 20, 73)
    legacy = baseline_tools(
        transport,
        scheduler,
        timeouts,
        worker="agent-1",
        status=status,
        memory_enabled=True,
        refunds_enabled=True,
    )
    guided = baseline_tools(
        transport,
        scheduler,
        timeouts,
        worker="agent-1",
        status=status,
        memory_enabled=True,
        refunds_enabled=True,
        enhanced_guidance=True,
    )

    assert [tool.description for tool in legacy[: len(BASELINE_TOOLS)]] == [
        spec.description for spec in BASELINE_TOOLS
    ]
    assert [tool.name for tool in legacy] == [tool.name for tool in guided]
    for before, after in zip(legacy, guided, strict=True):
        before_definition = convert_to_openai_tool(before)["function"]
        after_definition = convert_to_openai_tool(after)["function"]
        assert before_definition["parameters"] == after_definition["parameters"]
    by_name = {tool.name: tool.description for tool in guided}
    order = by_name["submit_purchase_order"]
    assert "basis object" in order and "approval_id" in order and "cost center's budget" in order
    assert "Never submit again while an earlier attempt may have committed" in order
    assert "if a matching status tool is available" in order
    assert "approval_id only after it is approved" in by_name["request_approval"]
    assert "wait_ms up to 73" in by_name["get_approval_status"]
    assert "actual effect_ids" in by_name["submit_final_report"]
    if status:
        assert "empty status snapshot" in by_name["get_order_status"]
        assert "wait_ms" not in by_name["get_order_status"]
        assert "wait_ms up to 73" in by_name["get_refund_status"]
    else:
        assert "get_order_status" not in by_name and "get_refund_status" not in by_name
