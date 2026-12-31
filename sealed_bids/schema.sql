-- Sealed bids: nobody but the bidder can read a price until the reveal.
-- The rule lives in the database, so a query that forgets to filter leaks nothing.
-- Load this as the role that owns the tables. The app connects as app_user
-- and sets app.current_user_id with SET LOCAL at the start of each transaction.

-- NULLIF matters: after a transaction that used SET LOCAL, the setting reads as
-- '' on a pooled connection, and ''::uuid would raise an error.
CREATE FUNCTION current_user_id() RETURNS uuid
    LANGUAGE sql STABLE
    RETURN NULLIF(current_setting('app.current_user_id', true), '')::uuid;

CREATE TABLE projects (
    id         uuid PRIMARY KEY,
    owner_id   uuid NOT NULL,
    status     text NOT NULL CHECK (status IN ('open', 'revealed', 'cancelled')),
    reveal_at  timestamptz NOT NULL
);

CREATE TABLE bids (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id    uuid NOT NULL REFERENCES projects (id) ON DELETE RESTRICT,
    bidder_id     uuid NOT NULL,
    amount_cents  bigint NOT NULL CHECK (amount_cents BETWEEN 1 AND 100000000),
    submitted_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, bidder_id)
);

ALTER TABLE bids ENABLE ROW LEVEL SECURITY;
-- Without FORCE, the role that owns the table skips every policy below.
ALTER TABLE bids FORCE ROW LEVEL SECURITY;

CREATE POLICY bidder_reads_own ON bids FOR SELECT
    USING (bidder_id = current_user_id());

-- Both conditions are needed. A status flipped early must not open the bids,
-- and neither must a clock that passes the deadline on a cancelled project.
CREATE POLICY owner_reads_after_reveal ON bids FOR SELECT
    USING (EXISTS (
        SELECT 1 FROM projects p
        WHERE p.id = bids.project_id
          AND p.owner_id = current_user_id()
          AND p.status = 'revealed'
          AND p.reveal_at <= now()
    ));

-- clock_timestamp() is the real time. now() is frozen when a transaction starts,
-- so a transaction opened before the deadline could still bid after it.
CREATE POLICY bidder_submits_while_open ON bids FOR INSERT
    WITH CHECK (
        bidder_id = current_user_id()
        AND EXISTS (
            SELECT 1 FROM projects p
            WHERE p.id = bids.project_id
              AND p.status = 'open'
              AND p.reveal_at > clock_timestamp()
        )
    );

-- No UPDATE or DELETE on bids, and no write on projects: an owner who could move
-- reveal_at could open the bids early. submitted_at is left out of the INSERT
-- grant so nobody can backdate a bid.
GRANT SELECT ON projects TO app_user;
GRANT SELECT, INSERT (project_id, bidder_id, amount_cents) ON bids TO app_user;
