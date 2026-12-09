"""Versioned database schema.

Each migration runs once, in order, recorded in schema_migrations. They run:
  * in the Argo CD "Sync" hook Job servicedesk-db-migrate (deploy/app/base/migrate-job.yaml),
    BEFORE the new pods start: the new code never meets an old schema;
  * again (no-op) when a process starts, so a laptop or a test needs nothing else.
A PostgreSQL advisory lock makes concurrent runs (several pods starting at the
same time) safe: the second one waits, then finds nothing to do.

Rule for production: a migration must stay compatible with the PREVIOUS
version of the code (add columns / tables, never rename or drop in the same
release), because old pods keep running during a rolling update.

Usage: python migrations.py          (applies what is missing)
       python migrations.py --status (prints the current version)
"""

import sys

import common

LOCK_ID = 7_342_001  # any constant, shared by every process of the application

MIGRATIONS: list[tuple[int, str, list[str]]] = [
    (1, "tickets, users, groups, SLA policies", [
        """CREATE TABLE support_groups (
               id SERIAL PRIMARY KEY,
               name TEXT NOT NULL UNIQUE,
               email TEXT NOT NULL,
               lead_id INTEGER)""",
        """CREATE TABLE users (
               id SERIAL PRIMARY KEY,
               username TEXT NOT NULL UNIQUE,
               email TEXT NOT NULL,
               display_name TEXT NOT NULL,
               role TEXT NOT NULL DEFAULT 'requester' CHECK (role IN ('requester', 'agent', 'manager')),
               group_id INTEGER REFERENCES support_groups(id),
               created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               last_seen_at TIMESTAMPTZ)""",
        "ALTER TABLE support_groups ADD FOREIGN KEY (lead_id) REFERENCES users(id)",
        """CREATE TABLE categories (
               name TEXT PRIMARY KEY,
               group_id INTEGER NOT NULL REFERENCES support_groups(id))""",
        """CREATE TABLE sla_policies (
               priority TEXT PRIMARY KEY CHECK (priority IN ('P1', 'P2', 'P3', 'P4')),
               response_minutes INTEGER NOT NULL CHECK (response_minutes > 0),
               resolution_minutes INTEGER NOT NULL CHECK (resolution_minutes > 0),
               calendar TEXT NOT NULL CHECK (calendar IN ('24x7', 'business')),
               warn_ratio NUMERIC(3, 2) NOT NULL DEFAULT 0.75 CHECK (warn_ratio > 0 AND warn_ratio < 1),
               updated_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
        """CREATE TABLE tickets (
               id BIGSERIAL PRIMARY KEY,
               ref TEXT GENERATED ALWAYS AS ('INC-' || lpad(id::text, 6, '0')) STORED UNIQUE,
               title TEXT NOT NULL CHECK (length(title) BETWEEN 3 AND 200),
               description TEXT NOT NULL,
               category TEXT NOT NULL REFERENCES categories(name),
               impact SMALLINT NOT NULL CHECK (impact BETWEEN 1 AND 3),
               urgency SMALLINT NOT NULL CHECK (urgency BETWEEN 1 AND 3),
               priority TEXT NOT NULL REFERENCES sla_policies(priority),
               status TEXT NOT NULL,
               requester_id INTEGER NOT NULL REFERENCES users(id),
               assignee_id INTEGER REFERENCES users(id),
               group_id INTEGER NOT NULL REFERENCES support_groups(id),
               created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               -- SLA
               response_due TIMESTAMPTZ NOT NULL,
               resolution_due TIMESTAMPTZ NOT NULL,
               first_response_at TIMESTAMPTZ,
               resolved_at TIMESTAMPTZ,
               closed_at TIMESTAMPTZ,
               paused_at TIMESTAMPTZ,                       -- waiting_on_customer since
               paused_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
               response_breached BOOLEAN NOT NULL DEFAULT false,
               resolution_breached BOOLEAN NOT NULL DEFAULT false,
               escalation_level SMALLINT NOT NULL DEFAULT 0,
               reminders_sent SMALLINT NOT NULL DEFAULT 0,
               reopen_count SMALLINT NOT NULL DEFAULT 0,
               resolution_note TEXT)""",
        "CREATE INDEX tickets_open_idx ON tickets (status) WHERE status NOT IN ('closed', 'cancelled')",
        "CREATE INDEX tickets_requester_idx ON tickets (requester_id, created_at DESC)",
        "CREATE INDEX tickets_assignee_idx ON tickets (assignee_id) WHERE assignee_id IS NOT NULL",
        "CREATE INDEX tickets_resolved_idx ON tickets (resolved_at) WHERE resolved_at IS NOT NULL",
        """CREATE TABLE comments (
               id BIGSERIAL PRIMARY KEY,
               ticket_id BIGINT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
               author_id INTEGER REFERENCES users(id),     -- NULL = the system
               body TEXT NOT NULL,
               public BOOLEAN NOT NULL DEFAULT true,       -- false = internal note, never shown to the requester
               created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
        "CREATE INDEX comments_ticket_idx ON comments (ticket_id, created_at)",
        # Audit trail: every change of a ticket, who, when. Never updated, never deleted.
        """CREATE TABLE ticket_events (
               id BIGSERIAL PRIMARY KEY,
               ticket_id BIGINT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
               actor_id INTEGER REFERENCES users(id),      -- NULL = the SLA engine
               type TEXT NOT NULL,
               data JSONB NOT NULL DEFAULT '{}',
               created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
        "CREATE INDEX ticket_events_ticket_idx ON ticket_events (ticket_id, created_at)",
        """CREATE TABLE attachments (
               id UUID PRIMARY KEY,
               ticket_id BIGINT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
               filename TEXT NOT NULL,
               content_type TEXT NOT NULL,
               size_bytes BIGINT NOT NULL,
               s3_key TEXT NOT NULL,
               uploaded_by INTEGER NOT NULL REFERENCES users(id),
               created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
        # One row per escalation actually done: the UNIQUE key is what makes the
        # SLA engine idempotent (two engines, or one engine restarted, never
        # escalate the same ticket twice at the same level).
        """CREATE TABLE escalations (
               ticket_id BIGINT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
               target TEXT NOT NULL CHECK (target IN ('response', 'resolution')),
               level SMALLINT NOT NULL,
               created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               PRIMARY KEY (ticket_id, target, level))""",
        # Transactional outbox: written in the same transaction as the ticket change,
        # published to SQS by the SLA engine.
        """CREATE TABLE outbox (
               id BIGSERIAL PRIMARY KEY,
               notification_id UUID NOT NULL UNIQUE,
               ticket_id BIGINT REFERENCES tickets(id) ON DELETE SET NULL,
               kind TEXT NOT NULL,
               payload JSONB NOT NULL,
               created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               published_at TIMESTAMPTZ,
               attempts INTEGER NOT NULL DEFAULT 0,
               last_error TEXT)""",
        "CREATE INDEX outbox_pending_idx ON outbox (id) WHERE published_at IS NULL",
        # What the notifier really sent: idempotency key + audit.
        """CREATE TABLE notification_deliveries (
               notification_id UUID PRIMARY KEY,
               ticket_ref TEXT NOT NULL,
               kind TEXT NOT NULL,
               recipients TEXT[] NOT NULL,
               subject TEXT NOT NULL,
               channel TEXT NOT NULL,                      -- ses | log
               provider_id TEXT,
               sent_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
        # Reference data. Edited later through the API (managers), never overwritten here.
        """INSERT INTO sla_policies (priority, response_minutes, resolution_minutes, calendar) VALUES
               ('P1', 15, 240, '24x7'),
               ('P2', 60, 480, 'business'),
               ('P3', 240, 1440, 'business'),
               ('P4', 480, 2400, 'business')""",
        """INSERT INTO support_groups (name, email) VALUES
               ('Service Desk L1', 'servicedesk-l1@example.com'),
               ('Network and security', 'network@example.com'),
               ('Business applications', 'applications@example.com')""",
        """INSERT INTO categories (name, group_id)
           SELECT c.name, g.id FROM (VALUES
               ('Workstation', 'Service Desk L1'),
               ('Accounts and access', 'Service Desk L1'),
               ('Email', 'Service Desk L1'),
               ('Network / VPN', 'Network and security'),
               ('Security', 'Network and security'),
               ('Business application', 'Business applications'),
               ('Other', 'Service Desk L1')) AS c(name, grp)
           JOIN support_groups g ON g.name = c.grp""",
    ]),
]

LATEST = MIGRATIONS[-1][0]


def current_version(conn) -> int:
    conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        description TEXT NOT NULL,
                        applied_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
    row = conn.execute("SELECT coalesce(max(version), 0) AS v FROM schema_migrations").fetchone()
    return row["v"]


def migrate(log) -> int:
    """Applies the missing migrations, each in its own transaction. Returns the final version."""
    with common.db_conn() as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (LOCK_ID,))
        try:
            version = current_version(conn)
            conn.commit()
            for number, description, statements in MIGRATIONS:
                if number <= version:
                    continue
                with conn.transaction():
                    for statement in statements:
                        conn.execute(statement)
                    conn.execute("INSERT INTO schema_migrations (version, description) VALUES (%s, %s)",
                                 (number, description))
                log.info("migration %s applied: %s", number, description)
                version = number
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_ID,))
    return version


if __name__ == "__main__":
    logger = common.setup_logging("servicedesk-migrate")
    if "--status" in sys.argv:
        with common.db_conn() as c:
            print(f"schema version {current_version(c)} (code expects {LATEST})")
        sys.exit(0)
    v = migrate(logger)
    logger.info("schema at version %s (latest %s)", v, LATEST)
