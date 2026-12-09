"""End to end scenario on a real PostgreSQL, with a fake clock.

Skipped unless TEST_DATABASE_URL is set (scripts/lint.sh starts a throw-away
PostgreSQL in a container when it can). The database is emptied first.
"""

import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from workflow import WorkflowError

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")

PARIS = ZoneInfo("Europe/Paris")
MONDAY_9 = datetime(2026, 12, 7, 9, 0, tzinfo=PARIS)


@pytest.fixture(scope="module")
def env():
    os.environ["DATABASE_URL"] = URL
    import psycopg

    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE")
        c.execute("CREATE SCHEMA public")
    import common
    import engine
    import migrations
    import tickets as tk

    log = common.setup_logging("test")
    assert migrations.migrate(log) == migrations.LATEST
    assert migrations.migrate(log) == migrations.LATEST           # second run: nothing to do
    with common.db_conn() as conn:
        users = {
            "alice": tk.ensure_user(conn, "alice", "alice@example.com", "Alice"),
            "bob": tk.ensure_user(conn, "bob", "bob@example.com", "Bob", "agent", "Service Desk L1"),
            "lead": tk.ensure_user(conn, "lead", "lead@example.com", "Lead", "agent", "Service Desk L1"),
            "diane": tk.ensure_user(conn, "diane", "diane@example.com", "Diane", "manager"),
        }
        conn.execute("UPDATE support_groups SET lead_id = %s WHERE name = 'Service Desk L1'", (users["lead"]["id"],))
    return common, engine, tk, users


def kinds(conn, ref):
    return [r["kind"] for r in conn.execute(
        "SELECT o.kind FROM outbox o JOIN tickets t ON t.id = o.ticket_id WHERE t.ref = %s ORDER BY o.id",
        (ref,)).fetchall()]


def test_p2_ticket_life(env):
    common, engine, tk, u = env
    with common.db_conn() as conn:
        t = tk.create(conn, u["alice"], "VPN unreachable", "Since this morning", "Workstation", 2, 1, MONDAY_9)
    ref = t["ref"]
    assert t["priority"] == "P2" and t["status"] == "new" and t["group_name"] == "Service Desk L1"
    assert t["response_due"] == MONDAY_9 + timedelta(hours=1)
    assert t["resolution_due"] == MONDAY_9 + timedelta(hours=8)

    # 09:50: 83 % of the response time used -> warning (level 1), only once even if run twice
    with common.db_conn() as conn:
        assert engine.evaluate_sla(conn, MONDAY_9 + timedelta(minutes=50)) == [(ref, "response", 1)]
    with common.db_conn() as conn:
        assert engine.evaluate_sla(conn, MONDAY_9 + timedelta(minutes=51)) == []

    # 10:05: response deadline passed, nobody took the ticket -> the group lead gets it
    with common.db_conn() as conn:
        assert engine.evaluate_sla(conn, MONDAY_9 + timedelta(minutes=65)) == [(ref, "response", 2)]
        t = tk.get(conn, ref)
        assert t["response_breached"] and t["assignee"] == "lead" and t["status"] == "assigned"
        assert kinds(conn, ref) == ["ticket_created", "ticket_created", "sla_warning", "ticket_assigned",
                                    "sla_breached"]

    # Bob takes it and answers: first response recorded (late)
    now = MONDAY_9 + timedelta(minutes=70)
    with common.db_conn() as conn:
        tk.assign(conn, u["bob"], ref, "bob", now)
        t = tk.comment(conn, u["bob"], ref, "Can you restart the VPN client?", True, now)
        assert t["first_response_at"] == now
        t = tk.transition(conn, u["bob"], ref, "waiting_on_customer", "", now)
        assert t["paused_at"] == now

    # The requester answers 2 h later: back in progress, resolution deadline pushed by 2 h
    now = MONDAY_9 + timedelta(minutes=190)
    with common.db_conn() as conn:
        t = tk.comment(conn, u["alice"], ref, "Still broken", True, now)
        assert t["status"] == "in_progress" and t["paused_at"] is None
        # paused 2 business hours: 17:00 + 2 h = 18:00 Monday + 1 h Tuesday = Tuesday 09:00
        assert t["resolution_due"].astimezone(PARIS) == datetime(2026, 12, 8, 9, 0, tzinfo=PARIS)

    # Resolved on time, then confirmed by the requester
    with common.db_conn() as conn:
        with pytest.raises(WorkflowError):
            tk.transition(conn, u["alice"], ref, "resolved", "all good", now)
    with common.db_conn() as conn:
        t = tk.transition(conn, u["bob"], ref, "resolved", "VPN profile recreated", MONDAY_9 + timedelta(hours=5))
        assert t["resolved_at"] and not t["resolution_breached"]
        t = tk.transition(conn, u["alice"], ref, "closed", "", MONDAY_9 + timedelta(hours=6))
        assert t["status"] == "closed"
        events = [e["type"] for e in tk.detail(conn, u["bob"], ref)["events"]]
        assert events[0] == "created" and "escalation" in events and events[-1] == "status"


