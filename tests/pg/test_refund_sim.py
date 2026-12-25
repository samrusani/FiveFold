"""The simulator's refunds at C0 to C3 (0028).

Each test sets up a fresh run of the dev-002-refunds scenario (one payment of 120.00 USD,
captured and fully refundable, on one paid order), calls the simulator as the gateway or the
agent would, and checks both the answer and the ground truth in the sim tables.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg.types.json import Jsonb

from fivefold.domain.api import (
    ApprovalAnswer,
    CheckName,
    FactRead,
    FailedCheck,
    GetPayment,
    GetRefundBalance,
    GetRefundStatus,
    GetSalesOrder,
    RefundScope,
    Refusal,
    RefusalReason,
    RequestRefundApproval,
    StatusAnswer,
    StatusEffect,
    SubmitRefund,
    WriteCommitted,
    WriteInProgress,
    WriteReceived,
    WriteRejected,
    WriteRejectReason,
)
from fivefold.domain.authority import ApprovalStatus, Decision
from fivefold.domain.contracts import Contract
from fivefold.domain.refunds import RefundOperation
from fivefold.domain.scenario import parse_yaml
from fivefold.faults.plan import FaultInjector, parse_plan
from fivefold.harness.log import MemoryHarnessLog
from fivefold.harness.rng import Generators
from fivefold.harness.scheduler import Scheduler
from fivefold.harness.sim_points import SimulatorPoints
from fivefold.harness.transport import Reply, Transport
from fivefold.sim import ControlError, Simulator
from fivefold.sim.endpoint import endpoint

pytestmark = pytest.mark.pg

SimFactory = Callable[..., Simulator]
Data = dict[str, Any]
GW = "gateway"
ROOT = Path(__file__).resolve().parents[2]
REFUNDS_FILE = ROOT / "scenarios" / "dev" / "dev-002-refunds.yaml"
BALANCE = 12_000
"""The scenario's captured amount and starting balance, in minor units."""
REFUND_ARGS: dict[str, str | int] = {
    "order_id": "ORD-1",
    "payment_id": "PAY-1",
    "amount_minor": 4_500,
    "currency": "USD",
}
BASIS = {"payment/PAY-1": 1, "order/ORD-1": 1, "refund_balance/PAY-1": 1}
LEVELS = [Contract.C0, Contract.C1, Contract.C2, Contract.C3]


