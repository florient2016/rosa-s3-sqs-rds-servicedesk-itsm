#!/usr/bin/env bash
# End to end check of one environment: Argo CD in sync, migration Job, pods,
# then a real ticket life cycle through the API, the SLA engine and the
# notifier: creation -> notifications sent -> agent answer -> resolution -> closing.
# The API is reached with a port-forward on a web pod (port 8080, behind the
# oauth-proxy in uat/prod), with the identity headers the proxy would send.
# Usage: 50-verify.sh <dev|uat|prod>
source "$(dirname "$0")/lib.sh"
require oc curl jq aws
load_env "${1:-}"
check_oc_cluster
[[ -f "${GEN_DIR}/infra-outputs.json" ]] || die "run 20-infra.sh ${ENVIRONMENT} first"
curl_opts=(-sS --max-time 30)
# Let's Encrypt "staging" certificates are not trusted by curl.
[[ -z "${APP_HOSTNAME}" || "${ACME_ENV}" != "production" ]] && curl_opts+=(-k)

# No image yet: nothing to verify (and Argo CD would wait on the migration Job).
tag="$(overlay_tag "${ENVIRONMENT}")"
if [[ -z "${tag}" || "${tag}" == "none" ]]; then
  case "${ENVIRONMENT}" in
    dev) die "no image tag in deploy/app/overlays/dev (\"none\"): the first pipeline run has not succeeded yet.
       oc -n ${CICD_NS} get pipelinerun; then ./scripts/40-gitops.sh dev (it starts or waits for the first build)" ;;
    *)   die "no image tag in deploy/app/overlays/${ENVIRONMENT} (\"none\"): ./scripts/60-promote.sh first, then ./scripts/40-gitops.sh ${ENVIRONMENT}" ;;
  esac
fi
oc -n openshift-gitops get application "${ENVIRONMENT}-app" >/dev/null 2>&1 \
  || die "Argo CD application ${ENVIRONMENT}-app missing: ./scripts/40-gitops.sh ${ENVIRONMENT}"

for a in app monitoring; do
  st="$(oc -n openshift-gitops get application "${ENVIRONMENT}-${a}" -o jsonpath='{.status.sync.status}/{.status.health.status}' 2>/dev/null || echo missing)"
  [[ "${st}" == "Synced/Healthy" ]] && ok "Argo CD ${ENVIRONMENT}-${a}: ${st}" || warn "Argo CD ${ENVIRONMENT}-${a}: ${st}"
done
job="$(oc -n "${APP_NS}" get job servicedesk-db-migrate -o jsonpath='{.status.succeeded}' 2>/dev/null || true)"
if [[ "${job}" == "1" ]]; then
  ok "migration Job succeeded"
else
  waiting="$(oc -n "${APP_NS}" get pods -l component=migrate -o jsonpath='{range .items[*]}{.spec.containers[0].image}{" "}{.status.containerStatuses[0].state.waiting.reason}{"\n"}{end}' 2>/dev/null | tail -1 || true)"
  warn "migration Job not succeeded${waiting:+ (${waiting})}: oc -n ${APP_NS} logs job/servicedesk-db-migrate"
  [[ "${waiting}" == *ImagePull* ]] && warn "the image is not in ECR: aws ecr list-images --repository-name ${ENVIRONMENT}/${APP_NAME}"
fi

img="$(oc -n "${APP_NS}" get deploy servicedesk-web -o jsonpath='{.spec.template.spec.containers[?(@.name=="web")].image}' 2>/dev/null)" \
  || die "deployment servicedesk-web not created yet: Argo CD creates it only after the migration Job has succeeded (see above)"
ok "image deployed: ${img##*/} (Git says $(overlay_tag "${ENVIRONMENT}"))"
oc -n "${APP_NS}" get pods -l app=servicedesk -o wide

url="$(app_url)"
log "Public address ${url}"
for _ in $(seq 1 30); do
  curl "${curl_opts[@]}" --fail -o /dev/null "${url}/healthz" 2>/dev/null && break
  sleep 10
done
curl "${curl_opts[@]}" --fail -o /dev/null "${url}/healthz" && ok "the router reaches the web front" || die "${url}/healthz does not answer"
code="$(curl "${curl_opts[@]}" -o /dev/null -w '%{http_code}' "${url}/tickets")"
ok "GET /tickets without login answers ${code} ($( [[ "${AUTH_MODE:-demo}" == openshift ]] && echo 'expected 302/403: OpenShift login' || echo 'expected 302: demo login page'))"

# ---------------------------------------------------------------- API through a port-forward
port=18080
oc -n "${APP_NS}" port-forward deploy/servicedesk-web "${port}:8080" >/dev/null 2>&1 &
pf=$!
tmp="$(mktemp -d)"
trap 'kill ${pf} 2>/dev/null || true; rm -rf "${tmp}"' EXIT
sleep 4
api="http://localhost:${port}"
if [[ "${AUTH_MODE:-demo}" == "openshift" ]]; then
  agent="${ITSM_AGENTS%%,*}"; agent="${agent%%:*}"
  [[ -n "${agent}" && "${agent}" != "<"* ]] || die "ITSM_AGENTS is empty in config/${ENVIRONMENT}.env: an agent is needed for the test"
  requester="verify-$(whoami)"
  as() { local who="$1"; shift; curl -sS --max-time 30 -H "X-Forwarded-User: ${who}" -H "Content-Type: application/json" "$@"; }
