#!/usr/bin/env bash
# Hands one environment over to Argo CD.
#   1. renders the overlays (scripts/render-overlays.sh) and commits them in Git;
#   2. creates the namespaces <env>-app, <env>-monitoring (and <env>-cicd in dev),
#      labelled so that the Argo CD instance "openshift-gitops" may manage them;
#   3. Secret of the session cookies; dev only: Secrets of the CI pipeline
#      (GitHub token, webhook secret). Never in Git;
#   4. creates the Argo CD AppProject "<env>" and the Applications <env>-monitoring
#      (and <env>-cicd);
#   5. dev only: if no image was built yet, starts the first pipeline run and
#      waits for it (FIRST_BUILD_TIMEOUT minutes, default 30);
#   6. creates the Application <env>-app, ONLY once the overlay has a real image
#      tag. With the placeholder tag "none" the migration Job could not pull its
#      image and Argo CD would stay blocked before the Deployments.
#      uat / prod get their tag from 60-promote.sh: run it, then this script again.
# The script is idempotent: run it again after any failure.
# Usage: 40-gitops.sh <dev|uat|prod>
source "$(dirname "$0")/lib.sh"
require oc git jq
load_env "${1:-}"
check_oc_cluster
oc get crd applications.argoproj.io >/dev/null 2>&1 || die "OpenShift GitOps missing: run scripts/05-platform.sh first"

# ---------------------------------------------------------------- 1. overlays in Git
cd "${REPO_ROOT}"
# The pipeline (dev) and 60-promote.sh (uat, prod) push image tags: start from the
# remote branch so that the tag is kept and the push below is a fast-forward.
if git ls-remote --exit-code --heads origin "${GIT_BRANCH}" >/dev/null 2>&1; then
  git pull -q --rebase --autostash origin "${GIT_BRANCH}" \
    || die "cannot update ${GIT_BRANCH} from origin: resolve it (git status), then run this script again"
fi
"${REPO_ROOT}/scripts/render-overlays.sh" "${ENVIRONMENT}"
git add "deploy/app/overlays/${ENVIRONMENT}" "deploy/monitoring/overlays/${ENVIRONMENT}"
[[ -d "deploy/cicd/overlays/${ENVIRONMENT}" ]] && git add "deploy/cicd/overlays/${ENVIRONMENT}"
if ! git diff --cached --quiet; then
  git commit -q -m "${ENVIRONMENT}: overlays rendered from Terraform outputs [skip ci]"
  ok "overlays committed"
fi
pushed=true
if [[ -n "$(git log "origin/${GIT_BRANCH}..HEAD" --oneline 2>/dev/null || echo unknown)" ]]; then
  if confirm "Push ${GIT_BRANCH} to ${GIT_REPO_URL} now (Argo CD reads from there)?"; then
    git push origin "HEAD:${GIT_BRANCH}"
  else
    pushed=false
    warn "not pushed: Argo CD will deploy the overlays of ${ENVIRONMENT} once you push"
  fi
fi

# ---------------------------------------------------------------- 2. namespaces
namespaces=("${APP_NS}" "${MON_NS}")
[[ "${CI_ENABLED}" == "true" ]] && namespaces+=("${CICD_NS}")
for ns in "${namespaces[@]}"; do
  oc create namespace "${ns}" --dry-run=client -o yaml | oc apply -f - >/dev/null
  oc label namespace "${ns}" --overwrite \
    argocd.argoproj.io/managed-by=openshift-gitops \
    environment="${ENVIRONMENT}" app.kubernetes.io/part-of="${APP_NAME}" owner="${OWNER}" >/dev/null
  ok "namespace ${ns}"
done

# ---------------------------------------------------------------- 3a. application secret
# Session cookies of the web front (SECRET_KEY) and of the oauth-proxy: the same
# value on every pod, generated here once, never written in Git.
if ! oc -n "${APP_NS}" get secret servicedesk-session >/dev/null 2>&1; then
  oc -n "${APP_NS}" create secret generic servicedesk-session \
    --from-literal=secret-key="$(openssl rand -hex 32)" \
    --from-literal=cookie-secret="$(openssl rand -hex 16)" >/dev/null
  ok "secret servicedesk-session created in ${APP_NS}"
