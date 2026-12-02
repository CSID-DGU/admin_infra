#!/usr/bin/env bash
# No image publication: only the chart provenance and one ingress rule may change.
set -euo pipefail
objects() {
  kubectl create --dry-run=client -f "$1" -o json |
    jq -csS '[.[] | if .kind == "List" then .items[] else . end] | sort_by(.kind,.metadata.name)'
}
objects "$RUNNER_TEMP/master-admin-manifest-before.yaml" |
  jq -cS --arg chart "$CHART_SHA" '
    def farm: {from:[{ipBlock:{cidr:"192.168.2.198/32"}}],ports:[{protocol:"TCP",port:8080}]};
    map(if .kind == "Deployment" and (.metadata.name == "master-admin-backend" or .metadata.name == "master-admin-frontend") then
          .spec.template.metadata.annotations["provi.dgu.ac.kr/infra-sha"] = $chart
        elif .kind == "ConfigMap" and .metadata.name == "master-admin-release-contract" then .data["infra-sha"] = $chart
        elif .kind == "NetworkPolicy" and .metadata.name == "master-admin-backend" then
          .spec.ingress |= (if index(farm) == null then . + [farm] else . end)
        else . end)' > "$RUNNER_TEMP/master-admin-routing-before.json"
objects "$RUNNER_TEMP/master-admin-active.yaml" > "$RUNNER_TEMP/master-admin-routing-after.json"
cmp "$RUNNER_TEMP/master-admin-routing-before.json" "$RUNNER_TEMP/master-admin-routing-after.json"
