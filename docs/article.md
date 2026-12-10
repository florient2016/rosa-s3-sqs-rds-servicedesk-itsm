---
title: "ROSA in production: an ITSM ticketing platform with SLAs, escalations and notifications"
description: "Build a real business application on ROSA: an internal Service Desk. Tickets, ITIL priority matrix, business-hours SLAs, a highly available escalation engine, a transactional outbox to SQS, e-mails through SES, migrations through an Argo CD hook, OpenShift sign-in and SLA dashboards in Grafana."
tags: [rosa, openshift, aws, itsm, itil, sla, postgresql, rds, sqs, ses, argocd, gitops, keda, grafana, oauth-proxy]
---

# ROSA in production: an ITSM platform with SLAs, escalations and notifications

This project builds a real business application on **ROSA HCP** (Red Hat OpenShift Service on AWS with Hosted Control
Planes), on top of a production-grade platform: **RDS PostgreSQL**, **S3**, **SQS**, **SES**, **ECR**, a **Tekton** pipeline,
**Argo CD** across three environments (`dev`, `uat`, `prod`), **KEDA**, RDS Multi-AZ, a real domain with a certificate, and alerts.

The application is something every IT department owns: a **Service Desk**, the **incident management** tool (ITSM, *IT Service
Management*). Employees report "the VPN does not work anymore", support handles it, and the tool **guarantees response times**:
that is what an **SLA** (*Service Level Agreement*, the service commitment) is. If a target is about to be missed, the tool
warns; if it is missed, it **escalates** to a team lead, then to management. Every step sends an e-mail.

An application like this one is not allowed to "miss": a critical ticket forgotten on a Saturday morning is a factory
stopped for the whole weekend. So we will see how to write the business logic **and** make it robust: two engines
working at the same time without stepping on each other, notifications that are never lost, database migrations
without downtime, and alerts that talk about customer commitments, not only about CPU.

Everything is code: **Terraform** for AWS, **Kustomize** manifests deployed by **Argo CD**, a **Tekton** pipeline, and numbered
**Bash** scripts to chain the steps. The ROSA cluster is the only prerequisite; this project neither creates nor destroys it.

---

## Table of contents

