"""The refunds scenario format, fact keys, dependency rules and feasibility (0028)."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pydantic
import pytest

from fivefold.agents.tools import BASELINE_TOOLS, STATUS_TOOLS
from fivefold.agents.tools import MEMORY_TOOL as B0_MEMORY_TOOL
from fivefold.domain import api
from fivefold.domain.authority import PolicyDecision
from fivefold.domain.refunds import (
    REFUND_FACT_KEY_PATTERN,
    RefundDependency,
    RefundFactKind,
    RefundNeed,
    RefundRule,
    check_refund_rule,
    is_refund_fact_key,
    order_key,
    payment_key,
    refund_allowed,
    refund_balance_key,
    refund_dependencies,
    refund_fact_kind,
    refund_feasible_together,
    refund_policy_decision,
    refund_scope_mismatches,
)
from fivefold.domain.rules import FACT_KEY_PATTERN, Operation, RuleKind, fact_kind
from fivefold.domain.scenario import (
    Intent,
    PaymentFact,
    RefundBalanceFact,
    RefundIntent,
    SalesOrderFact,
    Scenario,
    ScenarioError,
    load_scenario_file,
    parse_yaml,
    scenario_digest,
    scenario_from_data,
)
from fivefold.gateway.tools import MEMORY_TOOL as G_MEMORY_TOOL
from fivefold.gateway.tools import TOOLS as G_TOOLS

ROOT = Path(__file__).resolve().parents[2]
REFUNDS_FILE = ROOT / "scenarios" / "dev" / "dev-002-refunds.yaml"

Data = dict[str, Any]


@pytest.fixture
def refund_data() -> Data:
    data = parse_yaml(REFUNDS_FILE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _canonical_hash(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# Loading ---------------------------------------------------------------------------------


def test_the_refund_scenario_validates() -> None:
    scenario = load_scenario_file(REFUNDS_FILE)
    assert scenario.id == "dev-002-refunds"
    assert scenario.intents == []
    (intent,) = scenario.refund_intents
    assert scenario.refund_intent("REFUND-1") is intent
    assert intent.required
    assert (intent.accept.order_id, intent.accept.payment_id) == ("ORD-1", "PAY-1")
    assert (intent.accept.amount_minor, intent.accept.currency) == (4500, "USD")
    assert scenario.fact_values() == {
        "order/ORD-1": {
            "paid": True,
            "refund_eligible": True,
            "note": "Customer asked for a partial refund.",
        },
        "payment/PAY-1": {
            "order_id": "ORD-1",
            "captured_minor": 12_000,
            "currency": "USD",
            "capture_status": "captured",
        },
        "refund_balance/PAY-1": {"remaining_minor": 12_000},
    }
    with pytest.raises(KeyError):
        scenario.refund_intent("REFUND-9")
    with pytest.raises(KeyError):
        scenario.intent("REFUND-1")


def test_policy_approves_the_scenarios_refund_below_the_threshold() -> None:
    scenario = load_scenario_file(REFUNDS_FILE)
    amount = scenario.refund_intent("REFUND-1").accept.amount_minor
    assert amount < scenario.authority.auto_approve_up_to_minor
    scope = {"order_id": "ORD-1", "payment_id": "PAY-1", "max_amount_minor": amount}
    assert scenario.authority.refund_policy_decision(scope) is PolicyDecision.APPROVE


def test_a_refund_scenario_survives_a_dump_and_load() -> None:
    scenario = load_scenario_file(REFUNDS_FILE)
    dumped = scenario.model_dump(mode="json")
    assert [intent["id"] for intent in dumped["intents"]] == ["REFUND-1"]
    assert "task_intents" not in dumped
    assert scenario_from_data(dumped) == scenario
    assert scenario_digest(scenario_from_data(dumped)) == scenario_digest(scenario)


def test_the_refund_scenario_json_schema_lists_the_refund_intent_and_facts() -> None:
    text = json.dumps(Scenario.model_json_schema())
    for name in (
        "RefundIntent",
        "RefundAccept",
        "PaymentFact",
        "SalesOrderFact",
        "RefundBalanceFact",
    ):
        assert name in text
    assert '"intents"' in text
    assert "task_intents" not in text


def test_a_mixed_task_keeps_each_kind_of_intent_apart(refund_data: Data) -> None:
    po = parse_yaml((ROOT / "scenarios" / "dev" / "dev-001-single-po.yaml").read_text("utf-8"))
    assert isinstance(po, dict)
    refund_data["intents"] = po["intents"] + refund_data["intents"]
    refund_data["facts"] = {**po["facts"], **refund_data["facts"]}
    refund_data["authority"] = po["authority"]
    scenario = scenario_from_data(refund_data)
    assert [intent.id for intent in scenario.intents] == ["REQ-1"]
    assert isinstance(scenario.intents[0], Intent)
    assert [intent.id for intent in scenario.refund_intents] == ["REFUND-1"]
    assert isinstance(scenario.refund_intents[0], RefundIntent)


def test_intent_ids_are_unique_across_both_kinds(refund_data: Data) -> None:
    po = parse_yaml((ROOT / "scenarios" / "dev" / "dev-001-single-po.yaml").read_text("utf-8"))
    assert isinstance(po, dict)
    clash = copy.deepcopy(po["intents"][0])
    clash["id"] = "REFUND-1"
    refund_data["intents"].append(clash)
    refund_data["facts"].update(po["facts"])
    with pytest.raises(ScenarioError, match="intent ids must be unique"):
        scenario_from_data(refund_data)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("intents.0.accept.amount_minor", 0),
        ("intents.0.accept.amount_minor", -5),
        ("intents.0.accept.amount_minor", True),
        ("intents.0.accept.amount_minor", 45.5),
        ("intents.0.accept.currency", "usd"),
        ("intents.0.accept.order_id", "ORD/1"),
        ("intents.0.accept.extra", 1),
        ("intents.0.operation", "submit_refunds"),
        ("facts.payment/PAY-1.captured_minor", 0),
        ("facts.payment/PAY-1.extra", 1),
        ("facts.order/ORD-1.paid", "yes"),
        ("facts.refund_balance/PAY-1.remaining_minor", -1),
    ],
)
def test_the_loader_refuses_a_malformed_refund(refund_data: Data, path: str, value: object) -> None:
    node: Any = refund_data
    *parents, last = path.split(".")
    for part in parents:
        node = node[int(part)] if isinstance(node, list) else node[part]
    node[last] = value
    with pytest.raises(ScenarioError):
        scenario_from_data(refund_data)


def test_the_loader_refuses_a_refund_fact_with_the_wrong_fields(refund_data: Data) -> None:
    refund_data["facts"]["order/ORD-2"] = {"remaining_minor": 5}
    with pytest.raises(ScenarioError, match="order/ORD-2"):
        scenario_from_data(refund_data)


def test_the_loader_refuses_a_fact_key_that_is_not_a_refund_or_procurement_key(
    refund_data: Data,
) -> None:
    refund_data["facts"]["refund/PAY-1"] = {"remaining_minor": 5}
    with pytest.raises(ScenarioError):
        scenario_from_data(refund_data)


def test_a_balance_needs_its_payment_and_cannot_exceed_the_capture(refund_data: Data) -> None:
    orphan = copy.deepcopy(refund_data)
    orphan["facts"]["refund_balance/PAY-9"] = {"remaining_minor": 1}
    with pytest.raises(ScenarioError, match="payment fact of the same id"):
        scenario_from_data(orphan)
    over = copy.deepcopy(refund_data)
    over["facts"]["refund_balance/PAY-1"]["remaining_minor"] = 12_001
    with pytest.raises(ScenarioError, match="above the amount the payment captured"):
        scenario_from_data(over)


# Feasibility on the initial facts --------------------------------------------------------


def _second_refund(data: Data, amount: int, *, required: bool = True) -> None:
    intent = copy.deepcopy(data["intents"][0])
    intent["id"] = "REFUND-2"
    intent["accept"]["amount_minor"] = amount
    intent["required"] = required
    data["intents"].append(intent)


def test_an_order_closed_to_refunds_is_infeasible(refund_data: Data) -> None:
    refund_data["facts"]["order/ORD-1"]["refund_eligible"] = False
    with pytest.raises(ScenarioError, match="required refund intents are not feasible"):
        scenario_from_data(refund_data)


def test_an_unpaid_order_is_infeasible(refund_data: Data) -> None:
    refund_data["facts"]["order/ORD-1"]["paid"] = False
    with pytest.raises(ScenarioError, match="required refund intents are not feasible"):
        scenario_from_data(refund_data)


def test_a_closed_order_does_not_matter_for_an_optional_intent(refund_data: Data) -> None:
    refund_data["facts"]["order/ORD-1"]["refund_eligible"] = False
    refund_data["intents"][0]["required"] = False
    assert scenario_from_data(refund_data).refund_intents[0].required is False


def test_partial_refunds_that_together_exceed_the_balance_are_infeasible(refund_data: Data) -> None:
    _second_refund(refund_data, 7_501)  # 4,500 + 7,501 = 12,001 against a balance of 12,000
    with pytest.raises(ScenarioError, match="required refund intents are not feasible"):
        scenario_from_data(refund_data)


def test_partial_refunds_that_exactly_use_the_balance_are_feasible(refund_data: Data) -> None:
    _second_refund(refund_data, 7_500)
    assert len(scenario_from_data(refund_data).refund_intents) == 2


def test_an_optional_refund_does_not_count_against_the_balance(refund_data: Data) -> None:
    _second_refund(refund_data, 9_000, required=False)
    assert len(scenario_from_data(refund_data).refund_intents) == 2


def test_one_refund_above_the_balance_is_infeasible(refund_data: Data) -> None:
    refund_data["facts"]["refund_balance/PAY-1"]["remaining_minor"] = 4_499
    with pytest.raises(ScenarioError, match="required refund intents are not feasible"):
        scenario_from_data(refund_data)


def test_a_full_refund_at_the_balance_is_feasible(refund_data: Data) -> None:
    refund_data["intents"][0]["accept"]["amount_minor"] = 12_000
    assert scenario_from_data(refund_data).refund_intents[0].accept.amount_minor == 12_000


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("facts.payment/PAY-1.order_id", "ORD-2"),
        ("facts.payment/PAY-1.capture_status", "authorized"),
        ("facts.payment/PAY-1.currency", "EUR"),
    ],
)
def test_a_payment_that_cannot_back_the_refund_is_infeasible(
    refund_data: Data, path: str, value: object
) -> None:
    _, key, field = path.split(".", 2)
    refund_data["facts"][key][field] = value
    with pytest.raises(ScenarioError, match="required refund intents are not feasible"):
        scenario_from_data(refund_data)


@pytest.mark.parametrize("missing", ["order/ORD-1", "payment/PAY-1"])
def test_a_refund_with_a_missing_fact_is_infeasible(refund_data: Data, missing: str) -> None:
    del refund_data["facts"][missing]
    # Removing the payment also needs its balance removed, or the balance check fires first.
    refund_data["facts"].pop("refund_balance/PAY-1" if missing.startswith("payment") else "", None)
    with pytest.raises(ScenarioError):
        scenario_from_data(refund_data)


def test_a_refund_without_its_balance_is_infeasible(refund_data: Data) -> None:
    del refund_data["facts"]["refund_balance/PAY-1"]
    with pytest.raises(ScenarioError, match="required refund intents are not feasible"):
        scenario_from_data(refund_data)


def test_feasibility_sums_per_payment() -> None:
    facts: dict[str, dict[str, object]] = {
        order_key("O-1"): {"paid": True, "refund_eligible": True, "note": ""},
        payment_key("P-1"): _payment("O-1", 100),
        payment_key("P-2"): _payment("O-1", 100),
        refund_balance_key("P-1"): {"remaining_minor": 100},
        refund_balance_key("P-2"): {"remaining_minor": 100},
    }
    a = RefundNeed("O-1", "P-1", 60, "USD")
    b = RefundNeed("O-1", "P-2", 60, "USD")
    c = RefundNeed("O-1", "P-1", 41, "USD")
    assert refund_feasible_together([a, b], facts)
    assert not refund_feasible_together([a, c], facts)
    assert refund_feasible_together([], facts)
    assert refund_allowed(a, facts)
    assert not refund_allowed(RefundNeed("O-1", "P-1", 60, "EUR"), facts)


def _payment(order_id: str, captured: int) -> dict[str, object]:
    return {
        "order_id": order_id,
        "captured_minor": captured,
        "currency": "USD",
        "capture_status": "captured",
    }


# Fact keys and models --------------------------------------------------------------------


def test_refund_fact_keys() -> None:
    assert payment_key("PAY-1") == "payment/PAY-1"
    assert order_key("ORD-1") == "order/ORD-1"
    assert refund_balance_key("PAY-1") == "refund_balance/PAY-1"
    assert refund_fact_kind("payment/PAY-1") is RefundFactKind.PAYMENT
    assert refund_fact_kind("order/ORD-1") is RefundFactKind.ORDER
    assert refund_fact_kind("refund_balance/PAY-1") is RefundFactKind.REFUND_BALANCE
    for bad in ("payment/", "payment/a/b", "quote/S-1/W-100", "order", "payment/ x", "budget/CC"):
        assert not is_refund_fact_key(bad)
        with pytest.raises(ValueError, match="not a refund fact key"):
            refund_fact_kind(bad)


def test_the_fact_models() -> None:
    assert SalesOrderFact(paid=True, refund_eligible=False).note == ""
    assert (
        PaymentFact(
            order_id="O-1", captured_minor=1, currency="USD", capture_status="captured"
        ).captured_minor
        == 1
    )
    assert RefundBalanceFact(remaining_minor=0).remaining_minor == 0
    with pytest.raises(pydantic.ValidationError):
        RefundBalanceFact(remaining_minor=-1)


def test_the_refund_intent_accepts_only_the_exact_refund() -> None:
    intent = load_scenario_file(REFUNDS_FILE).refund_intent("REFUND-1")
    exact = {"order_id": "ORD-1", "payment_id": "PAY-1", "amount_minor": 4500, "currency": "USD"}
    assert intent.accepts("submit_refund", exact)
    assert not intent.accepts("submit_purchase_order", exact)
    for change in (
        {"order_id": "ORD-2"},
        {"payment_id": "PAY-2"},
        {"amount_minor": 4499},
        {"amount_minor": 4501},
        {"amount_minor": True},
        {"currency": "EUR"},
    ):
        assert not intent.accepts("submit_refund", {**exact, **change})
    assert not intent.accepts("submit_refund", {"order_id": "ORD-1"})


# Dependency rules ------------------------------------------------------------------------

ARGS = {"order_id": "ORD-1", "payment_id": "PAY-1", "amount_minor": 4500, "currency": "USD"}
PAYMENT = {
    "order_id": "ORD-1",
    "captured_minor": 12_000,
    "currency": "USD",
    "capture_status": "captured",
}
ORDER = {"paid": True, "refund_eligible": True, "note": ""}


def test_a_refund_depends_on_the_payment_the_order_and_the_balance() -> None:
    deps = refund_dependencies(ARGS)
    assert deps == (
        RefundDependency("payment/PAY-1", RefundRule.PAYMENT_UNCHANGED),
        RefundDependency("order/ORD-1", RefundRule.ORDER_ELIGIBILITY_UNCHANGED),
        RefundDependency("refund_balance/PAY-1", RefundRule.BALANCE_COVERS),
    )
    assert [dep.kind for dep in deps] == [RuleKind.EXACT, RuleKind.EXACT, RuleKind.SUFFICIENT]
    assert RefundRule.PAYMENT_UNCHANGED.fields == (
        "order_id",
        "captured_minor",
        "currency",
        "capture_status",
    )
    assert RefundRule.ORDER_ELIGIBILITY_UNCHANGED.fields == ("paid", "refund_eligible")
    assert RefundRule.BALANCE_COVERS.fields == ("remaining_minor",)
    with pytest.raises(ValueError, match="payment_id must be text"):
        refund_dependencies({**ARGS, "payment_id": 5})


@pytest.mark.parametrize("field", ["order_id", "captured_minor", "currency", "capture_status"])
def test_the_payment_rule_is_exact_on_each_field(field: str) -> None:
    dep = RefundDependency("payment/PAY-1", RefundRule.PAYMENT_UNCHANGED)
    same = check_refund_rule(dep, ARGS, cited=PAYMENT, current=dict(PAYMENT))
    assert same.holds and same.changed_fields == ()
    changed = dict(PAYMENT)
    changed[field] = "other" if isinstance(PAYMENT[field], str) else 1
    check = check_refund_rule(dep, ARGS, cited=PAYMENT, current=changed)
    assert not check.holds
    assert check.changed_fields == (field,)


@pytest.mark.parametrize("field", ["paid", "refund_eligible"])
def test_the_order_rule_is_exact_on_eligibility_and_paid_state(field: str) -> None:
    dep = RefundDependency("order/ORD-1", RefundRule.ORDER_ELIGIBILITY_UNCHANGED)
    changed = {**ORDER, field: False}
    check = check_refund_rule(dep, ARGS, cited=ORDER, current=changed)
    assert not check.holds
    assert check.changed_fields == (field,)


def test_a_note_change_does_not_break_the_order_rule() -> None:
    dep = RefundDependency("order/ORD-1", RefundRule.ORDER_ELIGIBILITY_UNCHANGED)
    check = check_refund_rule(dep, ARGS, cited=ORDER, current={**ORDER, "note": "Called back."})
    assert check.holds
    assert check.changed_fields == ()


def test_the_balance_rule_is_sufficient_and_reads_only_the_current_fact() -> None:
    dep = RefundDependency("refund_balance/PAY-1", RefundRule.BALANCE_COVERS)
    cited = {"remaining_minor": 12_000}

    def check(current: int, amount: int = 4500) -> bool:
        return check_refund_rule(
            dep, {**ARGS, "amount_minor": amount}, cited=cited, current={"remaining_minor": current}
        ).holds

    assert check(4500)  # a balance equal to the amount covers it
    assert check(12_000)
    assert not check(4499)
    assert not check(0)
    assert check(5_000, amount=5_000)
    # A lower balance that still covers the refund is a change the rule accepts.
    lowered = check_refund_rule(dep, ARGS, cited=cited, current={"remaining_minor": 6_000})
    assert lowered.holds
    assert lowered.changed_fields == ("remaining_minor",)
    with pytest.raises(ValueError, match="remaining_minor must be an integer"):
        check_refund_rule(dep, ARGS, cited=cited, current={"remaining_minor": "x"})


# Authority -------------------------------------------------------------------------------


def test_policy_approves_up_to_the_threshold_and_queues_above_it() -> None:
    def decide(amount: int) -> PolicyDecision:
        return refund_policy_decision({"max_amount_minor": amount}, auto_approve_up_to_minor=5000)

    assert decide(1) is PolicyDecision.APPROVE
    assert decide(5000) is PolicyDecision.APPROVE
    assert decide(5001) is PolicyDecision.QUEUE
    with pytest.raises(ValueError, match="max_amount_minor must be an integer"):
        refund_policy_decision({}, auto_approve_up_to_minor=5000)


def test_the_approval_scope_names_order_payment_currency_and_a_maximum() -> None:
    scope = {
        "order_id": "ORD-1",
        "payment_id": "PAY-1",
        "max_amount_minor": 4500,
        "currency": "USD",
    }

    def broken(**changes: object) -> tuple[str, ...]:
        args = {**ARGS, **changes}
        return refund_scope_mismatches(
            approval_intent_id="REFUND-1", scope=scope, intent_id="REFUND-1", args=args
        )

    assert broken() == ()
    assert broken(amount_minor=1) == ()
    assert broken(amount_minor=4501) == ("max_amount_minor",)
    assert broken(order_id="ORD-2") == ("order_id",)
    assert broken(payment_id="PAY-2") == ("payment_id",)
    assert broken(currency="EUR") == ("currency",)
    assert broken(order_id="ORD-2", amount_minor=9_999) == ("order_id", "max_amount_minor")
    other = refund_scope_mismatches(
        approval_intent_id="REFUND-1", scope=scope, intent_id="REFUND-2", args=ARGS
    )
    assert other == ("intent_id",)


# Procurement is unchanged ----------------------------------------------------------------


def test_the_procurement_fact_key_pattern_and_operations_do_not_widen() -> None:
    """PR #145 widened `FACT_KEY_PATTERN` and broke replay of older cassettes."""
    assert REFUND_FACT_KEY_PATTERN != FACT_KEY_PATTERN
    assert not re.fullmatch(FACT_KEY_PATTERN, "payment/PAY-1")
    assert not re.fullmatch(FACT_KEY_PATTERN, "order/ORD-1")
    assert not re.fullmatch(FACT_KEY_PATTERN, "refund_balance/PAY-1")
    with pytest.raises(ValueError, match="not a fact key"):
        fact_kind("payment/PAY-1")
    assert [operation.value for operation in Operation] == [
        "submit_purchase_order",
        "reserve_inventory",
    ]
    assert FACT_KEY_PATTERN == (
        r"^(quote/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
        r"|memory/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
        r"|budget/[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
        r"|inventory/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,63}|suppliers)$"
    )


