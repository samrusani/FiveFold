"""The simulator's API on the harness transport (0008, 0009).

`endpoint` turns the transport's requests into calls on the simulator: it parses the
body into the request model the API name selects (`fivefold.domain.api.REQUESTS`),
calls the simulator method of the same name with the sender as the caller and the
scheduler's time as `vt`, and answers with the answer model as JSON. A write's answer
carries its answer class (`committed`, `rejected` or `in_progress`), which the harness
log records and fault plans can match (0006, F2).

Both callers build requests from the same models, so a body that does not parse is a
bug in the caller. The endpoint raises, which fails the run loudly, instead of
inventing an answer the API does not define.

The simulator never waits. `get_approval_status` (0008) and direct `get_refund_status`
(0028) with `wait_ms` above 0 wait here, on the scheduler's clock. The endpoint asks
again every `poll_ms` while the approval is pending or the refund is still invisible.
A wait above the run's `max_wait_ms` does not parse (0005), so one wait makes at most
`1 + ceil(max_wait_ms / poll_ms)` lookups, 121 with the defaults.

Two fault points of record 0006 are reached here, and `points` decides what fires there:

- `sim.write.received`, as each write request reaches the destination. A `WriteDelay`
  (F5) holds the write in flight, through the simulator's two-phase write: it is
  received now, committed `delay_ms` later, and answered then, committed or aborted.
- `sim.status.answer`, as each status answer is produced. A `StatusShape` (F10) makes
  the answer stale, or holds it before it is sent.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel

from fivefold.domain.api import (
    ApiName,
    ApprovalAnswer,
    GetApprovalStatus,
    GetOrderStatus,
    GetRefundStatus,
    GetReservationStatus,
    ReserveInventory,
    StatusAnswer,
    SubmitPurchaseOrder,
    SubmitRefund,
    WaitLimit,
    Write,
    WriteReceived,
    request_model,
)
from fivefold.domain.authority import ApprovalStatus
from fivefold.harness.scheduler import Scheduler
from fivefold.harness.transport import Envelope, Handler, Reply
from fivefold.sim.service import Simulator

WRITES = frozenset(
    {ApiName.SUBMIT_PURCHASE_ORDER, ApiName.RESERVE_INVENTORY, ApiName.SUBMIT_REFUND}
)


Served = Callable[[ApiName, object], None]
"""Told of each answer the endpoint sends, with the call it answers."""


@dataclass(frozen=True)
class WriteDelay:
    """Hold a write that reached the destination, and commit it `delay_ms` later (F5).

    `waive_deadline` lets it commit after the commit deadline D, a contract violation
    (0005, 0006).
    """

    delay_ms: int
    waive_deadline: bool = False


@dataclass(frozen=True)
class StatusShape:
    """How to produce and send one status answer (F10).

    `as_of_vt`, `reflect_vt` and `contract_violation` go to the simulator's status call
    (`Simulator.get_order_status`), which refuses a broken promise unless a fault asks
    for it. `hold_ms` delays the answer's sending after it is produced.
    """

    hold_ms: int = 0
    as_of_vt: int | None = None
    reflect_vt: int | None = None
    contract_violation: bool = False


class FaultPoints(Protocol):
    """Decides what fires at the simulator's fault points (0006)."""

    def write_received(self, request: Envelope) -> WriteDelay | None:
        """`sim.write.received`: a write request reached the destination."""
        ...

    def status_answer(self, request: Envelope) -> StatusShape | None:
        """`sim.status.answer`: a status answer is being produced."""
        ...