fi

# ---------------------------------------------------------------- 3b. CI secrets (dev)
if [[ "${CI_ENABLED}" == "true" ]]; then
  if ! oc -n "${CICD_NS}" get secret git-credentials >/dev/null 2>&1; then
    token="${GIT_TOKEN:-}"
    if [[ -z "${token}" ]]; then
      read -r -s -p "GitHub token for ${GIT_USER:?GIT_USER missing in config/common.env} (contents: read and write on the repository): " token
      echo
    fi
    [[ -n "${token}" ]] || die "a GitHub token is needed so that the pipeline can push the new image tag"
    oc -n "${CICD_NS}" create secret generic git-credentials \
      --from-literal=username="${GIT_USER}" --from-literal=token="${token}" >/dev/null
    unset token
    ok "secret git-credentials created in ${CICD_NS}"
  fi
  if ! oc -n "${CICD_NS}" get secret github-webhook-secret >/dev/null 2>&1; then
    oc -n "${CICD_NS}" create secret generic github-webhook-secret \
      --from-literal=secret="$(openssl rand -hex 20)" >/dev/null
    ok "secret github-webhook-secret created in ${CICD_NS}"
  fi
fi

# ---------------------------------------------------------------- 4. Argo CD
sync_policy='syncPolicy:
    syncOptions: [CreateNamespace=false, ServerSideApply=true]
    retry: { limit: 5, backoff: { duration: 30s, factor: 2, maxDuration: 5m } }'
if [[ "${ARGOCD_AUTO_SYNC}" == "true" ]]; then
  sync_policy="${sync_policy}
    automated: { prune: true, selfHeal: true }"
fi

app() { # app <name> <path> <namespace>
  cat <<APP
---
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: ${ENVIRONMENT}-$1
  namespace: openshift-gitops
  labels: { environment: ${ENVIRONMENT}, app.kubernetes.io/part-of: ${APP_NAME} }
  annotations:
    # Diff computed by the API server: the defaults added by admission webhooks
    # (Tekton, OpenShift) are not reported as OutOfSync.
    argocd.argoproj.io/compare-options: ServerSideDiff=true
  finalizers: [resources-finalizer.argocd.argoproj.io]   # deleting the Application deletes what it deployed
spec:
  project: ${ENVIRONMENT}
  source:
    repoURL: ${GIT_REPO_URL}
    targetRevision: ${GIT_BRANCH}
    path: $2
  destination:
    server: https://kubernetes.default.svc
    namespace: $3
  ${sync_policy}
  ignoreDifferences:
    # The token Secrets are filled by OpenShift, the replicas by the autoscalers.
    - { group: "", kind: Secret, jsonPointers: [/data] }
    - { group: apps, kind: Deployment, jsonPointers: [/spec/replicas] }
APP
}

{
  cat <<PROJECT
apiVersion: argoproj.io/v1alpha1
kind: AppProject
metadata:
  name: ${ENVIRONMENT}
  namespace: openshift-gitops
  labels: { environment: ${ENVIRONMENT} }
spec:
  description: "Environment ${ENVIRONMENT} of ${APP_NAME}: may only deploy in the ${ENVIRONMENT}-* namespaces"
  sourceRepos: [${GIT_REPO_URL}]
  destinations:
$(for ns in "${namespaces[@]}"; do echo "    - { server: https://kubernetes.default.svc, namespace: ${ns} }"; done)
  clusterResourceWhitelist: []          # nothing cluster-wide: the platform is installed by 05-platform.sh
  namespaceResourceWhitelist: [{ group: "*", kind: "*" }]
PROJECT
  app monitoring "deploy/monitoring/overlays/${ENVIRONMENT}" "${MON_NS}"
  [[ "${CI_ENABLED}" == "true" ]] && app cicd "deploy/cicd/overlays/${ENVIRONMENT}" "${CICD_NS}"
} > "${GEN_DIR}/argocd.yaml"
oc apply -f "${GEN_DIR}/argocd.yaml"
ok "Argo CD project ${ENVIRONMENT} and applications ${ENVIRONMENT}-monitoring$( [[ "${CI_ENABLED}" == true ]] && echo " and ${ENVIRONMENT}-cicd") applied"

