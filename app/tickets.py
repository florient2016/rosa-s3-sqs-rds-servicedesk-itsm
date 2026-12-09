"""Use cases of the service desk, on top of PostgreSQL.

Every function receives an open connection (one transaction) and "now": the
caller decides when to commit, and the tests decide what time it is. Each
change of a ticket writes, in the same transaction:
  * the ticket row itself,
  * an event in ticket_events (audit trail),
  * the notifications to send in the outbox table.
"""

from __future__ import annotations

from datetime import datetime

from psycopg.types.json import Jsonb

import common
import notifications
import sla
import workflow as wf

TICKET_COLUMNS = """t.id, t.ref, t.title, t.description, t.category, t.impact, t.urgency, t.priority, t.status,
    t.requester_id, t.assignee_id, t.group_id, t.created_at, t.updated_at, t.response_due, t.resolution_due,
    t.first_response_at, t.resolved_at, t.closed_at, t.paused_at, t.paused_seconds, t.response_breached,
    t.resolution_breached, t.escalation_level, t.reminders_sent, t.reopen_count, t.resolution_note,
    r.username AS requester, r.display_name AS requester_name, r.email AS requester_email,
    a.username AS assignee, a.display_name AS assignee_name, a.email AS assignee_email,
    g.name AS group_name, g.email AS group_email"""

TICKET_FROM = """tickets t
    JOIN users r ON r.id = t.requester_id
    LEFT JOIN users a ON a.id = t.assignee_id
    JOIN support_groups g ON g.id = t.group_id"""


class NotFound(LookupError):
    pass


# ---------------------------------------------------------------- reference data
def policies(conn) -> dict[str, sla.Policy]:
    rows = conn.execute("SELECT priority, response_minutes, resolution_minutes, calendar, warn_ratio "
                        "FROM sla_policies ORDER BY priority").fetchall()
    return {r["priority"]: sla.Policy(r["priority"], r["response_minutes"], r["resolution_minutes"],
                                      r["calendar"], float(r["warn_ratio"])) for r in rows}


def categories(conn) -> list[dict]:
    return conn.execute("SELECT c.name, g.name AS group_name FROM categories c "
                        "JOIN support_groups g ON g.id = c.group_id ORDER BY c.name").fetchall()


def staff(conn) -> list[dict]:
    return conn.execute("SELECT u.id, u.username, u.display_name, u.role, g.name AS group_name FROM users u "
                        "LEFT JOIN support_groups g ON g.id = u.group_id "
                        "WHERE u.role IN ('agent', 'manager') ORDER BY u.display_name").fetchall()


def manager_emails(conn) -> list[str]:
    return [r["email"] for r in conn.execute("SELECT email FROM users WHERE role = 'manager'").fetchall()]


def ensure_user(conn, username: str, email: str, display_name: str, role: str | None = None,
                group: str | None = None) -> dict:
    """Creates the user on first visit (single sign-on), updates e-mail and name afterwards.
    The role is only changed when one is given (lists ITSM_AGENTS / ITSM_MANAGERS of the ConfigMap)."""
    row = conn.execute(
        """INSERT INTO users (username, email, display_name, role, group_id, last_seen_at)
           VALUES (%(u)s, %(e)s, %(n)s, coalesce(%(r)s, 'requester'),
                   (SELECT id FROM support_groups WHERE name = %(g)s), now())
           ON CONFLICT (username) DO UPDATE SET
               email = EXCLUDED.email, display_name = EXCLUDED.display_name, last_seen_at = now(),
               role = coalesce(%(r)s, users.role),
               group_id = coalesce((SELECT id FROM support_groups WHERE name = %(g)s), users.group_id)
           RETURNING id, username, email, display_name, role, group_id""",
        {"u": username, "e": email, "n": display_name, "r": role, "g": group},
    ).fetchone()
    return row


def find_user(conn, username: str) -> dict | None:
    return conn.execute("SELECT id, username, email, display_name, role, group_id FROM users WHERE username = %s",
                        (username,)).fetchone()


# ---------------------------------------------------------------- helpers
def event(conn, ticket_id: int, actor: dict | None, type_: str, data: dict, now: datetime) -> None:
    conn.execute("INSERT INTO ticket_events (ticket_id, actor_id, type, data, created_at) VALUES (%s, %s, %s, %s, %s)",
                 (ticket_id, actor["id"] if actor else None, type_, Jsonb(data), now))


