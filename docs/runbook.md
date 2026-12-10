# Incident runbook: Service Desk ITSM

This document says what to do when an alert fires. Each alert in
`deploy/app/base/alerts.yaml` points to a section below.

In every command, replace `<env>` with `dev`, `uat` or `prod`.

## First of all: the 5 first-look commands

```bash
oc -n <env>-app get pods -l app=servicedesk -o wide           # what runs, where, since when
oc -n <env>-app get hpa,scaledobject,job                        # how many pods, how many wanted, migration
oc -n openshift-gitops get application <env>-app                # do Git and the cluster agree?
curl -sk https://<address>/status | jq .                        # RDS, S3, schema up to date?
oc -n <env>-app logs deploy/servicedesk-engine --tail=50        # latest escalations and errors of the SLA engine
```

Golden rule of GitOps: **do not fix things by hand on the cluster**. Argo CD would restore
the state from Git (selfHeal). Fix it in Git, or go back to the previous commit (`git revert`).
The only exception: a one-off emergency action (restart a pod, purge a queue) that changes
no manifest.

---

## ServiceDeskWebDown

**What it means**: no web pod has answered for 3 minutes. Nobody can open or follow a ticket anymore: warn the users through another channel (phone, chat).

**Diagnosis**
1. `oc -n <env>-app get pods -l component=web`: do the pods exist?
   - `ImagePullBackOff`: the image does not exist in ECR `<env>/servicedesk`. Check the tag in
     `deploy/app/overlays/<env>/kustomization.yaml` and `aws ecr describe-images --repository-name <env>/servicedesk`.
     In uat/prod, was the image actually copied by `60-promote.sh`?
   - `CrashLoopBackOff`: `oc -n <env>-app logs <pod> --previous`. Is a variable missing from the ConfigMap?
     Does the `servicedesk-session` Secret exist (`oc -n <env>-app get secret servicedesk-session`)? If not, run `40-gitops.sh <env>` again.
   - Migration Job in `ImagePullBackOff` on `<env>/servicedesk:none`, no Deployment at all: the overlay still has the
     placeholder tag, no image was ever built or promoted. Argo CD waits on the Job and never creates the pods.
     dev: `oc -n dev-cicd get pipelinerun`, then `./scripts/40-gitops.sh dev` (it starts or waits for the first build,
     then stops the stuck sync and deploys the new tag). uat/prod: `./scripts/60-promote.sh`, then `./scripts/40-gitops.sh <env>`.
     By hand: once the tag is in Git, `oc -n openshift-gitops patch application <env>-app --type merge -p '{"status":{"operationState":{"phase":"Terminating"}}}'`,
<<<<<<< HEAD
     `oc -n <env>-app delete job servicedesk-db-migrate`, then `./scripts/65-sync.sh <env> app`.
=======
     `oc -n <env>-app patch job servicedesk-db-migrate --type merge -p '{"metadata":{"finalizers":null}}'` (finalizer of the Argo CD hook), `oc -n <env>-app delete job servicedesk-db-migrate`, then `./scripts/65-sync.sh <env> app`.
>>>>>>> 3ded902 (ROSA in production: an ITSM platform with SLAs, escalations and notifications)
   - Pods never created after a sync: the **migration Job** failed and Argo CD stopped before the Deployments
     (`oc -n <env>-app logs job/servicedesk-db-migrate`). The old version keeps running: that is on purpose.
   - `Pending`: no more room on the nodes (`oc describe pod`, Events section).
2. Was there a deployment just now? `oc -n openshift-gitops get application <env>-app -o jsonpath='{.status.history[-1]}'`.

**Action**
- Bad version: `git revert <tag commit>` then `git push` (dev/uat sync by themselves, prod: `./scripts/65-sync.sh prod`).
- Immediate rollback without waiting for Git (emergency): in the Argo CD console, *History and rollback*, pick the previous version. Then remember to align Git, otherwise the next sync will bring the bad version back.

## ServiceDeskWebNotRedundant

**What it means**: only one web pod in uat or prod for 15 minutes. Losing a node or a zone would cut the service.

