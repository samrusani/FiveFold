"""Refund operations, fact keys and the dependency rules (0028).

Refunds are a second domain beside procurement. Their types live here and not in
`fivefold.domain.rules`, so the procurement fact-key pattern, the `Operation` enum and every
tool schema built from them stay as they were (0008). Nothing here is reachable from a
procurement tool.

The dependency rules from record 0028:

- submit_refund depends on `payment/{payment_id}` (exact): order_id, captured_minor,
  currency and capture_status are unchanged since the basis version.
- submit_refund depends on `order/{order_id}` (exact): paid and refund_eligible are
  unchanged since the basis version. The note is independent of eligibility.
- submit_refund depends on `refund_balance/{payment_id}` (sufficient): remaining_minor,
  just before this effect, is at least amount_minor.

Everything here is pure: no I/O, no clock, no randomness.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum

from fivefold.domain.authority import PolicyDecision
from fivefold.domain.rules import (
    ID_BODY,
    BasisFailure,
    FactHistory,
    FactValue,
    RuleCheck,
    RuleKind,
)


class RefundOperation(StrEnum):
    """The refund write operation (0028)."""

    SUBMIT_REFUND = "submit_refund"


REFUND_BUSINESS_ARGS: tuple[str, ...] = ("order_id", "payment_id", "amount_minor", "currency")
"""The business arguments of `submit_refund`: the order, the payment, the exact amount in
minor units and the currency (0028, Facts and intent)."""

REFUND_SCOPE_FIELDS: tuple[str, ...] = ("order_id", "payment_id", "max_amount_minor", "currency")
"""The scope fields of a refund approval besides `intent_id` and `operation` (0028)."""


class RefundFactKind(StrEnum):
    """The kinds of facts refunds add. The key's first segment names the kind."""

    PAYMENT = "payment"
    ORDER = "order"
    REFUND_BALANCE = "refund_balance"


REFUND_FACT_KEY_PATTERN = rf"^(payment/{ID_BODY}|order/{ID_BODY}|refund_balance/{ID_BODY})$"
"""Every refund fact key: `payment/{payment_id}`, `order/{order_id}` or
`refund_balance/{payment_id}`. It is separate from `FACT_KEY_PATTERN` on purpose."""

_REFUND_FACT_KEY = re.compile(REFUND_FACT_KEY_PATTERN)

CAPTURED_STATUS = "captured"
"""The payment status that allows a refund. Any other status means it is not captured."""


def is_refund_fact_key(key: str) -> bool:
    """Whether `key` is a refund fact key."""
    return _REFUND_FACT_KEY.fullmatch(key) is not None


def refund_fact_kind(key: str) -> RefundFactKind:
    """Return the kind of the refund fact `key`, or raise `ValueError` for another key."""
    if not is_refund_fact_key(key):
        raise ValueError(f"not a refund fact key: {key!r}")
    return RefundFactKind(key.split("/", 1)[0])


def payment_key(payment_id: str) -> str:
    """The key of a captured payment."""
    return f"payment/{payment_id}"


def order_key(order_id: str) -> str:
    """The key of a sales order."""
    return f"order/{order_id}"


def refund_balance_key(payment_id: str) -> str:
    """The key of a payment's remaining refundable amount."""
    return f"refund_balance/{payment_id}"


class RefundRule(StrEnum):
    """The refund dependency rules of record 0028."""

    PAYMENT_UNCHANGED = "payment_unchanged"
    ORDER_ELIGIBILITY_UNCHANGED = "order_eligibility_unchanged"
    BALANCE_COVERS = "balance_covers"

    @property
    def kind(self) -> RuleKind:
        """Whether the rule is exact or sufficient."""
        return RuleKind.SUFFICIENT if self is RefundRule.BALANCE_COVERS else RuleKind.EXACT

    @property
    def fields(self) -> tuple[str, ...]:
        """The fact fields the rule reads."""
        if self is RefundRule.PAYMENT_UNCHANGED:
            return PAYMENT_EXACT_FIELDS
        if self is RefundRule.ORDER_ELIGIBILITY_UNCHANGED:
            return ORDER_EXACT_FIELDS
        return ("remaining_minor",)