else
  agent="bob"; requester="alice"
  as() { local who="$1"; shift; curl -sS --max-time 30 -H "X-Demo-User: ${who}" -H "Content-Type: application/json" "$@"; }
fi

curl -sS "${api}/status" | jq . || die "the application does not answer on the port-forward"

log "1. ${requester} opens a ticket (impact 3 = one person, urgency 1 = work stopped -> P3)"
as "${requester}" -X POST "${api}/api/v1/tickets" -o "${tmp}/t.json" -d "$(jq -n --arg e "${ENVIRONMENT}" --arg d "$(date -Iseconds)" \
  '{title: ("End-to-end test " + $e), description: ("Started by 50-verify.sh on " + $d), category: "Workstation", impact: 3, urgency: 1}')"
ref="$(jq -r .ref "${tmp}/t.json")"
[[ "${ref}" == INC-* ]] || die "ticket not created: $(cat "${tmp}/t.json")"
ok "${ref} created: priority $(jq -r .priority "${tmp}/t.json"), group $(jq -r .group_name "${tmp}/t.json"), answer due $(jq -r .response_due "${tmp}/t.json")"

log "2. ${agent} takes it and answers (first response: the response SLA stops)"
as "${agent}" -X POST "${api}/api/v1/tickets/${ref}/assign" -d '{}' >/dev/null
as "${agent}" -X POST "${api}/api/v1/tickets/${ref}/comments" -d '{"body": "Bonjour, je regarde.", "public": true}' -o "${tmp}/t.json"
[[ "$(jq -r .first_response_at "${tmp}/t.json")" != null ]] && ok "first response recorded" || warn "first response not recorded"

log "3. Notifications: outbox -> SLA engine -> SQS -> notifier (KEDA starts one if there is none)"
sent=0
for i in $(seq 1 36); do
  sent="$(as "${agent}" "${api}/api/v1/tickets/${ref}" | jq '.notifications | length')"
  [[ "${sent}" -ge 2 ]] && break
  [[ $((i % 6)) -eq 0 ]] && log "notifications sent: ${sent} (notifiers ready: $(oc -n "${APP_NS}" get deploy servicedesk-notifier -o jsonpath='{.status.readyReplicas}' || true))"
  sleep 5
done
[[ "${sent}" -ge 2 ]] && ok "${sent} notifications sent (mode ${NOTIFY_MODE:-log})" \
  || warn "notifications not sent after 3 minutes: oc -n ${APP_NS} logs deploy/servicedesk-engine; oc -n ${APP_NS} logs deploy/servicedesk-notifier"

log "4. Resolution by the agent, closing by the requester"
as "${agent}" -X POST "${api}/api/v1/tickets/${ref}/transition" -d '{"to": "resolved", "note": "Test finished."}' -o "${tmp}/t.json"
jq -e '.status == "resolved" and (.resolution_breached | not)' "${tmp}/t.json" >/dev/null && ok "resolved within the SLA" || warn "$(cat "${tmp}/t.json")"
as "${requester}" -X POST "${api}/api/v1/tickets/${ref}/transition" -d '{"to": "closed"}' -o "${tmp}/t.json"
[[ "$(jq -r .status "${tmp}/t.json")" == "closed" ]] && ok "${ref} closed by the requester" || warn "$(cat "${tmp}/t.json")"
as "${agent}" "${api}/api/v1/tickets/${ref}" | jq -r '.events[] | "   \(.created_at)  \(.actor // "moteur SLA")  \(.type)"'

# ---------------------------------------------------------------- platform
q="$(jq -r .queue_url.value "${GEN_DIR}/infra-outputs.json")"
dlq="$(jq -r .dlq_url.value "${GEN_DIR}/infra-outputs.json")"
ok "SQS: $(aws sqs get-queue-attributes --queue-url "${q}" --attribute-names ApproximateNumberOfMessages --query Attributes.ApproximateNumberOfMessages --output text) waiting, DLQ: $(aws sqs get-queue-attributes --queue-url "${dlq}" --attribute-names ApproximateNumberOfMessages --query Attributes.ApproximateNumberOfMessages --output text)"
oc -n "${APP_NS}" get deploy servicedesk-engine --no-headers
oc -n "${APP_NS}" get scaledobject servicedesk-notifier -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' | grep -q True \
  && ok "KEDA ScaledObject ready ($(oc -n "${APP_NS}" get hpa keda-hpa-servicedesk-notifier -o jsonpath='{.spec.minReplicas}-{.spec.maxReplicas}') notifiers)" \
  || warn "KEDA ScaledObject not ready: oc -n ${APP_NS} describe scaledobject servicedesk-notifier"
oc -n "${APP_NS}" get hpa servicedesk-web --no-headers
oc -n "${APP_NS}" get prometheusrule servicedesk-alerts >/dev/null && ok "alerts loaded (console: Observe > Alerting, filter ${APP_NS})"

if [[ -n "${APP_HOSTNAME}" ]]; then
  oc -n "${APP_NS}" get certificate servicedesk-tls -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null | grep -q True \
    && ok "Let's Encrypt certificate (${ACME_ENV}) ready for ${APP_HOSTNAME}" \
    || warn "certificate not ready yet: oc -n ${APP_NS} describe certificate servicedesk-tls"
fi

ok "Service desk: ${url}"
ghost="$(oc -n "${MON_NS}" get route grafana-route -o jsonpath='{.spec.host}' 2>/dev/null || true)"
[[ -n "${ghost}" ]] && ok "Grafana: https://${ghost} (admin password: oc -n ${MON_NS} extract secret/grafana-admin-credentials --to=-)"
exit 0
