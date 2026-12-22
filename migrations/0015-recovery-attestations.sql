-- STO-56: retain establishment snapshots and allow only the schema owner to
-- append attestations to open incidents from before snapshots were recorded.
CREATE FUNCTION provisiond.guard_recovery_attestations() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE
    attestation_key CONSTANT text := 'legacy_termination_evidence';
    prior jsonb;
    proposed jsonb := COALESCE(NEW.history_evidence->attestation_key, '{}'::jsonb);
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.history_evidence ? attestation_key THEN
            RAISE EXCEPTION 'attestations require an existing recovery incident';
        END IF;
        RETURN NEW;
    END IF;

    IF NEW.history_evidence->'terminated_at_establishment' IS DISTINCT FROM
       OLD.history_evidence->'terminated_at_establishment' THEN
        RAISE EXCEPTION 'the establishment termination snapshot is immutable';
    END IF;
    prior := COALESCE(OLD.history_evidence->attestation_key, '{}'::jsonb);
    IF proposed = prior THEN
        IF prior <> '{}'::jsonb AND NEW.id <> OLD.id THEN
            RAISE EXCEPTION 'attestations belong to the original recovery incident';
        END IF;
        RETURN NEW;
    END IF;

    IF current_user <> (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname=TG_TABLE_SCHEMA) THEN
        RAISE EXCEPTION 'only the schema owner can record a recovery attestation'
            USING ERRCODE='insufficient_privilege';
    END IF;
    IF OLD.closed_at IS NOT NULL OR OLD.legacy OR OLD.history_evidence ? 'terminated_at_establishment' THEN
        RAISE EXCEPTION 'attestations require an open recovery incident without an establishment snapshot';
    END IF;
    IF NEW.history_evidence-attestation_key IS DISTINCT FROM OLD.history_evidence-attestation_key
       OR to_jsonb(NEW)-'history_evidence' IS DISTINCT FROM to_jsonb(OLD)-'history_evidence' THEN
        RAISE EXCEPTION 'recording an attestation cannot change other incident evidence';
    END IF;
    IF jsonb_typeof(proposed) <> 'object' OR NOT (proposed @> prior) THEN
        RAISE EXCEPTION 'recovery attestations are immutable';
    END IF;
    IF EXISTS (
        SELECT FROM jsonb_each(proposed) AS entry
        WHERE jsonb_typeof(entry.value) <> 'string' OR btrim(entry.value #>> '{}') = ''
    ) THEN
        RAISE EXCEPTION 'recovery attestations require nonblank references';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER recovery_attestations_guarded BEFORE INSERT OR UPDATE ON provisiond.recovery_incidents
FOR EACH ROW EXECUTE FUNCTION provisiond.guard_recovery_attestations();

-- STO-56: no earlier release recorded attestations. Check under the trigger's
-- table lock so a write cannot slip between validation and guard installation.
DO $$
DECLARE
    incident uuid;
BEGIN
    SELECT id INTO incident FROM provisiond.recovery_incidents
    WHERE history_evidence ? 'legacy_termination_evidence'
    LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'inspect preexisting legacy_termination_evidence on recovery incident %', incident;
    END IF;
END $$;
