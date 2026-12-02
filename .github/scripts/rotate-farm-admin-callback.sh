#!/usr/bin/env bash
# The v3.3.115 FARM image predates the API maintenance switch. Fence its
# Service while the original API drains; keep the controller running to finish work.
set -euo pipefail
mode=${1:-}
[[ "$mode" == --plan || "$mode" == --apply ]] || { echo 'expected --plan or --apply' >&2; exit 2; }
umask 077
ns=ailab-operation
release=config-server-operation
service=containerssh-config-service
chart=proposed/config-server/Chart
previous_url=http://admin-prod.ailab-operation
target_url=http://192.168.2.199:31083
commit=16bfd987b7443a4f67275de8e412479f73a27010
cronjobs=("$release-gpu-check" "$release-krb5-reconcile")
selector='{"app":"containerssh-config-server","component":"api"}'
fenced_selector=$(jq -c '. + {"provi.dgu.ac.kr/callback-maintenance":"paused"}' <<<"$selector")
k=(kubectl -n "$ns")
h=(helm -n "$ns")
tmp=$(mktemp -d)
die() { echo "[ERROR] $*" >&2; exit 1; }

normalize() {
  "${k[@]}" create --dry-run=client -f - -o json |
    jq -csS '[.[] | if .kind=="List" then .items[] else . end] | sort_by(.kind,.metadata.name)'
}

compare_manifest() {
  # An exact diff against the previous Helm manifest additionally binds resource names,
  # images, volumes, RBAC, scheduling and the legacy selectors to the actual release.
  local from=$1 to=$2 gate=$3 replicas=$4 expected=$5 actual=$6
  jq -ceS --argjson gate "$gate" --argjson replicas "$replicas" --arg old "$from" --arg new "$to" --arg r "$release" \
    -f "$(dirname "${BASH_SOURCE[0]}")/farm-admin-callback-manifest.jq" "$tmp/before.json" > "$expected"
  cmp -s "$expected" "$actual" || die 'Helm resource changes outside the callback URL'
}

probe_callback() {
  local deployment=$1 url=$2
  "${k[@]}" exec -i "deployment/$deployment" -- python - "$url" <<'PY'
import os, sys, requests
url = sys.argv[1] + "/api/requests/config/by-request/0"
cluster = os.environ["CLUSTER_ID"].strip().upper()
if cluster != "FARM":
    sys.exit("wrong cluster identity")
try:
    response = requests.get(url, headers={"X-Internal-Token": os.environ["CONFIG_API_TOKEN"],
                           "X-Cluster-Id": cluster}, timeout=6, allow_redirects=False)
    if response.status_code != 404 or response.json().get("code") != "USER_APPROVAL_NOT_FOUND":
        sys.exit("FARM callback authorization/response mismatch (HTTP %s)" % response.status_code)
except (requests.RequestException, ValueError):
    sys.exit("FARM callback connection or JSON response failed")
PY
}

live_workloads() {
  "${k[@]}" get deploy "$release" "$release-controller" -o json |
    jq -e --arg endpoint "$1" --arg image "dguailab/config-server-exp:$commit" '
      (.items | length)==2 and all(.items[];
        .spec.replicas==1 and .status.availableReplicas==1 and
        ([.spec.template.spec.containers[]|.image]==[$image]) and
        ([.spec.template.spec.containers[].env[]|select(.name=="ADMIN_BE_INTERNAL_URL")|.value]==[$endpoint])) and
      any(.items[]; .metadata.name=="config-server-operation-controller" and .spec.strategy.type=="Recreate")' >/dev/null
  "${k[@]}" get cronjob "${cronjobs[@]}" -o json |
    jq -e --arg endpoint "$1" --arg image "dguailab/config-server-exp:$commit" '
      (.items|length)==2 and all(.items[]; [.spec.jobTemplate.spec.template.spec.containers[]|.image]==[$image] and
        [.spec.jobTemplate.spec.template.spec.containers[].env[]|select(.name=="ADMIN_BE_INTERNAL_URL")|.value]==[$endpoint])' >/dev/null
}

