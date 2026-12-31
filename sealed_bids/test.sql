-- Every check runs as a real role against a real Postgres. Any failure stops the run.
\set ON_ERROR_STOP on
\set QUIET on

CREATE FUNCTION pg_temp.sees(who text, expected int, what text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE n int;
BEGIN
    PERFORM set_config('app.current_user_id', who, true);
    SELECT count(*) INTO n FROM bids;
    ASSERT n = expected, format('%s: expected %s rows, saw %s', what, expected, n);
    RAISE NOTICE 'ok  %', what;
END $$;

CREATE FUNCTION pg_temp.refused(who text, statement text, what text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM set_config('app.current_user_id', who, true);
    BEGIN
        EXECUTE statement;
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE NOTICE 'ok  %', what;
        RETURN;
    END;
    RAISE EXCEPTION '%: the statement was allowed', what;
END $$;

\set owner '00000000-0000-0000-0000-00000000000a'
\set ann   '00000000-0000-0000-0000-00000000000b'
\set bob   '00000000-0000-0000-0000-00000000000c'
\set cam   '00000000-0000-0000-0000-00000000000d'
\set job   '10000000-0000-0000-0000-000000000001'
\set other '10000000-0000-0000-0000-000000000003'

SET ROLE app_owner;
INSERT INTO projects VALUES
    (:'job', :'owner', 'open', now() + interval '1 day'),
    (:'other', :'owner', 'open', now() + interval '1 day');

SET ROLE app_user;
BEGIN; SELECT set_config('app.current_user_id', :'ann', true) \g /dev/null
INSERT INTO bids (project_id, bidder_id, amount_cents) VALUES (:'job', :'ann', 1250000); COMMIT;
BEGIN; SELECT set_config('app.current_user_id', :'bob', true) \g /dev/null
INSERT INTO bids (project_id, bidder_id, amount_cents) VALUES
    (:'job', :'bob', 1190000), (:'other', :'bob', 900000); COMMIT;

\o /dev/null
-- Before the reveal
SELECT pg_temp.sees(:'ann', 1, 'a bidder sees only their own bid');
SELECT pg_temp.sees(:'owner', 0, 'the project owner sees nothing before the reveal');
SELECT pg_temp.sees('', 0, 'a pooled connection with no user sees nothing, without an error');
SELECT pg_temp.refused(:'ann', format('INSERT INTO bids (project_id, bidder_id, amount_cents) VALUES (%L, %L, 1)', :'job', gen_random_uuid()), 'nobody can bid as someone else');
SELECT pg_temp.refused(:'cam', format('INSERT INTO bids (project_id, bidder_id, amount_cents, submitted_at) VALUES (%L, %L, 1, now() - interval ''1 day'')', :'job', :'cam'), 'a bid cannot be backdated');
SELECT pg_temp.refused(:'ann', 'UPDATE bids SET amount_cents = 1', 'a submitted bid cannot be changed');
SELECT pg_temp.refused(:'owner', 'UPDATE projects SET reveal_at = now()', 'the owner cannot move the reveal date');

SET ROLE app_owner;
SELECT pg_temp.sees('', 0, 'even the role that owns the table sees nothing');

-- Status flipped too early
UPDATE projects SET status = 'revealed' WHERE id = :'job';
SET ROLE app_user;
SELECT pg_temp.sees(:'owner', 0, 'an early status change does not open the bids');
SELECT pg_temp.refused(:'cam', format('INSERT INTO bids (project_id, bidder_id, amount_cents) VALUES (%L, %L, 1)', :'job', :'cam'), 'no bids once the status is not open');

-- Deadline passes inside a transaction that was opened before it
SET ROLE app_owner;
UPDATE projects SET status = 'open', reveal_at = clock_timestamp() + interval '0.2 seconds' WHERE id = :'job';
SET ROLE app_user;
BEGIN; SELECT pg_sleep(0.3);
SELECT pg_temp.refused(:'cam', format('INSERT INTO bids (project_id, bidder_id, amount_cents) VALUES (%L, %L, 1)', :'job', :'cam'), 'no bids after the deadline, even from a transaction opened before it'); COMMIT;

-- Deadline passed on a cancelled project
SET ROLE app_owner;
UPDATE projects SET status = 'cancelled', reveal_at = now() - interval '1 minute' WHERE id = :'job';
SET ROLE app_user;
SELECT pg_temp.sees(:'owner', 0, 'a cancelled project never opens');

-- The real reveal
SET ROLE app_owner;
UPDATE projects SET status = 'revealed' WHERE id = :'job';
SET ROLE app_user;
SELECT pg_temp.sees(:'owner', 2, 'the reveal opens every bid on that project and none on the others');
SELECT pg_temp.sees(:'ann', 1, 'after the reveal a bidder still sees only their own');
SELECT pg_temp.refused(:'cam', format('INSERT INTO bids (project_id, bidder_id, amount_cents) VALUES (%L, %L, 1)', :'job', :'cam'), 'no bids after the reveal');
