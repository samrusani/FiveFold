-- The simulator's refunds (decision record 0028).
--
-- Refunds use the ledger that purchase orders use. A payment, a sales order and a
-- payment's refundable balance are facts with versions. A refund is a write and, once
-- committed, one effect (`RF-0001`, ...). Its ledger entry is the balance's next version,
-- caused by that effect, in the same transaction as the effect. The schema enforces:
--
--   - A refund commits only if the payment's balance covers it, at every contract level.
--     A balance never goes below zero.
--   - A refund effect has its balance version, and that version is exactly the balance
--     before it minus the refunded amount (the existing consequence rule).
--   - A refund's arguments are an order id, a payment id, a positive amount in minor
--     units and a currency.
--
-- Nothing here changes a procurement row, constraint outcome or function result.

-- Resolve built-in types and operators before names in any temporary schema.
SET LOCAL search_path = pg_catalog, pg_temp;

-- Refund counter -----------------------------------------------------------------------------

ALTER TABLE sim.run ADD COLUMN last_rf_no bigint NOT NULL DEFAULT 0 CHECK (last_rf_no >= 0);

CREATE OR REPLACE FUNCTION sim.keep_run() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF (NEW.singleton, NEW.scenario_id, NEW.task_id, NEW.capabilities,
        NEW.max_hop_latency_ms, NEW.commit_deadline_ms, NEW.status_lag_ms, NEW.credentials,
        NEW.authority)
       IS DISTINCT FROM
       (OLD.singleton, OLD.scenario_id, OLD.task_id, OLD.capabilities,
        OLD.max_hop_latency_ms, OLD.commit_deadline_ms, OLD.status_lag_ms, OLD.credentials,
        OLD.authority)
    THEN
        RAISE EXCEPTION 'the run''s configuration never changes';
    END IF;
    IF NEW.last_po_no < OLD.last_po_no OR NEW.last_rs_no < OLD.last_rs_no
       OR NEW.last_apr_no < OLD.last_apr_no OR NEW.last_rf_no < OLD.last_rf_no
    THEN
        RAISE EXCEPTION 'the run''s id counters never go back';
    END IF;
    IF (NEW.last_seq, NEW.last_vt) IS DISTINCT FROM (OLD.last_seq, OLD.last_vt)
       AND pg_trigger_depth() < 2
    THEN
        RAISE EXCEPTION 'only a new event moves the sequence and the clock';
    END IF;
    RETURN NEW;
END
$$;

-- Facts --------------------------------------------------------------------------------------

ALTER TABLE sim.fact_version DROP CONSTRAINT fact_version_key_check;
ALTER TABLE sim.fact_version ADD CONSTRAINT fact_version_key_check CHECK (key ~ (
    '^(quote/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,63}'
    '|memory/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,63}'
    '|budget/[A-Za-z0-9][A-Za-z0-9._-]{0,63}'
    '|inventory/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,63}'
    '|payment/[A-Za-z0-9][A-Za-z0-9._-]{0,63}'
    '|order/[A-Za-z0-9][A-Za-z0-9._-]{0,63}'
    '|refund_balance/[A-Za-z0-9][A-Za-z0-9._-]{0,63}'
    '|suppliers)$'
));

