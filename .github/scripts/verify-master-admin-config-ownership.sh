#!/usr/bin/env bash
# Run with the same SSA manager and release annotations as Helm 4. Only the
# backend may require force, and its effective change must be the Secret rotation.
set -euo pipefail
objects="$RUNNER_TEMP/master-admin-config-actual.json"
jq --arg release "$MASTER_RELEASE" --arg ns "$MASTER_NAMESPACE" '
  map(del(.status) | .metadata.annotations += {"meta.helm.sh/release-name":$release,"meta.helm.sh/release-namespace":$ns})
' "$objects" > "$RUNNER_TEMP/master-admin-config-helm-objects.json"
objects="$RUNNER_TEMP/master-admin-config-helm-objects.json"
others="$RUNNER_TEMP/master-admin-config-other-objects.json"
jq '{apiVersion:"v1",kind:"List",items:map(select(.kind != "Deployment" or .metadata.name != "master-admin-backend"))}' "$objects" > "$others"
normalize() {
  jq -csS '[.[] | if .kind == "List" then .items[] else . end |
    del(.status, .metadata.managedFields, .metadata.generation, .metadata.resourceVersion)] |
    sort_by(.kind,.metadata.namespace,.metadata.name)'
}
kubectl -n "$MASTER_NAMESPACE" get -f "$others" -o json | normalize > "$RUNNER_TEMP/master-admin-config-other-live.json"
kubectl -n "$MASTER_NAMESPACE" apply --server-side --field-manager=helm --dry-run=server -f "$others" -o json |
  normalize > "$RUNNER_TEMP/master-admin-config-other-preview.json"
cmp "$RUNNER_TEMP/master-admin-config-other-live.json" "$RUNNER_TEMP/master-admin-config-other-preview.json"
live=$(kubectl -n "$MASTER_NAMESPACE" get deploy master-admin-backend -o json)
preview=$(jq -e '.[]|select(.kind=="Deployment" and .metadata.name=="master-admin-backend")' "$objects" |
  kubectl -n "$MASTER_NAMESPACE" apply --server-side --field-manager=helm --force-conflicts --dry-run=server -f - -o json)
jq -en --arg target "$APPLICATION_SECRET" --slurpfile live <(printf '%s' "$live") --slurpfile after <(printf '%s' "$preview") '
  def effective: del(.status, .metadata.managedFields, .metadata.generation, .metadata.resourceVersion);
  ($live[0] | effective |
    .spec.template.metadata.annotations["provi.dgu.ac.kr/application-secret"] = $target |
    (.spec.template.spec.containers[] | select(.name=="backend") | .envFrom[0].secretRef.name) = $target |
    (.spec.template.spec.volumes[] | select(.name=="application-config") | .secret.secretName) = $target
  ) == ($after[0] | effective)' >/dev/null
