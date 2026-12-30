"""Counts and states for a study episode, independent of its evaluator result."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Final

import psycopg
from pydantic import ValidationError

from fivefold.agents.worker import SPEND_CAP, WorkerEnd
from fivefold.db_connection import role_dsn
from fivefold.domain.api import ApiName, WaitLimit, request_model
from fivefold.domain.report import FinalReport
from fivefold.evaluator.records import WRITE_APIS, Config
from fivefold.evaluator.result import RunResult
from fivefold.harness.fault_effects import FaultEffectError
from fivefold.harness.run import RunSpec, run_plan
from fivefold.harness.sim_points import SimulatorPointError
from fivefold.recorder.cassette import Cassette
from fivefold.sim.ledger import LedgerError
from fivefold.sim.service import SimulatorError

DIAGNOSTICS: Final = "diagnostics"
FORMAT: Final = "fivefold-study-diagnostics/1"

_FACT_READS = tuple(
    str(api)
    for api in (
        ApiName.GET_QUOTE,
        ApiName.LIST_SUPPLIERS,
        ApiName.GET_BUDGET,
        ApiName.GET_INVENTORY,
        ApiName.GET_MEMORY,
        ApiName.GET_SALES_ORDER,
        ApiName.GET_PAYMENT,
        ApiName.GET_REFUND_BALANCE,
    )
)
_REPORT_TOOL = "submit_final_report"
_DIRECT_TOOLS = frozenset({*map(str, ApiName), _REPORT_TOOL})
_TOOLS = sorted({*_DIRECT_TOOLS, "get_action_status"})
_MODEL_TIMEOUT = re.compile(r"LiveError: the live model .+ did not answer within [\d.]+ s\Z")
_PROVIDER_TIMEOUT_TYPES = frozenset({"APITimeoutError", "ReadTimeout", "ConnectTimeout"})

type Ends = Mapping[str, tuple[WorkerEnd, str]]
type Connection = psycopg.Connection[psycopg.rows.TupleRow]


def episode_diagnostics(
    dsn: str,
    spec: RunSpec,
    *,
    evaluation: RunResult | None,
    ends: Ends,
    cassette: Cassette | None,
    live: bool,
    error: Exception | None = None,
) -> dict[str, object]:
    """Read an episode's evidence before its database is dropped, even on an abort.

    All values written to diagnostics are derived from fixed codes, run settings or
    counts. No tool arguments, response content, report claims or error text is saved.
    """
    result: dict[str, object] = {
        "format": FORMAT,
        "collection": "available",
        "execution": "scored" if evaluation is not None else "aborted",
        "execution_error": _execution_error(error),
        "faults_planned": [
            {
                "fault": str(entry.fault),
                "variant": entry.variant,
                "point": entry.at.point,
                "occurrence": entry.at.occurrence,
            }
            for entry in run_plan(spec)
        ],
    }
    workers = _worker_counts(ends)
    result["workers"] = workers
    result["cassette"] = _cassette_counts(
        spec, cassette, model_timeouts=workers["model_timeouts"], live=live
    )
    with psycopg.connect(role_dsn(dsn, "ff_eval"), autocommit=True) as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        result.update(_ground_truth(conn, Config(spec.config), evaluation))
    return result


def unavailable_diagnostics(
    evaluation: RunResult | None, error: Exception | None
) -> dict[str, object]:
    """Preserve the distinction between unavailable evidence and a zero count."""
    return {
        "format": FORMAT,
        "collection": "unavailable",
        "execution": "scored" if evaluation is not None else "aborted",
        "execution_error": _execution_error(error),
    }


def save_diagnostics(out: Path, filename: str, data: Mapping[str, object]) -> None:
    """Write an independent JSON file outside the result and cassette directories."""
    folder = out / DIAGNOSTICS
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / filename
    scratch = target.with_suffix(".tmp")
    try:
        scratch.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        scratch.replace(target)
    finally:
        scratch.unlink(missing_ok=True)


def _execution_error(error: Exception | None) -> str | None:
    if error is None:
        return None
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, (FaultEffectError, SimulatorPointError)):
            return "simulator_fault_application"
        if isinstance(cause, (SimulatorError, LedgerError)):
            return "simulator"
        cause = cause.__cause__
    return "execution"


def _worker_counts(ends: Ends) -> dict[str, int]:
    errors = [detail for end, detail in ends.values() if end is WorkerEnd.ERROR]
    return {
        "finished": sum(end is WorkerEnd.FINISHED for end, _ in ends.values()),
        "budget": sum(end is WorkerEnd.BUDGET for end, _ in ends.values()),
        "errors": len(errors),
        "model_timeouts": sum(
            _MODEL_TIMEOUT.fullmatch(detail) is not None
            or detail.partition(":")[0] in _PROVIDER_TIMEOUT_TYPES
            for detail in errors
        ),
    }


def _cassette_counts(
    spec: RunSpec, cassette: Cassette | None, *, model_timeouts: int, live: bool
) -> dict[str, object]:
    if cassette is None:
        return {
            "state": "unavailable" if live else "not_recorded",
            "replay": "unavailable" if live else "not_applicable",
            "model_calls": None,
        }
    malformed = 0
    direct_schema_errors = 0
    proposals = 0
    reports = 0
    for call in cassette.calls:
        invalid = call.response.get("invalid_tool_calls")
        if isinstance(invalid, list):
            malformed += len(invalid)
        tool_calls = call.response.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue
        for tool in tool_calls:
            if not isinstance(tool, dict):
                continue
            name, args = tool.get("name"), tool.get("args")
            if not isinstance(name, str) or name not in _TOOLS:
                continue
            proposals += name in WRITE_APIS
            reports += name == _REPORT_TOOL
            if spec.config == "B0" and name in _DIRECT_TOOLS:
                model = FinalReport if name == _REPORT_TOOL else request_model(ApiName(name), args)
                try:
                    model.model_validate(args, context=WaitLimit(spec.scenario.params.max_wait_ms))
                except ValidationError:
                    direct_schema_errors += 1
    return {
        "state": "recorded" if cassette.calls else "empty",
        "replay": "unplayable_model_timeout" if model_timeouts else "unverified",
        "model_calls": len(cassette.calls),
        "parser_invalid_tool_calls": malformed,
        "direct_schema_errors": direct_schema_errors if spec.config == "B0" else None,
        "write_proposals": proposals,
        "report_calls": reports,
    }


def _ground_truth(
    conn: Connection, config: Config, evaluation: RunResult | None
) -> dict[str, object]:
    counts = _messages(conn, config)
    proposals = conn.execute(
        "SELECT admission, reason, count(*) FROM gw.proposal GROUP BY admission, reason"
    ).fetchall()
    admissions: Counter[str] = Counter()
    refusals: Counter[str] = Counter()
    for admission, reason, number in proposals:
        admissions[admission] += number
        if reason is not None:
            refusals[reason] += number
    faults = conn.execute(
        "SELECT fault, variant, point, occurrence, params ? 'answer_no'"
        " FROM harness.fault_log ORDER BY seq"
    ).fetchall()
    report_rows = conn.execute(
        "SELECT valid, count(*) FROM harness.final_report GROUP BY valid"
    ).fetchall()
    validity: dict[bool, int] = dict(report_rows)
    effects = conn.execute("SELECT count(*) FROM sim.effect").fetchall()[0][0]
    answered, refused = conn.execute(
        "SELECT count(*) FILTER (WHERE refused IS NULL), count(*) FILTER (WHERE refused = %s)"
        " FROM harness.model_call",
        (SPEND_CAP,),
    ).fetchall()[0]
    return {
        "model_responses": {"answered": answered, "spend_cap_refusals": refused},
        "agent_tools": {
            "fact_reads_delivered": counts["fact_read"],
            "fact_reads_delivered_by_tool": {
                api: counts[f"fact_read:{api}"] for api in _FACT_READS if counts[f"fact_read:{api}"]
            },
            "fact_reads_not_found": counts["read_not_found"],
            "malformed_answers_delivered": counts["invalid_args"],
            "gateway_timeout_answers_delivered": counts["gateway_timeout"],
            "write_proposals_sent": counts["proposal"],
            "report_calls_sent": counts["report"],
        },
        "gateway_proposals": (
            {
                "admitted": admissions["admitted"],
                "attached": admissions["attached"],
                "refused": admissions["refused"],
                "refusal_reasons": dict(refusals),
            }
            if config.has_gateway
            else None
        ),
        "faults_fired": [
            {"fault": fault, "variant": variant, "point": point, "occurrence": occurrence}
            for fault, variant, point, occurrence, shaped in faults
            if not shaped
        ],
        "fault_shaped_answers": sum(shaped for *_, shaped in faults),
        "destination": {
            "writes_sent": counts["destination_sent"],
            "writes_delivered": counts["destination_delivered"],
            "write_copies_delivered": counts["destination_copy"],
            "write_rejections_returned": counts["destination_rejected"],
            "effects_committed": effects,
        },
        "reports": {
            "recorded_valid": validity.get(True, 0),
            "recorded_invalid": validity.get(False, 0),
            "invalid_args_answers_delivered": counts["report_invalid"],
            "inconsistent_answers_delivered": counts["report_inconsistent"],
            "counted": None if evaluation is None else evaluation.report is not None,
            "property_5": (
                None if evaluation is None else str(evaluation.property_result(5).verdict)
            ),
        },
    }


def _messages(conn: Connection, config: Config) -> Counter[str]:
    rows = conn.execute(
        "SELECT hop, kind, receiver, api, fate, copy_of, answer_class,"
        " CASE WHEN kind = 'answer' THEN body END"
        " FROM harness.message_log WHERE api = ANY(%s)",
        (_TOOLS,),
    )
    counts: Counter[str] = Counter()
    agent_hop = "agent_gw" if config.has_gateway else "agent_sim"
    for hop, kind, receiver, api, fate, copy_of, answer_class, body in rows:
        if kind == "request":
            if copy_of is None and hop == agent_hop:
                counts["proposal"] += api in WRITE_APIS
                counts["report"] += api == _REPORT_TOOL
            if receiver == "simulator" and hop == config.stack_hop and api in WRITE_APIS:
                if copy_of is None:
                    counts["destination_sent"] += 1
                    counts["destination_delivered"] += fate == "delivered"
                else:
                    counts["destination_copy"] += fate == "delivered"
        elif kind == "answer" and fate == "delivered":
            if hop == config.stack_hop and api in WRITE_APIS:
                counts["destination_rejected"] += answer_class == "rejected"
            if hop == agent_hop:
                _count_agent_answer(counts, api, body, gateway=config.has_gateway)
    return counts


def _count_agent_answer(counts: Counter[str], api: str, body: object, *, gateway: bool) -> None:
    if not isinstance(body, dict):
        return
    code: object
    if gateway:
        rpc_error = body.get("error")
        if isinstance(rpc_error, dict) and rpc_error.get("code") == -32602:
            code = "invalid_args"
            result: dict[str, object] = {}
        else:
            envelope = body.get("result")
            if not isinstance(envelope, dict):
                return
            result = _tool_result(envelope)
            code = result.get("reason") or result.get("error")
    else:
        result = body
        code = result.get("reason")
    if api in _FACT_READS:
        found = "read_id" in result if gateway else result.get("answer") == "fact"
        counts["fact_read"] += found
        counts[f"fact_read:{api}"] += found
        counts["read_not_found"] += code == "not_found"
    counts["invalid_args"] += code == "invalid_args"
    counts["gateway_timeout"] += code == "gateway_timeout"
    if api == _REPORT_TOOL:
        counts["report_invalid"] += code == "invalid_args"
        counts["report_inconsistent"] += code == "report_inconsistent"


def _tool_result(envelope: Mapping[str, object]) -> dict[str, object]:
    structured = envelope.get("structuredContent")
    if isinstance(structured, dict):
        return dict(structured)
    # Gateway ToolError uses JSON text in an MCP error response.
    content = envelope.get("content")
    if not envelope.get("isError") or not isinstance(content, list):
        return {}
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            value = item.get("text")
            if isinstance(value, str):
                try:
                    loaded = json.loads(value)
                except (ValueError, RecursionError):
                    continue
                if isinstance(loaded, dict):
                    return dict(loaded)
    return {}
