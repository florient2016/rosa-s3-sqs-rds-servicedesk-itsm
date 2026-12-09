# Platform (once per cluster)

These operators are **shared** by dev, uat and prod when they run on the same cluster.
They live in the standard Red Hat namespaces (`openshift-gitops-operator`,
`openshift-operators`, `openshift-keda`, `cert-manager-operator`), so they do not carry
an environment name. Everything that belongs to an environment starts with
`dev-`, `uat-` or `prod-`.

Installed by `scripts/05-platform.sh`:

| Operator | Role in this project |
|---|---|
| Red Hat OpenShift GitOps (Argo CD) | deploys `deploy/` from Git into each environment |
| Red Hat OpenShift Pipelines (Tekton) | dev CI pipeline (build, tests, scan, push to ECR) |
| Custom Metrics Autoscaler (KEDA) | number of notifiers based on the length of the e-mail SQS queue |
| cert-manager Operator for Red Hat OpenShift | Let's Encrypt certificates for the public domain |
