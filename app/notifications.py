"""Notifications: the message that travels outbox -> SQS -> notifier, and its e-mail text.

Pure Python (no AWS call) so it is covered by the unit tests of the CI pipeline.
The web front and the SLA engine never send an e-mail themselves: they write a
row in the "outbox" table IN THE SAME TRANSACTION as the change of the ticket
(transactional outbox). The SLA engine publishes these rows to SQS, the
notifier sends them. A ticket change without its notification, or the
opposite, is therefore impossible.
"""

from __future__ import annotations

import json
import uuid

VERSION = 1

KINDS = {
    "ticket_created": "Acknowledgement",
    "ticket_assigned": "Ticket assigned",
    "comment_added": "New comment",
    "status_changed": "Status change",
    "sla_warning": "SLA about to be breached",
    "sla_breached": "SLA breached",
    "sla_critical": "SLA breached: management escalation",
    "customer_reminder": "Reminder: we are waiting for your answer",
}

TARGET_LABELS = {"response": "response", "resolution": "resolution"}


class InvalidMessage(ValueError):
    pass


def build(kind: str, ticket_ref: str, recipients: list[str], data: dict, notification_id: str | None = None) -> dict:
    msg = {"v": VERSION, "id": notification_id or str(uuid.uuid4()), "kind": kind, "ticket": ticket_ref,
           "to": sorted({r.strip().lower() for r in recipients if r and r.strip()}), "data": data}
    validate(msg)
    return msg


def dumps(msg: dict) -> str:
    return json.dumps(msg, separators=(",", ":"), ensure_ascii=False, default=str)


def parse(body: str) -> dict:
    try:
        msg = json.loads(body)
    except (TypeError, json.JSONDecodeError) as exc:
        raise InvalidMessage(f"not JSON: {exc}") from exc
    if not isinstance(msg, dict):
        raise InvalidMessage("message is not an object")
    validate(msg)
    return msg


def validate(msg: dict) -> None:
    if msg.get("v") != VERSION:
        raise InvalidMessage(f"unsupported message version {msg.get('v')!r}")
    if msg.get("kind") not in KINDS:
        raise InvalidMessage(f"unknown kind {msg.get('kind')!r}")
    try:
        uuid.UUID(str(msg.get("id")))
    except ValueError as exc:
        raise InvalidMessage("id is not a UUID") from exc
    if not isinstance(msg.get("ticket"), str) or not msg["ticket"].startswith("INC-"):
        raise InvalidMessage("ticket must be a reference INC-xxxxxx")
    to = msg.get("to")
    if not isinstance(to, list) or not all(isinstance(r, str) and "@" in r for r in to):
        raise InvalidMessage("to must be a list of e-mail addresses")
    if not isinstance(msg.get("data"), dict):
        raise InvalidMessage("data must be an object")


def render(msg: dict, base_url: str = "") -> tuple[str, str]:
    """(subject, text body) of the e-mail."""
    kind, ref, d = msg["kind"], msg["ticket"], msg["data"]
    title = d.get("title", "")
    link = f"{base_url.rstrip('/')}/tickets/{ref}" if base_url else ref
    subject = f"[{ref}] {KINDS[kind]}: {title}"
    lines: list[str]
    if kind == "ticket_created":
        lines = [f"Your request \"{title}\" has been recorded under reference {ref}.",
                 f"Priority {d.get('priority')}, group {d.get('group')}.",
                 f"Response expected before {d.get('response_due')}."]
    elif kind == "ticket_assigned":
        lines = [f"Ticket {ref} is assigned to you (priority {d.get('priority')}).",
                 f"Resolution expected before {d.get('resolution_due')}."]
    elif kind == "comment_added":
        lines = [f"{d.get('author')} wrote:", "", d.get("body", "")]
    elif kind == "status_changed":
        lines = [f"The ticket went from \"{d.get('from_label')}\" to \"{d.get('to_label')}\"."]
        if d.get("note"):
            lines += ["", d["note"]]
    elif kind in ("sla_warning", "sla_breached", "sla_critical"):
        target = TARGET_LABELS.get(d.get("target"), d.get("target"))
        verb = "is about to expire" if kind == "sla_warning" else "is breached"
        lines = [f"The {target} target of ticket {ref} (priority {d.get('priority')}) {verb}.",
                 f"Due: {d.get('due')}. Assigned to: {d.get('assignee') or 'nobody'}."]
        if kind == "sla_critical":
            lines.append("Management escalation: the delay exceeds half of the contractual target.")
    else:  # customer_reminder
        lines = [f"We have been waiting for your answer on ticket {ref} for {d.get('waiting_hours')} hours.",
                 "Without an answer, the ticket will be resolved automatically."]
    body = "\n".join(lines + ["", f"View the ticket: {link}", "", "-- Service Desk (automated message)"])
    return subject, body
