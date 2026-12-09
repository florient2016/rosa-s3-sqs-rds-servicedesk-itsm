"""Business rules of a ticket: priority matrix, life cycle, who may do what.

Pure Python, covered by the unit tests of the CI pipeline.
"""

from __future__ import annotations

# ---------------------------------------------------------------- priority (ITIL matrix)
# impact  : how many people are affected   1 = whole company ... 3 = one person
# urgency : how fast the business suffers  1 = work stopped   ... 3 = can wait
IMPACTS = {1: "Whole company / site", 2: "Department or team", 3: "One person"}
URGENCIES = {1: "Work stopped", 2: "Work degraded", 3: "Minor inconvenience"}

PRIORITY_MATRIX = {
    (1, 1): "P1", (1, 2): "P2", (1, 3): "P3",
    (2, 1): "P2", (2, 2): "P3", (2, 3): "P4",
    (3, 1): "P3", (3, 2): "P4", (3, 3): "P4",
}
PRIORITY_LABELS = {"P1": "Critical", "P2": "High", "P3": "Medium", "P4": "Low"}


def priority(impact: int, urgency: int) -> str:
    try:
        return PRIORITY_MATRIX[(int(impact), int(urgency))]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"impact and urgency must be 1, 2 or 3 (got {impact!r}, {urgency!r})") from exc


# ---------------------------------------------------------------- life cycle
NEW = "new"
ASSIGNED = "assigned"
IN_PROGRESS = "in_progress"
WAITING = "waiting_on_customer"
RESOLVED = "resolved"
CLOSED = "closed"
CANCELLED = "cancelled"

STATUS_LABELS = {
    NEW: "New", ASSIGNED: "Assigned", IN_PROGRESS: "In progress", WAITING: "Waiting on requester",
    RESOLVED: "Resolved", CLOSED: "Closed", CANCELLED: "Cancelled",
}
OPEN_STATUSES = (NEW, ASSIGNED, IN_PROGRESS, WAITING)
FINAL_STATUSES = (CLOSED, CANCELLED)

TRANSITIONS = {
    NEW: {ASSIGNED, IN_PROGRESS, WAITING, RESOLVED, CANCELLED},   # L1 may solve at once
    ASSIGNED: {IN_PROGRESS, WAITING, RESOLVED, CANCELLED},
    IN_PROGRESS: {WAITING, RESOLVED, CANCELLED},
    WAITING: {IN_PROGRESS, RESOLVED},
    RESOLVED: {CLOSED, IN_PROGRESS},      # in_progress = reopened
    CLOSED: set(),
    CANCELLED: set(),
}

# ---------------------------------------------------------------- roles
REQUESTER = "requester"
AGENT = "agent"
MANAGER = "manager"
ROLES = (REQUESTER, AGENT, MANAGER)

# What a requester may do on HIS OWN ticket. Agents and managers may do every allowed transition.
REQUESTER_TRANSITIONS = {
    (NEW, CANCELLED),          # "finally it works"
    (RESOLVED, CLOSED),        # confirms the resolution
    (RESOLVED, IN_PROGRESS),   # reopens: the problem is back
}


class WorkflowError(ValueError):
    """The action is not allowed: answered as HTTP 409 (state), 403 (rights) or 400 (input).
    Messages are shown as is to the users."""

    def __init__(self, message: str, http_status: int = 409):
        super().__init__(message)
        self.http_status = http_status


def is_staff(role: str) -> bool:
    return role in (AGENT, MANAGER)


def check_transition(current: str, target: str, role: str, is_requester: bool, note: str = "") -> None:
    if target not in STATUS_LABELS:
        raise WorkflowError(f"unknown status: {target!r}", 400)
    if target not in TRANSITIONS[current]:
        raise WorkflowError(f"a ticket cannot go from \"{STATUS_LABELS[current]}\" "
                            f"to \"{STATUS_LABELS[target]}\"")
    if not is_staff(role):
        if not is_requester or (current, target) not in REQUESTER_TRANSITIONS:
            raise WorkflowError("action reserved for agents", 403)
    if target == RESOLVED and not note.strip():
        raise WorkflowError("a resolution note is required to resolve a ticket", 400)


def allowed_transitions(current: str, role: str, is_requester: bool) -> list[str]:
    out = []
    for target in sorted(TRANSITIONS[current], key=list(STATUS_LABELS).index):
        if is_staff(role) or (is_requester and (current, target) in REQUESTER_TRANSITIONS):
            out.append(target)
    return out


def can_view(role: str, user_id: int, requester_id: int) -> bool:
    return is_staff(role) or user_id == requester_id


def counts_as_first_response(role: str, public: bool) -> bool:
    """The response SLA stops at the first public answer of an agent."""
    return is_staff(role) and public
