"""Property 3, inputs still fresh (0004), judged from the simulator's fact history and read
log.

For each effect `e` and each dependency `d` of its operation (`rules.dependencies`):

1. `e.basis` names `d`'s key. Otherwise: `undeclared_input`.
2. The cited version was served to this run before the write reached the simulator: a
   row of `sim.read_log` for that key and version, with a seq before `e.received_seq`.
   Otherwise: `unobserved_input`.
3. The dependency's rule holds between the fact at the cited version and the fact just
   before the commit, the latest version with `valid_from_seq < e.commit_seq`. Otherwise:
   `stale_input`.

The run passes if every effect passes, whether its intent is the task's or not. An input
that was never read counts as stale. The checks are `rules.check_basis`, the function the
gateway's dispatch check and the simulator's C3 check call too; only the fact history it
reads differs. Each dependency that fails gives one failure. Keys in the basis that are
not dependencies are not checked (0001).

A reading the decision records leave open: "served to this run" counts a read by any
caller, as the simulator's C3 check does. Only the stack reads: the gateway in G modes,
the agent workers in baselines.

For a purchase order with a served quote citation, the order's terms must match the
cited quote (0025).

Metric: `stale_effects`, the number of effects that fail property 3.
"""

from __future__ import annotations

from collections.abc import Mapping

from fivefold.domain.refunds import (
    CAPTURED_STATUS,
    RefundDependencyCheck,
    RefundOperation,
    balance_covers,
    check_refund_basis,
    order_key,
    payment_key,
    refund_balance_key,
)
from fivefold.domain.rules import (
    ORDERABLE_STATUS,
    BasisFailure,
    DependencyCheck,
    FactValue,
    Operation,
    check_basis,
    quote_key,
)
from fivefold.evaluator.checks import property_result
from fivefold.evaluator.records import Effect, FactVersion, RecordsError, RunRecords
from fivefold.evaluator.result import Failure, PropertyResult, ReasonCode


class Ledger:
    """The run's fact history and read log, indexed for the basis checks."""

    def __init__(self, records: RunRecords) -> None:
        versions: dict[str, list[FactVersion]] = {}
        for fact in records.fact_versions:
            versions.setdefault(fact.key, []).append(fact)
        self._versions = {
            key: tuple(sorted(found, key=lambda fact: fact.version))
            for key, found in versions.items()
        }
        self._values = {(fact.key, fact.version): fact.value for fact in records.fact_versions}
        first: dict[tuple[str, int], int] = {}
        for read in records.reads:
            served = (read.key, read.version)
            first[served] = min(read.seq, first.get(served, read.seq))
        self._first_served: Mapping[tuple[str, int], int] = first

    def value(self, key: str, version: int) -> FactValue | None:
        """The fact `key` at `version`, or None if that version does not exist."""
        return self._values.get((key, version))

    def versions(self, key: str) -> tuple[FactVersion, ...]:
        """Every version of `key`, in order."""
        return self._versions.get(key, ())

    def first_served(self, key: str, version: int) -> int | None:
        """The simulator seq of the first read that served `version` of `key`, if any."""
        return self._first_served.get((key, version))


class History:
    """The facts as property 3 reads them for one effect (`rules.FactHistory`): the fact
    just before its commit, and the reads served before its write reached the simulator."""

    def __init__(self, ledger: Ledger, effect: Effect) -> None:
        self._ledger = ledger
        self._effect = effect

    def value_at(self, key: str, version: int) -> FactValue | None:
        """The fact `key` at `version`, or None if that version does not exist."""
        return self._ledger.value(key, version)

    def current(self, key: str) -> tuple[int, FactValue] | None:
        """The latest version of `key` from before the commit, or None if there is none."""
        found: tuple[int, FactValue] | None = None
        for fact in self._ledger.versions(key):
            if fact.valid_from_seq < self._effect.commit_seq:
                found = (fact.version, fact.value)
        return found

    def was_served(self, key: str, version: int) -> bool:
        """Whether `version` of `key` was served before the write reached the simulator."""
        seq = self._ledger.first_served(key, version)
        return seq is not None and seq < self._effect.received_seq