**Diagnosis**: `oc -n <env>-app get hpa servicedesk-web` (minReplicas must be ≥ 2) and `oc -n <env>-app get pods -o wide` (pods Pending? nodes in a single zone?).

**Action**: if the HPA is right but the pods do not start, look at the events (`oc get events -n <env>-app --sort-by=.lastTimestamp`). Add nodes if needed (`rosa edit machinepool`).

## ServiceDeskDependencyDown

**What it means**: the front end has not reached `postgres`, `s3` or `sqs` for 5 minutes.

**Diagnosis**
- `postgres`: `aws rds describe-db-instances --db-instance-identifier <env>-infra-postgres --query 'DBInstances[0].[DBInstanceStatus,MultiAZ,AvailabilityZone]'`.
  Status `rebooting` or `modifying`: a Multi-AZ failover or maintenance is in progress; it lasts 1 to 2 minutes.
  Also look at the events: `aws rds describe-events --source-identifier <env>-infra-postgres --source-type db-instance --duration 60`.
- `postgres` at 0 but the database is available: the schema is not up to date (`/status` compares the schema version with the code version):
  did the migration Job run? `oc -n <env>-app get job servicedesk-db-migrate`.
- `s3`: a permissions problem? `oc -n <env>-app logs deploy/servicedesk-web | grep -i denied`. Does the IAM role
  `<env>-cd-servicedesk-web` exist, and is the `eks.amazonaws.com/role-arn` annotation on the ServiceAccount the right one?