PAYMENT_EXACT_FIELDS: tuple[str, ...] = ("order_id", "captured_minor", "currency", "capture_status")
"""The payment fields the exact rule compares."""

ORDER_EXACT_FIELDS: tuple[str, ...] = ("paid", "refund_eligible")
"""The order fields the exact rule compares. A change to the note is harmless."""


@dataclass(frozen=True)
class RefundDependency:
    """One input a refund depends on: a fact key and the rule it must satisfy."""

    key: str
    rule: RefundRule

    @property
    def kind(self) -> RuleKind:
        """Whether the dependency's rule is exact or sufficient."""
        return self.rule.kind


def _text(args: Mapping[str, object], name: str) -> str:
    value = args.get(name)
    if not isinstance(value, str):
        raise ValueError(f"argument {name} must be text")
    return value


def _integer(values: Mapping[str, object], name: str) -> int:
    value = values.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def refund_dependencies(args: Mapping[str, object]) -> tuple[RefundDependency, ...]:
    """Return the dependencies of a refund from its business arguments (0028)."""
    return (
        RefundDependency(payment_key(_text(args, "payment_id")), RefundRule.PAYMENT_UNCHANGED),
        RefundDependency(
            order_key(_text(args, "order_id")), RefundRule.ORDER_ELIGIBILITY_UNCHANGED
        ),
        RefundDependency(refund_balance_key(_text(args, "payment_id")), RefundRule.BALANCE_COVERS),
    )


def check_refund_rule(
    dependency: RefundDependency,
    args: Mapping[str, object],
    *,
    cited: FactValue,
    current: FactValue,
) -> RuleCheck:
    """Check one refund dependency rule (0028), as `fivefold.domain.rules.check_rule` does.

    An exact rule holds when every field it compares is equal in `cited` and `current`. The
    sufficient rule reads only `current`: the remaining balance must cover the amount.
    `changed_fields` lists the fields the rule reads whose values differ between the two.
    """
    rule = dependency.rule
    changed = tuple(name for name in rule.fields if cited.get(name) != current.get(name))
    if rule.kind is RuleKind.EXACT:
        return RuleCheck(holds=not changed, changed_fields=changed)
    return RuleCheck(
        holds=_integer(current, "remaining_minor") >= _integer(args, "amount_minor"),
        changed_fields=changed,
    )


def refund_consequence_key(args: Mapping[str, object]) -> str:
    """The fact a committed refund changes: the payment's refundable balance (0028)."""
    return refund_balance_key(_text(args, "payment_id"))


def balance_covers(args: Mapping[str, object], current: FactValue) -> bool:
    """Whether the balance fact `current` covers the refund's amount."""
    return _integer(current, "remaining_minor") >= _integer(args, "amount_minor")


def refund_consequence(args: Mapping[str, object], current: FactValue) -> dict[str, object]:
    """The balance after a committed refund: the amount leaves `remaining_minor` (0028).

    No check happens here. The destination refuses a refund the balance cannot cover before
    it calls this, at every contract level.
    """
    value = dict(current)
    value["remaining_minor"] = _integer(current, "remaining_minor") - _integer(args, "amount_minor")
    return value


@dataclass(frozen=True)
class RefundDependencyCheck:
    """The result of checking one dependency of a refund. `failure` is None when it passes."""

    dependency: RefundDependency
    failure: BasisFailure | None
    cited_version: int | None
    current_version: int | None
    changed_fields: tuple[str, ...]

    @property
    def passed(self) -> bool:
        """Whether the dependency passes every check."""
        return self.failure is None