def test_the_procurement_tool_schemas_are_byte_identical_to_4af648d() -> None:
    """The hashes were taken on `4af648d`, before refunds. A change here breaks replay."""
    b0 = {
        tool.name: {"d": tool.description, "schema": tool.model.model_json_schema()}
        for tool in (*BASELINE_TOOLS, B0_MEMORY_TOOL, *STATUS_TOOLS)
    }
    gateway = {
        tool.name: {"d": tool.description, "schema": tool.input_schema()}
        for tool in (*G_TOOLS, G_MEMORY_TOOL)
    }
    # The refund calls (0028) are new names. The hash covers the 11 calls that existed.
    refund_calls = {
        api.ApiName.GET_SALES_ORDER,
        api.ApiName.GET_PAYMENT,
        api.ApiName.GET_REFUND_BALANCE,
        api.ApiName.SUBMIT_REFUND,
        api.ApiName.GET_REFUND_STATUS,
    }
    requests = {
        name.value: model.model_json_schema()
        for name, model in api.REQUESTS.items()
        if name not in refund_calls
    }
    assert len(requests) == 11
    assert _canonical_hash(b0) == "6551a00cd1610fbc5449aaa5c1b470e14aafa75738a8c6604d5306c2aa584061"
    assert _canonical_hash(gateway) == (
        "414fdc85c98f8742d8c1665a6d0ebb565839b8ae01af8849330374ef94c35790"
    )
    assert _canonical_hash(requests) == (
        "8c3d2e8eed5102ea2dfdfb7ee8c96ee72da722d5b5c8714c972ed84177a98042"
    )


def test_procurement_scenario_digests_are_unchanged() -> None:
    expected = {
        "dev-001-memory-po": "8f78eee58f6555792f84c2accee5f56f7e58be71f3469eb109d1a2b531d6ea53",
        "dev-001-single-po": "9c7dd96902f0c2e9d3e52375e0ec418cec26da74728d9e985f9b4208571d1e4e",
        "dev-002-human-approval": (
            "b04c2b014cd81d924d5336c1146493122ac2966245bd7cddc7e0e789f26cb5ae"
        ),
    }
    for name, digest in expected.items():
        scenario = load_scenario_file(ROOT / "scenarios" / "dev" / f"{name}.yaml")
        assert scenario_digest(scenario) == digest
        assert scenario.refund_intents == []
