"""servicedesk, SLA engine.

Every ENGINE_INTERVAL seconds, in short transactions:
  1. SLA      : for each open ticket, compares now with the response and
                resolution deadlines and escalates:
                  level 1 (75 % of the time used)   -> warning to the assignee (or the group)
                  level 2 (deadline passed)         -> breach recorded, functional escalation:
                                                       group lead (assigned if nobody is)
                  level 3 (late by 50 % of the time) -> hierarchical escalation: managers
  2. waiting  : tickets waiting for the requester get a reminder every
                WAITING_REMINDER_HOURS; after MAX_REMINDERS they are resolved;
  3. closing  : resolved tickets are closed after AUTO_CLOSE_HOURS;
  4. outbox   : notifications written by the web front and by steps 1 to 3 are
                published to SQS (the notifier sends them);
  5. metrics  : open tickets, at risk, breached, SLA compliance, queue depth...

High availability: two replicas run at the same time, on two zones. Rows are
taken with SELECT ... FOR UPDATE SKIP LOCKED, so the replicas share the work
instead of doing it twice, and the escalations table has a unique key
(ticket, target, level): even a retried transaction cannot escalate twice.
Metrics on :9090/metrics, the liveness probe checks a heartbeat file.
"""

from __future__ import annotations

import os
import signal
import socket
import threading
import time
from datetime import datetime, timedelta

from prometheus_client import Counter, Gauge, Histogram, start_http_server

import common
import migrations
import notifications
import sla
import tickets as tk
import workflow as wf

log = common.setup_logging("servicedesk-engine")

POD = socket.gethostname()
INTERVAL = int(os.environ.get("ENGINE_INTERVAL", "30"))
BATCH = int(os.environ.get("ENGINE_BATCH", "200"))
REMINDER_HOURS = float(os.environ.get("WAITING_REMINDER_HOURS", "48"))
MAX_REMINDERS = int(os.environ.get("MAX_REMINDERS", "2"))
AUTO_CLOSE_HOURS = float(os.environ.get("AUTO_CLOSE_HOURS", "120"))
HEARTBEAT_FILE = os.environ.get("HEARTBEAT_FILE", "/tmp/engine-heartbeat")
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9090"))

ESCALATIONS = Counter("itsm_sla_escalations_total", "Escalations done", ["target", "level", "priority"])
REMINDERS = Counter("itsm_customer_reminders_total", "Reminders sent to requesters")
AUTO_ACTIONS = Counter("itsm_auto_actions_total", "Tickets resolved or closed by the engine", ["action"])
PUBLISHED = Counter("itsm_outbox_published_total", "Notifications published to SQS", ["result"])
CYCLE_SECONDS = Histogram("itsm_engine_cycle_seconds", "Duration of one engine cycle",
                          buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30))
LAST_CYCLE = Gauge("itsm_engine_last_cycle_timestamp_seconds", "End of the last successful cycle")
CYCLE_ERRORS = Counter("itsm_engine_cycle_errors_total", "Failed engine steps", ["step"])

OPEN = Gauge("itsm_tickets_open", "Open tickets", ["priority", "status"])
AT_RISK = Gauge("itsm_sla_at_risk", "Open tickets past the warning threshold, deadline not passed",
                ["target", "priority"])
BREACHED_OPEN = Gauge("itsm_sla_breached_open", "Open tickets whose deadline is passed", ["target", "priority"])
COMPLIANCE = Gauge("itsm_sla_compliance_ratio", "Share of tickets that met the target (last 30 days)", ["target"])
MEASURED = Gauge("itsm_sla_measured_tickets", "Tickets counted in itsm_sla_compliance_ratio", ["target"])
OLDEST = Gauge("itsm_backlog_oldest_age_seconds", "Age of the oldest open ticket", ["priority"])
RESOLUTION_AVG = Gauge("itsm_resolution_hours_avg", "Average resolution time, last 30 days (wall clock hours)",
                       ["priority"])