# ---------------------------------------------------------------- 5. first build (dev)
tag="$(overlay_tag "${ENVIRONMENT}")"
if [[ "${CI_ENABLED}" == "true" ]]; then
  log "Waiting for the pipeline objects (Argo CD sync of ${ENVIRONMENT}-cicd)"
  for _ in $(seq 1 30); do
    oc -n "${CICD_NS}" get pipeline servicedesk-ci >/dev/null 2>&1 \
      && oc -n "${CICD_NS}" get route servicedesk-github-webhook >/dev/null 2>&1 && break
    sleep 10
  done
  oc -n "${CICD_NS}" get pipeline servicedesk-ci >/dev/null 2>&1 \
    || die "pipeline servicedesk-ci not in ${CICD_NS} after 5 minutes: look at the Argo CD application ${ENVIRONMENT}-cicd, then run this script again"
  hook="https://$(oc -n "${CICD_NS}" get route servicedesk-github-webhook -o jsonpath='{.spec.host}')"
  cat <<HOOK

  GitHub webhook to create once (repository > Settings > Webhooks > Add webhook):
    Payload URL  : ${hook}
    Content type : application/json
    Secret       : oc -n ${CICD_NS} extract secret/github-webhook-secret --keys=secret --to=-
    Events       : Just the push event

HOOK
  if [[ "${tag}" == "none" ]]; then
    ${pushed} || die "no image yet and ${GIT_BRANCH} is not pushed: push it, then run this script again"
    # Reuse a run that is still going (script run twice), otherwise start one.
    run="$(oc -n "${CICD_NS}" get pipelinerun -l tekton.dev/pipeline=servicedesk-ci -o json \
      | jq -r '[.items[] | select(.status.completionTime == null)] | sort_by(.metadata.creationTimestamp) | last | .metadata.name // empty')"
    if [[ -z "${run}" ]]; then
      log "No image yet: starting the first pipeline run on ${GIT_BRANCH}"
      run="$(oc -n "${CICD_NS}" create -o jsonpath='{.metadata.name}' -f - <<RUN
apiVersion: tekton.dev/v1
kind: PipelineRun
metadata:
  generateName: servicedesk-ci-first-
spec:
  pipelineRef: { name: servicedesk-ci }
  taskRunTemplate: { serviceAccountName: ci-builder }
  params:
    - { name: git-url, value: "${GIT_REPO_URL}" }
    - { name: git-revision, value: "${GIT_BRANCH}" }
    - { name: git-branch, value: "${GIT_BRANCH}" }
    - { name: image-repository, value: "$(jq -r .ecr_repository_url.value "${GEN_DIR}/cd-outputs.json")" }
    - { name: overlay, value: "deploy/app/overlays/${ENVIRONMENT}" }
    - { name: max-critical, value: "${MAX_CRITICAL_VULNS:-0}" }
  workspaces:
    - name: shared
      volumeClaimTemplate:
        spec: { accessModes: [ReadWriteOnce], resources: { requests: { storage: 2Gi } } }
