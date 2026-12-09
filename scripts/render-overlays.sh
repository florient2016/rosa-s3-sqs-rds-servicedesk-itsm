#!/usr/bin/env bash
# Writes the Kustomize overlays of one environment from the Terraform outputs
# and config/<env>.env. No AWS or OpenShift call: the result is committed in Git
# and Argo CD deploys it.
#
#   render-overlays.sh <env>                    outputs from .generated/<env>/, writes in deploy/
#   render-overlays.sh <env> --outputs DIR --dest DIR   (used by scripts/lint.sh with fake outputs)
#
# Written files:
#   deploy/app/overlays/<env>/kustomization.yaml + params.env
#   deploy/monitoring/overlays/<env>/kustomization.yaml + dashboard.json
#   deploy/cicd/overlays/<env>/kustomization.yaml      (only if CI_ENABLED=true)
# The image tag already in deploy/app/overlays/<env>/kustomization.yaml is kept:
# it belongs to the CI pipeline (dev) and to scripts/60-promote.sh (uat, prod).
source "$(dirname "$0")/lib.sh"
env_name="${1:-}"; shift || true
load_config "${env_name}"

outputs="${GEN_DIR}" dest="${REPO_ROOT}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --outputs) outputs="$2"; shift 2 ;;
    --dest) dest="$2"; shift 2 ;;
    *) die "unknown option $1" ;;
  esac
done

for f in infra-outputs cd-outputs; do
  [[ -f "${outputs}/${f}.json" ]] || die "${outputs}/${f}.json missing: run 20-infra.sh and 30-cd.sh ${ENVIRONMENT} first"
done
infra() { jq -r --arg k "$1" '.[$k].value // empty' "${outputs}/infra-outputs.json"; }
cd_out() { jq -r --arg k "$1" '.[$k].value // empty' "${outputs}/cd-outputs.json"; }
edge() { [[ -f "${outputs}/edge-outputs.json" ]] && jq -r --arg k "$1" '.[$k].value // empty' "${outputs}/edge-outputs.json"; }

app_dir="${dest}/deploy/app/overlays/${ENVIRONMENT}"
mon_dir="${dest}/deploy/monitoring/overlays/${ENVIRONMENT}"
mkdir -p "${app_dir}" "${mon_dir}"

