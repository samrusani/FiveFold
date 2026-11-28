-- Record 0026, item 4: tighten the gateway's tables.
--
-- 1. ff_gw loses DELETE on the five tables it could still delete from. The gateway never
--    deletes a row from them; its store only inserts and updates (0003). Removing the
--    privilege makes that a database rule instead of a habit.
-- 2. An attempt's answer and an escalation's resolution are write-once. Once a field of
--    either is set, no role can change it or clear it. Setting a field that is still null
--    stays allowed, and so does writing the same value again. Every other update the
--    gateway makes (action state and basis, grant state) is unchanged.
--
-- Run databases are disposable (0009), so this migration changes grants and adds triggers
-- only; it rewrites no row.
SET LOCAL search_path = pg_catalog, pg_temp;

REVOKE DELETE ON gw.action, gw.attempt, gw.escalation, gw."grant", gw.tool_call FROM ff_gw;

CREATE FUNCTION gw.keep_attempt_answer() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF (OLD.answer_class IS NOT NULL AND NEW.answer_class IS DISTINCT FROM OLD.answer_class)
       OR (OLD.answer_ref IS NOT NULL AND NEW.answer_ref IS DISTINCT FROM OLD.answer_ref)
       OR (OLD.answered_vt IS NOT NULL AND NEW.answered_vt IS DISTINCT FROM OLD.answered_vt)
    THEN
        RAISE EXCEPTION 'the answer of attempt % is set and cannot change', OLD.attempt_id;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER attempt_keeps_answer BEFORE UPDATE ON gw.attempt
    FOR EACH ROW EXECUTE FUNCTION gw.keep_attempt_answer();

CREATE FUNCTION gw.keep_escalation_resolution() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF (OLD.resolved_vt IS NOT NULL AND NEW.resolved_vt IS DISTINCT FROM OLD.resolved_vt)
       OR (OLD.resolution IS NOT NULL AND NEW.resolution IS DISTINCT FROM OLD.resolution)
       OR (OLD.effect_id IS NOT NULL AND NEW.effect_id IS DISTINCT FROM OLD.effect_id)
       OR (OLD.actor IS NOT NULL AND NEW.actor IS DISTINCT FROM OLD.actor)
    THEN
        RAISE EXCEPTION 'the resolution of escalation % is set and cannot change',
            OLD.escalation_id;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER escalation_keeps_resolution BEFORE UPDATE ON gw.escalation
    FOR EACH ROW EXECUTE FUNCTION gw.keep_escalation_resolution();