ledger_idle() {
  local count
  # The database password is expanded inside the MySQL Pod.
  # shellcheck disable=SC2016
  count=$("${k[@]}" exec -i mysql-0 -- sh -ceu 'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec mysql --protocol=socket -uroot --batch --skip-column-names operation_state_db' <<'SQL'
SELECT COUNT(*) FROM operation_log s WHERE s.job_id=s.id AND s.phase='START' AND NOT EXISTS (SELECT 1 FROM operation_log e WHERE e.job_id=s.id AND e.action=s.action AND e.phase IN ('SUCCESS','FAIL','UNKNOWN'));
SQL
)
  [[ "$count" == 0 ]]
}

wait_until() {
  local i
  for ((i=0;i<100;i++)); do
    if "$@"; then return 0; fi
    sleep 3
  done
  echo "[ERROR] timed out: $1" >&2
  return 1
}

current_selector() { "${k[@]}" get svc "$service" -o json | jq -cS '.spec.selector'; }
set_cron() { "${k[@]}" patch cronjob "$1" -p "{\"spec\":{\"suspend\":$2}}" --type=merge >/dev/null; }
crons_idle() {
  "${k[@]}" get cronjob "${cronjobs[@]}" -o json | jq -e 'all(.items[]; .spec.suspend==true and ((.status.active//[])|length)==0)' >/dev/null
}
api_gone() {
  local pods
  pods=$("${k[@]}" get pods -l "app.kubernetes.io/instance=$release,app.kubernetes.io/component=api" -o name) || return 1
  [[ -z "$pods" ]]
}

service_ready() {
  "${k[@]}" get --raw "/api/v1/namespaces/$ns/services/http:$service:80/proxy/health" |
    jq -e '.status=="OK" and .cluster_id=="FARM"' >/dev/null
}

phase=preflight
paused_crons=()
finish() {
  local rc=$? ok=yes cron current
  trap - EXIT INT TERM
  set +e
  case "$phase" in
    gating)
      # This stage only gated the Service and reduced API replicas. Controller,
      # image and callback are unchanged, so restoring it cannot restart a job.
      "${h[@]}" rollback "$release" "$revision" --wait --timeout 8m || ok=no ;;
    rotating|opening)
      current=$(current_selector)
      if [[ "$current" == "$(jq -cS . <<<"$fenced_selector")" ]] && wait_until ledger_idle; then
        "${h[@]}" rollback "$release" "$revision" --wait --timeout 8m || ok=no
      else
        # Once traffic may have reopened a blind rollback could interrupt new work.
        ok=no
      fi ;;
  esac
  if [[ $ok == yes ]]; then
    for cron in "${paused_crons[@]}"; do set_cron "$cron" false || ok=no; done
    if [[ "$phase" != preflight ]]; then wait_until service_ready || ok=no; fi
  fi
  rm -rf -- "$tmp"
  if [[ $ok != yes ]]; then echo '[CRITICAL] Recovery incomplete; inspect Service selector, controller jobs and CronJobs before further writes.' >&2; exit 1; fi
  exit "$rc"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Use the executor's effective credential, including subresource authorization,
# before touching CronJobs or entering the temporary Helm gate.
"${k[@]}" auth can-i --quiet create pods --subresource=exec
"${k[@]}" auth can-i --quiet get services --subresource=proxy
for resource in deployments.apps cronjobs.batch services; do
  "${k[@]}" auth can-i --quiet patch "$resource"