OUTBOX_PENDING = Gauge("itsm_outbox_pending", "Notifications not yet published to SQS")
OUTBOX_OLDEST = Gauge("itsm_outbox_oldest_age_seconds", "Age of the oldest unpublished notification")
QUEUE = Gauge("itsm_queue_messages", "Messages in SQS (approximate)", ["queue", "state"])
DEPENDENCY_UP = Gauge("itsm_engine_dependency_up", "1 if the dependency answered the last cycle", ["dependency"])

PRIORITIES = ("P1", "P2", "P3", "P4")
stopping = threading.Event()


# ---------------------------------------------------------------- 1. SLA
def evaluate_sla(conn, now: datetime, batch: int = BATCH) -> list[tuple[str, str, int]]:
    """Escalates the open tickets of one batch. Returns [(ref, target, level)] of the new escalations."""
    pols = tk.policies(conn)
    business = common.business_calendar()
    rows = conn.execute(
        f"""SELECT {tk.TICKET_COLUMNS}, g.lead_id, l.email AS lead_email, l.username AS lead_username
            FROM {tk.TICKET_FROM} LEFT JOIN users l ON l.id = g.lead_id
            WHERE t.status IN ('new', 'assigned', 'in_progress', 'waiting_on_customer')
              AND (t.first_response_at IS NULL OR (t.resolved_at IS NULL AND t.paused_at IS NULL))
            ORDER BY t.response_due LIMIT %s FOR UPDATE OF t SKIP LOCKED""", (batch,)).fetchall()
    done = []
    for t in rows:
        policy = pols[t["priority"]]
        cal = sla.calendar_for(policy, business)
        targets = []
        if t["first_response_at"] is None:
            targets.append(("response", t["response_due"], policy.response_minutes))
        if t["resolved_at"] is None and t["paused_at"] is None:
            targets.append(("resolution", t["resolution_due"], policy.resolution_minutes))
        for target, due, minutes in targets:
            lvl = sla.level(now, due, minutes, cal, policy.warn_ratio)
            new_levels = []
            for candidate in range(1, lvl + 1):
                if conn.execute("""INSERT INTO escalations (ticket_id, target, level, created_at)
                                   VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING level""",
                                (t["id"], target, candidate, now)).fetchone():
                    new_levels.append(candidate)
            if new_levels:
                _escalate(conn, t, target, max(new_levels), due, now)
                done.append((t["ref"], target, max(new_levels)))
    return done


def _escalate(conn, t: dict, target: str, level: int, due: datetime, now: datetime) -> None:
    """Side effects of reaching `level` (the lower levels, if skipped, are only recorded)."""
    data = {"target": target, "priority": t["priority"], "due": common.fmt_local(due),
            "assignee": t["assignee_name"]}
    owner = t["assignee_email"] or t["group_email"]
    if level >= sla.LEVEL_BREACHED:
        conn.execute(f"UPDATE tickets SET {target}_breached = true, escalation_level = greatest(escalation_level, %s) "
                     "WHERE id = %s", (level, t["id"]))
        if t["assignee_id"] is None and t["lead_id"]:
            # Functional escalation: nobody took the ticket, the lead of the group gets it.
            lead = tk.find_user(conn, t["lead_username"])
            tk._assign(conn, None, t, lead, now)
            owner = lead["email"]
    else:
        conn.execute("UPDATE tickets SET escalation_level = greatest(escalation_level, %s) WHERE id = %s",
                     (level, t["id"]))
    if level == sla.LEVEL_WARNING:
        kind, to = "sla_warning", [owner]
    elif level == sla.LEVEL_BREACHED:
        kind, to = "sla_breached", [owner, t["lead_email"] or t["group_email"]]
    else:
        kind, to = "sla_critical", [owner, t["lead_email"], *tk.manager_emails(conn)]
    tk.notify(conn, t, kind, to, data, now)
    tk.event(conn, t["id"], None, "escalation", {"target": target, "level": level, "name": sla.LEVEL_NAMES[level]}, now)
    ESCALATIONS.labels(target, str(level), t["priority"]).inc()
    log.info("escalation", extra={"event": {"event": "escalation", "ticket": t["ref"], "target": target,
                                            "sla_level": level, "priority": t["priority"]}})


