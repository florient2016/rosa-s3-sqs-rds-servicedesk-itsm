"""servicedesk, web front: pages for requesters and agents + REST API (/api/v1).

Stateless: every pod can answer every request (the session is a signed cookie,
the data is in PostgreSQL, the attachments in S3), so the front runs with
several replicas spread over the zones, behind the OpenShift router.

Identity:
  AUTH_MODE=openshift  the oauth-proxy sidecar logs the user in with the OpenShift
                       accounts (or the company SSO configured in OpenShift) and
                       passes X-Forwarded-User / X-Forwarded-Email. Roles come from
                       ITSM_AGENTS / ITSM_MANAGERS (ConfigMap).
  AUTH_MODE=demo       a page to pick a demo user (dev only). Scripts may send
                       the header X-Demo-User.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import socket
import threading
import time
import uuid
from datetime import date, datetime
from functools import wraps

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template, request, session,
                   url_for)
from flask.json.provider import DefaultJSONProvider
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge
from werkzeug.utils import secure_filename

import common
import migrations
import tickets as tk
import workflow as wf

log = common.setup_logging("servicedesk-web")

POD = socket.gethostname()
VERSION = os.environ.get("APP_VERSION", "dev")
AUTH_MODE = os.environ.get("AUTH_MODE", "demo")
MAIL_DOMAIN = os.environ.get("MAIL_DOMAIN", "example.com")
MAX_ATTACHMENT_MB = int(os.environ.get("MAX_ATTACHMENT_MB", "10"))
S3_BUCKET = os.environ.get("S3_BUCKET", "")
CHECK_PERIOD = int(os.environ.get("DEPENDENCY_CHECK_PERIOD", "30"))



class IsoJSONProvider(DefaultJSONProvider):
    """Dates as ISO 8601 (2026-12-07T21:34:49+00:00) instead of the HTTP date format."""

    sort_keys = False
    ensure_ascii = False

    @staticmethod
    def default(o):
        if isinstance(o, (datetime, date)):
            return o.isoformat()
        return DefaultJSONProvider.default(o)


app = Flask(__name__)
app.json = IsoJSONProvider(app)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or os.urandom(32),
    MAX_CONTENT_LENGTH=MAX_ATTACHMENT_MB * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "true") == "true",
)
if not os.environ.get("SECRET_KEY"):
    log.warning("SECRET_KEY not set: sessions are lost on restart and differ between pods")

REQUESTS = Counter("itsm_http_requests_total", "HTTP requests", ["endpoint", "method", "status"])
LATENCY = Histogram("itsm_http_request_seconds", "Request latency", ["endpoint"],
                    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5))
CREATED = Counter("itsm_tickets_created_total", "Tickets created", ["priority", "category"])
TRANSITIONS = Counter("itsm_ticket_transitions_total", "Status changes made by users", ["from_status", "to_status"])
RESOLUTION = Histogram("itsm_resolution_seconds", "Opening to resolution (wall clock)", ["priority"],
                       buckets=(900, 3600, 4 * 3600, 8 * 3600, 86400, 3 * 86400, 7 * 86400, 30 * 86400))
FIRST_RESPONSE = Histogram("itsm_first_response_seconds", "Opening to first answer of an agent (wall clock)",
                           ["priority"], buckets=(60, 300, 900, 1800, 3600, 4 * 3600, 8 * 3600, 86400))
DEPENDENCY_UP = Gauge("itsm_dependency_up", "1 if the dependency answered the last check", ["dependency"])

# Demo users (AUTH_MODE=demo only): username, name, role, group, lead of the group
DEMO_USERS = [
    ("alice", "Alice Martin (accounting)", "requester", None, False),
    ("bruno", "Bruno Petit (logistics)", "requester", None, False),
    ("bob", "Bob Leroy (L1 agent)", "agent", "Service Desk L1", True),
    ("emma", "Emma Roux (L1 agent)", "agent", "Service Desk L1", False),
    ("carol", "Carol Diallo (network)", "agent", "Network and security", True),
    ("dan", "Dan Moreau (applications)", "agent", "Business applications", True),
    ("diane", "Diane Laurent (support manager)", "manager", None, False),
]


def _parse_roles() -> dict[str, tuple[str, str | None]]:
    """ITSM_AGENTS="bob:Service Desk L1,carol:Network and security"  ITSM_MANAGERS="diane"."""
    roles: dict[str, tuple[str, str | None]] = {}
    for var, role in (("ITSM_AGENTS", wf.AGENT), ("ITSM_MANAGERS", wf.MANAGER)):
        for item in os.environ.get(var, "").split(","):
            if item.strip():
                name, _, group = item.partition(":")
                roles[name.strip()] = (role, group.strip() or None)
    return roles


ROLE_MAP = _parse_roles()


# ---------------------------------------------------------------- helpers
def now():
    return common.utcnow()


def is_api() -> bool:
    return request.path.startswith("/api/")


def csrf_token() -> str:
    user = session.get("user") or g.get("user", {}).get("username", "")
    return hmac.new(app.secret_key if isinstance(app.secret_key, bytes) else app.secret_key.encode(),
                    f"csrf:{user}".encode(), hashlib.sha256).hexdigest()


def _authenticate(conn) -> dict | None:
    if AUTH_MODE == "openshift":
        username = request.headers.get("X-Forwarded-User", "").strip()
        if not username:
            return None
        email = request.headers.get("X-Forwarded-Email", "").strip() or f"{username}@{MAIL_DOMAIN}"
        user = tk.find_user(conn, username)
        role, group = ROLE_MAP.get(username, (None, None))
        if user is None or (role and user["role"] != role) or user["email"] != email:
            user = tk.ensure_user(conn, username, email, username, role, group)
        return user
    username = request.headers.get("X-Demo-User") or session.get("user")
    return tk.find_user(conn, username) if username else None


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        with common.db_conn() as conn:
            g.user = _authenticate(conn)
        if g.user is None:
            if is_api():
                return jsonify(error="authentication required"), 401
            return redirect(url_for("login", next=request.path))
        if request.method == "POST" and not is_api() and not request.headers.get("X-Demo-User"):
            if not hmac.compare_digest(request.form.get("csrf", ""), csrf_token()):
                abort(400, "invalid form token, reload the page")
        if is_api() and request.method in ("POST", "PUT") and not request.is_json \
                and not request.path.endswith("/attachments"):
            return jsonify(error="send JSON (Content-Type: application/json)"), 415
        return fn(*args, **kwargs)
    return wrapper


def payload() -> dict:
    return (request.get_json(silent=True) or {}) if is_api() else request.form.to_dict()


def to_json(t: dict) -> dict:
    keep = ("ref", "title", "description", "category", "impact", "urgency", "priority", "status", "requester",
            "assignee", "group_name", "created_at", "updated_at", "response_due", "resolution_due",
            "first_response_at", "resolved_at", "closed_at", "response_breached", "resolution_breached",
            "escalation_level", "reopen_count", "resolution_note")
    out = {k: t.get(k) for k in keep}
    for k in ("comments", "attachments", "events", "notifications"):
        if k in t:
            out[k] = t[k]
    return out


def _observe_change(before: dict | None, after: dict) -> None:
    if before and before["status"] != after["status"]:
        TRANSITIONS.labels(before["status"], after["status"]).inc()
        if after["status"] == wf.RESOLVED and after["resolved_at"]:
            RESOLUTION.labels(after["priority"]).observe((after["resolved_at"] - after["created_at"]).total_seconds())
    if before and before["first_response_at"] is None and after["first_response_at"]:
        FIRST_RESPONSE.labels(after["priority"]).observe(
            (after["first_response_at"] - after["created_at"]).total_seconds())


def ticket_action(ref: str, fn, success: str):
    """Runs one change of a ticket in one transaction, answers JSON (API) or redirects (pages)."""
    try:
        with common.db_conn() as conn:
            before = tk.get(conn, ref)
            after = fn(conn)
        _observe_change(before, after)
    except tk.NotFound:
        if is_api():
            return jsonify(error=f"{ref} not found"), 404
        abort(404)
    except wf.WorkflowError as exc:
        if is_api():
            return jsonify(error=str(exc)), exc.http_status
        flash(str(exc), "error")
        return redirect(url_for("ticket_page", ref=ref))
    log.info(success, extra={"event": {"event": success, "ticket": ref, "user": g.user["username"]}})
    if is_api():
        return jsonify(to_json(after))
    flash(success, "ok")
    return redirect(url_for("ticket_page", ref=ref))


# ---------------------------------------------------------------- request hooks and errors
@app.before_request
def _start_timer():
    g.t0 = time.time()


@app.after_request
def _count(resp):
    endpoint = request.url_rule.rule if request.url_rule else "other"
    if endpoint not in ("/metrics", "/healthz", "/readyz"):
        REQUESTS.labels(endpoint, request.method, str(resp.status_code)).inc()
        LATENCY.labels(endpoint).observe(time.time() - g.get("t0", time.time()))
    resp.headers.setdefault("X-Served-By", POD)
    return resp


@app.errorhandler(RequestEntityTooLarge)
def _too_large(_exc):
    return jsonify(error=f"file too large (max {MAX_ATTACHMENT_MB} MB)"), 413


@app.errorhandler(HTTPException)
def _http_error(exc):
    if is_api():
        return jsonify(error=exc.description), exc.code
    return exc


@app.context_processor
def _template_globals():
    return {"env": common.APP_ENV, "pod": POD, "version": VERSION, "user": g.get("user"), "wf": wf,
            "csrf": csrf_token, "auth_mode": AUTH_MODE, "attachments_enabled": bool(S3_BUCKET)}


@app.template_filter("dt")
def _dt(value):
    return common.fmt_local(value)


@app.template_filter("duration")
def _duration(seconds):
    if seconds is None:
        return ""
    late, s = seconds < 0, abs(int(seconds))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    text = (f"{d} d " if d else "") + (f"{h} h " if h else "") + f"{m} min"
    return f"{text} late" if late else text


# ---------------------------------------------------------------- operations
@app.get("/healthz")
def healthz():
    """Liveness: the process answers. No dependency here, or a DB outage would restart every pod."""
    return jsonify(status="ok")


@app.get("/readyz")
def readyz():
    """Readiness: the pod itself only. RDS is shared by every pod: checking it here would take
    ALL the pods out of the router during a Multi-AZ failover. Dependencies are metrics + alerts."""
    return jsonify(status="ready")


def check_dependencies() -> dict:
    checks = {}
    try:
        with common.db_conn() as conn:
            row = conn.execute("SELECT coalesce(max(version), 0) AS v FROM schema_migrations").fetchone()
        checks["postgres"] = row["v"] >= migrations.LATEST
    except Exception as exc:  # noqa: BLE001
        log.warning("postgres check failed: %s", exc)
        checks["postgres"] = False
    if S3_BUCKET:
        try:
            common.client("s3").head_bucket(Bucket=S3_BUCKET)
            checks["s3"] = True
        except Exception as exc:  # noqa: BLE001
            log.warning("s3 check failed: %s", exc)
            checks["s3"] = False
    for name, ok in checks.items():
        DEPENDENCY_UP.labels(name).set(1 if ok else 0)
    return checks


def _background_checks():
    while True:
        check_dependencies()
        time.sleep(CHECK_PERIOD)


@app.get("/status")
def status():
    checks = check_dependencies()
    return jsonify(env=common.APP_ENV, pod=POD, version=VERSION, auth=AUTH_MODE, schema=migrations.LATEST,
                   dependencies=checks), (200 if all(checks.values()) else 503)


@app.get("/metrics")
def metrics():
    return generate_latest(), 200, {"Content-Type": CONTENT_TYPE_LATEST}


# ---------------------------------------------------------------- login (demo mode)
@app.route("/login", methods=["GET", "POST"])
def login():
    if AUTH_MODE != "demo":
        return redirect("/")
    if request.method == "POST":
        username = request.form.get("username", "")
        with common.db_conn() as conn:
            if tk.find_user(conn, username):
                session["user"] = username
                nxt = request.args.get("next", "/")
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
        flash("unknown user", "error")
    with common.db_conn() as conn:
        users = conn.execute("SELECT username, display_name, role FROM users ORDER BY role DESC, username").fetchall()
    return render_template("login.html", users=users)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login") if AUTH_MODE == "demo" else "/")


# ---------------------------------------------------------------- pages
@app.get("/")
def home():
    return redirect(url_for("tickets_page"))


@app.get("/tickets")
@login_required
def tickets_page():
    f = {k: request.args.get(k, "") for k in ("status", "priority", "scope", "q")}
    f["status"] = f["status"] or "open"
    with common.db_conn() as conn:
        rows = tk.list_tickets(conn, g.user, f["status"], f["priority"], f["scope"], f["q"])
        pols = tk.policies(conn)
    current = now()
    for t in rows:
        t["sla"] = tk.sla_view(t, pols[t["priority"]], current)
    counters = {
        "open": sum(1 for t in rows if t["status"] in wf.OPEN_STATUSES),
        "at_risk": sum(1 for t in rows
                       if "at_risk" in (t["sla"]["response"]["state"], t["sla"]["resolution"]["state"])),
        "breached": sum(1 for t in rows if t["response_breached"] or t["resolution_breached"]),
    }
    return render_template("list.html", tickets=rows, f=f, counters=counters)


@app.get("/tickets/new")
@login_required
def new_ticket_page():
    with common.db_conn() as conn:
        cats = tk.categories(conn)
    return render_template("new.html", categories=cats)


@app.get("/tickets/<ref>")
@login_required
def ticket_page(ref):
    try:
        with common.db_conn() as conn:
            t = tk.detail(conn, g.user, ref)
            pol = tk.policies(conn)[t["priority"]]
            agents = tk.staff(conn) if wf.is_staff(g.user["role"]) else []
    except tk.NotFound:
        abort(404)
    t["sla"] = tk.sla_view(t, pol, now())
    transitions = wf.allowed_transitions(t["status"], g.user["role"], g.user["id"] == t["requester_id"])
    return render_template("ticket.html", t=t, transitions=transitions, agents=agents)


# ---------------------------------------------------------------- tickets (pages + API)
@app.post("/tickets")
@app.post("/api/v1/tickets")
@login_required
def create_ticket():
    p = payload()
    try:
        with common.db_conn() as conn:
            t = tk.create(conn, g.user, p.get("title", ""), p.get("description", ""), p.get("category", ""),
                          p.get("impact", 0), p.get("urgency", 0), now())
    except (wf.WorkflowError, ValueError) as exc:
        if is_api():
            return jsonify(error=str(exc)), getattr(exc, "http_status", 400)
        flash(str(exc), "error")
        return redirect(url_for("new_ticket_page"))
    CREATED.labels(t["priority"], t["category"]).inc()
    log.info("ticket created", extra={"event": {"event": "created", "ticket": t["ref"], "priority": t["priority"],
                                                "user": g.user["username"]}})
    if is_api():
        return jsonify(to_json(t)), 201, {"Location": f"/api/v1/tickets/{t['ref']}"}
    flash(f"Ticket {t['ref']} created (priority {t['priority']})", "ok")
    return redirect(url_for("ticket_page", ref=t["ref"]))


@app.get("/api/v1/tickets")
@login_required
def api_list():
    a = request.args
    with common.db_conn() as conn:
        rows = tk.list_tickets(conn, g.user, a.get("status", "open"), a.get("priority", ""), a.get("scope", ""),
                               a.get("q", ""), int(a.get("limit", "100")))
    return jsonify([to_json(t) for t in rows])


@app.get("/api/v1/tickets/<ref>")
@login_required
def api_get(ref):
    try:
        with common.db_conn() as conn:
            t = tk.detail(conn, g.user, ref)
            pol = tk.policies(conn)[t["priority"]]
    except tk.NotFound:
        return jsonify(error=f"{ref} not found"), 404
    out = to_json(t)
    out["sla"] = tk.sla_view(t, pol, now())
    return jsonify(out)


@app.post("/tickets/<ref>/comments")
@app.post("/api/v1/tickets/<ref>/comments")
@login_required
def add_comment(ref):
    p = payload()
    if is_api():
        public = str(p.get("public", True)).lower() not in ("false", "0", "off", "")
    else:  # an unticked checkbox sends nothing: missing = internal note
        public = p.get("public") == "true"
    return ticket_action(ref, lambda c: tk.comment(c, g.user, ref, p.get("body", ""), public, now()),
                         "Comment added")


@app.post("/tickets/<ref>/transition")
@app.post("/api/v1/tickets/<ref>/transition")
@login_required
def change_status(ref):
    p = payload()
    return ticket_action(ref, lambda c: tk.transition(c, g.user, ref, p.get("to", ""), p.get("note", ""), now()),
                         "Status changed")


@app.post("/tickets/<ref>/assign")
@app.post("/api/v1/tickets/<ref>/assign")
@login_required
def assign(ref):
    p = payload()
    username = p.get("assignee") or g.user["username"]
    return ticket_action(ref, lambda c: tk.assign(c, g.user, ref, username, now()), "Ticket assigned")


@app.post("/tickets/<ref>/priority")
@app.post("/api/v1/tickets/<ref>/priority")
@login_required
def reprioritize(ref):
    p = payload()
    return ticket_action(ref, lambda c: tk.reprioritize(c, g.user, ref, p.get("impact", 0), p.get("urgency", 0),
                                                        now()), "Priority recalculated")


@app.post("/tickets/<ref>/attachments")
@app.post("/api/v1/tickets/<ref>/attachments")
@login_required
def upload(ref):
    """multipart/form-data, field "file". Streamed to S3, never written on the pod disk."""
    if not S3_BUCKET:
        return jsonify(error="attachments are disabled (S3_BUCKET not set)"), 501
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="no file (form field 'file')"), 400
    name = secure_filename(f.filename) or "piece-jointe"
    att_id = str(uuid.uuid4())
    try:
        with common.db_conn() as conn:
            t = tk.get(conn, ref)
            if not wf.can_view(g.user["role"], g.user["id"], t["requester_id"]):
                raise tk.NotFound(ref)
            key = f"attachments/{t['id']}/{att_id}/{name}"
            s3 = common.client("s3")
            s3.upload_fileobj(f.stream, S3_BUCKET, key,
                              ExtraArgs={"ContentType": f.mimetype or "application/octet-stream"})
            size = s3.head_object(Bucket=S3_BUCKET, Key=key)["ContentLength"]
            tk.add_attachment(conn, g.user, ref, att_id, name, f.mimetype or "application/octet-stream", size, key,
                              now())
    except tk.NotFound:
        return (jsonify(error=f"{ref} not found"), 404) if is_api() else abort(404)
    if is_api():
        return jsonify(id=att_id, filename=name, size=size), 201
    flash(f"Attachment {name} added", "ok")
    return redirect(url_for("ticket_page", ref=ref))


@app.get("/tickets/<ref>/attachments/<uuid:att_id>")
@login_required
def download(ref, att_id):
    try:
        with common.db_conn() as conn:
            a = tk.attachment(conn, g.user, ref, str(att_id))
    except tk.NotFound:
        abort(404)
    obj = common.client("s3").get_object(Bucket=S3_BUCKET, Key=a["s3_key"])
    return Response(obj["Body"].iter_chunks(chunk_size=256 * 1024), mimetype=a["content_type"],
                    headers={"Content-Disposition": f'attachment; filename="{a["filename"]}"',
                             "Content-Length": str(obj["ContentLength"])})


# ---------------------------------------------------------------- reference data
@app.get("/api/v1/me")
@login_required
def me():
    return jsonify({k: g.user[k] for k in ("username", "email", "display_name", "role")})


@app.get("/api/v1/categories")
@login_required
def api_categories():
    with common.db_conn() as conn:
        return jsonify(tk.categories(conn))


@app.get("/api/v1/sla-policies")
@login_required
def api_policies():
    with common.db_conn() as conn:
        return jsonify([p.__dict__ for p in tk.policies(conn).values()])


@app.put("/api/v1/sla-policies/<priority>")
@login_required
def api_update_policy(priority):
    p = payload()
    try:
        with common.db_conn() as conn:
            tk.update_policy(conn, g.user, priority.upper(), int(p.get("response_minutes", 0)),
                             int(p.get("resolution_minutes", 0)), p.get("calendar", ""),
                             float(p.get("warn_ratio", 0.75)))
    except wf.WorkflowError as exc:
        return jsonify(error=str(exc)), exc.http_status
    except (TypeError, ValueError):
        return jsonify(error="invalid policy"), 400
    except tk.NotFound:
        return jsonify(error=f"no policy {priority}"), 404
    log.info("SLA policy changed", extra={"event": {"event": "policy", "priority": priority,
                                                    "user": g.user["username"], **p}})
    return api_policies()


# ---------------------------------------------------------------- start
def _startup():
    """Schema (normally already done by the migration Job) and demo users."""
    migrations.migrate(log)
    if AUTH_MODE == "demo":
        with common.db_conn() as conn:
            for username, name, role, group, lead in DEMO_USERS:
                u = tk.ensure_user(conn, username, f"{username}@{MAIL_DOMAIN}", name, role, group)
                if lead:
                    conn.execute("UPDATE support_groups SET lead_id = %s WHERE name = %s AND lead_id IS NULL",
                                 (u["id"], group))


try:
    _startup()
except Exception as exc:  # noqa: BLE001
    log.error("startup tasks failed (database not ready?), the pod still starts: %s", exc)

if os.environ.get("DISABLE_BACKGROUND_CHECKS") != "true":
    threading.Thread(target=_background_checks, name="dependency-checks", daemon=True).start()