RUN
)"
    fi
    timeout_min="${FIRST_BUILD_TIMEOUT:-30}"
    log "Waiting for ${run} (tests, build, ECR scan, tag in Git; up to ${timeout_min} min)"
    log "follow it in the console (Pipelines > ${CICD_NS}) or: tkn -n ${CICD_NS} pipelinerun logs -f ${run}"
    status=""
    for i in $(seq 1 $((timeout_min * 3))); do
      status="$(oc -n "${CICD_NS}" get pipelinerun "${run}" -o jsonpath='{.status.conditions[?(@.type=="Succeeded")].status}')"
      [[ "${status}" == "True" || "${status}" == "False" ]] && break
      [[ $((i % 9)) -eq 0 ]] && log "still running: $(oc -n "${CICD_NS}" get taskrun -l tekton.dev/pipelineRun="${run}" --no-headers 2>/dev/null | awk '$2=="Unknown"{print $1}' | head -1)"
      sleep 20
    done
    case "${status}" in
      True) ok "first build ${run} succeeded" ;;
      False) die "first build ${run} failed ($(oc -n "${CICD_NS}" get pipelinerun "${run}" -o jsonpath='{.status.conditions[0].message}')).
       Logs: tkn -n ${CICD_NS} pipelinerun logs ${run}   (or the console). Fix, push, then run this script again." ;;
      *) die "first build ${run} still running after ${timeout_min} min: run this script again once it has succeeded" ;;
    esac
    git pull -q --rebase --autostash origin "${GIT_BRANCH}" || die "cannot pull the tag commit of the pipeline"
    tag="$(overlay_tag "${ENVIRONMENT}")"
    [[ "${tag}" != "none" ]] || die "the pipeline succeeded but deploy/app/overlays/${ENVIRONMENT} still says \"none\":
       look at the update-gitops step (tkn -n ${CICD_NS} pipelinerun logs ${run} -t update-gitops): token without write access?"
  fi
fi

# ---------------------------------------------------------------- 6. the application
if [[ -z "${tag}" || "${tag}" == "none" ]]; then
  warn "${ENVIRONMENT}-app NOT created: no image tag in deploy/app/overlays/${ENVIRONMENT} yet"
  case "${ENVIRONMENT}" in
    uat)  warn "next: ./scripts/60-promote.sh dev uat, then ./scripts/40-gitops.sh uat again" ;;
    prod) warn "next: ./scripts/60-promote.sh uat prod, merge the pull request, then ./scripts/40-gitops.sh prod again" ;;
    *)    warn "next: build an image (CI_ENABLED=true in config/${ENVIRONMENT}.env), then run this script again" ;;
  esac
else
  app app "deploy/app/overlays/${ENVIRONMENT}" "${APP_NS}" > "${GEN_DIR}/argocd-app.yaml"
  oc apply -f "${GEN_DIR}/argocd-app.yaml"
  # Repair an environment created by an older version of this script with the
  # placeholder tag: its sync waits forever on a migration Job that cannot pull "...:none".
  job_image="$(oc -n "${APP_NS}" get job servicedesk-db-migrate -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null || true)"
  if [[ "${job_image}" == *":none" ]]; then
    warn "stuck sync on the placeholder image ${job_image##*/}: stopping it and syncing ${tag}"
    if [[ "$(oc -n openshift-gitops get application "${ENVIRONMENT}-app" -o jsonpath='{.status.operationState.phase}')" == "Running" ]]; then
      oc -n openshift-gitops patch application "${ENVIRONMENT}-app" --type merge \
        -p '{"status":{"operationState":{"phase":"Terminating"}}}' >/dev/null || true
      sleep 10
    fi
    oc -n "${APP_NS}" delete job servicedesk-db-migrate --ignore-not-found >/dev/null
    oc -n openshift-gitops annotate application "${ENVIRONMENT}-app" argocd.argoproj.io/refresh=hard --overwrite >/dev/null
  fi
  ok "Argo CD application ${ENVIRONMENT}-app (image ${tag}, sync: $( [[ "${ARGOCD_AUTO_SYNC}" == true ]] && echo automatic || echo "manual: ./scripts/65-sync.sh ${ENVIRONMENT}"))"
fi
argocd_url="https://$(oc -n openshift-gitops get route openshift-gitops-server -o jsonpath='{.spec.host}')"
ok "Argo CD: ${argocd_url}/applications?labels=environment%253D${ENVIRONMENT}"