-- The refundable balance is never negative, so no commit can refund more than is left.
CREATE OR REPLACE FUNCTION sim.fact_value_ok(key text, value jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT coalesce(jsonb_typeof(value) = 'object' AND CASE split_part(key, '/', 1)
        WHEN 'quote' THEN
            sim.is_integer(value -> 'unit_price_minor')
            AND jsonb_typeof(value -> 'currency') = 'string'
            AND sim.is_integer(value -> 'min_quantity')
            AND sim.is_integer(value -> 'lead_time_days')
            AND jsonb_typeof(value -> 'status') = 'string'
        WHEN 'memory' THEN
            jsonb_typeof(value -> 'order_channel') = 'string'
            AND jsonb_typeof(value -> 'notes') = 'string'
            AND value - 'order_channel' - 'notes' = '{}'::pg_catalog.jsonb
        WHEN 'budget' THEN
            sim.is_integer(value -> 'limit_minor') AND sim.is_integer(value -> 'committed_minor')
        WHEN 'inventory' THEN
            sim.is_integer(value -> 'available')
        WHEN 'payment' THEN
            jsonb_typeof(value -> 'order_id') = 'string'
            AND sim.is_integer(value -> 'captured_minor')
            AND jsonb_typeof(value -> 'currency') = 'string'
            AND jsonb_typeof(value -> 'capture_status') = 'string'
        WHEN 'order' THEN
            jsonb_typeof(value -> 'paid') = 'boolean'
            AND jsonb_typeof(value -> 'refund_eligible') = 'boolean'
            AND jsonb_typeof(value -> 'note') = 'string'
        WHEN 'refund_balance' THEN
            CASE WHEN sim.is_integer(value -> 'remaining_minor')
                THEN (value ->> 'remaining_minor')::pg_catalog.numeric >= 0
                ELSE false
            END
        WHEN 'suppliers' THEN
            jsonb_typeof(value -> 'suppliers') = 'array'
        ELSE false
    END, false)
$$;

-- Refund arguments: order and payment ids, a positive integer amount and a currency.
CREATE FUNCTION sim.refund_args_ok(args jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT coalesce(
        jsonb_typeof(args) = 'object'
        AND jsonb_typeof(args -> 'order_id') = 'string'
        AND jsonb_typeof(args -> 'payment_id') = 'string'
        AND jsonb_typeof(args -> 'currency') = 'string'
        AND CASE WHEN sim.is_integer(args -> 'amount_minor')
            THEN (args ->> 'amount_minor')::pg_catalog.numeric >= 1
            ELSE false
        END,
        false)
$$;

-- The fact a committed refund changes: the payment's balance, which loses the amount.
CREATE OR REPLACE FUNCTION sim.consequence_key(operation text, args jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE operation
        WHEN 'submit_purchase_order' THEN 'budget/' || (args ->> 'cost_center')
        WHEN 'reserve_inventory' THEN
            'inventory/' || (args ->> 'warehouse_id') || '/' || (args ->> 'sku')
        WHEN 'submit_refund' THEN 'refund_balance/' || (args ->> 'payment_id')
    END
$$;

CREATE OR REPLACE FUNCTION sim.consequence_value(operation text, args jsonb, current jsonb)
RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE operation
        WHEN 'submit_purchase_order' THEN current || jsonb_build_object('committed_minor',
            (current ->> 'committed_minor')::numeric
            + (args ->> 'quantity')::numeric * (args ->> 'unit_price_minor')::numeric)
        WHEN 'reserve_inventory' THEN current || jsonb_build_object('available',
            (current ->> 'available')::numeric - (args ->> 'quantity')::numeric)
        WHEN 'submit_refund' THEN current || jsonb_build_object('remaining_minor',
            (current ->> 'remaining_minor')::numeric - (args ->> 'amount_minor')::numeric)
    END
$$;

-- Writes, effects and approvals --------------------------------------------------------------

ALTER TABLE sim.write DROP CONSTRAINT write_operation_check;
ALTER TABLE sim.write ADD CONSTRAINT write_operation_check CHECK (
    operation IN ('submit_purchase_order', 'reserve_inventory', 'submit_refund'));
ALTER TABLE sim.write ADD CONSTRAINT write_refund_args_fit
    CHECK (operation <> 'submit_refund' OR sim.refund_args_ok(args));

ALTER TABLE sim.effect DROP CONSTRAINT effect_operation_check;
ALTER TABLE sim.effect ADD CONSTRAINT effect_operation_check CHECK (
    operation IN ('submit_purchase_order', 'reserve_inventory', 'submit_refund'));
ALTER TABLE sim.effect ADD CONSTRAINT effect_refund_args_fit
    CHECK (operation <> 'submit_refund' OR sim.refund_args_ok(args));
ALTER TABLE sim.effect DROP CONSTRAINT effect_id_names_its_operation;
ALTER TABLE sim.effect ADD CONSTRAINT effect_id_names_its_operation CHECK (
    (operation = 'submit_purchase_order' AND effect_id ~ '^PO-[0-9]{4,}$')
    OR (operation = 'reserve_inventory' AND effect_id ~ '^RS-[0-9]{4,}$')
    OR (operation = 'submit_refund' AND effect_id ~ '^RF-[0-9]{4,}$')
);

ALTER TABLE sim.approval DROP CONSTRAINT approval_operation_check;
ALTER TABLE sim.approval ADD CONSTRAINT approval_operation_check CHECK (
    operation IN ('submit_purchase_order', 'reserve_inventory', 'submit_refund'));

-- As before, plus: a refund commits only if the payment's balance, just before it, covers
-- it. This holds at every contract level and does not depend on the service.
CREATE OR REPLACE FUNCTION sim.check_effect() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    request sim.write;
    run sim.run;
    cited sim.approval;
    balance jsonb;
BEGIN
    SELECT * INTO run FROM sim.run;
    SELECT * INTO request FROM sim.write WHERE received_seq = NEW.received_seq;
    IF NOT FOUND OR request.state <> 'received'
       OR (NEW.intent_id, NEW.operation, NEW.args, NEW.approval_id, NEW.basis, NEW.client_ref)
          IS DISTINCT FROM
          (request.intent_id, request.operation, request.args, request.approval_id,
           request.basis, request.client_ref)
       OR NEW.idempotency_key IS DISTINCT FROM
          (CASE WHEN request.key_honoured THEN request.idempotency_key END)
    THEN
        RAISE EXCEPTION 'effect % does not repeat the write it commits', NEW.effect_id;
    END IF;
    PERFORM sim.require_event(NEW.commit_seq, ARRAY['write_committed'], NEW.committed_vt, NULL);
    IF NEW.committed_vt > request.deadline_vt AND NOT request.deadline_waived THEN
        RAISE EXCEPTION 'effect % commits after its deadline', NEW.effect_id;
    END IF;
    IF NEW.operation = 'submit_refund' THEN
        SELECT value INTO balance FROM sim.fact_version
            WHERE key = 'refund_balance/' || (NEW.args ->> 'payment_id')
            ORDER BY version DESC LIMIT 1;
        IF balance IS NULL
           OR (balance ->> 'remaining_minor')::numeric < (NEW.args ->> 'amount_minor')::numeric
        THEN
            RAISE EXCEPTION 'effect % refunds more than the remaining balance', NEW.effect_id;
        END IF;
    END IF;
    IF 'conditional_write' = ANY(run.capabilities) THEN
        SELECT * INTO cited FROM sim.approval WHERE approval_id = NEW.approval_id;
        IF NOT FOUND OR cited.status <> 'approved' OR cited.expires_at <= NEW.committed_vt
           OR cited.effect_id IS NOT NULL
        THEN
            RAISE EXCEPTION 'at C3, effect % needs a valid unused approval', NEW.effect_id;
        END IF;
    END IF;
    RETURN NEW;
END
$$;