def test_p1_critical_escalation_to_managers(env):
    common, engine, tk, u = env
    saturday_3am = datetime(2026, 12, 12, 3, 0, tzinfo=PARIS)    # P1 = 24x7: the weekend counts
    with common.db_conn() as conn:
        t = tk.create(conn, u["alice"], "ERP down", "Nobody can invoice anymore", "Business application", 1, 1,
                      saturday_3am)
    assert t["priority"] == "P1" and t["group_name"] == "Business applications"
    # Engine down for 6 hours: levels 1, 2, 3 are recorded at once, one notification only (the highest)
    with common.db_conn() as conn:
        done = engine.evaluate_sla(conn, saturday_3am + timedelta(hours=6))
    assert (t["ref"], "response", 3) in done and (t["ref"], "resolution", 3) in done
    with common.db_conn() as conn:
        assert kinds(conn, t["ref"]).count("sla_critical") == 2
        to = conn.execute("SELECT payload->'to' AS to FROM outbox WHERE kind = 'sla_critical' LIMIT 1").fetchone()["to"]
        assert "diane@example.com" in to
        n = conn.execute("SELECT count(*) AS n FROM escalations WHERE ticket_id = %s", (t["id"],)).fetchone()["n"]
        assert n == 6


def test_reminders_auto_resolve_and_close(env):
    common, engine, tk, u = env
    with common.db_conn() as conn:
        t = tk.create(conn, u["alice"], "Printer", "Paper jam", "Workstation", 3, 3, MONDAY_9)
        tk.transition(conn, u["bob"], t["ref"], "in_progress", "", MONDAY_9)
        tk.transition(conn, u["bob"], t["ref"], "waiting_on_customer", "Which model?", MONDAY_9)
    # One reminder after 48 h, a second after 96 h, resolved after 144 h (MAX_REMINDERS = 2)
    for day, reminders, status in ((1, 0, "waiting_on_customer"), (2, 1, "waiting_on_customer"),
                                   (4, 2, "waiting_on_customer"), (6, 2, "resolved")):
        with common.db_conn() as conn:
            engine.process_waiting(conn, MONDAY_9 + timedelta(days=day, minutes=1))
            row = tk.get(conn, t["ref"])
        assert (row["reminders_sent"], row["status"]) == (reminders, status), day
    with common.db_conn() as conn:
        assert tk.get(conn, t["ref"])["status"] == "resolved"
        assert engine.auto_close(conn, MONDAY_9 + timedelta(days=12)) >= 1
        assert tk.get(conn, t["ref"])["status"] == "closed"


def test_requester_isolation_and_outbox_relay(env):
    common, engine, tk, u = env
    with common.db_conn() as conn:
        bruno = tk.ensure_user(conn, "bruno", "bruno@example.com", "Bruno")
        t = tk.create(conn, u["alice"], "Password", "Account locked", "Accounts and access", 3, 2, MONDAY_9)
        with pytest.raises(tk.NotFound):
            tk.detail(conn, bruno, t["ref"])
        assert all(x["requester_id"] == bruno["id"] for x in tk.list_tickets(conn, bruno, "all"))
    sent = []

    def fake_sqs(messages):
        sent.extend(messages)
        return {oid: (None if i % 2 == 0 else "Throttled") for i, (oid, _) in enumerate(messages)}

    with common.db_conn() as conn:
        pending = conn.execute("SELECT count(*) AS n FROM outbox WHERE published_at IS NULL").fetchone()["n"]
        published = engine.relay_outbox(conn, fake_sqs, MONDAY_9, batch=500)
    assert published == (pending + 1) // 2
    with common.db_conn() as conn:
        left = conn.execute("SELECT count(*) AS n FROM outbox WHERE published_at IS NULL").fetchone()["n"]
        assert left == pending - published
        snap = engine.snapshot(conn, MONDAY_9 + timedelta(days=1))
    assert snap["outbox"][0] == left
    assert snap["compliance"]["response"][1] >= 1