tag="$(sed -n 's/.*newTag: "\{0,1\}\([^"]*\)"\{0,1\} # ci:image-tag.*/\1/p' "${app_dir}/kustomization.yaml" 2>/dev/null | head -1 || true)"
tag="${tag:-none}"

web_min="${WEB_REPLICAS_MIN:-1}" web_max="${WEB_REPLICAS_MAX:-2}"
engine_replicas="${ENGINE_REPLICAS:-2}"
nt_min="${NOTIFIER_REPLICAS_MIN:-0}" nt_max="${NOTIFIER_REPLICAS_MAX:-3}"
per_notifier="${MESSAGES_PER_NOTIFIER:-20}"
auth_mode="${AUTH_MODE:-demo}"
proxy_image="${OAUTH_PROXY_IMAGE:-registry.redhat.io/openshift4/ose-oauth-proxy-rhel9:v4.17}"
queue_name="$(infra queue_url)"; queue_name="${queue_name##*/}"

# Address used in the links of the e-mails: the custom domain, or the default
# route <route>-<namespace>.apps.<cluster> (known once 20-infra.sh has read the cluster).
base_url=""
if [[ -n "${APP_HOSTNAME}" ]]; then
  base_url="https://${APP_HOSTNAME}"
elif [[ -f "${GEN_DIR}/cluster.json" ]]; then
  console="$(jq -r '.console.url // empty' "${GEN_DIR}/cluster.json")"
  [[ -n "${console}" ]] && base_url="${console/console-openshift-console/${APP_NAME}-${APP_NS}}"
fi

# ---------------------------------------------------------------- application
cat > "${app_dir}/params.env" <<PARAMS
APP_ENV=${ENVIRONMENT}
AWS_REGION=${AWS_REGION}
DB_HOST=$(infra rds_endpoint)
DB_PORT=$(infra rds_port)
DB_NAME=$(infra rds_db_name)
DB_SECRET_ARN=$(infra rds_master_secret_arn)
S3_BUCKET=$(infra app_bucket_name)
QUEUE_URL=$(infra queue_url)
DLQ_URL=$(infra dlq_url)
VISIBILITY_TIMEOUT=$(infra queue_visibility_timeout)
MAX_RECEIVES=$(infra queue_max_receives)
AUTH_MODE=${auth_mode}
ITSM_AGENTS=${ITSM_AGENTS:-}
ITSM_MANAGERS=${ITSM_MANAGERS:-}
MAIL_DOMAIN=${MAIL_DOMAIN:-example.com}
NOTIFY_MODE=${NOTIFY_MODE:-log}
NOTIFY_SENDER=$(infra notification_sender)
APP_BASE_URL=${base_url}
BUSINESS_TZ=${BUSINESS_TZ:-Europe/Paris}
BUSINESS_HOURS=${BUSINESS_HOURS:-08:00-18:00}
BUSINESS_DAYS=${BUSINESS_DAYS:-1-5}
BUSINESS_HOLIDAYS=${BUSINESS_HOLIDAYS:-}
ENGINE_INTERVAL=${ENGINE_INTERVAL:-30}
WAITING_REMINDER_HOURS=${WAITING_REMINDER_HOURS:-48}
MAX_REMINDERS=${MAX_REMINDERS:-2}
AUTO_CLOSE_HOURS=${AUTO_CLOSE_HOURS:-120}
MAX_ATTACHMENT_MB=10
PARAMS

components=""
component() { components="${components:-components:}
  - ../../components/$1"; }
extra_patches=""
if [[ "${auth_mode}" == "openshift" ]]; then
  component openshift-auth
elif [[ "${auth_mode}" != "demo" ]]; then
  die "AUTH_MODE must be demo or openshift (got ${auth_mode})"
fi
if [[ -n "${APP_HOSTNAME}" && -n "$(edge cert_manager_role_arn)" ]]; then
  acme="https://acme-staging-v02.api.letsencrypt.org/directory"
  [[ "${ACME_ENV}" == "production" ]] && acme="https://acme-v02.api.letsencrypt.org/directory"
  component custom-domain
  extra_patches="${extra_patches}
  - target: { kind: Issuer, name: letsencrypt }
    patch: |-
      - { op: replace, path: /spec/acme/server, value: \"${acme}\" }
      - { op: replace, path: /spec/acme/email, value: \"${ACME_EMAIL:?ACME_EMAIL is required with BASE_DOMAIN}\" }
      - { op: replace, path: /spec/acme/solvers/0/dns01/route53/region, value: \"${AWS_REGION}\" }
      - { op: replace, path: /spec/acme/solvers/0/dns01/route53/hostedZoneID, value: \"$(edge hosted_zone_id)\" }
      - { op: replace, path: /spec/acme/solvers/0/dns01/route53/role, value: \"$(edge cert_manager_role_arn)\" }
  - target: { kind: Ingress, name: servicedesk-public }
    patch: |-
      - { op: replace, path: /spec/tls/0/hosts/0, value: \"${APP_HOSTNAME}\" }
      - { op: replace, path: /spec/rules/0/host, value: \"${APP_HOSTNAME}\" }"
  if [[ "${auth_mode}" == "openshift" ]]; then
    # OpenShift OAuth must accept the custom name as a redirect address too.
    extra_patches="${extra_patches}
  - target: { kind: ServiceAccount, name: servicedesk-web }
    patch: |-
      - { op: add, path: /metadata/annotations/serviceaccounts.openshift.io~1oauth-redirecturi.custom, value: \"https://${APP_HOSTNAME}\" }"
  fi
fi

# dev runs a single web pod: the "not redundant" alert would always fire there.
if [[ "${web_min}" -lt 2 ]]; then
  extra_patches="${extra_patches}
  - target: { kind: PrometheusRule, name: servicedesk-alerts }
    patch: |-
      - { op: test, path: /spec/groups/0/rules/1/alert, value: ServiceDeskWebNotRedundant }
      - { op: remove, path: /spec/groups/0/rules/1 }"
fi

cat > "${app_dir}/kustomization.yaml" <<KUSTO
# GENERATED by scripts/render-overlays.sh ${ENVIRONMENT} from the Terraform outputs and
# config/${ENVIRONMENT}.env. Re-run the script instead of editing by hand.
# Only the image tag (line "ci:image-tag") is changed by the CI pipeline / 60-promote.sh.
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: ${APP_NS}
resources:
  - ../../base
${components}
labels:
  - pairs:
      environment: ${ENVIRONMENT}
configMapGenerator:
  - name: ${APP_NAME}
    envs: [params.env]
    options:
      annotations:
        argocd.argoproj.io/sync-wave: "-2"     # before the migration Job (wave -1)
images:
  - name: ${APP_NAME}
    newName: $(cd_out ecr_repository_url)
    newTag: "${tag}" # ci:image-tag
  - name: oauth-proxy
    newName: ${proxy_image%:*}
    newTag: "${proxy_image##*:}"
patches:
  - target: { kind: ServiceAccount, name: servicedesk-web }
    patch: |-
      - { op: add, path: /metadata/annotations/eks.amazonaws.com~1role-arn, value: "$(cd_out web_role_arn)" }
  - target: { kind: ServiceAccount, name: servicedesk-engine }
    patch: |-
      - { op: add, path: /metadata/annotations/eks.amazonaws.com~1role-arn, value: "$(cd_out engine_role_arn)" }
  - target: { kind: ServiceAccount, name: servicedesk-notifier }
    patch: |-
      - { op: add, path: /metadata/annotations/eks.amazonaws.com~1role-arn, value: "$(cd_out notifier_role_arn)" }
  - target: { kind: HorizontalPodAutoscaler, name: servicedesk-web }
    patch: |-
      - { op: replace, path: /spec/minReplicas, value: ${web_min} }
      - { op: replace, path: /spec/maxReplicas, value: ${web_max} }
  - target: { kind: Deployment, name: servicedesk-engine }
    patch: |-
      - { op: replace, path: /spec/replicas, value: ${engine_replicas} }
  - target: { kind: ScaledObject, name: servicedesk-notifier }
    patch: |-
      - { op: replace, path: /spec/minReplicaCount, value: ${nt_min} }
      - { op: replace, path: /spec/maxReplicaCount, value: ${nt_max} }
      - { op: replace, path: /spec/triggers/0/metadata/namespace, value: "${APP_NS}" }
      - { op: replace, path: /spec/triggers/0/metadata/threshold, value: "${per_notifier}" }
  - target: { kind: RoleBinding, name: grafana-thanos-view }
    patch: |-
      - { op: replace, path: /subjects/0/namespace, value: "${MON_NS}" }
${extra_patches}
KUSTO
sed -i '/^$/d' "${app_dir}/kustomization.yaml"

# ---------------------------------------------------------------- monitoring
sed -e "s/__APP_NAMESPACE__/${APP_NS}/g" -e "s/__DB_IDENTIFIER__/$(infra rds_identifier)/g" \
    -e "s/__AWS_REGION__/${AWS_REGION}/g" -e "s/__QUEUE_NAME__/${queue_name}/g" \
    -e "s/__ENVIRONMENT__/${ENVIRONMENT}/g" \
    "${REPO_ROOT}/deploy/monitoring/base/dashboard.json.tpl" > "${mon_dir}/dashboard.json"

cat > "${mon_dir}/kustomization.yaml" <<KUSTO
# GENERATED by scripts/render-overlays.sh ${ENVIRONMENT}. Re-run the script instead of editing by hand.
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: ${MON_NS}
resources:
  - ../../base
labels:
  - pairs:
      environment: ${ENVIRONMENT}
configMapGenerator:
  - name: servicedesk-dashboard
    files: [dashboard.json]
    options:
      disableNameSuffixHash: true
patches:
  - target: { kind: OperatorGroup, name: grafana-operator }
    patch: |-
      - { op: replace, path: /spec/targetNamespaces/0, value: "${MON_NS}" }
  - target: { kind: Grafana, name: grafana }
    patch: |-
      - { op: replace, path: /spec/serviceAccount/metadata/annotations/eks.amazonaws.com~1role-arn, value: "$(cd_out grafana_role_arn)" }
      - { op: replace, path: /spec/deployment/spec/template/spec/containers/0/env/0/value, value: "${AWS_REGION}" }
  - target: { kind: GrafanaDatasource, name: thanos }
    patch: |-
      - { op: replace, path: /spec/datasource/jsonData/customQueryParameters, value: "namespace=${APP_NS}" }
  - target: { kind: GrafanaDatasource, name: cloudwatch }
    patch: |-
      - { op: replace, path: /spec/datasource/jsonData/defaultRegion, value: "${AWS_REGION}" }
KUSTO

# ---------------------------------------------------------------- CI (dev)
if [[ "${CI_ENABLED}" == "true" ]]; then
  ci_dir="${dest}/deploy/cicd/overlays/${ENVIRONMENT}"
  mkdir -p "${ci_dir}"
  [[ -n "$(cd_out pipeline_role_arn)" ]] || die "pipeline_role_arn empty: run 30-cd.sh ${ENVIRONMENT} with CI_ENABLED=true"
  cat > "${ci_dir}/kustomization.yaml" <<KUSTO
# GENERATED by scripts/render-overlays.sh ${ENVIRONMENT}. Re-run the script instead of editing by hand.
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: ${CICD_NS}
resources:
  - ../../base
labels:
  - pairs:
      environment: ${ENVIRONMENT}
patches:
  - target: { kind: ServiceAccount, name: ci-builder }
    patch: |-
      - { op: add, path: /metadata/annotations/eks.amazonaws.com~1role-arn, value: "$(cd_out pipeline_role_arn)" }
  - target: { kind: TriggerTemplate, name: servicedesk-ci }
    patch: |-
      - { op: replace, path: /spec/resourcetemplates/0/spec/params/2/value, value: "${GIT_BRANCH}" }
      - { op: replace, path: /spec/resourcetemplates/0/spec/params/3/value, value: "$(cd_out ecr_repository_url)" }
      - { op: replace, path: /spec/resourcetemplates/0/spec/params/4/value, value: "deploy/app/overlays/${ENVIRONMENT}" }
      - { op: replace, path: /spec/resourcetemplates/0/spec/params/5/value, value: "${MAX_CRITICAL_VULNS:-0}" }
  - target: { kind: EventListener, name: servicedesk-github }
    patch: |-
      - op: replace
        path: /spec/triggers/0/interceptors/1/params/0/value
        value: "body.ref == 'refs/heads/${GIT_BRANCH}' && !body.head_commit.message.contains('[skip ci]')"
KUSTO
fi

ok "overlays of ${ENVIRONMENT} written in ${dest}/deploy/*/overlays/${ENVIRONMENT} (image tag: ${tag})"