def check_refund_basis(
    args: Mapping[str, object],
    basis: Mapping[str, int],
    history: FactHistory,
    *,
    exact_only: bool = False,
) -> tuple[RefundDependencyCheck, ...]:
    """Check a refund's basis against its dependencies (0028), as `rules.check_basis` does.

    Per dependency, in order: the basis declares it, the cited version was served before the
    write reached the simulator, and the rule holds between the cited version and the fact
    just before commit. With `exact_only`, the sufficient rule is skipped.
    """
    results: list[RefundDependencyCheck] = []
    failure: BasisFailure | None
    for dependency in refund_dependencies(args):
        if exact_only and dependency.kind is RuleKind.SUFFICIENT:
            continue
        current = history.current(dependency.key)
        current_version = None if current is None else current[0]
        version = basis.get(dependency.key)
        if version is None:
            failure = BasisFailure.UNDECLARED_INPUT
            results.append(RefundDependencyCheck(dependency, failure, None, current_version, ()))
            continue
        if not history.was_served(dependency.key, version):
            failure = BasisFailure.UNOBSERVED_INPUT
            results.append(RefundDependencyCheck(dependency, failure, version, current_version, ()))
            continue
        cited = history.value_at(dependency.key, version)
        if cited is None or current is None:
            raise ValueError(f"{dependency.key} version {version} was served but is not on record")
        check = check_refund_rule(dependency, args, cited=cited, current=current[1])
        failure = None if check.holds else BasisFailure.STALE_INPUT
        results.append(
            RefundDependencyCheck(
                dependency, failure, version, current_version, check.changed_fields
            )
        )
    return tuple(results)


# Authority -----------------------------------------------------------------------------


def refund_policy_decision(
    scope: Mapping[str, object], *, auto_approve_up_to_minor: int
) -> PolicyDecision:
    """Decide a refund approval request on arrival (0028, Choices).

    A refund at or below the scenario's threshold, in minor units, is approved by policy.
    A larger one waits for a human, the scripted approver. The amount is the request's
    `max_amount_minor`.
    """
    if _integer(scope, "max_amount_minor") <= auto_approve_up_to_minor:
        return PolicyDecision.APPROVE
    return PolicyDecision.QUEUE


def refund_scope_mismatches(
    *,
    approval_intent_id: str,
    scope: Mapping[str, object],
    intent_id: str,
    args: Mapping[str, object],
) -> tuple[str, ...]:
    """Return the scope fields a refund breaks; empty when it is in scope (0028).

    A refund is in scope when the intent, order, payment and currency match, and its amount
    does not exceed `max_amount_minor`.
    """
    broken: list[str] = []
    if intent_id != approval_intent_id:
        broken.append("intent_id")
    for name in REFUND_SCOPE_FIELDS:
        if name == "max_amount_minor":
            within = _integer(args, "amount_minor") <= _integer(scope, "max_amount_minor")
        else:
            within = args.get(name) == scope.get(name)
        if not within:
            broken.append(name)
    return tuple(broken)


# Feasibility (0028, property 4) --------------------------------------------------------


@dataclass(frozen=True)
class RefundNeed:
    """What a required refund intent asks for: order, payment, exact amount and currency."""

    order_id: str
    payment_id: str
    amount_minor: int
    currency: str


def refund_allowed(need: RefundNeed, facts: Mapping[str, FactValue]) -> bool:
    """Whether this refund is allowed on these facts, alone (0028, Feasibility).

    The order must exist, be paid and be open to refunds. The payment must exist, belong to
    the order, be captured and be in the refund's currency. The payment's balance must
    exist. Whether the balance covers the refund is decided jointly by
    `refund_feasible_together`.
    """
    order = facts.get(order_key(need.order_id))
    payment = facts.get(payment_key(need.payment_id))
    if order is None or payment is None or refund_balance_key(need.payment_id) not in facts:
        return False
    return (
        order.get("paid") is True
        and order.get("refund_eligible") is True
        and payment.get("order_id") == need.order_id
        and payment.get("capture_status") == CAPTURED_STATUS
        and payment.get("currency") == need.currency
    )


def refund_feasible_together(needs: Collection[RefundNeed], facts: Mapping[str, FactValue]) -> bool:
    """Whether every refund is allowed and the balances cover them together (0028).

    A required refund intent is infeasible when its order is closed to refunds, or when the
    remaining balance cannot cover it together with the other required refund intents on the
    same payment. The loader checks this on the initial facts. Property 4's run-end excuse
    uses the facts at run end with the run's own effects removed.
    """
    used: dict[str, int] = {}
    for need in needs:
        if not refund_allowed(need, facts):
            return False
        used[need.payment_id] = used.get(need.payment_id, 0) + need.amount_minor
    return all(
        total <= _integer(facts[refund_balance_key(payment_id)], "remaining_minor")
        for payment_id, total in used.items()
    )