done
[[ $(git -C proposed rev-parse HEAD) == "$commit" ]] || die 'wrong release chart commit'
revision=$("${h[@]}" history "$release" --max 1 -o json | jq -er '.[] | select(.status=="deployed")|.revision')
"${h[@]}" get values "$release" -o json > "$tmp/values.json"
old=$(jq -er .infra.adminBeInternalUrl "$tmp/values.json")
[[ "$old" == "$previous_url" || "$old" == "$target_url" ]] || die 'unrecognized source callback'
live_workloads "$old"
[[ $(current_selector) == "$(jq -cS . <<<"$selector")" ]] || die 'unexpected FARM API service selector'
"${k[@]}" get cronjob "${cronjobs[@]}" -o json | jq -e 'all(.items[]; (.spec.suspend//false)==false)' >/dev/null
"${h[@]}" get manifest "$release" --revision "$revision" | normalize > "$tmp/before.json"
# The deployed chart predates maintenance values. Make two temporary copies of
# that exact chart. Prove the full rendered delta for each copy before any write;
# the last revision uses the untouched source chart.
gate_chart="$tmp/gate"
rotate_chart="$tmp/rotate"
cp -R "$chart" "$rotate_chart"
sed -i '/^  selector:$/a\    provi.dgu.ac.kr/callback-maintenance: paused' "$rotate_chart/templates/service.yaml"
cp -R "$rotate_chart" "$gate_chart"
sed -i 's/^  replicas: 1$/  replicas: 0/' "$gate_chart/templates/deployment.yaml"
for stage in gate rotate final; do
  case "$stage" in
    gate)   stage_chart=$gate_chart;   url=$old;        gate=true;  replicas=0 ;;
    rotate) stage_chart=$rotate_chart; url=$target_url; gate=true;  replicas=1 ;;
    final)  stage_chart=$chart;        url=$target_url; gate=false; replicas=1 ;;
  esac
  "${h[@]}" template "$release" "$stage_chart" -f "$tmp/values.json" --set-string "infra.adminBeInternalUrl=$url" |
    normalize > "$tmp/render-$stage.json"
  compare_manifest "$old" "$url" "$gate" "$replicas" "$tmp/expected-$stage.json" "$tmp/render-$stage.json"
done
probe_callback "$release-controller" "$target_url"
if [[ "$mode" == --plan ]]; then echo 'Verified three FARM rollout manifests and authenticated GET (no mutation).'; exit 0; fi
if [[ "$old" == "$target_url" ]]; then echo 'FARM callback already current and verified.'; exit 0; fi

upgrade_stage() {
  "${h[@]}" upgrade "$release" "$1" --reuse-values --set-string "infra.adminBeInternalUrl=$2" \
    --server-side=true --wait --timeout 8m
  "${h[@]}" get manifest "$release" | normalize > "$tmp/effective.json"
  cmp -s "$tmp/expected-$3.json" "$tmp/effective.json" || die "unexpected $3 release manifest"
}
for cron in "${cronjobs[@]}"; do
  paused_crons+=("$cron")
  set_cron "$cron" true
done
wait_until crons_idle
[[ $("${h[@]}" history "$release" --max 1 -o json | jq -er '.[]|select(.status=="deployed")|.revision') == "$revision" ]] || die 'FARM revision changed during preflight'
phase=gating
upgrade_stage "$gate_chart" "$old" gate
[[ $(current_selector) == "$(jq -cS . <<<"$fenced_selector")" ]] || die 'Service fence missing'
wait_until api_gone
wait_until ledger_idle

phase=rotating
upgrade_stage "$rotate_chart" "$target_url" rotate
[[ $(current_selector) == "$(jq -cS . <<<"$fenced_selector")" ]] || die 'Service fence missing'
live_workloads "$target_url"
probe_callback "$release" "$target_url"
probe_callback "$release-controller" "$target_url"

phase=opening
# After the original Service selector is restored, the new controller can
# receive real work. A later observation must not roll back an accepted job.
upgrade_stage "$chart" "$target_url" final
phase=committed
[[ $(current_selector) == "$(jq -cS . <<<"$selector")" ]] || die 'Service selector not restored'
live_workloads "$target_url"
"${h[@]}" get values "$release" -o json | jq -es --slurpfile original "$tmp/values.json" --arg url "$target_url" '
  .[0]==($original[0] | .infra.adminBeInternalUrl=$url)' >/dev/null
echo 'FARM callback updated; API and controller authenticated GET probes passed.'
