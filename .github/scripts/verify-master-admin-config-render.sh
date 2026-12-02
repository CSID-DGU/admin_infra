#!/usr/bin/env bash
# A config-only upgrade must reproduce the deployed chart, except for the backend Secret.
set -euo pipefail
canonical_manifest() {
  kubectl create --dry-run=client -f "$1" -o json |
    jq -ecsS --arg secret "$2" --arg source "$START_APPLICATION_SECRET" '
      [ .[] | if .kind == "List" then .items[] else . end |
        if .kind == "Deployment" and .metadata.name == "master-admin-backend" then
          if (.spec.template.metadata.annotations["provi.dgu.ac.kr/application-secret"] != $source or
              [.spec.template.spec.containers[] | select(.name == "backend") | .envFrom[0].secretRef.name] != [$source] or
              [.spec.template.spec.volumes[] | select(.name == "application-config") | .secret.secretName] != [$source])
          then error("unexpected source Secret references") else . end |
          .spec.template.metadata.annotations["provi.dgu.ac.kr/application-secret"] = $secret |
          (.spec.template.spec.containers[] | select(.name == "backend") | .envFrom[0].secretRef.name) = $secret |
          (.spec.template.spec.volumes[] | select(.name == "application-config") | .secret.secretName) = $secret
        else . end ] | sort_by(.kind,.metadata.name)'
}
canonical_manifest "$RUNNER_TEMP/master-admin-manifest-before.yaml" "$APPLICATION_SECRET" > "$RUNNER_TEMP/master-admin-config-expected.json"
kubectl create --dry-run=client -f "$RUNNER_TEMP/master-admin-active.yaml" -o json |
  jq -csS '[.[] | if .kind == "List" then .items[] else . end] | sort_by(.kind,.metadata.name)' > "$RUNNER_TEMP/master-admin-config-actual.json"
cmp "$RUNNER_TEMP/master-admin-config-expected.json" "$RUNNER_TEMP/master-admin-config-actual.json"