def notify(conn, ticket: dict, kind: str, recipients: list[str | None], data: dict, now: datetime) -> str | None:
    """Writes one notification in the outbox (same transaction as the change). Returns its id."""
    to = [r for r in recipients if r]
    if not to:
        return None
    msg = notifications.build(kind, ticket["ref"], to, {"title": ticket["title"], **data})
    conn.execute("INSERT INTO outbox (notification_id, ticket_id, kind, payload, created_at) "
                 "VALUES (%s, %s, %s, %s, %s)",
                 (msg["id"], ticket["id"], kind, Jsonb(msg), now))
    return msg["id"]


def get(conn, ref: str, for_update: bool = False) -> dict:
    lock = " FOR UPDATE OF t" if for_update else ""
    row = conn.execute(f"SELECT {TICKET_COLUMNS} FROM {TICKET_FROM} WHERE t.ref = %s{lock}", (ref.upper(),)).fetchone()
    if not row:
        raise NotFound(ref)
    return row


def _reload(conn, ticket_id: int) -> dict:
    return conn.execute(f"SELECT {TICKET_COLUMNS} FROM {TICKET_FROM} WHERE t.id = %s", (ticket_id,)).fetchone()


def _check_view(actor: dict, ticket: dict) -> None:
    if not wf.can_view(actor["role"], actor["id"], ticket["requester_id"]):
        raise NotFound(ticket["ref"])  # 404, not 403: do not reveal that the ticket exists


# ---------------------------------------------------------------- read
def list_tickets(conn, actor: dict, status: str = "open", priority: str = "", scope: str = "",
                 query: str = "", limit: int = 100) -> list[dict]:
    where, params = [], {"me": actor["id"], "limit": min(max(limit, 1), 500)}
    if not wf.is_staff(actor["role"]):
        where.append("t.requester_id = %(me)s")
    if status == "open":
        where.append("t.status IN ('new', 'assigned', 'in_progress', 'waiting_on_customer')")
    elif status in wf.STATUS_LABELS:
        where.append("t.status = %(status)s")
        params["status"] = status
    if priority in ("P1", "P2", "P3", "P4"):
        where.append("t.priority = %(priority)s")
        params["priority"] = priority
    if scope == "mine":
        where.append("t.assignee_id = %(me)s")
    elif scope == "unassigned":
        where.append("t.assignee_id IS NULL")
    elif scope == "group" and actor.get("group_id"):
        where.append("t.group_id = %(group)s")
        params["group"] = actor["group_id"]
    elif scope == "breached":
        where.append("(t.response_breached OR t.resolution_breached)")
    if query:
        where.append("(t.ref ILIKE %(q)s OR t.title ILIKE %(q)s)")
        params["q"] = f"%{query}%"
    sql = f"SELECT {TICKET_COLUMNS} FROM {TICKET_FROM}"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY t.priority, t.resolution_due LIMIT %(limit)s"
    return conn.execute(sql, params).fetchall()


def detail(conn, actor: dict, ref: str) -> dict:
    ticket = get(conn, ref)
    _check_view(actor, ticket)
    public_only = "" if wf.is_staff(actor["role"]) else " AND c.public"
    ticket["comments"] = conn.execute(
        f"""SELECT c.id, c.body, c.public, c.created_at, u.display_name AS author, u.role AS author_role
            FROM comments c LEFT JOIN users u ON u.id = c.author_id
            WHERE c.ticket_id = %s{public_only} ORDER BY c.created_at""", (ticket["id"],)).fetchall()
    ticket["events"] = conn.execute(
        """SELECT e.type, e.data, e.created_at, u.display_name AS actor FROM ticket_events e
           LEFT JOIN users u ON u.id = e.actor_id WHERE e.ticket_id = %s ORDER BY e.created_at""",
        (ticket["id"],)).fetchall() if wf.is_staff(actor["role"]) else []
    ticket["attachments"] = conn.execute(
        """SELECT a.id, a.filename, a.size_bytes, a.created_at, u.display_name AS uploaded_by FROM attachments a
           JOIN users u ON u.id = a.uploaded_by WHERE a.ticket_id = %s ORDER BY a.created_at""",
        (ticket["id"],)).fetchall()
    ticket["notifications"] = conn.execute(
        """SELECT kind, recipients, subject, channel, sent_at FROM notification_deliveries
           WHERE ticket_ref = %s ORDER BY sent_at""", (ticket["ref"],)).fetchall() if wf.is_staff(actor["role"]) else []
    return ticket


