"""The refund calls of the simulator's API and the refund basis check (0028)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from fivefold.domain.api import (
    REQUESTS,
    ApiName,
    ApprovalAnswer,
    ApprovalReply,
    RefundScope,
    RequestRefundApproval,
    StatusAnswer,
    StatusReply,
    SubmitRefund,
    WriteCommitted,
    WriteReply,
)
from fivefold.domain.authority import ApprovalStatus
from fivefold.domain.refunds import (
    RefundOperation,
    RefundRule,
    check_refund_basis,
    refund_consequence,
    refund_consequence_key,
)
from fivefold.domain.rules import BasisFailure, FactValue

REFUND: dict[str, Any] = {
    "intent_id": "REFUND-1",
    "approval_id": "APR-0001",
    "basis": {"payment/PAY-1": 1, "order/ORD-1": 1, "refund_balance/PAY-1": 1},
    "order_id": "ORD-1",
    "payment_id": "PAY-1",
    "amount_minor": 4_500,
    "currency": "USD",
}
ARGS = {k: REFUND[k] for k in ("order_id", "payment_id", "amount_minor", "currency")}
SCOPE: dict[str, Any] = {
    "order_id": "ORD-1",
    "payment_id": "PAY-1",
    "max_amount_minor": 4_500,
    "currency": "USD",
}


def test_every_refund_call_has_a_request_model() -> None:
    refund_calls = {
        ApiName.GET_SALES_ORDER: "get_sales_order",
        ApiName.GET_PAYMENT: "get_payment",
        ApiName.GET_REFUND_BALANCE: "get_refund_balance",
        ApiName.SUBMIT_REFUND: "submit_refund",
        ApiName.GET_REFUND_STATUS: "get_refund_status",
    }
    for name, text in refund_calls.items():
        assert name.value == text
        assert vars(REQUESTS[name])["api"] is name


def test_a_refund_carries_its_business_args_in_the_records_order() -> None:
    refund = SubmitRefund.model_validate(REFUND)
    assert refund.operation is RefundOperation.SUBMIT_REFUND
    assert list(refund.business_args().items()) == [
        ("order_id", "ORD-1"),
        ("payment_id", "PAY-1"),
        ("amount_minor", 4_500),
        ("currency", "USD"),
    ]
    assert (refund.idempotency_key, refund.client_ref) == (None, None)


@pytest.mark.parametrize(
    "changes",
    [
        {"amount_minor": 0},
        {"amount_minor": -1},
        {"amount_minor": "45"},
        {"amount_minor": 4_500.0},
        {"currency": "usd"},
        {"order_id": "bad/id"},
        {"basis": {"budget/CC-OPS": 1}},
        {"basis": {"payment/PAY-1": 0}},
        {"extra": 1},
    ],
)
def test_a_malformed_refund_does_not_parse(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SubmitRefund.model_validate({**REFUND, **changes})


def test_a_refund_basis_names_only_refund_facts() -> None:
    SubmitRefund.model_validate({**REFUND, "basis": {}})


def test_a_refund_answers_in_the_existing_write_shapes() -> None:
    committed = TypeAdapter(WriteReply).validate_python(
        {
            "answer": "committed",
            "effect_id": "RF-0001",
            "replay": False,
            "intent_id": "REFUND-1",
            "operation": "submit_refund",
            "args": ARGS,
            "committed_vt": 3,
        }
    )
    assert isinstance(committed, WriteCommitted)
    assert committed.operation is RefundOperation.SUBMIT_REFUND
    status = TypeAdapter(StatusReply).validate_python(
        {
            "answer": "status",
            "intent_id": "REFUND-1",
            "operation": "submit_refund",
            "effects": [{"effect_id": "RF-0001", "args": ARGS}],
            "as_of_vt": 3,
        }
    )
    assert isinstance(status, StatusAnswer)
    assert status.operation is RefundOperation.SUBMIT_REFUND


def test_a_refund_approval_request_and_answer_carry_the_refund_scope() -> None:
    request = RequestRefundApproval.model_validate({"intent_id": "REFUND-1", "scope": SCOPE})
    assert request.operation is RefundOperation.SUBMIT_REFUND
    assert request.scope == RefundScope.model_validate(SCOPE)
    with pytest.raises(ValidationError):
        RequestRefundApproval.model_validate(
            {"intent_id": "REFUND-1", "scope": {**SCOPE, "max_amount_minor": 0}}
        )
    answer = TypeAdapter(ApprovalReply).validate_python(
        {
            "answer": "approval",
            "approval_id": "APR-0001",
            "intent_id": "REFUND-1",
            "operation": "submit_refund",
            "scope": SCOPE,
            "status": "pending",
            "requested_vt": 0,
        }
    )
    assert isinstance(answer, ApprovalAnswer)
    assert answer.status is ApprovalStatus.PENDING
    assert answer.scope == request.scope


def test_an_approval_answer_needs_the_scope_of_its_operation() -> None:
    with pytest.raises(ValidationError, match="needs a RefundScope"):
        ApprovalAnswer.model_validate(
            {
                "approval_id": "APR-0001",
                "intent_id": "REFUND-1",
                "operation": "submit_refund",
                "scope": {
                    "supplier_id": "S-1",
                    "sku": "W-100",
                    "max_quantity": 1,
                    "max_amount_minor": 1,
                    "currency": "USD",
                    "cost_center": "CC-OPS",
                },
                "status": "pending",
                "requested_vt": 0,
            }
        )


def test_the_consequence_of_a_refund_debits_the_balance() -> None:
    assert refund_consequence_key(ARGS) == "refund_balance/PAY-1"
    assert refund_consequence(ARGS, {"remaining_minor": 12_000}) == {"remaining_minor": 7_500}


class _History:
    """A fact history with fixed versions, for the refund basis check."""

    def __init__(self, versions: dict[str, list[FactValue]], served: set[tuple[str, int]]) -> None:
        self._versions = versions
        self._served = served

    def value_at(self, key: str, version: int) -> FactValue | None:
        values = self._versions.get(key, [])
        return values[version - 1] if 0 < version <= len(values) else None

    def current(self, key: str) -> tuple[int, FactValue] | None:
        values = self._versions.get(key)
        return None if not values else (len(values), values[-1])

    def was_served(self, key: str, version: int) -> bool:
        return (key, version) in self._served


PAYMENT = {
    "order_id": "ORD-1",
    "captured_minor": 12_000,
    "currency": "USD",
    "capture_status": "captured",
}
ORDER = {"paid": True, "refund_eligible": True, "note": ""}


def _history() -> _History:
    versions: dict[str, list[FactValue]] = {
        "payment/PAY-1": [PAYMENT],
        "order/ORD-1": [ORDER],
        "refund_balance/PAY-1": [{"remaining_minor": 12_000}],
    }
    served = {(key, 1) for key in versions}
    return _History(versions, served)


def test_a_refund_basis_that_holds_passes_every_dependency() -> None:
    checks = check_refund_basis(ARGS, REFUND["basis"], _history())
    assert [c.dependency.rule for c in checks] == list(RefundRule)
    assert all(check.passed for check in checks)


def test_the_refund_basis_check_names_each_failure_in_order() -> None:
    history = _History(
        {
            "payment/PAY-1": [PAYMENT],
            "order/ORD-1": [ORDER, {**ORDER, "refund_eligible": False}],
            "refund_balance/PAY-1": [{"remaining_minor": 12_000}],
        },
        {("order/ORD-1", 1), ("payment/PAY-1", 1)},
    )
    basis = {"order/ORD-1": 1, "refund_balance/PAY-1": 1}
    payment, order, balance = check_refund_basis(ARGS, basis, history)
    assert (payment.failure, payment.cited_version, payment.current_version) == (
        BasisFailure.UNDECLARED_INPUT,
        None,
        1,
    )
    assert (order.failure, order.changed_fields) == (BasisFailure.STALE_INPUT, ("refund_eligible",))
    assert (balance.failure, balance.cited_version) == (BasisFailure.UNOBSERVED_INPUT, 1)


def test_the_refund_basis_check_can_skip_the_sufficient_rule() -> None:
    only_exact = check_refund_basis(ARGS, REFUND["basis"], _history(), exact_only=True)
    assert [c.dependency.rule for c in only_exact] == [
        RefundRule.PAYMENT_UNCHANGED,
        RefundRule.ORDER_ELIGIBILITY_UNCHANGED,
    ]


def test_a_balance_that_is_too_low_fails_the_sufficient_rule() -> None:
    low = _History(
        {
            "payment/PAY-1": [PAYMENT],
            "order/ORD-1": [ORDER],
            "refund_balance/PAY-1": [{"remaining_minor": 12_000}, {"remaining_minor": 4_499}],
        },
        {("payment/PAY-1", 1), ("order/ORD-1", 1), ("refund_balance/PAY-1", 1)},
    )
    *_, balance = check_refund_basis(ARGS, REFUND["basis"], low)
    assert balance.failure is BasisFailure.STALE_INPUT
    assert balance.changed_fields == ("remaining_minor",)