- Regional AWS outage: [AWS Health Dashboard](https://health.aws.amazon.com/health/status).

**Action**: nothing to do on the application during an RDS failover: pods stay ready (the readiness probe does not depend on the database),
requests fail for a few seconds and then resume. If RDS is stopped or deleted, see "Restoring the database" below.

## ServiceDeskSlaEngineStopped

**What it means**: no complete SLA engine cycle for 5 minutes. **No due date is watched anymore**:
no warning to agents, no escalation, and notifications stay in the outbox. The service looks normal to
users, which is what makes this failure dangerous.

**Diagnosis**
1. `oc -n <env>-app get pods -l component=engine`: running? `oc -n <env>-app logs -l component=engine --tail=30`.
2. The `step sla failed` / `step outbox failed` lines say which step fails (database, SQS permissions…).
3. A cycle that never ends (blocked query): `statement_timeout` cuts a query after 15 s; look at the locks
   from the bastion: `select pid, state, wait_event_type, query from pg_stat_activity where application_name like 'servicedesk%';`

**Action**: restarting the engine loses nothing (`oc -n <env>-app rollout restart deploy/servicedesk-engine`): on the next cycle,
it catches up on every missed escalation level and only sends the highest one. Escalations already done are never redone
(`escalations` table, unique key).

## ServiceDeskOutboxBacklog

**What it means**: notifications have been waiting for more than 10 minutes in the `outbox` table: the engine cannot publish them to SQS.

**Diagnosis**: `oc -n <env>-app logs -l component=engine | grep -i "not published\|outbox"`. From the bastion:
`select id, kind, attempts, last_error from outbox where published_at is null order by id limit 20;`.
`AccessDenied`: IAM role `<env>-cd-servicedesk-engine` or ServiceAccount annotation. If ServiceDeskSlaEngineStopped fires too, start there.

**Action**: fixing the cause is enough: the outbox is republished automatically, in order. Nothing is lost.

## ServiceDeskQueueBacklog

**What it means**: more than 200 e-mails have been waiting in SQS for 10 minutes. The notifiers cannot keep up.

**Diagnosis**
1. `oc -n <env>-app get scaledobject servicedesk-notifier`: READY and ACTIVE must be True. Otherwise
   `oc -n <env>-app describe scaledobject servicedesk-notifier` (Thanos token, KEDA operator in `openshift-keda`).
2. `oc -n <env>-app logs -l component=notifier --tail=50`: `Throttling` = SES quota reached (sandbox: 1 e-mail/s, 200 per day).

**Action**: SES quota: request an increase in the SES console. Otherwise increase `NOTIFIER_REPLICAS_MAX` in
`config/<env>.env`, then `./scripts/render-overlays.sh <env>`, commit, push.

## ServiceDeskDeadLetters

**What it means**: at least one notification failed 5 times and was set aside in `<env>-infra-notifications-dlq`. Nothing is lost.

**Diagnosis**
```bash
DLQ=$(aws sqs get-queue-url --queue-name <env>-infra-notifications-dlq --query QueueUrl --output text)
aws sqs receive-message --queue-url "$DLQ" --max-number-of-messages 5 --visibility-timeout 30 | jq -r '.Messages[].Body' | jq '{id, kind, ticket, to}'
oc -n <env>-app logs -l component=notifier --tail=-1 | grep <id>
```
Frequent causes: `MessageRejected` (SES sandbox: recipient not verified), SES identity not verified (link never clicked), RDS unavailable during the 5 attempts.

**Action**
- Cause fixed: send the messages back to the main queue: `aws sqs start-message-move-task --source-arn <DLQ arn>`.
  The notifier is idempotent: a message already sent is ignored (`duplicate`).
- Truly invalid address: delete the message (`aws sqs delete-message`) and fix the user's e-mail.

## ServiceDeskP1Breached

**What it means**: a **critical** incident (P1: the whole company or a site is blocked) has exceeded its target.
This is not a platform failure: the **service commitment** is not being met.

**Action ("major incident" process)**
1. Open the list: *Tickets* page, *P1* and *SLA breached* filters (or `GET /api/v1/tickets?priority=P1&scope=breached`).
2. A manager names an incident lead, who stays assigned until the end, and a communication update every 30 minutes
   (public comment on the ticket: the requester receives it by e-mail).
3. After the resolution: post-incident review within 5 business days (root cause, actions), recorded in the ticket as an internal note.

## ServiceDeskSlaAtRisk

**What it means**: more than 10 tickets have used more than 75% of their target. The team is overloaded; breaches are coming.

**Action**: *Unassigned* filter then *My group*: spread the work, call in level 2, tell the requesters of P3/P4 tickets that they
will come later. If it is chronic, the team size or the SLA policy targets need a review (`PUT /api/v1/sla-policies/<P>`, manager role).

## ServiceDeskSlaComplianceLow

**What it means**: over 30 days, fewer than 90% of tickets met their target (response or resolution).

**Diagnosis** from the bastion, by group and priority:
```sql
select g.name, t.priority, count(*) as tickets,
       round(100.0 * count(*) filter (where not t.resolution_breached) / count(*), 1) as pct_on_time
from tickets t join support_groups g on g.id = t.group_id
where t.resolved_at > now() - interval '30 days' group by 1, 2 order by 4;
```
**Action**: a management decision (staffing, hours, category routing), not a technical one. The Grafana
"Service Desk ITSM" dashboard supports the meeting.

---

## Restoring the database (data loss, human error)

1. Do not touch the current instance: it serves as evidence and as a point of comparison.
2. Restore a copy at the desired point in time (before the mistake):
   ```bash
   ./scripts/75-restore-test.sh <env> <minutes-before-now> --keep
   ```
   The script prints the name of the copy (`<env>-infra-postgres-restore-...`) and its restore time.
3. Check the data in the copy from the bastion.
4. To point the application at the copy: put its address in `DB_HOST` (file `deploy/app/overlays/<env>/params.env`), commit, push.
   The copy has a different secret: also change `DB_SECRET_ARN`. The IAM roles only allow the secret of the original database:
   the durable fix is to re-import the corrected tables into the original database (`pg_dump` of the copy, `psql` into the original).

## Rolling back a version

```bash
git log --oneline -- deploy/app/overlays/<env>/kustomization.yaml   # version history of the environment
git revert <commit>                                                 # goes back to the previous tag
git push                                                            # dev/uat: Argo CD applies by itself
./scripts/65-sync.sh prod                                           # prod: manual sync
```

## After the incident

Write it up in 10 lines: what happened, start and end time, impact (how many tickets late, how many notifications delayed),
the cause, what was done, and the action so it does not happen again. Add what you learned to this runbook.