def sla_view(ticket: dict, policy: sla.Policy, now: datetime) -> dict:
    """SLA state of both targets, for the pages and the API."""
    cal = sla.calendar_for(policy, common.business_calendar())
    out = {"calendar": policy.calendar}
    for target, due, done, minutes, breached in (
        ("response", ticket["response_due"], ticket["first_response_at"], policy.response_minutes,
         ticket["response_breached"]),
        ("resolution", ticket["resolution_due"], ticket["resolved_at"], policy.resolution_minutes,
         ticket["resolution_breached"]),
    ):
        state = {"due": due, "target_minutes": minutes, "done_at": done, "breached": breached}
        if done:
            state["state"] = "breached" if breached or done > due else "met"
        elif ticket["status"] in wf.FINAL_STATUSES:
            state["state"] = "cancelled"
        elif target == "resolution" and ticket["paused_at"]:
            state["state"] = "paused"
        else:
            lvl = sla.level(now, due, minutes, cal, policy.warn_ratio)
            state["state"] = sla.LEVEL_NAMES[lvl]
            state["remaining_seconds"] = round(sla.remaining_seconds(now, due, cal))
            state["consumed_ratio"] = round(1 - sla.remaining_seconds(now, due, cal) / (minutes * 60), 3)
        out[target] = state
    return out


# ---------------------------------------------------------------- write
def create(conn, actor: dict, title: str, description: str, category: str, impact: int, urgency: int,
           now: datetime) -> dict:
    title, description = (title or "").strip(), (description or "").strip()
    if not 3 <= len(title) <= 200:
        raise wf.WorkflowError("the summary must be 3 to 200 characters long", 400)
    if not description:
        raise wf.WorkflowError("the description is required", 400)
    prio = wf.priority(impact, urgency)
    cat = conn.execute("SELECT group_id FROM categories WHERE name = %s", (category,)).fetchone()
    if not cat:
        raise wf.WorkflowError(f"unknown category: {category!r}", 400)
    policy = policies(conn)[prio]
    response_due, resolution_due = sla.deadlines(now, policy, common.business_calendar())
    row = conn.execute(
        """INSERT INTO tickets (title, description, category, impact, urgency, priority, status, requester_id,
                                group_id, created_at, updated_at, response_due, resolution_due)
           VALUES (%s, %s, %s, %s, %s, %s, 'new', %s, %s, %s, %s, %s, %s) RETURNING id""",
        (title, description, category, int(impact), int(urgency), prio, actor["id"], cat["group_id"], now, now,
         response_due, resolution_due),
    ).fetchone()
    ticket = _reload(conn, row["id"])
    event(conn, ticket["id"], actor, "created", {"priority": prio, "category": category}, now)
    data = {"priority": prio, "group": ticket["group_name"], "response_due": common.fmt_local(response_due)}
    notify(conn, ticket, "ticket_created", [ticket["requester_email"]], data, now)
    notify(conn, ticket, "ticket_created", [ticket["group_email"]], data, now)
    return ticket


def comment(conn, actor: dict, ref: str, body: str, public: bool, now: datetime) -> dict:
    ticket = get(conn, ref, for_update=True)
    _check_view(actor, ticket)
    body = (body or "").strip()
    if not body:
        raise wf.WorkflowError("empty comment", 400)
    if ticket["status"] in wf.FINAL_STATUSES:
        raise wf.WorkflowError("the ticket is closed: open a new one")
    if not wf.is_staff(actor["role"]):
        public = True  # a requester cannot write internal notes
    conn.execute("INSERT INTO comments (ticket_id, author_id, body, public, created_at) VALUES (%s, %s, %s, %s, %s)",
                 (ticket["id"], actor["id"], body, public, now))
    event(conn, ticket["id"], actor, "comment", {"public": public}, now)
    if wf.counts_as_first_response(actor["role"], public) and ticket["first_response_at"] is None:
        _first_response(conn, ticket, now)
    if public:
        to = [ticket["assignee_email"] or ticket["group_email"]] if actor["id"] == ticket["requester_id"] \
            else [ticket["requester_email"]]
        notify(conn, ticket, "comment_added", to, {"author": actor["display_name"], "body": body[:2000]}, now)
    # The requester answered: the ticket goes back to the agents, the SLA clock restarts.
    if actor["id"] == ticket["requester_id"] and ticket["status"] == wf.WAITING:
        _set_status(conn, None, ticket, wf.IN_PROGRESS, "answer from the requester", now)
    return _reload(conn, ticket["id"])