def endpoint(
    simulator: Simulator,
    scheduler: Scheduler,
    *,
    poll_ms: int = 500,
    max_wait_ms: int = 60_000,
    served: Sequence[Served] = (),
    points: FaultPoints | None = None,
) -> Handler:
    """A transport handler that serves `simulator`'s API.

    Each of `served` is told of every answer, as the scripted approver needs to learn of
    queued approval requests (0002, rule 7). `points`, if given, decides the faults at
    the simulator's fault points. `max_wait_ms` is the run's longest status wait (0005).
    """
    if poll_ms <= 0:
        raise ValueError("approval status poll_ms must be positive")
    limit = WaitLimit(max_wait_ms)

    async def handle(request: Envelope) -> Reply:
        if request.api is None:
            raise ValueError(f"request {request.seq} names no API call")
        api = ApiName(request.api)
        parsed = request_model(api, request.body).model_validate(request.body, context=limit)
        answer = await respond(request, api, parsed)
        for listener in served:
            listener(api, answer)
        body = answer.model_dump(mode="json")
        return Reply(body, answer_class=str(body["answer"]) if api in WRITES else None)

    async def respond(request: Envelope, api: ApiName, parsed: BaseModel) -> BaseModel:
        method = getattr(simulator, str(api))
        caller = request.sender
        if points is not None and isinstance(
            parsed, SubmitPurchaseOrder | ReserveInventory | SubmitRefund
        ):
            delay = points.write_received(request)
            if delay is not None:
                return await commit_late(parsed, caller, delay)
        started = scheduler.now
        shape = None
        if points is not None and isinstance(
            parsed, GetOrderStatus | GetReservationStatus | GetRefundStatus
        ):
            shape = points.status_answer(request)
        if (
            isinstance(parsed, GetRefundStatus)
            and parsed.wait_ms > 0
            and (shape is None or (shape.hold_ms == 0 and not shape.contract_violation))
        ):
            return await wait_for_refund(parsed, caller, started + parsed.wait_ms, shape)
        if shape is not None:
            shaped: BaseModel = method(
                parsed,
                caller=caller,
                vt=scheduler.now,
                as_of_vt=shape.as_of_vt,
                reflect_vt=shape.reflect_vt,
                contract_violation=shape.contract_violation,
            )
            if shape.hold_ms > 0:
                await scheduler.sleep(shape.hold_ms)
            return shaped
        answer: BaseModel = method(parsed, caller=caller, vt=scheduler.now)
        if isinstance(parsed, GetApprovalStatus) and parsed.wait_ms > 0:
            deadline = scheduler.now + parsed.wait_ms
            while (
                isinstance(answer, ApprovalAnswer)
                and answer.status is ApprovalStatus.PENDING
                and scheduler.now < deadline
            ):
                await scheduler.sleep(min(poll_ms, deadline - scheduler.now))
                answer = method(parsed, caller=caller, vt=scheduler.now)
        return answer

    async def wait_for_refund(
        request: GetRefundStatus, caller: str, deadline: int, shape: StatusShape | None
    ) -> BaseModel:
        # F10 shapes the outgoing answer once. Internal polls use the same lag against
        # the current run time without consuming more answers from the fault's count.
        lag = (
            simulator.config.params.status_lag_ms
            if shape is not None and shape.as_of_vt is not None
            else 0
        )
        while True:
            now = scheduler.now
            answer = simulator.get_refund_status(
                request, caller=caller, vt=now, as_of_vt=max(0, now - lag) if lag else None
            )
            remaining = deadline - scheduler.now
            if not isinstance(answer, StatusAnswer) or answer.effects or remaining <= 0:
                return answer
            await scheduler.sleep(min(poll_ms, remaining))

    async def commit_late(write: Write, caller: str, delay: WriteDelay) -> BaseModel:
        """F5: receive the write now, and commit it `delay_ms` later.

        A write the key lookup answers on arrival (a replay, or `in_progress`), or that
        the simulator refuses, is not in flight, so its answer goes back at once.
        """
        received = simulator.receive_write(
            write, caller=caller, vt=scheduler.now, waive_deadline=delay.waive_deadline
        )
        if not isinstance(received, WriteReceived):
            return received
        await scheduler.sleep(delay.delay_ms)
        return simulator.commit_received(received.received_seq, vt=scheduler.now)

    return handle
