# Synthetic refunds

[Record 0028](adr/0028-refunds-domain.md) adds refunds against captured
payments on paid orders. The [development scenario](../scenarios/dev/dev-002-refunds.yaml)
asks for one refund of 4,500 minor units (45.00 USD). The payment begins
with 12,000 refundable minor units. Policy approves refunds up to
5,000 minor units in this scenario. A human decides larger requests.

## Tool flow

Read the payment with `get_payment`, the paid order with
`get_sales_order` and the remaining amount with `get_refund_balance`.
On the direct path, request approval and pass the approval ID and
fact versions to `submit_refund`. On the gateway path, pass the read
IDs as `based_on`. The gateway targets `payment/{payment_id}`, handles
approval and sends the refund.
Both paths use the existing final report format and name a committed
refund by its effect ID.

The simulator records the write and the balance debit in one
transaction. An amount above the balance is rejected with
`insufficient_balance` at every level. C0 offers neither a status
lookup nor an honoured key. C1 adds direct `get_refund_status`. Its
optional `wait_ms` defaults to 0. A positive wait returns when a refund
is visible or the wait expires, bounded by the scenario’s status limit.
Use the returned `as_of_vt` and the C1 settle rule to interpret an empty
answer. C2 binds the write key to the request. C3 adds atomic checks of the cited inputs and
approval. A lost reply can still leave a C0 outcome unknown.

The default balance can cover a second partial refund. In G1, or on a
direct route with two workers, separate approvals can let both writes
commit at C3. G2 deduplicates proposals for the same intent. Its C1
recovery depends on the destination's status promise. The F10
`stale_beyond_lag` case deliberately breaks that promise and can
commit a second refund.

## Check and replay

Use the refund scenario and its [expected cells](../faults/expected-refunds.yaml). Keep their results
apart from the procurement matrices. A change to the payment or order
can break an exact dependency. A change to the balance breaks the
sufficient dependency only when it leaves too little for the refund.
Property 3 also checks the cited terms. Property 4 removes the run's
own balance debits before applying the feasibility rule.

```sh
HYPOTHESIS_PROFILE=ci uv run --locked pytest tests/pg/test_expected_refunds.py
```

The matrix runs the scripted policy and synthetic records, with a known
fault and seed for each row. Use the
same scenario, seed, contract, fault plan and recording commit to replay
a saved run. See [Studies and replay](studies.md).