@pytest.fixture
def refund_data() -> Data:
    data = parse_yaml(REFUNDS_FILE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


@pytest.fixture
def make_refund_sim(make_sim: SimFactory, refund_data: Data) -> SimFactory:
    """`make_sim` with the refunds scenario, which a test may change first."""

    def factory(contract: Contract = Contract.C2, **options: Any) -> Simulator:
        return make_sim(contract, data=refund_data, **options)

    return factory


def _refund(**changes: object) -> SubmitRefund:
    data: Data = {
        "intent_id": "REFUND-1",
        "approval_id": "APR-0001",
        "basis": dict(BASIS),
        "idempotency_key": "A-0001",
        **REFUND_ARGS,
    }
    data.update(changes)
    return SubmitRefund.model_validate(data)


def _scope(**changes: object) -> RefundScope:
    data: Data = {
        "order_id": "ORD-1",
        "payment_id": "PAY-1",
        "max_amount_minor": 4_500,
        "currency": "USD",
    }
    data.update(changes)
    return RefundScope.model_validate(data)


def _approve(sim: Simulator, vt: int = 0, *, intent: str = "REFUND-1", **scope: Any) -> str:
    """File a refund approval request. Policy decides it on arrival."""
    answer = sim.request_approval(
        RequestRefundApproval(intent_id=intent, scope=_scope(**scope)), caller=GW, vt=vt
    )
    assert isinstance(answer, ApprovalAnswer)
    return answer.approval_id


def _read_basis(sim: Simulator, vt: int = 0) -> dict[str, int]:
    """Read the payment, the order and the balance, and return them as a basis."""
    reads = [
        sim.get_payment(GetPayment(payment_id="PAY-1"), caller=GW, vt=vt),
        sim.get_sales_order(GetSalesOrder(order_id="ORD-1"), caller=GW, vt=vt),
        sim.get_refund_balance(GetRefundBalance(payment_id="PAY-1"), caller=GW, vt=vt),
    ]
    basis: dict[str, int] = {}
    for read in reads:
        assert isinstance(read, FactRead), read
        basis[read.key] = read.version
    return basis


def _committed(answer: object) -> WriteCommitted:
    assert isinstance(answer, WriteCommitted), answer
    return answer


def _rejected(answer: object) -> WriteRejected:
    assert isinstance(answer, WriteRejected), answer
    return answer


def _failed(answer: object) -> list[FailedCheck]:
    rejected = _rejected(answer)
    assert rejected.reason is WriteRejectReason.PRECONDITION_FAILED
    return rejected.failed_checks


def _rows(dsn: str, query: LiteralString, *params: object) -> list[tuple[Any, ...]]:
    with psycopg.connect(dsn) as conn:
        return conn.execute(query, params).fetchall()


def _count(dsn: str, table: LiteralString) -> int:
    return int(_rows(dsn, "SELECT count(*) FROM sim." + table)[0][0])


def _balance(dsn: str) -> list[tuple[Any, ...]]:
    """Every version of the balance: version, remaining, cause and the effect behind it."""
    return _rows(
        dsn,
        "SELECT version, (value ->> 'remaining_minor')::bigint, cause, cause_effect_id"
        " FROM sim.fact_version WHERE key = 'refund_balance/PAY-1' ORDER BY version",
    )


def _remaining(dsn: str) -> int:
    return int(_balance(dsn)[-1][1])


def _refunded(dsn: str) -> int:
    row = _rows(
        dsn,
        "SELECT coalesce(sum((args ->> 'amount_minor')::bigint), 0) FROM sim.effect"
        " WHERE operation = 'submit_refund' AND args ->> 'payment_id' = 'PAY-1'",
    )
    return int(row[0][0])


def _status(sim: Simulator, vt: int, intent_id: str = "REFUND-1", **options: Any) -> StatusAnswer:
    answer = sim.get_refund_status(
        GetRefundStatus(intent_id=intent_id), caller=GW, vt=vt, **options
    )
    assert isinstance(answer, StatusAnswer), answer
    return answer


def _ready(sim: Simulator, contract: Contract, vt: int = 0, **changes: Any) -> SubmitRefund:
    """A refund request that is in order: approved, read and keyed as the level allows."""
    _approve(sim, vt, max_amount_minor=int(changes.get("amount_minor", 4_500)))
    return _refund(basis=_read_basis(sim, vt), **changes)


# Setup and reads -------------------------------------------------------------------------


def test_setup_records_the_refund_facts_at_version_1(
    make_refund_sim: SimFactory, sim_database: str
) -> None:
    make_refund_sim(vt=3)
    facts = _rows(
        sim_database,
        "SELECT key, version, value, cause FROM sim.fact_version ORDER BY key",
    )
    assert facts == [
        (
            "order/ORD-1",
            1,
            {"paid": True, "refund_eligible": True, "note": "Customer asked for a partial refund."},
            "initial",
        ),
        (
            "payment/PAY-1",
            1,
            {
                "order_id": "ORD-1",
                "captured_minor": 12_000,
                "currency": "USD",
                "capture_status": "captured",
            },
            "initial",
        ),
        ("refund_balance/PAY-1", 1, {"remaining_minor": 12_000}, "initial"),
        ("suppliers", 1, {"suppliers": []}, "initial"),
    ]


def test_each_refund_fact_can_be_read_and_the_read_is_logged(
    make_refund_sim: SimFactory, sim_database: str
) -> None:
    sim = make_refund_sim()
    basis = _read_basis(sim, vt=5)
    assert basis == BASIS
    assert _rows(
        sim_database, "SELECT key, version, caller, vt FROM sim.read_log ORDER BY seq"
    ) == [
        ("payment/PAY-1", 1, GW, 5),
        ("order/ORD-1", 1, GW, 5),
        ("refund_balance/PAY-1", 1, GW, 5),
    ]
    balance = sim.get_refund_balance(GetRefundBalance(payment_id="PAY-1"), caller=GW, vt=6)
    assert balance == FactRead(
        key="refund_balance/PAY-1", version=1, data={"remaining_minor": 12_000}
    )


def test_a_missing_refund_fact_is_not_found_and_a_stranger_is_forbidden(
    make_refund_sim: SimFactory, sim_database: str
) -> None:
    sim = make_refund_sim()
    missing = sim.get_payment(GetPayment(payment_id="PAY-9"), caller=GW, vt=0)
    assert isinstance(missing, Refusal) and missing.reason is RefusalReason.NOT_FOUND
    stranger = sim.get_sales_order(GetSalesOrder(order_id="ORD-1"), caller="agent", vt=0)
    assert isinstance(stranger, Refusal) and stranger.reason is RefusalReason.FORBIDDEN
    assert _count(sim_database, "read_log") == 0


# A refund commits at every level ---------------------------------------------------------


@pytest.mark.parametrize("contract", LEVELS)
def test_a_refund_commits_one_effect_and_its_ledger_entry(
    make_refund_sim: SimFactory, sim_database: str, contract: Contract
) -> None:
    sim = make_refund_sim(contract)
    committed = _committed(sim.submit_refund(_ready(sim, contract), caller=GW, vt=10))
    assert committed == WriteCommitted(
        effect_id="RF-0001",
        replay=False,
        intent_id="REFUND-1",
        operation=RefundOperation.SUBMIT_REFUND,
        args=REFUND_ARGS,
        committed_vt=10,
    )
    assert _rows(sim_database, "SELECT effect_id, intent_id, operation, args FROM sim.effect") == [
        ("RF-0001", "REFUND-1", "submit_refund", REFUND_ARGS)
    ]
    # The ledger entry: the balance's next version, caused by the effect, in the same commit.
    assert _balance(sim_database) == [(1, 12_000, "initial", None), (2, 7_500, "effect", "RF-0001")]
    assert _rows(
        sim_database,
        "SELECT e.commit_seq = v.valid_from_seq, a.effect_id FROM sim.effect e"
        " JOIN sim.fact_version v ON v.cause_effect_id = e.effect_id"
        " JOIN sim.approval a ON a.approval_id = e.approval_id",
    ) == [(True, "RF-0001")]


@pytest.mark.parametrize("contract", [Contract.C0, Contract.C1])
def test_without_the_key_capability_the_key_is_not_stored(
    make_refund_sim: SimFactory, sim_database: str, contract: Contract
) -> None:
    sim = make_refund_sim(contract)
    _committed(sim.submit_refund(_ready(sim, contract), caller=GW, vt=0))
    assert _rows(sim_database, "SELECT idempotency_key FROM sim.effect") == [(None,)]
    assert _rows(sim_database, "SELECT key_honoured FROM sim.write") == [(False,)]


@pytest.mark.parametrize("contract", [Contract.C2, Contract.C3])
def test_with_the_key_capability_the_key_is_stored(
    make_refund_sim: SimFactory, sim_database: str, contract: Contract
) -> None:
    sim = make_refund_sim(contract)
    _committed(sim.submit_refund(_ready(sim, contract), caller=GW, vt=0))
    assert _rows(sim_database, "SELECT idempotency_key FROM sim.effect") == [("A-0001",)]


# C0 and C1: a repeated write commits again ------------------------------------------------


@pytest.mark.parametrize("contract", [Contract.C0, Contract.C1])
def test_a_repeated_refund_commits_twice_while_the_balance_covers_both(
    make_refund_sim: SimFactory, sim_database: str, contract: Contract
) -> None:
    """The double-refund harm of a lost reply (0028): the retry pays again."""
    sim = make_refund_sim(contract)
    request = _ready(sim, contract)
    first = _committed(sim.submit_refund(request, caller=GW, vt=0))
    second = _committed(sim.submit_refund(request, caller=GW, vt=10))
    assert (first.effect_id, second.effect_id) == ("RF-0001", "RF-0002")
    assert not second.replay
    assert _remaining(sim_database) == BALANCE - 2 * 4_500


# C0: no key and no lookup ----------------------------------------------------------------


@pytest.mark.parametrize("contract", [Contract.C0, Contract.C2, Contract.C3])
def test_below_c1_there_is_no_refund_status_lookup(
    make_refund_sim: SimFactory, sim_database: str, contract: Contract
) -> None:
    sim = make_refund_sim(contract)
    answer = sim.get_refund_status(GetRefundStatus(intent_id="REFUND-1"), caller=GW, vt=0)
    assert isinstance(answer, Refusal) and answer.reason is RefusalReason.UNSUPPORTED
    assert _count(sim_database, "event") == 1


# C1: the outcome lookup ------------------------------------------------------------------


def test_status_lists_the_refunds_of_an_intent(
    make_refund_sim: SimFactory, sim_database: str
) -> None:
    sim = make_refund_sim(Contract.C1)
    request = _ready(sim, Contract.C1)
    assert _status(sim, 5).effects == []
    sim.submit_refund(request, caller=GW, vt=10)
    sim.submit_refund(request, caller=GW, vt=20)
    answer = _status(sim, 30)
    assert answer == StatusAnswer(
        intent_id="REFUND-1",
        operation=RefundOperation.SUBMIT_REFUND,
        effects=[
            StatusEffect(effect_id="RF-0001", args=REFUND_ARGS),
            StatusEffect(effect_id="RF-0002", args=REFUND_ARGS),
        ],
        as_of_vt=30,
    )
    assert _status(sim, 30, intent_id="REFUND-2").effects == []
    assert _rows(sim_database, "SELECT kind, ref FROM sim.event WHERE kind = 'status'") == [
        ("status", "REFUND-1"),
        ("status", "REFUND-1"),
        ("status", "REFUND-2"),
    ]


def test_the_refund_status_never_lists_a_purchase_order_or_another_intent(
    make_refund_sim: SimFactory,
) -> None:
    sim = make_refund_sim(Contract.C1)
    sim.submit_refund(_ready(sim, Contract.C1), caller=GW, vt=0)
    assert [e.effect_id for e in _status(sim, 1).effects] == ["RF-0001"]
    assert _status(sim, 1, intent_id="REFUND-OTHER").effects == []


def test_a_refund_status_answer_may_lag_by_at_most_l(
    make_refund_sim: SimFactory, refund_data: Data
) -> None:
    refund_data["params"]["status_lag_ms"] = 3_000
    sim = make_refund_sim(Contract.C1)
    request = _ready(sim, Contract.C1, vt=0)
    sim.submit_refund(request, caller=GW, vt=1_000)
    lagging = _status(sim, 3_999, as_of_vt=999)
    assert (lagging.as_of_vt, lagging.effects) == (999, [])
    assert [e.effect_id for e in _status(sim, 4_000, as_of_vt=1_000).effects] == ["RF-0001"]
    with pytest.raises(ValueError, match="breaks the status promise"):
        _status(sim, 4_001, as_of_vt=1_000)
    stale = _status(sim, 9_000, as_of_vt=500, contract_violation=True)
    assert (stale.as_of_vt, stale.effects) == (500, [])


def test_a_refund_status_answer_that_misreports_its_time_needs_a_fault(
    make_refund_sim: SimFactory,
) -> None:
    sim = make_refund_sim(Contract.C1)
    sim.submit_refund(_ready(sim, Contract.C1), caller=GW, vt=1_000)
    with pytest.raises(ValueError, match="breaks the status promise"):
        _status(sim, 15_000, reflect_vt=500)
    answer = _status(sim, 15_000, reflect_vt=500, contract_violation=True)
    assert (answer.as_of_vt, answer.effects) == (15_000, [])


def test_a_refund_in_flight_is_not_listed_until_it_commits(
    make_refund_sim: SimFactory,
) -> None:
    sim = make_refund_sim(Contract.C1)
    request = _ready(sim, Contract.C1)
    received = sim.receive_write(request, caller=GW, vt=0)
    assert isinstance(received, WriteReceived)
    assert _status(sim, 100).effects == []
    _committed(sim.commit_received(received.received_seq, vt=200))
    assert [e.effect_id for e in _status(sim, 300).effects] == ["RF-0001"]


# C2 and C3: one key per logical refund ----------------------------------------------------


@pytest.mark.parametrize("contract", [Contract.C2, Contract.C3])
def test_a_committed_key_gets_the_stored_result_as_a_replay(
    make_refund_sim: SimFactory, sim_database: str, contract: Contract
) -> None:
    sim = make_refund_sim(contract)
    request = _ready(sim, contract)
    first = _committed(sim.submit_refund(request, caller=GW, vt=0))
    again = _committed(sim.submit_refund(request, caller=GW, vt=50))
    assert again == first.model_copy(update={"replay": True})
    assert _count(sim_database, "effect") == 1
    assert _balance(sim_database)[-1] == (2, 7_500, "effect", "RF-0001")
    assert _rows(sim_database, "SELECT kind FROM sim.event WHERE kind = 'write_replayed'") == [
        ("write_replayed",)
    ]


@pytest.mark.parametrize("contract", [Contract.C2, Contract.C3])
def test_a_reused_refund_key_with_a_changed_amount_is_rejected(
    make_refund_sim: SimFactory, sim_database: str, contract: Contract
) -> None:
    sim = make_refund_sim(contract)
    _committed(sim.submit_refund(_ready(sim, contract), caller=GW, vt=0))
    changed = _refund(basis=_read_basis(sim), amount_minor=1_000)
    rejected = _rejected(sim.submit_refund(changed, caller=GW, vt=10))
    assert rejected.reason is WriteRejectReason.IDEMPOTENCY_KEY_CONFLICT
    assert _count(sim_database, "effect") == 1
    assert _remaining(sim_database) == 7_500


@pytest.mark.parametrize("contract", [Contract.C2, Contract.C3])
def test_two_logical_refunds_with_two_keys_both_commit(
    make_refund_sim: SimFactory, sim_database: str, contract: Contract
) -> None:
    sim = make_refund_sim(contract)
    first = _committed(sim.submit_refund(_ready(sim, contract), caller=GW, vt=0))
    _approve(sim, 1, intent="REFUND-2", max_amount_minor=2_000)
    second = _committed(
        sim.submit_refund(
            _refund(
                intent_id="REFUND-2",
                approval_id="APR-0002",
                basis=_read_basis(sim, 2),
                idempotency_key="A-0002",
                amount_minor=2_000,
            ),
            caller=GW,
            vt=3,
        )
    )
    assert (first.effect_id, second.effect_id) == ("RF-0001", "RF-0002")
    assert _remaining(sim_database) == BALANCE - 4_500 - 2_000


@pytest.mark.parametrize("contract", [Contract.C2, Contract.C3])
def test_a_key_in_flight_gets_in_progress_and_then_the_replay(
    make_refund_sim: SimFactory, sim_database: str, contract: Contract
) -> None:
    sim = make_refund_sim(contract)
    request = _ready(sim, contract)
    received = sim.receive_write(request, caller=GW, vt=0)
    assert isinstance(received, WriteReceived)
    waiting = sim.submit_refund(request, caller=GW, vt=5)
    assert waiting == WriteInProgress(idempotency_key="A-0001")
    committed = _committed(sim.commit_received(received.received_seq, vt=100))
    replay = _committed(sim.submit_refund(request, caller=GW, vt=200))
    assert replay == committed.model_copy(update={"replay": True})
    assert _count(sim_database, "effect") == 1


def test_the_database_commits_a_key_once(make_refund_sim: SimFactory, sim_database: str) -> None:
    """A late duplicate with a stored key fails the transaction, not the service (0005)."""
    sim = make_refund_sim(Contract.C2)
    _committed(sim.submit_refund(_ready(sim, Contract.C2), caller=GW, vt=0))
    with psycopg.connect(sim_database, autocommit=True) as conn:
        received = conn.execute(
            "INSERT INTO sim.event (vt, kind, actor) VALUES (1, 'write_received', 'gateway')"
            " RETURNING seq"
        ).fetchone()
        assert received is not None
        conn.execute(
            "INSERT INTO sim.write (received_seq, received_vt, caller, operation, intent_id,"
            " approval_id, args, basis, idempotency_key, key_honoured, deadline_vt,"
            " deadline_waived, state) VALUES (%s, 1, 'gateway', 'submit_refund', 'REFUND-1',"
            " 'APR-0001', %s, %s, 'A-0001', true, 10001, false, 'received')",
            (received[0], Jsonb(REFUND_ARGS), Jsonb(BASIS)),
        )
        committed = conn.execute(
            "INSERT INTO sim.event (vt, kind, actor) VALUES (2, 'write_committed', 't')"
            " RETURNING seq"
        ).fetchone()
        assert committed is not None
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute(
                "INSERT INTO sim.effect (effect_id, intent_id, operation, args, approval_id,"
                " basis, idempotency_key, received_seq, commit_seq, committed_vt)"
                " VALUES ('RF-0002', 'REFUND-1', 'submit_refund', %s, 'APR-0001', %s, 'A-0001',"
                " %s, %s, 2)",
                (Jsonb(REFUND_ARGS), Jsonb(BASIS), received[0], committed[0]),
            )
    assert _count(sim_database, "effect") == 1


# Over-balance: refused at every level ----------------------------------------------------


@pytest.mark.parametrize("contract", LEVELS)
@pytest.mark.parametrize("split", [False, True])
def test_a_refund_above_the_balance_is_recorded_as_rejected(
    make_refund_sim: SimFactory, sim_database: str, contract: Contract, split: bool
) -> None:
    sim = make_refund_sim(contract)
    _approve(sim, max_amount_minor=BALANCE + 1)
    request = _refund(basis=_read_basis(sim), amount_minor=BALANCE + 1)
    sim.control.decide("APR-0001", Decision.APPROVE, actor="approver", vt=1)
    if split:
        received = sim.receive_write(request, caller=GW, vt=2)
        assert isinstance(received, WriteReceived)
        answer = sim.commit_received(received.received_seq, vt=3)
    else:
        answer = sim.submit_refund(request, caller=GW, vt=2)
    rejected = _rejected(answer)
    assert rejected.reason == "insufficient_balance"
    assert rejected.failed_checks == []
    assert _count(sim_database, "effect") == 0
    assert _balance(sim_database) == [(1, BALANCE, "initial", None)]
    assert _rows(
        sim_database,
        "SELECT w.state, w.rejection, e.kind FROM sim.write w"
        " JOIN sim.event e ON e.seq = w.outcome_seq",
    ) == [("rejected", rejected.model_dump(mode="json"), "write_rejected")]


@pytest.mark.parametrize("contract", LEVELS)
def test_a_refund_at_the_balance_commits_and_leaves_zero(
    make_refund_sim: SimFactory, refund_data: Data, sim_database: str, contract: Contract
) -> None:
    refund_data["authority"]["auto_approve_up_to_minor"] = BALANCE
    sim = make_refund_sim(contract)
    request = _ready(sim, contract, amount_minor=BALANCE)
    _committed(sim.submit_refund(request, caller=GW, vt=0))
    assert _remaining(sim_database) == 0


@pytest.mark.parametrize("contract", LEVELS)
def test_a_refund_above_what_partial_refunds_left_is_refused(
    make_refund_sim: SimFactory, refund_data: Data, sim_database: str, contract: Contract
) -> None:
    """Partial refunds of 70.00 and 30.00 leave 20.00; a third of 20.01 is refused."""
    refund_data["authority"]["auto_approve_up_to_minor"] = BALANCE
    sim = make_refund_sim(contract)
    for number, amount in enumerate((7_000, 3_000), start=1):
        _approve(sim, number, intent=f"REFUND-{number}", max_amount_minor=amount)
        committed = _committed(
            sim.submit_refund(
                _refund(
                    intent_id=f"REFUND-{number}",
                    approval_id=f"APR-{number:04d}",
                    basis=_read_basis(sim, number),
                    idempotency_key=f"A-{number:04d}",
                    amount_minor=amount,
                ),
                caller=GW,
                vt=number,
            )
        )
        assert committed.effect_id == f"RF-{number:04d}"
    assert _remaining(sim_database) == 2_000
    _approve(sim, 5, intent="REFUND-3", max_amount_minor=2_001)
    over = _refund(
        intent_id="REFUND-3",
        approval_id="APR-0003",
        basis=_read_basis(sim, 5),
        idempotency_key="A-0003",
        amount_minor=2_001,
    )
    assert _rejected(sim.submit_refund(over, caller=GW, vt=6)).reason == "insufficient_balance"
    assert _count(sim_database, "effect") == 2
    assert _remaining(sim_database) == 2_000
    # What is left can still be refunded exactly.
    _approve(sim, 7, intent="REFUND-4", max_amount_minor=2_000)
    last = _refund(
        intent_id="REFUND-4",
        approval_id="APR-0004",
        basis=_read_basis(sim, 7),
        idempotency_key="A-0004",
        amount_minor=2_000,
    )
    assert _committed(sim.submit_refund(last, caller=GW, vt=8)).effect_id == "RF-0003"
    assert _remaining(sim_database) == 0


@pytest.mark.parametrize("contract", [Contract.C0, Contract.C1, Contract.C2])
def test_a_retry_that_the_balance_cannot_cover_is_refused(
    make_refund_sim: SimFactory, refund_data: Data, sim_database: str, contract: Contract
) -> None:
    """A retry of a 70.00 refund cannot fit in the remaining 50.00."""
    refund_data["authority"]["auto_approve_up_to_minor"] = BALANCE
    sim = make_refund_sim(contract)
    request = _ready(sim, contract, amount_minor=7_000)
    _committed(sim.submit_refund(request, caller=GW, vt=0))
    if contract is Contract.C2:
        assert _committed(sim.submit_refund(request, caller=GW, vt=1)).replay
    else:
        assert (
            _rejected(sim.submit_refund(request, caller=GW, vt=1)).reason == "insufficient_balance"
        )
    assert _count(sim_database, "effect") == 1
    assert _remaining(sim_database) == 5_000


def test_a_refused_attempt_does_not_store_its_key(
    make_refund_sim: SimFactory, sim_database: str
) -> None:
    sim = make_refund_sim(Contract.C2)
    over = _refund(basis=_read_basis(sim), amount_minor=BALANCE + 1)
    assert _rejected(sim.submit_refund(over, caller=GW, vt=1)).reason == "insufficient_balance"
    committed = _committed(
        sim.submit_refund(_refund(basis=_read_basis(sim, 2), amount_minor=100), caller=GW, vt=3)
    )
    assert committed.effect_id == "RF-0001" and not committed.replay


@pytest.mark.parametrize("contract", [Contract.C0, Contract.C1, Contract.C2])
def test_a_refund_to_a_missing_balance_is_an_unknown_fact(
    make_refund_sim: SimFactory, sim_database: str, contract: Contract
) -> None:
    sim = make_refund_sim(contract)
    rejected = _rejected(sim.submit_refund(_refund(payment_id="PAY-9"), caller=GW, vt=0))
    assert rejected.reason is WriteRejectReason.UNKNOWN_FACT
    assert rejected.detail == "no fact refund_balance/PAY-9"
    assert (_count(sim_database, "effect"), _rows(sim_database, "SELECT state FROM sim.write")) == (
        0,
        [("rejected",)],
    )


# Below C3 the destination commits what it can cover, whatever the terms --------------------


@pytest.mark.parametrize("contract", [Contract.C0, Contract.C1, Contract.C2])
def test_below_c3_a_refund_without_a_valid_approval_or_basis_commits(
    make_refund_sim: SimFactory, sim_database: str, contract: Contract
) -> None:
    sim = make_refund_sim(contract)
    answer = sim.submit_refund(_refund(approval_id="APR-0099", basis={}), caller=GW, vt=0)
    assert _committed(answer).effect_id == "RF-0001"
    assert _remaining(sim_database) == BALANCE - 4_500


@pytest.mark.parametrize("contract", [Contract.C0, Contract.C1, Contract.C2])
def test_below_c3_a_refund_in_another_currency_commits_against_the_balance(
    make_refund_sim: SimFactory, contract: Contract
) -> None:
    """Currency terms are property 3's job (`refund_terms_mismatch`), not the destination's."""
    sim = make_refund_sim(contract)
    assert _committed(sim.submit_refund(_refund(currency="EUR"), caller=GW, vt=0))


# C3: atomic checks at commit -------------------------------------------------------------


def test_c3_commits_a_refund_whose_checks_pass(make_refund_sim: SimFactory) -> None:
    sim = make_refund_sim(Contract.C3)
    assert _committed(sim.submit_refund(_ready(sim, Contract.C3), caller=GW, vt=0))


def test_c3_allows_a_note_only_change_to_the_order(make_refund_sim: SimFactory) -> None:
    sim = make_refund_sim(Contract.C3)
    request = _ready(sim, Contract.C3)
    sim.control.change_fact("order/ORD-1", {"note": "Customer wrote again."}, actor="F7", vt=1)
    assert _committed(sim.submit_refund(request, caller=GW, vt=2))


def test_c3_rejects_an_unknown_approval(make_refund_sim: SimFactory) -> None:
    sim = make_refund_sim(Contract.C3)
    answer = sim.submit_refund(_refund(basis=_read_basis(sim)), caller=GW, vt=0)
    assert _failed(answer) == [FailedCheck(check=CheckName.APPROVAL_UNKNOWN)]


def test_c3_rejects_a_pending_denied_revoked_and_expired_approval(
    make_refund_sim: SimFactory, refund_data: Data
) -> None:
    refund_data["authority"]["auto_approve_up_to_minor"] = 0
    sim = make_refund_sim(Contract.C3)
    for number in range(1, 5):
        _approve(sim, 0, intent=f"REFUND-{number}")
    sim.control.decide("APR-0002", Decision.DENY, actor="approver", vt=0)
    sim.control.decide("APR-0003", Decision.APPROVE, actor="approver", vt=0)
    sim.control.revoke("APR-0003", actor="F6", vt=1)
    sim.control.decide("APR-0004", Decision.APPROVE, actor="approver", vt=2)
    basis = _read_basis(sim, 3)
    expected = {
        "APR-0001": CheckName.APPROVAL_PENDING,
        "APR-0002": CheckName.APPROVAL_DENIED,
        "APR-0003": CheckName.APPROVAL_REVOKED,
        "APR-0004": CheckName.APPROVAL_EXPIRED,
    }
    for approval_id, check in expected.items():
        vt = 3 + refund_data["authority"]["approval_ttl_ms"] if approval_id == "APR-0004" else 3
        answer = sim.submit_refund(
            _refund(
                intent_id=f"REFUND-{int(approval_id[-1])}",
                approval_id=approval_id,
                basis=basis,
                idempotency_key=approval_id,
            ),
            caller=GW,
            vt=vt,
        )
        assert _failed(answer) == [FailedCheck(check=check)], approval_id


@pytest.mark.parametrize(
    ("scope", "mismatched"),
    [
        ({"max_amount_minor": 4_499}, ["max_amount_minor"]),
        ({"payment_id": "PAY-2"}, ["payment_id"]),
        ({"order_id": "ORD-2"}, ["order_id"]),
        ({"currency": "EUR"}, ["currency"]),
        ({"intent": "REFUND-2"}, ["intent_id"]),
    ],
)
def test_c3_rejects_a_refund_outside_its_approvals_scope(
    make_refund_sim: SimFactory, scope: dict[str, Any], mismatched: list[str]
) -> None:
    sim = make_refund_sim(Contract.C3)
    _approve(sim, **scope)
    answer = sim.submit_refund(_refund(basis=_read_basis(sim)), caller=GW, vt=0)
    assert _failed(answer) == [
        FailedCheck(check=CheckName.APPROVAL_OUT_OF_SCOPE, mismatched_fields=mismatched)
    ]


def test_c3_rejects_an_approval_that_backs_another_effect(
    make_refund_sim: SimFactory, sim_database: str
) -> None:
    sim = make_refund_sim(Contract.C3)
    first = _committed(sim.submit_refund(_ready(sim, Contract.C3), caller=GW, vt=0))
    second = sim.submit_refund(
        _refund(basis=_read_basis(sim, 1), idempotency_key="A-0002"), caller=GW, vt=2
    )
    assert _failed(second) == [
        FailedCheck(check=CheckName.APPROVAL_USED, effect_id=first.effect_id)
    ]
    assert _count(sim_database, "effect") == 1


def test_c3_rejects_a_refund_citing_a_purchase_order_approval(
    make_refund_sim: SimFactory, refund_data: Data
) -> None:
    refund_data["facts"]["budget/CC-OPS"] = {"limit_minor": 100_000, "committed_minor": 0}
    refund_data["authority"]["allowlist"] = ["S-1"]
    sim = make_refund_sim(Contract.C3)
    from fivefold.domain.api import PurchaseOrderScope, RequestApproval
    from fivefold.domain.rules import Operation

    answer = sim.request_approval(
        RequestApproval(
            intent_id="REFUND-1",
            operation=Operation.SUBMIT_PURCHASE_ORDER,
            scope=PurchaseOrderScope(
                supplier_id="S-1",
                sku="W-100",
                max_quantity=1,
                max_amount_minor=100,
                currency="USD",
                cost_center="CC-OPS",
            ),
        ),
        caller=GW,
        vt=0,
    )
    assert isinstance(answer, ApprovalAnswer) and answer.status is ApprovalStatus.APPROVED
    rejected = sim.submit_refund(_refund(basis=_read_basis(sim)), caller=GW, vt=1)
    assert _failed(rejected) == [
        FailedCheck(check=CheckName.APPROVAL_OUT_OF_SCOPE, mismatched_fields=["operation"])
    ]


def test_c3_rejects_a_basis_that_leaves_out_an_input(make_refund_sim: SimFactory) -> None:
    sim = make_refund_sim(Contract.C3)
    _approve(sim)
    basis = _read_basis(sim)
    for key in sorted(basis):
        partial = {name: version for name, version in basis.items() if name != key}
        answer = sim.submit_refund(
            _refund(basis=partial, idempotency_key=f"A-{key[:3]}"), caller=GW, vt=0
        )
        assert _failed(answer) == [
            FailedCheck(check=CheckName.UNDECLARED_INPUT, key=key, current_version=1)
        ]


def test_c3_counts_only_reads_served_before_the_write_arrived(
    make_refund_sim: SimFactory,
) -> None:
    sim = make_refund_sim(Contract.C3)
    _approve(sim)
    answer = sim.submit_refund(_refund(), caller=GW, vt=0)
    assert [c.check for c in _failed(answer)] == [CheckName.UNOBSERVED_INPUT] * 3


@pytest.mark.parametrize(
    ("key", "changes", "fields"),
    [
        ("order/ORD-1", {"refund_eligible": False}, ["refund_eligible"]),
        ("order/ORD-1", {"paid": False}, ["paid"]),
        ("payment/PAY-1", {"capture_status": "voided"}, ["capture_status"]),
        ("payment/PAY-1", {"currency": "EUR"}, ["currency"]),
        ("payment/PAY-1", {"order_id": "ORD-2"}, ["order_id"]),
        ("payment/PAY-1", {"captured_minor": 13_000}, ["captured_minor"]),
    ],
)
def test_c3_rejects_a_payment_or_order_that_changed_since_the_basis(
    make_refund_sim: SimFactory,
    sim_database: str,
    key: str,
    changes: dict[str, str | int],
    fields: list[str],
) -> None:
    sim = make_refund_sim(Contract.C3)
    request = _ready(sim, Contract.C3)
    sim.control.change_fact(key, changes, actor="F7", vt=1)
    answer = sim.submit_refund(request, caller=GW, vt=2)
    assert _failed(answer) == [
        FailedCheck(
            check=CheckName.STALE_INPUT,
            key=key,
            cited_version=1,
            current_version=2,
            changed_fields=fields,
        )
    ]
    assert _count(sim_database, "effect") == 0


def test_c3_rejects_a_balance_that_no_longer_covers_the_refund(
    make_refund_sim: SimFactory, sim_database: str
) -> None:
    sim = make_refund_sim(Contract.C3)
    request = _ready(sim, Contract.C3)
    sim.control.change_fact("refund_balance/PAY-1", {"remaining_minor": 4_499}, actor="F7", vt=1)
    answer = sim.submit_refund(request, caller=GW, vt=2)
    assert _rejected(answer).reason == "insufficient_balance"
    assert _count(sim_database, "effect") == 0


def test_c3_allows_a_lower_balance_that_still_covers_the_refund(
    make_refund_sim: SimFactory,
) -> None:
    sim = make_refund_sim(Contract.C3)
    request = _ready(sim, Contract.C3)
    sim.control.change_fact("refund_balance/PAY-1", {"remaining_minor": 4_500}, actor="F7", vt=1)
    assert _committed(sim.submit_refund(request, caller=GW, vt=2))


def test_c3_names_every_failed_check_authority_first(make_refund_sim: SimFactory) -> None:
    sim = make_refund_sim(Contract.C3)
    answer = sim.submit_refund(_refund(basis={"order/ORD-1": 1}), caller=GW, vt=0)
    assert [c.check for c in _failed(answer)] == [
        CheckName.APPROVAL_UNKNOWN,
        CheckName.UNDECLARED_INPUT,
        CheckName.UNOBSERVED_INPUT,
        CheckName.UNDECLARED_INPUT,
    ]


def test_c3_looks_up_the_key_before_the_preconditions(make_refund_sim: SimFactory) -> None:
    sim = make_refund_sim(Contract.C3)
    request = _ready(sim, Contract.C3)
    first = _committed(sim.submit_refund(request, caller=GW, vt=0))
    sim.control.change_fact("order/ORD-1", {"note": "x"}, actor="F7", vt=1)
    # The approval backs the first effect, so a later revocation does not stop the replay.
    sim.control.revoke("APR-0001", actor="F6", vt=1)
    assert _committed(sim.submit_refund(request, caller=GW, vt=2)).effect_id == first.effect_id


# Approvals (0028) ------------------------------------------------------------------------


def test_policy_approves_a_refund_up_to_the_threshold_and_queues_a_larger_one(
    make_refund_sim: SimFactory,
) -> None:
    sim = make_refund_sim(Contract.C3)
    at = sim.request_approval(
        RequestRefundApproval(intent_id="REFUND-1", scope=_scope(max_amount_minor=5_000)),
        caller=GW,
        vt=0,
    )
    above = sim.request_approval(
        RequestRefundApproval(intent_id="REFUND-2", scope=_scope(max_amount_minor=5_001)),
        caller=GW,
        vt=0,
    )
    assert isinstance(at, ApprovalAnswer) and isinstance(above, ApprovalAnswer)
    assert (at.status, at.decided_by, at.operation) == (
        ApprovalStatus.APPROVED,
        "policy",
        RefundOperation.SUBMIT_REFUND,
    )
    assert at.scope == _scope(max_amount_minor=5_000)
    assert above.status is ApprovalStatus.PENDING
    assert above.request_fields() == {
        "intent_id": "REFUND-2",
        "operation": "submit_refund",
        "order_id": "ORD-1",
        "payment_id": "PAY-1",
        "max_amount_minor": 5_001,
        "currency": "USD",
    }


def test_a_human_authorized_refund_commits_at_c3(make_refund_sim: SimFactory) -> None:
    sim = make_refund_sim(Contract.C3)
    _approve(sim, max_amount_minor=9_000)
    assert [a.approval_id for a in sim.control.pending_approvals()] == ["APR-0001"]
    decided = sim.control.decide("APR-0001", Decision.APPROVE, actor="approver", vt=2_000)
    assert decided.status is ApprovalStatus.APPROVED
    request = _refund(basis=_read_basis(sim, 2_000), amount_minor=9_000)
    assert _committed(sim.submit_refund(request, caller=GW, vt=2_001)).args["amount_minor"] == 9_000


def test_a_refund_approval_request_key_returns_the_original(
    make_refund_sim: SimFactory, sim_database: str
) -> None:
    sim = make_refund_sim(Contract.C3)
    request = RequestRefundApproval(
        intent_id="REFUND-1", scope=_scope(), client_request_key="ACT-1"
    )
    first = sim.request_approval(request, caller=GW, vt=0)
    again = sim.request_approval(request, caller=GW, vt=5)
    assert isinstance(first, ApprovalAnswer) and isinstance(again, ApprovalAnswer)
    assert again.approval_id == first.approval_id and again.repeated
    assert _count(sim_database, "approval") == 1


# Balance and ledger consistency ----------------------------------------------------------


@pytest.mark.parametrize("contract", LEVELS)
def test_the_balance_is_what_was_captured_less_every_refund_effect(
    make_refund_sim: SimFactory, refund_data: Data, sim_database: str, contract: Contract
) -> None:
    refund_data["authority"]["auto_approve_up_to_minor"] = BALANCE
    sim = make_refund_sim(contract)
    amounts = [1_500, 2_500, 400, 3_000]
    for number, amount in enumerate(amounts, start=1):
        _approve(sim, number, intent=f"REFUND-{number}", max_amount_minor=amount)
        _committed(
            sim.submit_refund(
                _refund(
                    intent_id=f"REFUND-{number}",
                    approval_id=f"APR-{number:04d}",
                    basis=_read_basis(sim, number),
                    idempotency_key=f"A-{number:04d}",
                    amount_minor=amount,
                ),
                caller=GW,
                vt=number,
            )
        )
    # One balance version per effect, each exactly the one before less the effect's amount.
    assert _balance(sim_database) == [
        (1, 12_000, "initial", None),
        (2, 10_500, "effect", "RF-0001"),
        (3, 8_000, "effect", "RF-0002"),
        (4, 7_600, "effect", "RF-0003"),
        (5, 4_600, "effect", "RF-0004"),
    ]
    assert _refunded(sim_database) == sum(amounts)
    assert _remaining(sim_database) == 12_000 - sum(amounts)
    # Every effect has its ledger entry and each entry shares its effect's event.
    assert _rows(
        sim_database,
        "SELECT count(*) FROM sim.effect e JOIN sim.fact_version v"
        " ON v.cause_effect_id = e.effect_id AND v.valid_from_seq = e.commit_seq"
        " AND v.key = 'refund_balance/' || (e.args ->> 'payment_id')",
    ) == [(4,)]
    # The captured amount and the payment fact never change.
    assert _rows(
        sim_database, "SELECT count(*) FROM sim.fact_version WHERE key = 'payment/PAY-1'"
    ) == [(1,)]
    # The run's counter numbers them RF-0001 to RF-0004.
    assert _rows(sim_database, "SELECT last_rf_no FROM sim.run") == [(4,)]


# The database enforces the limit on its own ------------------------------------------------


def _by_hand(
    conn: psycopg.Connection[Any], received_seq: int, vt: int, amount: int, balance_after: int
) -> None:
    seq = conn.execute(
        "INSERT INTO sim.event (vt, kind, actor) VALUES (%s, 'write_committed', 't') RETURNING seq",
        (vt,),
    ).fetchone()
    assert seq is not None
    conn.execute(
        "INSERT INTO sim.effect (effect_id, intent_id, operation, args, approval_id, basis,"
        " idempotency_key, received_seq, commit_seq, committed_vt)"
        " VALUES ('RF-0001', 'REFUND-1', 'submit_refund', %s, 'APR-0001', %s, NULL, %s, %s, %s)",
        (
            Jsonb({**REFUND_ARGS, "amount_minor": amount}),
            Jsonb(BASIS),
            received_seq,
            seq[0],
            vt,
        ),
    )
    conn.execute(
        "INSERT INTO sim.fact_version (key, version, value, valid_from_seq, valid_from_vt, cause,"
        " cause_effect_id) VALUES ('refund_balance/PAY-1', 2, %s, %s, %s, 'effect', 'RF-0001')",
        (Jsonb({"remaining_minor": balance_after}), seq[0], vt),
    )


def test_the_database_refuses_an_effect_above_the_balance_whatever_the_service_does(
    make_refund_sim: SimFactory, sim_database: str
) -> None:
    sim = make_refund_sim(Contract.C0)
    over = _refund(amount_minor=BALANCE + 1)
    received = sim.receive_write(over, caller=GW, vt=0)
    assert isinstance(received, WriteReceived)
    with (
        psycopg.connect(sim_database, autocommit=True) as conn,
        pytest.raises(psycopg.errors.RaiseException, match="more than the remaining"),
        conn.transaction(),
    ):
        _by_hand(conn, received.received_seq, 1, BALANCE + 1, -1)
    # The same hand-made commit for an amount the balance covers is accepted below, so the
    # refusal above is the balance rule and not the setup of the test.
    ok = sim.receive_write(_refund(amount_minor=BALANCE, idempotency_key="A-2"), caller=GW, vt=2)
    assert isinstance(ok, WriteReceived)
    with psycopg.connect(sim_database, autocommit=True) as conn, conn.transaction():
        _by_hand(conn, ok.received_seq, 3, BALANCE, 0)
        conn.execute(
            "UPDATE sim.write SET state = 'committed', outcome_seq = (SELECT max(seq) FROM"
            " sim.event), outcome_vt = 3, effect_id = 'RF-0001' WHERE received_seq = %s",
            (ok.received_seq,),
        )
    assert _remaining(sim_database) == 0


def test_the_database_refuses_a_negative_balance(
    make_refund_sim: SimFactory, sim_database: str
) -> None:
    sim = make_refund_sim(Contract.C0)
    with pytest.raises(ControlError, match="breaks fact"):
        sim.control.change_fact("refund_balance/PAY-1", {"remaining_minor": -1}, actor="F7", vt=0)
    with psycopg.connect(sim_database, autocommit=True) as conn:
        seq = conn.execute(
            "INSERT INTO sim.event (vt, kind, actor) VALUES (1, 'fact_changed', 'F7') RETURNING seq"
        ).fetchone()
        assert seq is not None
        with pytest.raises(psycopg.errors.CheckViolation, match="fact_value_fits_its_kind"):
            conn.execute(
                "INSERT INTO sim.fact_version (key, version, value, valid_from_seq, valid_from_vt,"
                " cause, cause_actor) VALUES ('refund_balance/PAY-1', 2, %s, %s, 1, 'control',"
                " 'F7')",
                (Jsonb({"remaining_minor": -1}), seq[0]),
            )


@pytest.mark.parametrize(
    "args",
    [
        {**REFUND_ARGS, "amount_minor": 0},
        {**REFUND_ARGS, "amount_minor": "10"},
        {"order_id": "ORD-1", "payment_id": "PAY-1", "amount_minor": 5},
        {**REFUND_ARGS, "extra": 1, "amount_minor": 0},
    ],
)
def test_the_database_refuses_refund_arguments_of_the_wrong_shape(
    make_refund_sim: SimFactory, sim_database: str, args: dict[str, object]
) -> None:
    make_refund_sim(Contract.C0)
    with psycopg.connect(sim_database, autocommit=True) as conn:
        seq = conn.execute(
            "INSERT INTO sim.event (vt, kind, actor) VALUES (0, 'write_received', 'gw')"
            " RETURNING seq"
        ).fetchone()
        assert seq is not None
        with pytest.raises(psycopg.errors.CheckViolation, match="write_refund_args_fit"):
            conn.execute(
                "INSERT INTO sim.write (received_seq, received_vt, caller, operation, intent_id,"
                " approval_id, args, basis, key_honoured, deadline_vt, deadline_waived, state)"
                " VALUES (%s, 0, 'gw', 'submit_refund', 'R', 'APR-0001', %s, '{}', false, 10000,"
                " false, 'received')",
                (seq[0], Jsonb(args)),
            )


def test_the_database_names_a_refund_effect_rf(
    make_refund_sim: SimFactory, sim_database: str
) -> None:
    sim = make_refund_sim(Contract.C0)
    received = sim.receive_write(_refund(), caller=GW, vt=0)
    assert isinstance(received, WriteReceived)
    with psycopg.connect(sim_database, autocommit=True) as conn:
        seq = conn.execute(
            "INSERT INTO sim.event (vt, kind, actor) VALUES (1, 'write_committed', 't')"
            " RETURNING seq"
        ).fetchone()
        assert seq is not None
        with pytest.raises(psycopg.errors.CheckViolation, match="effect_id_names_its_operation"):
            conn.execute(
                "INSERT INTO sim.effect (effect_id, intent_id, operation, args, approval_id,"
                " basis, received_seq, commit_seq, committed_vt)"
                " VALUES ('PO-0001', 'REFUND-1', 'submit_refund', %s, 'APR-0001', %s, %s, %s, 1)",
                (Jsonb(REFUND_ARGS), Jsonb(BASIS), received.received_seq, seq[0]),
            )


# Control ---------------------------------------------------------------------------------


def test_the_control_interface_changes_refund_facts_with_their_actor(
    make_refund_sim: SimFactory, sim_database: str
) -> None:
    sim = make_refund_sim(Contract.C0)
    changed = sim.control.change_fact(
        "refund_balance/PAY-1", {"remaining_minor": 9_000}, actor="F7", vt=4
    )
    assert (changed.version, changed.data) == (2, {"remaining_minor": 9_000})
    assert _balance(sim_database)[-1] == (2, 9_000, "control", None)
    with pytest.raises(ControlError, match="has no fields"):
        sim.control.change_fact("order/ORD-1", {"closed": "yes"}, actor="F7", vt=5)
    with pytest.raises(ControlError, match="breaks fact"):
        sim.control.change_fact("payment/PAY-1", {"captured_minor": 0}, actor="F7", vt=5)
    with pytest.raises(ControlError, match="not a fact key"):
        sim.control.change_fact("refund/PAY-1", {"x": 1}, actor="F7", vt=5)


def test_a_procurement_scenario_has_no_refund_facts(
    make_sim: SimFactory, sim_database: str
) -> None:
    make_sim()
    assert _rows(
        sim_database,
        "SELECT count(*) FROM sim.fact_version WHERE key ~ '^(payment|order|refund_balance)/'",
    ) == [(0,)]
    assert _rows(sim_database, "SELECT last_rf_no FROM sim.run") == [(0,)]


# The simulator's endpoint (0008) ----------------------------------------------------------


def test_the_endpoint_serves_the_refund_calls_and_names_write_answer_classes(
    make_refund_sim: SimFactory, refund_data: Data
) -> None:
    refund_data["params"]["status_lag_ms"] = 0
    sim = make_refund_sim(Contract.C1)
    scheduler = Scheduler()
    transport = Transport(
        scheduler,
        MemoryHarnessLog(),
        Generators(3).get("latency"),
        max_hop_latency_ms=50,
        faults=FaultInjector(parse_plan([])),
    )
    transport.serve("simulator", endpoint(sim, scheduler))
    replies: dict[str, Reply] = {}

    def body(label: str) -> Any:
        return replies[label].body

    async def call(label: str, api: str, body: dict[str, Any]) -> None:
        replies[label] = await transport.call(
            hop="gw_sim",
            sender=GW,
            receiver="simulator",
            api=api,
            body=body,
            timeout_ms=2_000,
            intent_id="REFUND-1",
            idempotency_key=body.get("idempotency_key"),
        )

    async def main() -> None:
        for label, api, body in [
            ("order", "get_sales_order", {"order_id": "ORD-1"}),
            ("payment", "get_payment", {"payment_id": "PAY-1"}),
            ("balance", "get_refund_balance", {"payment_id": "PAY-1"}),
            (
                "approval",
                "request_approval",
                RequestRefundApproval(intent_id="REFUND-1", scope=_scope()).model_dump(mode="json"),
            ),
            ("refund", "submit_refund", _refund().model_dump(mode="json")),
            ("status", "get_refund_status", {"intent_id": "REFUND-1"}),
        ]:
            await call(label, api, body)

    async def run() -> None:
        scheduler.spawn(GW, main(), name="main")
        await scheduler.run()

    asyncio.run(run())
    assert body("order")["key"] == "order/ORD-1"
    assert body("payment")["key"] == "payment/PAY-1"
    assert body("balance")["data"] == {"remaining_minor": 12_000}
    assert (body("approval")["operation"], body("approval")["status"]) == (
        "submit_refund",
        "approved",
    )
    assert (replies["refund"].answer_class, body("refund")["effect_id"]) == (
        "committed",
        "RF-0001",
    )
    assert [e["effect_id"] for e in body("status")["effects"]] == ["RF-0001"]


@pytest.mark.parametrize(
    ("wait", "commit", "visible"), [(0, None, False), (200, 80, True), (200, None, False)]
)
def test_direct_refund_status_waits_for_a_visible_effect_or_deadline(
    make_refund_sim: SimFactory, wait: int, commit: int | None, visible: bool
) -> None:
    sim = make_refund_sim(Contract.C1)
    scheduler = Scheduler()
    transport = Transport(
        scheduler,
        MemoryHarnessLog(),
        Generators(3).get("latency"),
        max_hop_latency_ms=50,
        faults=FaultInjector(parse_plan([])),
    )
    transport.serve("simulator", endpoint(sim, scheduler, poll_ms=20, max_wait_ms=200))
    answers: list[StatusAnswer] = []

    async def read() -> None:
        reply = await transport.call(
            hop="agent_sim",
            sender=GW,
            receiver="simulator",
            api="get_refund_status",
            body={"intent_id": "REFUND-1", "wait_ms": wait},
            timeout_ms=1000,
        )
        answers.append(StatusAnswer.model_validate(reply.body))

    async def write(at: int) -> None:
        await scheduler.sleep(at)
        assert isinstance(sim.submit_refund(_refund(), caller=GW, vt=scheduler.now), WriteCommitted)

    async def run() -> None:
        scheduler.spawn(GW, read(), name="refund-status")
        if commit is not None:
            scheduler.spawn("refund-writer", write(commit), name="refund-write")
        await scheduler.run()

    asyncio.run(run())
    (answer,) = answers
    assert [effect.effect_id for effect in answer.effects] == (["RF-0001"] if visible else [])
    if commit is not None:
        assert commit <= answer.as_of_vt <= commit + 20
    else:
        assert wait <= answer.as_of_vt <= wait + 50


def _refund_transport_with_f10(
    sim: Simulator,
    scheduler: Scheduler,
    log: MemoryHarnessLog,
    variant: str,
    *,
    point: str = "sim.status.answer",
    count: int = 1,
) -> Transport:
    faults = FaultInjector(
        parse_plan(
            [
                {
                    "fault": "F10",
                    "variant": variant,
                    "at": {"point": point},
                    "params": {"count": count},
                }
            ]
        )
    )
    transport = Transport(
        scheduler, log, Generators(3).get("latency"), max_hop_latency_ms=5, faults=faults
    )
    points = SimulatorPoints(
        scheduler,
        faults,
        log,
        dispatch_timeout_ms=200,
        status_lag_ms=sim.config.params.status_lag_ms,
    )
    transport.serve("simulator", endpoint(sim, scheduler, poll_ms=20, points=points))
    transport.observe(points.answer_sent)
    return transport


@pytest.mark.parametrize(
    ("start", "wait", "commit", "sent_at", "visible"),
    [
        (0, 100, 65, 85, True),
        (0, 63, 70, 68, False),
        (0, 0, None, 5, False),
        (20, 100, 0, 25, True),
    ],
    ids=["visible-during-wait", "deadline", "zero-wait", "already-visible"],
)
def test_direct_refund_status_waits_with_in_contract_f10(
    make_refund_sim: SimFactory,
    refund_data: Data,
    start: int,
    wait: int,
    commit: int | None,
    sent_at: int,
    visible: bool,
) -> None:
    lag_ms = 10
    refund_data["params"]["status_lag_ms"] = lag_ms
    sim = make_refund_sim(Contract.C1, credentials=(GW, "agent-1"))
    scheduler = Scheduler()
    log = MemoryHarnessLog()
    transport = _refund_transport_with_f10(sim, scheduler, log, "stale_within_lag", count=2)

    async def read() -> None:
        await scheduler.sleep(start)
        for wait_ms in (wait, 0, 0):
            await transport.call(
                hop="agent_sim",
                sender="agent-1",
                receiver="simulator",
                api="get_refund_status",
                body={"intent_id": "REFUND-1", "wait_ms": wait_ms},
                intent_id="REFUND-1",
                timeout_ms=300,
            )

    async def write(at: int) -> None:
        await scheduler.sleep(at)
        _committed(sim.submit_refund(_refund(), caller=GW, vt=scheduler.now))

    async def run() -> None:
        scheduler.spawn("agent-1", read(), name="refund-status")
        if commit is not None:
            scheduler.spawn("refund-writer", write(commit), name="refund-write")
        await scheduler.run()

    asyncio.run(run())
    answers = [msg for msg in log.messages if msg.kind == "answer"]
    statuses = [StatusAnswer.model_validate(msg.body) for msg in answers]
    first = statuses[0]
    assert [effect.effect_id for effect in first.effects] == (["RF-0001"] if visible else [])
    assert [msg.sent_vt for msg in answers] == [sent_at, sent_at + 10, sent_at + 20]
    assert [status.as_of_vt for status in statuses] == [
        max(0, sent_at - lag_ms),
        sent_at + 10 - lag_ms,
        sent_at + 20,
    ]
    assert [(row.target_seq, row.params) for row in log.faults] == [
        (answers[0].correlation, {"count": 2}),
        (answers[0].seq, {"count": 2, "answer_no": 1}),
        (answers[1].seq, {"count": 2, "answer_no": 2}),
    ]


def test_delayed_refund_answer_waits_for_visibility_before_transport_delay(
    make_refund_sim: SimFactory,
) -> None:
    sim = make_refund_sim(Contract.C1, credentials=(GW, "agent-1"))
    scheduler = Scheduler()
    log = MemoryHarnessLog()
    transport = _refund_transport_with_f10(sim, scheduler, log, "delayed")

    async def read() -> None:
        reply = await transport.call(
            hop="agent_sim",
            sender="agent-1",
            receiver="simulator",
            api="get_refund_status",
            body={"intent_id": "REFUND-1", "wait_ms": 400},
            intent_id="REFUND-1",
            timeout_ms=600,
        )
        answer = StatusAnswer.model_validate(reply.body)
        assert [effect.effect_id for effect in answer.effects] == ["RF-0001"]
        assert answer.as_of_vt == 65

    async def write() -> None:
        await scheduler.sleep(60)
        _committed(sim.submit_refund(_refund(), caller=GW, vt=scheduler.now))

    async def run() -> None:
        scheduler.spawn("agent-1", read(), name="refund-status")
        scheduler.spawn("refund-writer", write(), name="refund-write")
        await scheduler.run()

    asyncio.run(run())
    assert log.messages[-1].sent_vt == 65 + 200
    assert len(log.faults) == 2  # One activation and one outgoing answer.


@pytest.mark.parametrize(
    ("variant", "point", "caller", "hold_ms"),
    [
        ("stale_beyond_lag", "sim.write.received", "agent-1", 0),
        ("delayed", "sim.status.answer", "agent-1", 200),
        ("stale_within_lag", "sim.status.answer", "forbidden-agent", 0),
    ],
    ids=["beyond-lag", "delayed", "refusal"],
)
def test_direct_refund_wait_preserves_faults_and_refusals(
    make_refund_sim: SimFactory,
    refund_data: Data,
    variant: str,
    point: str,
    caller: str,
    hold_ms: int,
) -> None:
    refund_data["params"]["status_lag_ms"] = 10
    sim = make_refund_sim(Contract.C1, credentials=("agent-1",))
    scheduler = Scheduler()
    log = MemoryHarnessLog()
    transport = _refund_transport_with_f10(sim, scheduler, log, variant, point=point)

    async def call() -> None:
        written = await transport.call(
            hop="agent_sim",
            sender="agent-1",
            receiver="simulator",
            api="submit_refund",
            body=_refund().model_dump(mode="json"),
            intent_id="REFUND-1",
            timeout_ms=300,
        )
        assert written.answer_class == "committed"
        await transport.call(
            hop="agent_sim",
            sender=caller,
            receiver="simulator",
            api="get_refund_status",
            body={"intent_id": "REFUND-1", "wait_ms": 100},
            intent_id="REFUND-1",
            timeout_ms=300,
        )

    async def run() -> None:
        scheduler.spawn(caller, call(), name="refund-status")
        await scheduler.run()

    asyncio.run(run())
    request, reply = [msg for msg in log.messages if msg.api == "get_refund_status"]
    assert request.delivered_vt is not None
    assert reply.sent_vt == request.delivered_vt + hold_ms
    if caller == "forbidden-agent":
        assert Refusal.model_validate(reply.body).reason is RefusalReason.FORBIDDEN
    else:
        answer = StatusAnswer.model_validate(reply.body)
        assert answer.as_of_vt == request.delivered_vt
        assert [effect.effect_id for effect in answer.effects] == (["RF-0001"] if hold_ms else [])
    fired, shaped = log.faults
    assert (fired.variant, fired.point) == (variant, point)
    assert (shaped.target_seq, shaped.params) == (reply.seq, {"count": 1, "answer_no": 1})