# ---------------------------------------------------------------- 2. and 3. waiting and closing
def process_waiting(conn, now: datetime) -> dict:
    out = {"reminders": 0, "auto_resolved": 0}
    rows = conn.execute(
        f"""SELECT {tk.TICKET_COLUMNS} FROM {tk.TICKET_FROM}
            WHERE t.status = 'waiting_on_customer'
              AND t.paused_at + make_interval(secs => %s * (t.reminders_sent + 1)) <= %s
            ORDER BY t.paused_at LIMIT %s FOR UPDATE OF t SKIP LOCKED""",
        (REMINDER_HOURS * 3600, now, BATCH)).fetchall()
    for t in rows:
        if t["reminders_sent"] < MAX_REMINDERS:
            conn.execute("UPDATE tickets SET reminders_sent = reminders_sent + 1 WHERE id = %s", (t["id"],))
            waited = int((now - t["paused_at"]).total_seconds() // 3600)
            tk.notify(conn, t, "customer_reminder", [t["requester_email"]], {"waiting_hours": waited}, now)
            tk.event(conn, t["id"], None, "reminder", {"number": t["reminders_sent"] + 1}, now)
            REMINDERS.inc()
            out["reminders"] += 1
        else:
            note = (f"Resolved automatically: no answer from the requester after {MAX_REMINDERS} reminders. "
                    "Reopen the ticket if the problem persists.")
            tk._set_status(conn, None, t, wf.RESOLVED, note, now)
            AUTO_ACTIONS.labels("auto_resolved").inc()
            out["auto_resolved"] += 1
    return out


def auto_close(conn, now: datetime) -> int:
    rows = conn.execute(
        f"""SELECT {tk.TICKET_COLUMNS} FROM {tk.TICKET_FROM}
            WHERE t.status = 'resolved' AND t.resolved_at <= %s
            ORDER BY t.resolved_at LIMIT %s FOR UPDATE OF t SKIP LOCKED""",
        (now - timedelta(hours=AUTO_CLOSE_HOURS), BATCH)).fetchall()
    for t in rows:
        tk._set_status(conn, None, t, wf.CLOSED, "Closed automatically after the validation period.", now)
        AUTO_ACTIONS.labels("auto_closed").inc()
    return len(rows)


# ---------------------------------------------------------------- 4. outbox -> SQS
def sqs_publisher(queue_url: str):
    sqs = common.client("sqs")

    def publish(messages: list[tuple[int, dict]]) -> dict[int, str | None]:
        """{outbox id: None if published, else the error}."""
        result: dict[int, str | None] = {}
        for i in range(0, len(messages), 10):  # SQS takes 10 messages per call
            chunk = messages[i:i + 10]
            resp = sqs.send_message_batch(QueueUrl=queue_url, Entries=[
                {"Id": str(oid), "MessageBody": notifications.dumps(payload)} for oid, payload in chunk])
            for ok in resp.get("Successful", []):
                result[int(ok["Id"])] = None
            for ko in resp.get("Failed", []):
                result[int(ko["Id"])] = f"{ko.get('Code')}: {ko.get('Message')}"
        return result
    return publish


def inline_publisher(messages: list[tuple[int, dict]]) -> dict[int, str | None]:
    """No queue (laptop, tests): the notifier code is called directly."""
    import notifier  # noqa: PLC0415  (only needed without SQS)

    result: dict[int, str | None] = {}
    for oid, payload in messages:
        try:
            notifier.deliver(payload)
            result[oid] = None
        except Exception as exc:  # noqa: BLE001
            result[oid] = str(exc)[:500]
    return result


def relay_outbox(conn, publish, now: datetime, batch: int = 50) -> int:
    rows = conn.execute("""SELECT id, payload FROM outbox WHERE published_at IS NULL
                           ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED""", (batch,)).fetchall()
    if not rows:
        return 0
    try:
        result = publish([(r["id"], r["payload"]) for r in rows])
    except Exception as exc:  # noqa: BLE001  (SQS unreachable: everything stays in the outbox)
        result = {r["id"]: f"{type(exc).__name__}: {exc}"[:500] for r in rows}
    sent = [oid for oid, err in result.items() if err is None]
    if sent:
        conn.execute("UPDATE outbox SET published_at = %s, attempts = attempts + 1 WHERE id = ANY(%s)", (now, sent))
    for oid, err in result.items():
        if err is not None:
            conn.execute("UPDATE outbox SET attempts = attempts + 1, last_error = %s WHERE id = %s", (err, oid))
    PUBLISHED.labels("ok").inc(len(sent))
    PUBLISHED.labels("error").inc(len(result) - len(sent))
    if len(sent) < len(result):
        log.warning("%s notification(s) not published, retried next cycle", len(result) - len(sent))
    return len(sent)


# ---------------------------------------------------------------- 5. metrics from the database
def snapshot(conn, now: datetime) -> dict:
    pols = tk.policies(conn)
    business = common.business_calendar()
    open_rows = conn.execute(
        """SELECT priority, status, created_at, response_due, resolution_due, first_response_at, paused_at
           FROM tickets WHERE status IN ('new', 'assigned', 'in_progress', 'waiting_on_customer')""").fetchall()
    open_count = {(p, s): 0 for p in PRIORITIES for s in wf.OPEN_STATUSES}
    at_risk = {(tg, p): 0 for tg in ("response", "resolution") for p in PRIORITIES}
    breached = dict(at_risk)
    oldest = {p: 0.0 for p in PRIORITIES}
    for r in open_rows:
        p = r["priority"]
        open_count[(p, r["status"])] += 1
        oldest[p] = max(oldest[p], (now - r["created_at"]).total_seconds())
        policy = pols[p]
        cal = sla.calendar_for(policy, business)
        checks = []
        if r["first_response_at"] is None:
            checks.append(("response", r["response_due"], policy.response_minutes))
        if r["paused_at"] is None:
            checks.append(("resolution", r["resolution_due"], policy.resolution_minutes))
        for target, due, minutes in checks:
            lvl = sla.level(now, due, minutes, cal, policy.warn_ratio)
            if lvl == sla.LEVEL_WARNING:
                at_risk[(target, p)] += 1
            elif lvl >= sla.LEVEL_BREACHED:
                breached[(target, p)] += 1
    since = now - timedelta(days=30)
    comp = conn.execute(
        """SELECT count(*) FILTER (WHERE first_response_at >= %(s)s) AS resp_n,
                  count(*) FILTER (WHERE first_response_at >= %(s)s AND NOT response_breached) AS resp_ok,
                  count(*) FILTER (WHERE resolved_at >= %(s)s) AS reso_n,
                  count(*) FILTER (WHERE resolved_at >= %(s)s AND NOT resolution_breached) AS reso_ok
           FROM tickets WHERE created_at >= %(s)s - interval '30 days'""", {"s": since}).fetchone()
    avg = {r["priority"]: float(r["h"]) for r in conn.execute(
        """SELECT priority, avg(extract(epoch FROM resolved_at - created_at)) / 3600 AS h FROM tickets
           WHERE resolved_at >= %s GROUP BY priority""", (since,)).fetchall()}
    ob = conn.execute("SELECT count(*) AS n, min(created_at) AS oldest FROM outbox "
                      "WHERE published_at IS NULL").fetchone()
    return {"open": open_count, "at_risk": at_risk, "breached": breached, "oldest": oldest,
            "compliance": {"response": (comp["resp_ok"], comp["resp_n"]),
                           "resolution": (comp["reso_ok"], comp["reso_n"])},
            "resolution_avg": avg, "outbox": (ob["n"], (now - ob["oldest"]).total_seconds() if ob["oldest"] else 0.0)}


def publish_snapshot(s: dict) -> None:
    for (p, st), n in s["open"].items():
        OPEN.labels(p, st).set(n)
    for (tg, p), n in s["at_risk"].items():
        AT_RISK.labels(tg, p).set(n)
    for (tg, p), n in s["breached"].items():
        BREACHED_OPEN.labels(tg, p).set(n)
    for p, age in s["oldest"].items():
        OLDEST.labels(p).set(age)
    for tg, (ok, n) in s["compliance"].items():
        MEASURED.labels(tg).set(n)
        COMPLIANCE.labels(tg).set(ok / n if n else 1.0)  # no ticket measured = nothing missed
    for p in PRIORITIES:
        RESOLUTION_AVG.labels(p).set(s["resolution_avg"].get(p, 0.0))
    OUTBOX_PENDING.set(s["outbox"][0])
    OUTBOX_OLDEST.set(s["outbox"][1])


def queue_depth(queue_url: str, dlq_url: str) -> None:
    """Published for KEDA (number of notifiers) and for the dead letter alert."""
    sqs = common.client("sqs")
    for name, url in (("main", queue_url), ("dlq", dlq_url)):
        if not url:
            continue
        attrs = sqs.get_queue_attributes(
            QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
        )["Attributes"]
        QUEUE.labels(name, "visible").set(int(attrs["ApproximateNumberOfMessages"]))
        QUEUE.labels(name, "inflight").set(int(attrs["ApproximateNumberOfMessagesNotVisible"]))


# ---------------------------------------------------------------- loop
def run_cycle(publish, queue_url: str, dlq_url: str) -> bool:
    """One pass. Each step has its own transaction: a failure in one does not block the others."""
    all_ok = True
    steps = (
        ("sla", lambda c, now: evaluate_sla(c, now)),
        ("waiting", process_waiting),
        ("closing", auto_close),
        ("outbox", lambda c, now: relay_outbox(c, publish, now)),
        ("metrics", lambda c, now: publish_snapshot(snapshot(c, now))),
    )
    for name, step in steps:
        try:
            with common.db_conn() as conn:
                step(conn, common.utcnow())
            DEPENDENCY_UP.labels("postgres").set(1)
        except Exception as exc:  # noqa: BLE001
            all_ok = False
            CYCLE_ERRORS.labels(name).inc()
            DEPENDENCY_UP.labels("postgres").set(0)
            log.warning("step %s failed: %s", name, exc)
    if queue_url:
        try:
            queue_depth(queue_url, dlq_url)
            DEPENDENCY_UP.labels("sqs").set(1)
        except Exception as exc:  # noqa: BLE001
            DEPENDENCY_UP.labels("sqs").set(0)
            log.warning("cannot read queue depth: %s", exc)
    return all_ok


def _on_sigterm(signum, _frame):
    log.info("signal %s received: finishing the current cycle, then exit", signum)
    stopping.set()


def main():
    signal.signal(signal.SIGTERM, _on_sigterm)
    signal.signal(signal.SIGINT, _on_sigterm)
    start_http_server(METRICS_PORT)
    queue_url, dlq_url = os.environ.get("QUEUE_URL", ""), os.environ.get("DLQ_URL", "")
    publish = sqs_publisher(queue_url) if queue_url else inline_publisher
    while not stopping.is_set():
        try:
            migrations.migrate(log)
            break
        except Exception as exc:  # noqa: BLE001
            log.error("database not ready (%s), retrying in 10 s", exc)
            stopping.wait(10)
    log.info("SLA engine started on %s: every %s s, queue %s", POD, INTERVAL, queue_url or "none (inline delivery)")
    while not stopping.is_set():
        t0 = time.time()
        if run_cycle(publish, queue_url, dlq_url):
            LAST_CYCLE.set_to_current_time()
        CYCLE_SECONDS.observe(time.time() - t0)
        with open(HEARTBEAT_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(time.time()))
        stopping.wait(max(1.0, INTERVAL - (time.time() - t0)))
    log.info("SLA engine stopped cleanly")


if __name__ == "__main__":
    main()