def transition(conn, actor: dict, ref: str, target: str, note: str, now: datetime) -> dict:
    ticket = get(conn, ref, for_update=True)
    _check_view(actor, ticket)
    wf.check_transition(ticket["status"], target, actor["role"], actor["id"] == ticket["requester_id"], note or "")
    # An agent who works on an unassigned ticket takes it.
    if target in (wf.IN_PROGRESS, wf.WAITING, wf.RESOLVED) and ticket["assignee_id"] is None \
            and wf.is_staff(actor["role"]):
        _assign(conn, actor, ticket, find_user(conn, actor["username"]), now)
        ticket = _reload(conn, ticket["id"])
    _set_status(conn, actor, ticket, target, note or "", now)
    if note and target != wf.RESOLVED:
        conn.execute("INSERT INTO comments (ticket_id, author_id, body, public, created_at) "
                     "VALUES (%s, %s, %s, %s, %s)", (ticket["id"], actor["id"], note, True, now))
    return _reload(conn, ticket["id"])


def _first_response(conn, ticket: dict, now: datetime) -> None:
    conn.execute("UPDATE tickets SET first_response_at = %s, "
                 "response_breached = response_breached OR %s > response_due WHERE id = %s",
                 (now, now, ticket["id"]))
    event(conn, ticket["id"], None, "first_response", {"late": now > ticket["response_due"]}, now)


def _set_status(conn, actor: dict | None, ticket: dict, target: str, note: str, now: datetime) -> None:
    """Applies a status change and its side effects on the SLA clocks."""
    current = ticket["status"]
    sets, params = ["status = %(to)s", "updated_at = %(now)s"], {"to": target, "now": now, "id": ticket["id"]}
    policy = policies(conn)[ticket["priority"]]
    cal = sla.calendar_for(policy, common.business_calendar())

    due = ticket["resolution_due"]
    if current == wf.WAITING and ticket["paused_at"]:
        # Leaving the pause: the resolution deadline moves by the paused service time.
        paused = cal.between(ticket["paused_at"], now)
        if paused:
            due = cal.add(due, paused)
        sets += ["paused_at = NULL", "paused_seconds = paused_seconds + %(paused)s", "resolution_due = %(due)s"]
        params["paused"] = paused
    params["due"] = due
    if target == wf.WAITING:
        sets += ["paused_at = %(now)s", "reminders_sent = 0"]
    if target == wf.IN_PROGRESS and ticket["first_response_at"] is None and actor and wf.is_staff(actor["role"]):
        _first_response(conn, ticket, now)
    if target == wf.RESOLVED:
        sets += ["resolved_at = %(now)s", "resolution_note = %(note)s",
                 "resolution_breached = resolution_breached OR %(now)s > %(due)s"]
        params["note"] = note
        if ticket["first_response_at"] is None:
            _first_response(conn, ticket, now)
    if current == wf.RESOLVED and target == wf.IN_PROGRESS:
        # Reopened: the resolution clock goes on from where it stopped.
        sets += ["resolved_at = NULL", "reopen_count = reopen_count + 1"]
    if target in wf.FINAL_STATUSES:
        sets += ["closed_at = %(now)s"]
    conn.execute(f"UPDATE tickets SET {', '.join(sets)} WHERE id = %(id)s", params)
    event(conn, ticket["id"], actor, "status", {"from": current, "to": target, "note": note[:500]}, now)
    if target in (wf.WAITING, wf.RESOLVED, wf.CLOSED, wf.CANCELLED) or (current == wf.RESOLVED):
        notify(conn, ticket, "status_changed", [ticket["requester_email"]],
               {"from_label": wf.STATUS_LABELS[current], "to_label": wf.STATUS_LABELS[target], "note": note}, now)


def assign(conn, actor: dict, ref: str, username: str, now: datetime) -> dict:
    if not wf.is_staff(actor["role"]):
        raise wf.WorkflowError("only an agent can assign a ticket", 403)
    ticket = get(conn, ref, for_update=True)
    if ticket["status"] not in wf.OPEN_STATUSES:
        raise wf.WorkflowError("only an open ticket can be assigned")
    assignee = find_user(conn, username)
    if not assignee or not wf.is_staff(assignee["role"]):
        raise wf.WorkflowError(f"{username!r} is not an agent", 400)
    _assign(conn, actor, ticket, assignee, now)
    return _reload(conn, ticket["id"])


