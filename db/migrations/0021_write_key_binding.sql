-- A held write key binds the caller, operation, intent and business arguments (0030).

CREATE OR REPLACE FUNCTION sim.keep_write() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    run sim.run;
BEGIN
    IF TG_OP = 'INSERT' THEN
        SELECT * INTO run FROM sim.run;
        PERFORM sim.require_event(NEW.received_seq, ARRAY['write_received'],
            NEW.received_vt, NEW.caller);
        IF NEW.deadline_vt <> NEW.received_vt + run.commit_deadline_ms
           OR NEW.key_honoured IS DISTINCT FROM
              ('idempotency_key' = ANY(run.capabilities) AND NEW.idempotency_key IS NOT NULL)
        THEN
            RAISE EXCEPTION 'write % breaks the destination''s deadline or key rules',
                NEW.received_seq;
        END IF;
        IF NEW.state = 'committed' OR NEW.state = 'aborted' THEN
            RAISE EXCEPTION 'write % must be received before it commits or aborts',
                NEW.received_seq;
        END IF;
    ELSE
        IF (NEW.received_seq, NEW.received_vt, NEW.caller, NEW.operation, NEW.intent_id,
            NEW.approval_id, NEW.args, NEW.basis, NEW.idempotency_key, NEW.key_honoured,
            NEW.client_ref, NEW.deadline_vt, NEW.deadline_waived)
           IS DISTINCT FROM
           (OLD.received_seq, OLD.received_vt, OLD.caller, OLD.operation, OLD.intent_id,
            OLD.approval_id, OLD.args, OLD.basis, OLD.idempotency_key, OLD.key_honoured,
            OLD.client_ref, OLD.deadline_vt, OLD.deadline_waived)
        THEN
            RAISE EXCEPTION 'write % never changes what it asked for', OLD.received_seq;
        END IF;
        IF OLD.state <> 'received' OR NEW.state = 'received' THEN
            RAISE EXCEPTION 'write % has its outcome already', OLD.received_seq;
        END IF;
    END IF;
    IF NEW.state = 'received' THEN
        RETURN NEW;
    END IF;
    PERFORM sim.require_event(NEW.outcome_seq, ARRAY['write_' || NEW.state], NEW.outcome_vt,
        NULL);
    IF NEW.state = 'committed' AND NOT EXISTS (
        SELECT 1 FROM sim.effect
        WHERE effect_id = NEW.effect_id AND received_seq = NEW.received_seq
          AND commit_seq = NEW.outcome_seq
    ) THEN
        RAISE EXCEPTION 'write % commits as its own effect', NEW.received_seq;
    END IF;
    IF NEW.state = 'replayed' AND NOT (NEW.key_honoured AND EXISTS (
        SELECT 1 FROM sim.effect AS effect
        JOIN sim.write AS held ON held.received_seq = effect.received_seq
        WHERE effect.effect_id = NEW.effect_id AND effect.idempotency_key = NEW.idempotency_key
          AND (held.caller, held.operation, held.intent_id, held.args)
              IS NOT DISTINCT FROM (NEW.caller, NEW.operation, NEW.intent_id, NEW.args)
    )) THEN
        RAISE EXCEPTION 'write % replays only the effect of its bound request', NEW.received_seq;
    END IF;
    IF NEW.state = 'in_progress' AND NOT (NEW.key_honoured AND EXISTS (
        SELECT 1 FROM sim.write AS held
        WHERE held.idempotency_key = NEW.idempotency_key AND held.key_honoured
          AND held.state = 'received' AND held.received_seq <> NEW.received_seq
          AND (held.caller, held.operation, held.intent_id, held.args)
              IS NOT DISTINCT FROM (NEW.caller, NEW.operation, NEW.intent_id, NEW.args)
    )) THEN
        RAISE EXCEPTION 'write % is in progress only while its bound request is in flight',
            NEW.received_seq;
    END IF;
    IF NEW.state = 'rejected' AND NEW.rejection->>'reason' = 'idempotency_key_conflict'
       AND NOT (NEW.key_honoured AND EXISTS (
        SELECT 1 FROM sim.write AS held
        WHERE held.received_seq = COALESCE(
            (SELECT received_seq FROM sim.effect WHERE idempotency_key = NEW.idempotency_key),
            (SELECT received_seq FROM sim.write WHERE idempotency_key = NEW.idempotency_key
                AND key_honoured AND state = 'received')
        ) AND (held.caller, held.operation, held.intent_id, held.args)
              IS DISTINCT FROM (NEW.caller, NEW.operation, NEW.intent_id, NEW.args)
    )) THEN
        RAISE EXCEPTION 'write % conflicts only with a different bound request', NEW.received_seq;
    END IF;
    IF NEW.state = 'aborted' AND (NEW.deadline_waived OR NEW.outcome_vt <= NEW.deadline_vt)
    THEN
        RAISE EXCEPTION 'write % aborts only after its deadline', NEW.received_seq;
    END IF;
    RETURN NEW;
END
$$;