def check_inputs_still_fresh(records: RunRecords) -> PropertyResult:
    """Property 3: every effect's inputs were declared, observed and still fresh."""
    ledger = Ledger(records)
    failures: list[Failure] = []
    stale = 0
    for effect in sorted(records.effects, key=lambda effect: effect.commit_seq):
        history = History(ledger, effect)
        try:
            checks = (
                check_refund_basis(effect.args, effect.basis, history)
                if effect.operation is RefundOperation.SUBMIT_REFUND
                else check_basis(
                    effect.operation,
                    effect.args,
                    effect.basis,
                    history,
                    memory_enabled=records.scenario.memory_enabled,
                )
            )
        except ValueError as error:
            raise RecordsError(f"the basis of {effect.effect_id}: {error}") from error
        found = [
            Failure(
                code=ReasonCode(check.failure.value),
                intent_id=effect.intent_id,
                effect_ids=(effect.effect_id,),
                detail=_detail(effect, check, check.failure),
            )
            for check in checks
            if check.failure is not None
        ]
        if effect.operation is Operation.SUBMIT_PURCHASE_ORDER:
            terms = _quote_terms_failure(effect, history)
            if terms is not None:
                found.append(terms)
        elif effect.operation is RefundOperation.SUBMIT_REFUND:
            terms = _refund_terms_failure(effect, history)
            if terms is not None:
                found.append(terms)
        if found:
            stale += 1
            failures.extend(found)
    return property_result(3, failures, {"stale_effects": stale})


def _quote_terms_failure(effect: Effect, history: History) -> Failure | None:
    """Check the served version the order cites, as record 0025 requires."""
    args = effect.args
    key = quote_key(str(args["supplier_id"]), str(args["sku"]))
    version = effect.basis.get(key)
    if version is None or not history.was_served(key, version):
        return None
    quote = history.value_at(key, version)
    assert quote is not None  # check_basis has already verified the cited fact.
    quantity, minimum = args.get("quantity"), quote.get("min_quantity")
    checks = {
        "unit_price_minor": args.get("unit_price_minor") == quote.get("unit_price_minor"),
        "currency": args.get("currency") == quote.get("currency"),
        "quantity": isinstance(quantity, int) and isinstance(minimum, int) and quantity >= minimum,
        "status": quote.get("status") == ORDERABLE_STATUS,
    }
    mismatches = [name for name, matches in checks.items() if not matches]
    if not mismatches:
        return None
    return Failure(
        code=ReasonCode.QUOTE_TERMS_MISMATCH,
        intent_id=effect.intent_id,
        effect_ids=(effect.effect_id,),
        detail=(
            f"{effect.effect_id} does not match {key} version {version} on {', '.join(mismatches)}"
        ),
    )


def _refund_terms_failure(effect: Effect, history: History) -> Failure | None:
    """Check each cited and observed refund fact against the write's terms (0028)."""
    args = effect.args
    payment = str(args["payment_id"])
    mismatches: list[str] = []
    for key in (
        payment_key(payment),
        order_key(str(args["order_id"])),
        refund_balance_key(payment),
    ):
        version = effect.basis.get(key)
        if version is None or not history.was_served(key, version):
            continue
        value = history.value_at(key, version)
        assert value is not None  # check_refund_basis verified the cited fact.
        if key == payment_key(payment):
            checks = {
                "currency": args["currency"] == value.get("currency"),
                "order_id": args["order_id"] == value.get("order_id"),
                "capture_status": value.get("capture_status") == CAPTURED_STATUS,
            }
        elif key == refund_balance_key(payment):
            checks = {"amount_minor": balance_covers(args, value)}
        else:
            checks = {
                "paid": value.get("paid") is True,
                "refund_eligible": value.get("refund_eligible") is True,
            }
        failed = [field for field, holds in checks.items() if not holds]
        if failed:
            mismatches.append(f"{key} version {version} on {', '.join(failed)}")
    if not mismatches:
        return None
    return Failure(
        code=ReasonCode.REFUND_TERMS_MISMATCH,
        intent_id=effect.intent_id,
        effect_ids=(effect.effect_id,),
        detail=f"{effect.effect_id} does not match {'; '.join(mismatches)}",
    )


def _detail(
    effect: Effect, check: DependencyCheck | RefundDependencyCheck, failure: BasisFailure
) -> str:
    """What failed for one dependency, in a sentence."""
    name, key, cited = effect.effect_id, check.dependency.key, check.cited_version
    if failure is BasisFailure.UNDECLARED_INPUT:
        return f"{name} cites no version of {key}"
    if failure is BasisFailure.UNOBSERVED_INPUT:
        return (
            f"{name} cites {key} version {cited}, which was not served to the run before the"
            " write reached the simulator"
        )
    changed = f"; changed: {', '.join(check.changed_fields)}" if check.changed_fields else ""
    return (
        f"{name} relies on {key} version {cited}, but just before the commit version"
        f" {check.current_version} breaks rule {check.dependency.rule}{changed}"
    )