def _assign(conn, actor: dict | None, ticket: dict, assignee: dict, now: datetime) -> None:
    group = assignee["group_id"] or ticket["group_id"]
    status = wf.ASSIGNED if ticket["status"] == wf.NEW else ticket["status"]
    conn.execute("UPDATE tickets SET assignee_id = %s, group_id = %s, status = %s, updated_at = %s WHERE id = %s",
                 (assignee["id"], group, status, now, ticket["id"]))
    event(conn, ticket["id"], actor, "assigned", {"to": assignee["username"], "from": ticket["assignee"]}, now)
    if not actor or actor["id"] != assignee["id"]:
        notify(conn, ticket, "ticket_assigned", [assignee["email"]],
               {"priority": ticket["priority"], "resolution_due": common.fmt_local(ticket["resolution_due"])}, now)


def reprioritize(conn, actor: dict, ref: str, impact: int, urgency: int, now: datetime) -> dict:
    """New impact / urgency. The deadlines are recomputed from the opening time (ITIL practice)."""
    if not wf.is_staff(actor["role"]):
        raise wf.WorkflowError("only an agent can change the priority", 403)
    ticket = get(conn, ref, for_update=True)
    if ticket["status"] not in wf.OPEN_STATUSES:
        raise wf.WorkflowError("only an open ticket can be reclassified")
    prio = wf.priority(impact, urgency)
    policy = policies(conn)[prio]
    response_due, resolution_due = sla.deadlines(ticket["created_at"], policy, common.business_calendar(),
                                                 ticket["paused_seconds"])
    conn.execute("""UPDATE tickets SET impact = %s, urgency = %s, priority = %s, response_due = %s,
                    resolution_due = %s, updated_at = %s WHERE id = %s""",
                 (int(impact), int(urgency), prio, response_due, resolution_due, now, ticket["id"]))
    # Warnings given for the old deadlines are forgotten (the new ones may warn again);
    # breaches stay on record: a missed deadline is a fact.
    if prio != ticket["priority"]:
        conn.execute("DELETE FROM escalations WHERE ticket_id = %s AND level = 1", (ticket["id"],))
    event(conn, ticket["id"], actor, "priority", {"from": ticket["priority"], "to": prio}, now)
    return _reload(conn, ticket["id"])


def add_attachment(conn, actor: dict, ref: str, att_id: str, filename: str, content_type: str, size: int,
                   s3_key: str, now: datetime) -> None:
    ticket = get(conn, ref)
    _check_view(actor, ticket)
    conn.execute("""INSERT INTO attachments (id, ticket_id, filename, content_type, size_bytes, s3_key, uploaded_by,
                    created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                 (att_id, ticket["id"], filename, content_type, size, s3_key, actor["id"], now))
    event(conn, ticket["id"], actor, "attachment", {"filename": filename, "size": size}, now)


def attachment(conn, actor: dict, ref: str, att_id: str) -> dict:
    ticket = get(conn, ref)
    _check_view(actor, ticket)
    row = conn.execute("SELECT filename, content_type, s3_key FROM attachments WHERE id = %s AND ticket_id = %s",
                       (att_id, ticket["id"])).fetchone()
    if not row:
        raise NotFound(att_id)
    return row


def update_policy(conn, actor: dict, priority: str, response_minutes: int, resolution_minutes: int,
                  calendar: str, warn_ratio: float) -> None:
    """Applies to tickets created from now on; open tickets keep their deadlines."""
    if actor["role"] != wf.MANAGER:
        raise wf.WorkflowError("only a manager can change the SLAs", 403)
    if calendar not in ("24x7", "business") or response_minutes <= 0 or resolution_minutes < response_minutes \
            or not 0 < warn_ratio < 1:
        raise wf.WorkflowError("invalid SLA policy", 400)
    n = conn.execute("""UPDATE sla_policies SET response_minutes = %s, resolution_minutes = %s, calendar = %s,
                        warn_ratio = %s, updated_at = now() WHERE priority = %s""",
                     (response_minutes, resolution_minutes, calendar, warn_ratio, priority)).rowcount
    if n != 1:
        raise NotFound(priority)