1. [The need: what a company expects from a Service Desk](#1-the-need-what-a-company-expects-from-a-service-desk)
2. [Architecture: three components, one image](#2-architecture-three-components-one-image)
3. [The data model](#3-the-data-model)
4. [Priority: the impact × urgency matrix](#4-priority-the-impact--urgency-matrix)
5. [The life cycle of a ticket](#5-the-life-cycle-of-a-ticket)
6. [Computing an SLA in business hours](#6-computing-an-sla-in-business-hours)
7. [The SLA engine: escalations without duplicates, highly available](#7-the-sla-engine-escalations-without-duplicates-highly-available)
8. [Notifications: the transactional outbox](#8-notifications-the-transactional-outbox)
9. [Schema migrations with an Argo CD hook](#9-schema-migrations-with-an-argo-cd-hook)
10. [Who is signed in? oauth-proxy and roles](#10-who-is-signed-in-oauth-proxy-and-roles)
11. [AWS: the Terraform stacks](#11-aws-the-terraform-stacks)
12. [Deploying, step by step](#12-deploying-step-by-step)
13. [Using the application](#13-using-the-application)
14. [Steering the SLAs: metrics, Grafana, business alerts](#14-steering-the-slas-metrics-grafana-business-alerts)
15. [Failure drills](#15-failure-drills)
16. [What has been verified](#16-what-has-been-verified)
17. [Conclusion](#17-conclusion)

---

## 1. The need: what a company expects from a Service Desk

Let's start from the real requests of a support manager, not from the technology:

| The business asks | Translation in the application |
|---|---|
| "I want everyone to report their incidents in the same place" | Web form + REST API, unique reference `INC-000123` |
| "A broken payroll server comes before a printer" | Priority **P1 to P4** computed, not chosen (ITIL matrix) |
| "The ticket must go straight to the right team" | Category → **support group** |
| "We promise a response within 1 h and a resolution within 8 h for a P2" | Two **SLAs** per ticket, computed at creation |
| "Support works 8 am to 6 pm on weekdays, except for P1" | **Business hours** calendar with public holidays, P1 in **24/7** |
| "If the user does not answer, the delay is not ours" | *Waiting on requester* status: **SLA paused** |
| "I want to be warned before, not after" | **Escalation** at 75% of the target, at the breach, then at +50% |
| "People must know where their request stands" | **E-mails** at every important step |
| "In case of dispute, I must know who did what" | Immutable **audit log** |
| "Every month, I present the SLA compliance rate" | **Metrics** and a **Grafana** dashboard, alerts if < 90% |

The vocabulary is the one of **ITIL**, the framework most IT departments follow. We stay on
**incident management**: no change or problem management, no knowledge base. It is
already a real application, with real rules.

---

## 2. Architecture: three components, one image

```mermaid
flowchart LR
  U[Requesters and agents] -- HTTPS --> R[OpenShift router]
  subgraph APP["namespace env-app"]
    R --> P["oauth-proxy<br/>(uat, prod)"]
    P --> WEB["servicedesk-web<br/>2 to N pods (HPA)"]
    ENG["servicedesk-engine<br/>SLA engine, 2 pods"]
    NT["servicedesk-notifier<br/>0 to N pods (KEDA)"]
    JOB["db-migrate Job<br/>(Argo CD hook)"]
  end
  WEB -- "tickets + outbox<br/>(same transaction)" --> RDS[(RDS PostgreSQL)]
  WEB -- attachments --> S3[(S3)]
  ENG -- "due dates, escalations" --> RDS
  ENG -- publishes the outbox --> SQS[[SQS notifications]]
  SQS -- 5 failures --> DLQ[[DLQ]]
  NT -- receives --> SQS
  NT -- e-mails --> SES[Amazon SES]
  JOB -- schema --> RDS
```

| Component | What it does | Why separate |
|---|---|---|
| **web** (`app.py`) | HTML pages and `/api/v1` API: create, comment, assign, change status | must answer fast, pod count based on CPU (HPA) |
| **engine** (`engine.py`) | every 30 s: SLAs, escalations, reminders, automatic closures, notification publishing, business metrics | **background** work, which must run even when nobody uses the site |
| **notifier** (`notifier.py`) | reads SQS, sends the e-mails, records the send | depends on an external service (SES) that can slow down: isolated and scaled by KEDA |
| **db-migrate** (`migrations.py`) | brings the schema up to date | must run **before** the new pods |

It is **the same image** for all of them; only the command changes. The application only needs Python, so it uses a Red Hat
**UBI 9** image (*Universal Base Image*): free, redistributable, updated regularly and designed to run with the random user
that OpenShift enforces.

```dockerfile
FROM registry.access.redhat.com/ubi9/python-312:latest
USER 0
RUN dnf -y update --setopt=install_weak_deps=0 && dnf clean all
USER 1001
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
COPY templates/ templates/
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "8", ... "app:app"]
```

The code is split to be testable: the pure business logic (`workflow.py`, `sla.py`, `notifications.py`) touches
neither the database nor AWS. `tickets.py` holds the use cases in SQL. `app.py`, `engine.py` and `notifier.py`
only call them.

---

## 3. The data model

A simple demo application can live with a single history table. Here, the business requires a real model:

```mermaid
erDiagram
  support_groups ||--o{ users : "members"
  support_groups ||--o{ categories : "handles"
  users ||--o{ tickets : "requests"
  users ||--o{ tickets : "is assigned"
  sla_policies ||--o{ tickets : "sets the targets (priority)"
  tickets ||--o{ comments : ""
  tickets ||--o{ ticket_events : "audit"
  tickets ||--o{ attachments : "S3"
  tickets ||--o{ escalations : "one row per level reached"
  tickets ||--o{ outbox : "notifications to send"
```

A few choices deserve an explanation:

- **The reference is computed by PostgreSQL**: `ref TEXT GENERATED ALWAYS AS ('INC-' || lpad(id::text, 6, '0')) STORED`.
  No risk that two pods build the same one.
- **Due dates are stored** (`response_due`, `resolution_due`) instead of being recomputed on every display:
  they serve as an index, and they stay true even if the SLA policies are changed later (a contract does not change
  for tickets already open).
- **`ticket_events` is an audit log**: rows are added, never modified. Who changed the status, the
  priority, the assignment, and when.
- **Comments have a `public` field**: `false` = internal note between agents, never shown to the requester.
- **`escalations` has a primary key `(ticket_id, target, level)`**. That detail is the heart of the engine's robustness
  (section 7).
- **`outbox`** holds the notifications to send (section 8).

Reference data is inserted by the migration: four SLA policies, three groups (Service Desk L1, Network and security,
Business applications) and seven categories.

| Priority | Response | Resolution | Calendar |
|---|---|---|---|
| P1 Critical | 15 min | 4 h | 24/7 |
| P2 High | 1 h | 8 h | business hours |
| P3 Medium | 4 h | 24 business hours (≈ 2.5 days) | business hours |
| P4 Low | 8 h | 40 business hours (≈ 1 week) | business hours |

A manager can change them without redeploying: `PUT /api/v1/sla-policies/P3`.

---

## 4. Priority: the impact × urgency matrix

Ask a user "what priority?" and the answer is always "urgent". ITIL therefore splits it into two questions
that are easier to answer honestly:

- **Impact**: who is affected? (1 = the whole company or a site, 2 = a department, 3 = one person)
- **Urgency**: how blocked is the work? (1 = stopped, 2 = degraded, 3 = minor inconvenience)

```python
PRIORITY_MATRIX = {
    (1, 1): "P1", (1, 2): "P2", (1, 3): "P3",
    (2, 1): "P2", (2, 2): "P3", (2, 3): "P4",
    (3, 1): "P3", (3, 2): "P4", (3, 3): "P4",
}
```

A single blocked person (3, 1) gets a P3; a whole degraded department (2, 2) too. An agent can
**reclassify** the ticket upon discovering that the impact is wider: the due dates are then **recomputed from
the opening of the ticket**, not from the reclassification. Otherwise, reclassifying a late ticket would be enough to
erase the delay. Level 1 warnings already sent are forgotten (the new due dates can warn again),
but a breach stays recorded: a missed target is a fact.

---

## 5. The life cycle of a ticket

```mermaid
stateDiagram-v2
  [*] --> new: creation
  new --> assigned: assignment
  new --> in_progress
  new --> waiting_on_customer
  new --> resolved: solved at first contact
  new --> cancelled: the requester cancels
  assigned --> in_progress
  assigned --> waiting_on_customer
  assigned --> resolved
  in_progress --> waiting_on_customer: question to the requester (SLA paused)
  waiting_on_customer --> in_progress: the requester answers
  in_progress --> resolved: resolution note required
  waiting_on_customer --> resolved: no answer after 2 reminders
  resolved --> in_progress: the requester reopens
  resolved --> closed: the requester confirms, or after 5 days
  closed --> [*]
  cancelled --> [*]
```

These rules live in `workflow.py`, as data:

```python
TRANSITIONS = {
    NEW: {ASSIGNED, IN_PROGRESS, WAITING, RESOLVED, CANCELLED},
    ASSIGNED: {IN_PROGRESS, WAITING, RESOLVED, CANCELLED},
    IN_PROGRESS: {WAITING, RESOLVED, CANCELLED},
    WAITING: {IN_PROGRESS, RESOLVED},
    RESOLVED: {CLOSED, IN_PROGRESS},      # in_progress = reopened
    CLOSED: set(), CANCELLED: set(),
}
# What a requester may do on THEIR OWN ticket. Agents may do everything TRANSITIONS allows.
REQUESTER_TRANSITIONS = {(NEW, CANCELLED), (RESOLVED, CLOSED), (RESOLVED, IN_PROGRESS)}
```

Three roles: **requester** (only sees their own tickets), **agent** (sees everything, assigns, writes internal notes),
**manager** (agent + SLA changes). A requester who asks for a colleague's ticket gets a **404**, not
a 403: we do not even confirm that the ticket exists.

A few business rules encoded in `tickets.py`, all tested:

- the **first public answer of an agent** stops the response SLA (an internal note does not count: the
  requester does not see it);
- when the **requester answers** a waiting ticket, the ticket goes back to *In progress* by itself;
- an agent who starts an unassigned ticket **takes it automatically**;
- resolving requires a **resolution note** (it is e-mailed to the requester and feeds a future knowledge base).

Every change happens in **a single transaction** that writes, together: the ticket, the audit event and the
notifications. Rows are locked (`SELECT ... FOR UPDATE`): if two agents click at the same time, the second one
waits for the first and then sees the up-to-date state, instead of overwriting the other's work.

---

## 6. Computing an SLA in business hours

This is the part that looks simple and is not. A P2 opened **Friday at 5:30 pm** with a 1 h response target
is not late at 6:30 pm: support is closed. The due date is **Monday at 8:30 am**. And if Monday is a public holiday,
Tuesday 8:30 am. And the night of the daylight saving time change must not break anything.

`sla.py` contains a `Calendar` that can do two things:

```python
cal = Calendar.from_config("Europe/Paris", "08:00-18:00", "1-5", "2026-12-25")
cal.add(start, seconds)       # when will these seconds of service have elapsed?
cal.between(a, b)             # how many seconds of service between a and b?
```

`add` moves forward day by day: for each business day, it takes the 8:00-18:00 window **in the support team's time zone**
(`zoneinfo`, so daylight saving changes included), consumes what it can, and moves on to the next day. A P1 uses an
`ALWAYS` calendar (24/7) that does a simple addition.

The tests pin down cases anyone can check in their head:

```python
def test_add_crosses_the_weekend():
    # Friday 11 Dec 17:30 + 1 h = Monday 14 Dec 08:30
    assert CAL.add(paris(2026, 12, 11, 17, 30), 3600) == paris(2026, 12, 14, 8, 30)

def test_holiday_is_skipped():
    # Thursday 24 Dec 17:00 + 2 h: Friday 25 is a holiday -> Monday 28 at 09:00
    assert CAL.add(paris(2026, 12, 24, 17, 0), 2 * 3600) == paris(2026, 12, 28, 9, 0)
```

### The "waiting on requester" pause

When the agent asks a question, the ticket goes to *Waiting on requester* and `paused_at` is recorded. When the requester
answers, the service time elapsed during the pause is computed and the **resolution due date is pushed back** by that much:

```python
paused = cal.between(ticket["paused_at"], now)     # in business hours
due = cal.add(ticket["resolution_due"], paused)
```

A ticket put on hold at 10:10 and resumed at 12:10 gains exactly 2 business hours: the 17:00 due date moves to
9:00 the next day. That is one of the end-to-end tests.

### Escalation levels

For each target not met, `sla.level()` answers 0, 1, 2 or 3:

| Level | When | Who is notified | Action |
|---|---|---|---|
| 1, *at risk* | 75% of the target used (`warn_ratio`, tunable per priority) | the assigned agent, or the group mailbox | none |
| 2, *breached* | due date passed | the agent + the **group lead** | breach recorded; if nobody took the ticket, it is **assigned to the group lead** (*functional* escalation) |
| 3, *critical* | delay ≥ 50% of the target | + **all managers** | *management* escalation |

---

## 7. The SLA engine: escalations without duplicates, highly available

The engine is a loop: every `ENGINE_INTERVAL` seconds (30 by default), it runs five steps, **each in its
own transaction** (a failing step does not prevent the others):

1. **SLA**: evaluate the open tickets and escalate;
2. **waiting**: remind silent requesters (every 48 h), resolve after 2 reminders;
3. **closure**: close tickets resolved for 5 days;
4. **outbox**: publish the notifications to SQS;
5. **metrics**: count open, at-risk and late tickets, the 30-day compliance…

The high availability problem is a classic: **a single engine is a single point of failure**. If its node goes down
on a Saturday at 3 am, no more escalations until it restarts. But **two engines** risk sending **every
alert twice**. Two PostgreSQL tools solve both at once.

### `FOR UPDATE SKIP LOCKED`: sharing the work

```sql
SELECT ... FROM tickets t ...
WHERE t.status IN ('new', 'assigned', 'in_progress', 'waiting_on_customer') ...
ORDER BY t.response_due LIMIT 200
FOR UPDATE OF t SKIP LOCKED
```

The first engine locks the rows it processes. The second one, instead of waiting, **skips** the locked rows and
takes the next ones. The two replicas share the queue instead of processing it twice. If one dies in the middle of a
transaction, PostgreSQL releases its locks and the other picks those tickets up on the next cycle. That is also why
an agent editing a ticket (`FOR UPDATE` lock on the web side) never gets overwritten by the engine.

### The unique key: never escalate twice

```python
for candidate in range(1, lvl + 1):
    if conn.execute("""INSERT INTO escalations (ticket_id, target, level, created_at)
                       VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING level""", ...).fetchone():
        new_levels.append(candidate)
if new_levels:
    _escalate(conn, t, target, max(new_levels), due, now)
```

Each level reached is **recorded** in `escalations`. `ON CONFLICT DO NOTHING` only returns a row when the
insert really happened: a level already handled (by this engine on the previous cycle, or by the other replica)
triggers nothing. And the insert, the ticket update and the notification are **in the same transaction**: either
everything is done, or nothing.

A very useful side effect: if the engine was stopped for 6 hours (that case is in the tests), on restart it finds
that a P1 crossed levels 1, 2 and 3. It **records them all** but **only sends the highest**: managers
receive one "critical" e-mail, not three contradictory ones.

### Testing time

Every engine function receives `now` as a parameter instead of reading the clock. The tests can thus
travel in time on a real PostgreSQL database:

```python
with common.db_conn() as conn:          # 09:50: 83% of the response target used
    assert engine.evaluate_sla(conn, MONDAY_9 + timedelta(minutes=50)) == [(ref, "response", 1)]
with common.db_conn() as conn:          # one minute later: nothing new
    assert engine.evaluate_sla(conn, MONDAY_9 + timedelta(minutes=51)) == []
with common.db_conn() as conn:          # 10:05: breached, nobody took the ticket
    assert engine.evaluate_sla(conn, MONDAY_9 + timedelta(minutes=65)) == [(ref, "response", 2)]
    t = tk.get(conn, ref)
    assert t["response_breached"] and t["assignee"] == "lead"
```

### On the OpenShift side

```yaml
spec:
  replicas: 2                 # overlay: ENGINE_REPLICAS (1 in dev)
  template:
    spec:
      terminationGracePeriodSeconds: 60     # SIGTERM: the current cycle finishes
      topologySpreadConstraints:
        - topologyKey: topology.kubernetes.io/zone   # one engine per zone
```

No HPA or KEDA here: the engine's work does not depend on web load. The *liveness* probe checks a
"heartbeat" file rewritten on every cycle (a loop that no longer comes back gets restarted), and a PDB prevents a node
update from stopping both engines at once.

---

## 8. Notifications: the transactional outbox

Naive version: when a ticket is created, the front end writes to the database, then sends a message to SQS. What happens if the pod
dies **in between**? The ticket exists, but nobody is notified. In the other order, you can notify about a ticket
that does not exist. You cannot run one transaction that covers both PostgreSQL and SQS.

The classic answer is the **transactional outbox**: the notification is first a **database row**, written in
the **same transaction** as the ticket.

```mermaid
sequenceDiagram
  participant W as Web
  participant DB as PostgreSQL
  participant E as SLA engine
  participant Q as SQS
  participant N as Notifier
  participant S as SES
  W->>DB: BEGIN ; INSERT tickets ; INSERT ticket_events ; INSERT outbox ; COMMIT
  loop every 30 s
    E->>DB: SELECT unpublished outbox FOR UPDATE SKIP LOCKED
    E->>Q: SendMessageBatch (10 per call)
    E->>DB: published_at = now()
  end
  N->>Q: ReceiveMessage (10, 20 s wait)
  N->>DB: already sent? (notification_deliveries)
  N->>S: SendEmail
  N->>DB: INSERT notification_deliveries
  N->>Q: DeleteMessage
```

Every link tolerates failure:

- **SQS does not answer**: rows stay in `outbox` with `attempts` and `last_error`, and go out again on the next
  cycle. The test simulates an SQS that accepts one message out of two: exactly half are marked published.
- **The engine publishes and then dies before recording `published_at`**: the message goes out twice. The notifier recognizes it
  by its identifier (`notification_deliveries`, primary key) and answers `duplicate` without sending the e-mail again.
- **SES rejects or slows down**: the message is not deleted, SQS delivers it again after 60 s; after **5 failures** it goes
  to the **DLQ** and an alert fires.
- **Too many e-mails at once** (100 tickets created by a script): the engine publishes the queue depth as a metric,
  and **KEDA** starts notifiers (from 0 to N) based on it.

The result is **at-least-once** delivery with deduplication: that is what real tools do.

The e-mail text is built by `notifications.py`, from the type and the data of the message:

```
Subject: [INC-000042] SLA breached: VPN unreachable
The resolution target of ticket INC-000042 (priority P2) is breached.
Due: 07/12/2026 17:00. Assigned to: Bob Leroy (L1 agent).

View the ticket: https://servicedesk-prod.example.com/tickets/INC-000042
```

In `dev`, `NOTIFY_MODE=log`: e-mails are written to the notifier logs, nothing goes out. In `prod`,
`NOTIFY_MODE=ses` with the sender address `NOTIFY_SENDER` (section 11). The history of the e-mails actually sent
is shown on the ticket page, for agents.

---

## 9. Schema migrations with an Argo CD hook

A tiny application can get away with `CREATE TABLE IF NOT EXISTS` at pod startup. That works for one table; for a real model
that evolves, you need **versioned migrations**: `migrations.py` holds a numbered list, the
`schema_migrations` table remembers the last one applied, and a PostgreSQL **advisory lock** (`pg_advisory_lock`) prevents
two simultaneous runs.

The real question is **when** to run them. The schema must be up to date **before** the new code starts,
and a failure must **stop** the deployment. Argo CD can do that with **hooks** and **sync waves**:

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: servicedesk-db-migrate
  annotations:
    argocd.argoproj.io/hook: Sync
    argocd.argoproj.io/hook-delete-policy: BeforeHookCreation
    argocd.argoproj.io/sync-wave: "-1"
spec:
  backoffLimit: 3
  template:
    spec:
      serviceAccountName: servicedesk-web      # allowed to read the database secret
      containers:
        - name: migrate
          image: servicedesk
          command: ["python", "migrations.py"]
```

| Wave | Objects | Why |
|---|---|---|
| -2 | ServiceAccounts, ConfigMap (annotation added by the overlay to the `configMapGenerator`) | the Job needs them |
| -1 | **Migration Job** | Argo CD **waits for it to succeed** |
| 0 | Deployments, Services, HPA… | the new code finds the right schema |

If the Job fails, the sync stops: **the old version keeps running** on the old schema, and
the Argo CD application goes into error. `BeforeHookCreation` deletes the old Job right before creating a new one (a Job
is immutable, it cannot be modified): the last one stays visible so you can read its logs.

A production rule to keep in mind: during a rolling update, **the old and new versions
run together**. A migration must therefore stay compatible with the previous version: add columns or
tables; do not rename or drop anything in the same release (do it in the next one).

The pods also call `migrate()` at startup: it does nothing once the Job has run, but it lets you start
the application on a developer workstation with nothing more than an empty database.

---

## 10. Who is signed in? oauth-proxy and roles

A Service Desk cannot do without authentication: you need to know **who** reports, **who** answers, and prevent an
employee from reading other people's tickets.

We do not reinvent password management. OpenShift already authenticates users with the cluster's identity
provider (company SSO, LDAP, GitHub…). It is enough to put an **oauth-proxy** in front of the application,
the same component that protects the OpenShift monitoring console:

```mermaid
sequenceDiagram
  participant N as Browser
  participant R as Router
  participant P as oauth-proxy (sidecar :4180)
  participant O as OpenShift OAuth
  participant A as Application (:8080)
  N->>R: GET /tickets
  R->>P: (Service servicedesk-web, port http -> 4180)
  P-->>N: redirect to the OpenShift sign-in
  N->>O: username + password (or SSO)
  O-->>P: token
  P->>A: GET /tickets + X-Forwarded-User: jdoe + X-Forwarded-Email
  A-->>N: the list of THEIR tickets
```

It is a **Kustomize component** (`deploy/app/components/openshift-auth`), enabled when `AUTH_MODE=openshift` (uat and
prod). It adds the container to the web pod, points the Service `http` port to the proxy, allows the router
**only** on port 4180 (NetworkPolicy), and annotates the ServiceAccount so that OpenShift agrees to redirect to
the Route (`oauth-redirectreference`) and, if there is one, to the real domain (`oauth-redirecturi`).

Why can the application trust the `X-Forwarded-User` header? Because **nobody else can send it**:
from outside, traffic necessarily goes through the proxy, which overwrites that header. The application's port 8080 can only be reached
from the namespace itself and from Prometheus (which reads `/metrics` on a dedicated Service port).

**Roles** come from the configuration:

```bash
export ITSM_AGENTS="jdoe:Service Desk L1,msmith:Network and security"   # agent:group
export ITSM_MANAGERS="cmartin"
```

Anyone else who signs in is created automatically as a **requester** on their first visit. In `dev`,
`AUTH_MODE=demo` shows a page to pick a fictitious user (Alice the requester, Bob the L1 agent, Carol from
network, Diane the support manager…): handy to test permissions without creating accounts.

The other classic protections are there: a session cookie signed by a key shared by all pods (Secret
`servicedesk-session`, created by `40-gitops.sh`, never in Git), `HttpOnly`, `Secure`, `SameSite=Lax`, and a **CSRF
token** in every form. The API only accepts JSON, which a third-party site cannot send without the browser's
consent.

---

## 11. AWS: the Terraform stacks

The infrastructure is split into four stacks, each with its own remote state in a per-environment S3 bucket
(`<env>-tfstate-<account>-<region>`, versioned, encrypted, TLS only) with native S3 locking (`use_lockfile = true`,
Terraform ≥ 1.10). The scripts read the VPC and the private worker subnets from the cluster (`rosa describe cluster`), so you
never type an ID by hand.

| Stack | Content |
|---|---|
| `00-bootstrap` | the state bucket of the environment (local state) |
| `10-infra` | RDS PostgreSQL, S3, SQS + DLQ, SES identity (optional), two dedicated database subnets, SSM bastion |
| `20-cd` | ECR `<env>/servicedesk`, IAM roles for the pods, Grafana and the pipeline |
| `30-edge` | Route 53 record + cert-manager IAM role |

Once `20-infra.sh dev` and `30-cd.sh dev` have run, the AWS console shows the resources of the environment, all named `dev-…`:

![RDS console: instance dev-infra-postgres, PostgreSQL, db.t4g.micro, Available](images/rds-postgres.png)
*The dev database: a single-AZ db.t4g.micro instance, enough for dev (Multi-AZ in uat and prod).*

![S3 console: buckets dev-infra-appdata and dev-tfstate](images/s3-buckets.png)
*Two buckets per environment: the attachments (dev-infra-appdata-…) and the Terraform state (dev-tfstate-…).*

![SQS console: queues dev-infra-notifications and dev-infra-notifications-dlq](images/sqs-queues.png)
*The notification queue and its dead-letter queue, both encrypted with SSE-SQS.*

![EC2 console: three ROSA worker nodes m5.xlarge and the dev-infra-bastion t3.micro](images/ec2-workers-bastion.png)
*The three ROSA worker nodes and the small SSM bastion of dev (no public IP, no SSH key).*

**`10-infra`**
- **RDS PostgreSQL 16**, encrypted, `rds.force_ssl = 1`, in two dedicated subnets whose route table only holds the VPC
  local route. `manage_master_user_password = true` lets **RDS generate the password** and keep it in **Secrets Manager**:
  Terraform never sees it. Multi-AZ, 7 days of backups, deletion protection and a final snapshot in prod.
- The queue is called `<env>-infra-notifications`: **60 s** visibility (an e-mail takes less than a second), **5
  attempts** before the DLQ (SES can throttle for a moment), **4 days** retention (a weekend of SES
  outage loses nothing).
- The bucket keeps the **attachments** (`attachments/<ticket>/<id>/<name>`): 30 days in dev, 365 in prod.
- A small **SSM bastion** (no public IP, no SSH key, no inbound rule) gives administrative access to the database.
- **Optional**: `ses.tf` creates the sender identity if `NOTIFY_SENDER` is set.

```hcl
resource "aws_sesv2_email_identity" "sender" {
  count          = var.notification_sender == "" ? 0 : 1
  email_identity = var.notification_sender
}
```

AWS sends a verification e-mail to that address: click the link once. Careful: a new SES account is in the
**sandbox**: it only writes to verified addresses, 200 per day. For real use, request production access in
the SES console.

**`20-cd`**: pods get AWS access through **STS**, never through access keys. ROSA HCP clusters register their OIDC issuer as an
identity provider in IAM, and OpenShift turns an `eks.amazonaws.com/role-arn` annotation on a ServiceAccount into temporary
credentials. Each IAM role trusts only one ServiceAccount, and has strictly what it needs:

| Role | RDS secret | S3 | SQS | SES |
|---|---|---|---|---|
| `<env>-cd-servicedesk-web` | read | `attachments/*` read and write | none | none |
| `<env>-cd-servicedesk-engine` | read | none | send + queue depth | none |
| `<env>-cd-servicedesk-notifier` | read | none | receive, delete | `ses:SendEmail` **only from** `NOTIFY_SENDER` |

```hcl
condition {
  test     = "StringEquals"
  variable = "ses:FromAddress"
  values   = [statement.value]      # the notifier cannot impersonate anyone else
}
```

The web tier has **no SQS permission at all**: thanks to the outbox, it only writes to PostgreSQL.

---

## 12. Deploying, step by step

**Prerequisites.** A **ROSA HCP** cluster in state `ready` (at least 3 `m5.xlarge` nodes for the three environments);
`aws` (v2), `rosa`, `oc` (cluster-admin), `terraform` ≥ 1.10, `jq`, `git`, `openssl`, `python3`, `skopeo` or `podman`
(`./scripts/install-prereqs.sh` installs what is missing on Linux or WSL2). The resource names (`dev-infra-postgres`,
`dev-app`…) only depend on the environment: if something else on the same cluster and account already uses them, remove it
first or use another cluster or account.

![oc get nodes: three worker nodes Ready](images/oc-get-nodes.png)
*The cluster used for this article: ROSA HCP with three worker nodes.*

**0. The repository.** Argo CD reads Git and CI writes the image tags to it: you need your own repository
and a fine-grained GitHub token with "Contents: read and write" on it.

```bash
git init && git add -A && git commit -m "servicedesk: initial import" && git branch -M main
git remote add origin https://github.com/<your-account>/rosa-servicedesk-itsm.git && git push -u origin main
```

**1. Configuration.** Everything specific to your company lives in `config/`:

```bash
cp config/common.env.example config/common.env
for e in dev uat prod; do cp config/$e.env.example config/$e.env; done
```

In `common.env`, besides the region, the cluster and the repository: the **support hours** (`BUSINESS_HOURS`,
`BUSINESS_DAYS`, `BUSINESS_HOLIDAYS`, `BUSINESS_TZ`), the **reminder** and closure delays, and the e-mail **sending mode**.
In `uat.env` and `prod.env`: `ITSM_AGENTS` and `ITSM_MANAGERS` with real OpenShift user names.

**2. The shared operators** (once per cluster): `./scripts/05-platform.sh dev` installs OpenShift GitOps (Argo CD),
OpenShift Pipelines (Tekton), the Custom Metrics Autoscaler (KEDA) and cert-manager from the `platform/` folder.

![Installed Operators: Custom Metrics Autoscaler, Grafana Operator, OpenShift GitOps, OpenShift Pipelines](images/installed-operators.png)
*Installed Operators seen from dev-monitoring: the shared operators, plus the Grafana operator that Argo CD installs in the namespace.*

**3. The dev environment.**

```bash
./scripts/00-check-prereqs.sh dev
./scripts/20-infra.sh dev        # RDS, S3, SQS + DLQ, (SES), bastion: ~10 min
./scripts/30-cd.sh dev           # ECR dev/servicedesk, roles web / engine / notifier / pipeline
./scripts/35-edge.sh dev         # DNS name + cert-manager role, if BASE_DOMAIN
./scripts/40-gitops.sh dev       # overlays in Git, namespaces, secrets, Argo CD, first build, then the app
```

`40-gitops.sh` renders the Kustomize overlay of the environment from the Terraform outputs and `config/<env>.env`, commits it,
creates the namespaces, the Argo CD project, the CI secrets (the GitHub token is asked at the keyboard, never
written to a file) and the `servicedesk-session` Secret (cookie key and oauth-proxy secret) with `openssl rand`.

**Order matters.** A fresh overlay carries the placeholder image tag `none`: no image exists in ECR yet. If Argo CD
synced the application at that point, the migration Job (a `Sync` hook in wave -1) would sit in `ImagePullBackOff` on
`dev/servicedesk:none`, and Argo CD would wait on it forever without ever creating the Deployments. So the script
creates `dev-cicd` and `dev-monitoring` first, starts the **first pipeline run** (tests, build with buildah, ECR scan, tag
update in Git) and **waits for it** (up to 30 minutes, `FIRST_BUILD_TIMEOUT`). Only once the overlay has a real tag does it
create `dev-app`, and Argo CD deploys: wave -2, migration Job, then the pods. If the build fails or takes longer, the
script stops with the command to read the logs: fix, push, run it again (it is idempotent and reuses a run in progress).
Then add the GitHub webhook it prints, so that every following push is built. In dev, Argo CD syncs automatically
(`prune` and `selfHeal`); in prod, a human syncs after reviewing the change.

The Applications are compared with `ServerSideDiff=true`: the fields that the Tekton and OpenShift admission webhooks
add by default (`kind: Task` in a `taskRef`, for example) do not show up as a permanent *OutOfSync*. Right after the
first sync, `dev-monitoring` may be *Degraded* for a few minutes: that is OLM installing the Grafana operator.
<<<<<<< HEAD
=======

![Pods of dev-cicd: EventListener running, fetch-source, ecr-prepare and build-push completed](images/pipeline-pods-dev-cicd.png)
*The first pipeline run in dev-cicd: one pod per task (fetch-source, ecr-prepare, build-push…), next to the EventListener that receives the GitHub webhook.*

![ECR repository dev/servicedesk with images git-e4bf807 and git-a01ce38](images/ecr-images.png)
*Each build pushes an immutable tag git-<commit> to ECR dev/servicedesk; the pipeline then writes it in the dev overlay.*

![Argo CD: dev-app, dev-cicd and dev-monitoring Healthy and Synced](images/argocd-applications.png)
*Once the overlay has a real tag: the three Applications of dev are Synced and Healthy.*

![OpenShift topology of dev-app: web, engine, notifier Deployments and the migrate Job](images/topology-dev-app.png)
*Topology of dev-app: the web front, the SLA engine, the notifier (scaled by KEDA) and the migration Job run by the Argo CD hook.*
>>>>>>> 3ded902 (ROSA in production: an ITSM platform with SLAs, escalations and notifications)

**4. End-to-end verification.**

```bash
./scripts/50-verify.sh dev
```

The script does not stop at a `curl`: it plays **the full life cycle of a ticket** through the API. It opens a
port-forward to a web pod and presents itself with the headers the proxy would send (or `X-Demo-User` in dev):

```
[ OK ] INC-000001 created: priority P3, group Service Desk L1, answer due 2026-12-08T08:00:00+00:00
[ OK ] first response recorded
[ OK ] 3 notifications sent (mode log)
[ OK ] resolved within the SLA
[ OK ] INC-000001 closed by the requester
```

and prints the ticket's audit log, the state of the SQS queues, KEDA and the alerts.

![Service Desk ticket list in dev showing INC-000001 End-to-end test dev, P3, assigned, SLA met](images/app-tickets.png)
*The ticket created by 50-verify.sh, seen as an agent: response SLA met, resolution on time. The footer shows the pod and the deployed version (git-e4bf807).*

**5. uat then prod.** Nothing is rebuilt: the tested image is **promoted** (copied from one ECR repository to the next with
skopeo, and its tag written to the next overlay in Git). Promotion to prod goes through a pull request.

```bash
./scripts/20-infra.sh uat && ./scripts/30-cd.sh uat && ./scripts/35-edge.sh uat && ./scripts/40-gitops.sh uat
./scripts/60-promote.sh dev uat       # copies the image, writes its tag in the uat overlay
./scripts/40-gitops.sh uat && ./scripts/50-verify.sh uat     # now creates uat-app
./scripts/20-infra.sh prod && ./scripts/30-cd.sh prod && ./scripts/35-edge.sh prod && ./scripts/40-gitops.sh prod
./scripts/60-promote.sh uat prod      # pull request to approve and merge
./scripts/40-gitops.sh prod && ./scripts/65-sync.sh prod && ./scripts/50-verify.sh prod
```

The first `40-gitops.sh` of uat and prod prepares everything but the application itself: there is no tag to deploy yet,
and it says so. After the first promotion, run it again to create `<env>-app`; later promotions only need
`60-promote.sh` (and `65-sync.sh prod`).

In uat and prod, `render-overlays.sh` adds the `openshift-auth` component: the first visit redirects to the OpenShift
sign-in page. With `BASE_DOMAIN` set, each environment also gets a real address (`servicedesk-<env>.<domain>`) with a
**Let's Encrypt** certificate obtained by cert-manager through the Route 53 DNS-01 challenge.

---

## 13. Using the application

Sign in as **Alice** (requester) and create a ticket: "VPN unreachable", category *Network / VPN*, impact
*Department or team*, urgency *Work stopped*. The application computes **P2**, routes it to **Network and security** and
shows both due dates. The notifier log shows the acknowledgement sent to Alice and to the group.

Sign in again as **Carol** (network agent). The list shows, for each ticket, the state of both SLAs (*on time*,
*at risk*, *breached*) and the remaining time **in business hours**. On the ticket, the progress bar fills up.
Answer publicly "Can you test over 4G?" and move the ticket to *Waiting on requester*: the response target
is **met**, the resolution clock is **paused**.

As **Alice**, answer "Same problem over 4G": the ticket goes back to *In progress* by itself, and the resolution due date
moved by the time spent waiting. As **Carol**, resolve with a note. As **Alice**, confirm: the ticket is closed.
As **Diane** (manager), the ticket page shows the whole **audit history** and the **e-mails sent**.

The same through the API:

```bash
H='-H X-Demo-User:alice -H Content-Type:application/json'     # in dev
curl $H -X POST https://<address>/api/v1/tickets \
  -d '{"title":"VPN unreachable","description":"Since this morning","category":"Network / VPN","impact":2,"urgency":1}'
curl -H X-Demo-User:carol https://<address>/api/v1/tickets/INC-000001 | jq .sla
```

To see an escalation without waiting an hour, shorten the P4 policy as Diane, then create a P4:

```bash
curl -H X-Demo-User:diane -H Content-Type:application/json -X PUT https://<address>/api/v1/sla-policies/P4 \
  -d '{"response_minutes":2,"resolution_minutes":10,"calendar":"24x7"}'
```

Two minutes later, the ticket is *breached*, assigned to the lead of the L1 group, and the engine wrote it to its logs
(`"event": "escalation", "sla_level": 2`). Then put the original policy back (480 / 2400 / business).

---

## 14. Steering the SLAs: metrics, Grafana, business alerts

A Service Desk is steered by its numbers. On every cycle, the engine computes metrics from the database that
Prometheus (OpenShift user workload monitoring, enabled by default on ROSA) scrapes:

| Metric | Meaning |
|---|---|
| `itsm_tickets_open{priority, status}` | the stock |
| `itsm_sla_at_risk{target, priority}` | tickets past 75% of their target |
| `itsm_sla_breached_open{target, priority}` | open tickets already late |
| `itsm_sla_compliance_ratio{target}` | share of tickets of the last 30 days that met their target |
| `itsm_backlog_oldest_age_seconds{priority}` | age of the oldest open ticket |
| `itsm_sla_escalations_total{target, level, priority}` | escalations done |
| `itsm_outbox_pending`, `itsm_queue_messages{queue, state}` | pending notifications (and the KEDA target) |
| `itsm_engine_last_cycle_timestamp_seconds` | is the engine alive? |

The web tier adds the activity counters (`itsm_tickets_created_total`, `itsm_ticket_transitions_total`) and the
histograms of actual times (`itsm_first_response_seconds`, `itsm_resolution_seconds`). Since both engines publish
the same value, the queries take the `max()`: a replica going down skews nothing.

The **"Service Desk ITSM (env)"** Grafana dashboard, deployed by Argo CD in `<env>-monitoring` with the community Grafana
operator, starts with what the support manager cares about (compliance, late P1s, tickets at risk, stock by priority, p50/p90 times),
then the activity, then the platform (dependencies, engine, queues, pods) and finally RDS and SQS through CloudWatch. Grafana reads
Prometheus through the Thanos querier "tenancy" port (9092), so it only sees its own environment, and CloudWatch through its own
read-only STS role.

The **alerts** follow the same logic, in two families:

| Family | Alert | Severity |
|---|---|---|
| platform | `ServiceDeskWebDown`, `ServiceDeskWebNotRedundant`, `ServiceDeskDependencyDown` | critical / warning |
| platform | `ServiceDeskSlaEngineStopped`: no cycle for 5 min | **critical**: nothing is watched anymore, and users notice nothing |
| notifications | `ServiceDeskOutboxBacklog`, `ServiceDeskQueueBacklog`, `ServiceDeskDeadLetters` | warning |
| **business** | `ServiceDeskP1Breached`: a late P1 | **critical** |
| **business** | `ServiceDeskSlaAtRisk`: more than 10 tickets at risk | warning |
| **business** | `ServiceDeskSlaComplianceLow`: under 90% over 30 days (and at least 20 tickets measured) | warning |

Each alert points to a section of `docs/runbook.md`. For business alerts, the runbook does not talk about pods: it
describes the **major incident process** (named incident lead, communication update every 30 minutes, post-incident review)
and the SQL query that shows which group and which priority drag compliance down.

---

## 15. Failure drills

```bash
./scripts/70-ha-test.sh uat pods        # deletes a web pod, an SLA engine and a notifier
./scripts/70-ha-test.sh uat load 100    # 100 tickets at once = 200 e-mails
./scripts/70-ha-test.sh prod failover   # RDS Multi-AZ failover
./scripts/75-restore-test.sh prod 15    # point-in-time restore into a copy
```

During each drill, a probe calls `/healthz` (the pod) and `/status` (the pod and the database) every second, and counts
the errors a user would see. What to look for:

- **pods**: no user-facing error (at least 2 web pods); the surviving engine keeps escalating alone,
  without duplicates, while Kubernetes replaces the other one;
- **load**: the SQS queue grows, KEDA starts notifiers, the queue drains, then KEDA goes back to the minimum 5 minutes
  later;
- **failover**: `/status` fails for about a minute, `/healthz` never. The engine may miss a cycle and catches up on
  the next one: an escalation can be **delayed** by 30 s, never **lost** or **doubled**;
- **restore**: the script counts the tickets in the copy and measures the restore time, your real RTO.

---

## 16. What has been verified

`./scripts/lint.sh` groups everything that can be checked without an AWS account or a cluster, and also runs in GitHub Actions:

- `terraform fmt` and `terraform validate` of the four stacks (AWS provider 6.75);
- `shellcheck`, `yamllint`;
- `ruff` and **52 Python tests**. 48 need nothing: business calendar (weekend, public holidays, daylight saving change),
  priority matrix, life cycle and permissions, message format. **4 end-to-end scenarios** run on a real
  PostgreSQL 16 when `TEST_DATABASE_URL` is set: P2 with warning, functional escalation, pause and resolution; P1
  escalated up to the managers after the engine was stopped for 6 h on a Saturday; reminders then automatic resolution and
  closure; requester isolation and an outbox with an SQS that fails one time out of two;
- rendering of the dev, uat (with oauth-proxy and a real domain) and prod overlays, `kustomize build` and `kubeconform`.

The application also ran locally (web + engine on PostgreSQL) and was used through the API and the pages:
demo sign-in, CSRF token (a form without a token is rejected), permissions (a requester can neither resolve nor read
someone else's ticket), SLA pause and resume, notifications delivered and visible on the ticket.

The **dev environment** was then deployed for real on a ROSA HCP cluster (three `m5.xlarge` workers, us-east-1) with the
scripts of section 12: Terraform stacks, first pipeline run (tests, buildah build, ECR scan, tag in Git), Argo CD sync with the
migration hook, KEDA, and `50-verify.sh dev` green from ticket creation to closure. The screenshots of this article come
from that deployment.

What **has not** been run yet: uat and prod (oauth-proxy, custom domain with Let's Encrypt, promotion through a pull request),
SES in `ses` mode and the RDS Multi-AZ failover.

To tear down, one environment at a time: `./scripts/99-destroy.sh <env>` deletes the Argo CD applications (and everything they
deployed, a sync stuck on the migration hook included), the namespaces, then the Terraform stacks of that environment only
(ECR images, RDS, S3, SQS, IAM roles), `--purge-state` also removes the Terraform state bucket, and the rendered overlays of the
environment are removed from Git so that the next deployment starts clean; in prod it lifts the database protection and keeps a
final snapshot. `./scripts/check-leftovers.sh <env>` then lists what really still exists. The shared operators and the ROSA
cluster are not touched.

---

## 17. Conclusion

We built an application that **looks like what you find in a company**, and saw that robustness is not
only a matter of pods:

- the **business rules** (priority, life cycle, permissions, business calendar) are pure, tested code, readable by the business;
- **time** is a parameter, which makes testable what is usually impossible to test ("what happens on
  Friday at 5:30 pm?");
- **the database does the hard work**: `SKIP LOCKED` locks to share the work, unique keys for
  idempotency, transactions so a change is never separated from its notification;
- **notifications** go through an outbox, a queue and an idempotent consumer: at least once, never
  twice for the user;
- the **deployment** migrates the schema before the code, and stops cleanly if the migration fails;
- **monitoring** speaks the customer's language: "2 late P1s", not only "CPU at 80%".

Ideas to go further: read roles from directory groups instead of a list, a self-service portal
with a knowledge base, problem and change management, a Teams or Slack channel in addition to e-mail,
monthly PDF reports generated by a CronJob, and Argo Rollouts to deploy prod progressively.

```bash
./scripts/05-platform.sh dev
./scripts/20-infra.sh dev && ./scripts/30-cd.sh dev && ./scripts/35-edge.sh dev && ./scripts/40-gitops.sh dev
./scripts/50-verify.sh dev
# ... tickets, escalations, promotions, drills ...
./scripts/99-destroy.sh dev --purge-state
```
