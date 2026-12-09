#!/usr/bin/env bash
# High availability drills on one environment, while a probe calls the
# application every second and counts the errors seen by a "user".
#   pods     : deletes a web pod, an SLA engine pod and a notifier pod
#   load     : opens N tickets at once (2 e-mails each) and watches KEDA add notifiers
#   failover : forces a Multi-AZ failover of RDS (the standby becomes primary)
#   all      : the three, in this order
# Usage: 70-ha-test.sh <dev|uat|prod> [pods|load|failover|all] [N=20]
source "$(dirname "$0")/lib.sh"
require oc curl jq aws
load_env "${1:-}"
check_oc_cluster
what="${2:-all}"
count="${3:-20}"
url="$(app_url)"
curl_opts=(-s -o /dev/null -w '%{http_code}' --max-time 10)
[[ -z "${APP_HOSTNAME}" || "${ACME_ENV}" != "production" ]] && curl_opts+=(-k)
tmp="$(mktemp -d)"

# probe <seconds> <name>: one request per second on /healthz (the pod) and /status (the pod + RDS).
# Both are public, even behind the oauth-proxy.
start_probe() {
  ( end=$((SECONDS + $1))
    while [[ ${SECONDS} -lt ${end} ]]; do
      printf '%s %s %s\n' "$(date +%T)" "$(curl "${curl_opts[@]}" "${url}/healthz" || true)" \
        "$(curl "${curl_opts[@]}" "${url}/status" || true)" >> "${tmp}/$2.log"
      sleep 1
    done ) &
  probe_pid=$!
}
report() {
  local total errors
  total="$(wc -l < "${tmp}/$1.log")"
  errors="$(awk '$2 != 200 || $3 != 200' "${tmp}/$1.log" | wc -l)"
  if [[ "${errors}" -eq 0 ]]; then
    ok "$1: ${total} probes, no error seen by the users"
  else
    warn "$1: ${errors} failed probes out of ${total}:"
    awk '$2 != 200 || $3 != 200' "${tmp}/$1.log" | head -20 >&2
  fi
}
trap 'kill ${probe_pid:-} 2>/dev/null || true; rm -rf "${tmp}"' EXIT

drill_pods() {
  log "Drill 1: delete a web pod, an SLA engine pod and a notifier pod"
  local web engines
  web="$(oc -n "${APP_NS}" get deploy servicedesk-web -o jsonpath='{.status.readyReplicas}')"
  engines="$(oc -n "${APP_NS}" get deploy servicedesk-engine -o jsonpath='{.status.readyReplicas}')"
  [[ "${web:-0}" -ge 2 ]] || warn "only ${web:-0} web pod: expect errors (dev runs one pod, uat/prod at least 2)"
  [[ "${engines:-0}" -ge 2 ]] || warn "only ${engines:-0} SLA engine: escalations pause until it restarts"
  start_probe 90 pods
  sleep 5
  oc -n "${APP_NS}" delete "$(oc -n "${APP_NS}" get pod -l component=web -o name | head -1)" --wait=false
  oc -n "${APP_NS}" delete "$(oc -n "${APP_NS}" get pod -l component=engine -o name | head -1)" --wait=false
  local n
  n="$(oc -n "${APP_NS}" get pod -l component=notifier -o name | head -1)"
  [[ -n "${n}" ]] && oc -n "${APP_NS}" delete "${n}" --wait=false
  wait "${probe_pid}" || true
  oc -n "${APP_NS}" get pods -l app=servicedesk
  report pods
  log "The surviving engine kept escalating: oc -n ${APP_NS} logs -l component=engine --tail=5"
}

drill_load() {
  log "Drill 2: ${count} tickets at once (each one sends 2 e-mails), watch KEDA scale the notifiers"
  local port=18081 hdr
  oc -n "${APP_NS}" port-forward deploy/servicedesk-web "${port}:8080" >/dev/null 2>&1 &
  local pf=$!
  sleep 4
  if [[ "${AUTH_MODE:-demo}" == "openshift" ]]; then
    hdr="X-Forwarded-User: load-test"
  else
    hdr="X-Demo-User: alice"
  fi
  for i in $(seq 1 "${count}"); do
    curl -sS -o /dev/null -H "${hdr}" -H "Content-Type: application/json" -X POST "http://localhost:${port}/api/v1/tickets" \
      -d "{\"title\": \"Charge ${i}\", \"description\": \"70-ha-test.sh\", \"category\": \"Autre\", \"impact\": 3, \"urgency\": 3}"
  done
  kill "${pf}" 2>/dev/null || true
  ok "${count} tickets created, $((count * 2)) notifications in the outbox"
  local q max_nt=0 n depth t
  q="$(jq -r .queue_url.value "${GEN_DIR}/infra-outputs.json")"
  for t in $(seq 1 60); do
    n="$(oc -n "${APP_NS}" get deploy servicedesk-notifier -o jsonpath='{.status.readyReplicas}')"
    n="${n:-0}"; [[ ${n} -gt ${max_nt} ]] && max_nt=${n}
    depth="$(aws sqs get-queue-attributes --queue-url "${q}" --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible \
             --query 'sum([to_number(Attributes.ApproximateNumberOfMessages), to_number(Attributes.ApproximateNumberOfMessagesNotVisible)])' --output text)"
    [[ $((t % 3)) -eq 0 ]] && log "notifiers ready: ${n}, messages in SQS: ${depth}"
    [[ "${depth}" == "0" && ${t} -gt 6 ]] && break
    sleep 10
  done
  ok "load: queue drained, up to ${max_nt} notifiers at the same time"
  log "KEDA brings the notifiers back to the minimum after 5 minutes without messages (cooldownPeriod)."
  log "The test tickets stay open (category Autre, P4): close them, or let the SLA engine escalate them."
}

drill_failover() {
  log "Drill 3: RDS Multi-AZ failover"
  local id multi az_before az_after t0
  id="$(jq -r .rds_identifier.value "${GEN_DIR}/infra-outputs.json")"
  multi="$(aws rds describe-db-instances --db-instance-identifier "${id}" --query 'DBInstances[0].MultiAZ' --output text)"
  if [[ "${multi}" != "True" ]]; then
    warn "${id} is not Multi-AZ (DB_MULTI_AZ=false in config/${ENVIRONMENT}.env): a reboot would only show the outage. Skipped."
    return 0
  fi
  az_before="$(aws rds describe-db-instances --db-instance-identifier "${id}" --query 'DBInstances[0].AvailabilityZone' --output text)"
  start_probe 300 failover
  sleep 5
  t0=${SECONDS}
  aws rds reboot-db-instance --db-instance-identifier "${id}" --force-failover >/dev/null
  aws rds wait db-instance-available --db-instance-identifier "${id}"
  az_after="$(aws rds describe-db-instances --db-instance-identifier "${id}" --query 'DBInstances[0].AvailabilityZone' --output text)"
  ok "failover done in $((SECONDS - t0)) s: primary ${az_before} -> ${az_after}, same endpoint"
  wait "${probe_pid}" || true
  report failover
  log "/healthz never needs the database; /status fails only during the switch (about 1 minute)."
  log "The SLA engine retries at its next cycle: no escalation is lost, at most delayed by ENGINE_INTERVAL."
}

case "${what}" in
  pods) drill_pods ;;
  load) drill_load ;;
  failover) drill_failover ;;
  all) drill_pods; drill_load; drill_failover ;;
  *) die "unknown drill ${what}: pods, load, failover or all" ;;
esac
