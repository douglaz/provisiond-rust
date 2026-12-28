-- The tests' own way to state a rate. The product has no table that a rate can be written into except
-- its accepted observations, so the harness installs this input beside it after each migration. A
-- statement on `rates` accepts one observation whose verdict is that price, or none.
CREATE VIEW provisiond.fixture_rate_history AS SELECT acceptance_order AS sequence,currency,
    jsonb_build_object('currency',currency,'minor_scale',minor_scale,'rate_num',rate_num,'rate_den',rate_den,
        'haircut_bps',haircut_bps,'source',source) AS value,
    window_rate_num IS NOT NULL AS available,observed_at,accepted_at,staleness_bound_seconds
FROM provisiond.rate_observations;
CREATE FUNCTION provisiond.accept_fixture_rate() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog AS $$
DECLARE previous_order bigint; previous_time timestamptz; accepted timestamptz;
BEGIN
    -- The engine's own key and rules: one order for each currency, and time never moves back.
    PERFORM pg_advisory_xact_lock(1347572820,hashtext(NEW.currency));
    SELECT max(acceptance_order),max(accepted_at) INTO previous_order,previous_time
    FROM provisiond.rate_observations WHERE currency=NEW.currency;
    accepted=greatest(COALESCE(NEW.accepted_at,clock_timestamp()),previous_time);
    INSERT INTO provisiond.rate_observations(currency,acceptance_order,observed_at,accepted_at,
        staleness_bound_seconds,rate_num,rate_den,source,haircut_bps,minor_scale,rounding_version,
        window_rate_num,window_rate_den)
    SELECT NEW.currency,COALESCE(previous_order,0)+1,COALESCE(NEW.observed_at,accepted),accepted,
        COALESCE(NEW.staleness_bound_seconds,3600),p.num,p.den,NEW.value->>'source',
        (NEW.value->>'haircut_bps')::bigint,(NEW.value->>'minor_scale')::bigint,'ceil-v1',
        CASE WHEN NEW.available THEN p.num END,CASE WHEN NEW.available THEN p.den END
    FROM (SELECT (NEW.value->>'rate_num')::bigint AS num,(NEW.value->>'rate_den')::bigint AS den) p;
    RETURN NEW;
END $$;
CREATE TRIGGER accepted INSTEAD OF INSERT ON provisiond.fixture_rate_history
    FOR EACH ROW EXECUTE FUNCTION provisiond.accept_fixture_rate();
CREATE TABLE provisiond.rates(currency text PRIMARY KEY,value jsonb NOT NULL,available boolean NOT NULL);
-- After an upgrade: the rate that the last retained observation left in force.
INSERT INTO provisiond.rates SELECT DISTINCT ON (currency) currency,value,available
    FROM provisiond.fixture_rate_history ORDER BY currency,sequence DESC;
CREATE FUNCTION provisiond.state_fixture_rate() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog AS $$ BEGIN
    IF TG_OP='DELETE' THEN
        INSERT INTO provisiond.fixture_rate_history(currency,value,available) VALUES(OLD.currency,OLD.value,false);
    ELSE
        INSERT INTO provisiond.fixture_rate_history(currency,value,available) VALUES(NEW.currency,NEW.value,NEW.available);
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER stated AFTER INSERT OR UPDATE OR DELETE ON provisiond.rates
    FOR EACH ROW EXECUTE FUNCTION provisiond.state_fixture_rate();
-- What a test itself writes into the money tables, so that the replay of the books (oracle.py) never
-- takes it for the product's. The components write as `app`.
CREATE TABLE provisiond.fixture_writes(sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL,old jsonb,new jsonb);
CREATE FUNCTION provisiond.note_fixture_write() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog AS $$ BEGIN
    INSERT INTO provisiond.fixture_writes(kind,old,new)
        VALUES(TG_TABLE_NAME,CASE WHEN TG_OP='UPDATE' THEN to_jsonb(OLD) END,to_jsonb(NEW));
    RETURN NULL;
END $$;
DO $$ DECLARE name text; BEGIN
    FOREACH name IN ARRAY ARRAY['ledger_entries','commitments','meter_totals','machines','operator_deficiencies','episodes'] LOOP
        EXECUTE format('CREATE TRIGGER noted AFTER INSERT OR UPDATE ON provisiond.%I
            FOR EACH ROW WHEN (current_user<>''app'') EXECUTE FUNCTION provisiond.note_fixture_write()',name);
        -- Some fixtures switch ordinary triggers off for their own write.
        EXECUTE format('ALTER TABLE provisiond.%I ENABLE ALWAYS TRIGGER noted',name);
    END LOOP;
END $$;
CREATE TRIGGER noted AFTER UPDATE OF admitted_sats ON provisiond.operations
    FOR EACH ROW WHEN (current_user<>'app') EXECUTE FUNCTION provisiond.note_fixture_write();
-- Rows that were there before: a fixture's copy of an older release's history.
INSERT INTO provisiond.fixture_writes(kind) SELECT 'inherited' WHERE EXISTS(SELECT FROM provisiond.commitments);
