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
  local from=$1 to=$2
  jq -ceS --arg old "$from" --arg new "$to" --arg r "$release" \
    -f "$(dirname "${BASH_SOURCE[0]}")/farm-admin-callback-manifest.jq" "$tmp/before.json" > "$tmp/expected.json"
  cmp -s "$tmp/expected.json" "$tmp/after.json" || die 'Helm resource changes outside the callback URL'
}

probe_callback() {
  local deployment=$1 url=$2
  "${k[@]}" exec -i "deployment/$deployment" -- python - "$url" <<'PY'
import os, sys, requests
url = sys.argv[1] + "/api/requests/config/by-request/0"
try:
    response = requests.get(url, headers={"X-Internal-Token": os.environ["CONFIG_API_TOKEN"],
                           "X-Cluster-Id": os.environ["CLUSTER_ID"]}, timeout=6, allow_redirects=False)
    if os.environ["CLUSTER_ID"] != "FARM":
        sys.exit("wrong cluster identity")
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

set_selector() {
  local patch
  patch=$(jq -cn --argjson old "$1" --argjson new "$2" '
    [{op:"test",path:"/spec/selector",value:$old},{op:"replace",path:"/spec/selector",value:$new}]')
  "${k[@]}" patch service "$service" --type=json -p "$patch" >/dev/null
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

fenced=no
api_stopped=no
attempted=no
paused_crons=()
finish() {
  local rc=$? current ok=yes cron
  trap - EXIT INT TERM
  set +e
  if [[ $rc != 0 && $attempted == yes ]]; then
    current=$(current_selector)
    if [[ "$current" == "$(jq -cS . <<<"$selector")" ]]; then
      set_selector "$selector" "$fenced_selector" || ok=no
    elif [[ "$current" != "$(jq -cS . <<<"$fenced_selector")" ]]; then
      ok=no
    fi
    # Never roll back under newly accepted work. If the guard cannot be verified,
    # retain the gate and report it rather than guessing at the live state.
    if [[ $ok == yes ]] && "${k[@]}" scale deployment "$release" --replicas=0 >/dev/null &&
        wait_until api_gone && wait_until ledger_idle; then
      "${h[@]}" rollback "$release" "$revision" --wait --timeout 8m || ok=no
    else
      ok=no
    fi
  fi
  if [[ $api_stopped == yes && $ok == yes ]]; then
    "${k[@]}" scale deployment "$release" --replicas=1 >/dev/null &&
      "${k[@]}" rollout status "deployment/$release" --timeout=5m || ok=no
  fi
  if [[ $fenced == yes && $ok == yes ]]; then
    current=$(current_selector)
    if [[ "$current" == "$(jq -cS . <<<"$fenced_selector")" ]]; then
      set_selector "$fenced_selector" "$selector" || ok=no
    elif [[ "$current" != "$(jq -cS . <<<"$selector")" ]]; then
      ok=no
    fi
  fi
  if [[ $ok == yes ]]; then
    for cron in "${paused_crons[@]}"; do set_cron "$cron" false || ok=no; done
  fi
  if [[ $fenced == yes && $ok == yes ]]; then
    wait_until service_ready || ok=no
  fi
  rm -rf -- "$tmp"
  if [[ $ok != yes ]]; then echo '[CRITICAL] Callback recovery incomplete; inspect API gate and CronJobs.' >&2; exit 1; fi
  exit "$rc"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

[[ $(git -C proposed rev-parse HEAD) == "$commit" ]] || die 'wrong release chart commit'
revision=$("${h[@]}" history "$release" --max 1 -o json | jq -er '.[] | select(.status=="deployed")|.revision')
"${h[@]}" get values "$release" -o json > "$tmp/values.json"
old=$(jq -er .infra.adminBeInternalUrl "$tmp/values.json")
[[ "$old" == "$previous_url" || "$old" == "$target_url" ]] || die 'unrecognized source callback'
live_workloads "$old"
[[ $(current_selector) == "$(jq -cS . <<<"$selector")" ]] || die 'unexpected FARM API service selector'
"${k[@]}" get cronjob "${cronjobs[@]}" -o json | jq -e 'all(.items[]; (.spec.suspend//false)==false)' >/dev/null
"${h[@]}" get manifest "$release" --revision "$revision" | normalize > "$tmp/before.json"
"${h[@]}" template "$release" "$chart" -f "$tmp/values.json" --set-string "infra.adminBeInternalUrl=$target_url" | normalize > "$tmp/after.json"
compare_manifest "$old" "$target_url"
probe_callback "$release-controller" "$target_url"
if [[ "$mode" == --plan ]]; then echo "Verified FARM callback plan and authenticated GET (no mutation)."; exit 0; fi
if [[ "$old" == "$target_url" ]]; then echo 'FARM callback is already current and verified.'; exit 0; fi

for cron in "${cronjobs[@]}"; do
  paused_crons+=("$cron")
  set_cron "$cron" true
done
wait_until crons_idle
fenced=yes
set_selector "$selector" "$fenced_selector"
api_stopped=yes
"${k[@]}" scale deployment "$release" --current-replicas=1 --replicas=0 >/dev/null
wait_until api_gone
wait_until ledger_idle
[[ $("${h[@]}" history "$release" --max 1 -o json | jq -er '.[] | select(.status=="deployed")|.revision') == "$revision" ]] || die 'FARM revision changed during preflight'
attempted=yes
"${h[@]}" upgrade "$release" "$chart" --reuse-values --set-string "infra.adminBeInternalUrl=$target_url" --wait --timeout 8m
# The legacy chart declares one replica. If Helm preserved our temporary scale,
# resume it explicitly behind the Service gate, then verify the new processes.
"${k[@]}" scale deployment "$release" --replicas=1 >/dev/null
"${k[@]}" rollout status "deployment/$release" --timeout=5m
"${k[@]}" rollout status "deployment/$release-controller" --timeout=5m
live_workloads "$target_url"
"${h[@]}" get manifest "$release" | normalize > "$tmp/effective.json"
cmp -s "$tmp/expected.json" "$tmp/effective.json" || die 'deployed manifest differs from reviewed result'
"${h[@]}" get values "$release" -o json | jq -es --slurpfile original "$tmp/values.json" --arg url "$target_url" '
  .[0]==($original[0] | .infra.adminBeInternalUrl=$url)' >/dev/null
probe_callback "$release" "$target_url"
probe_callback "$release-controller" "$target_url"
[[ $(current_selector) == "$(jq -cS . <<<"$fenced_selector")" ]] || die 'Service gate changed during rollout'
attempted=no
echo 'FARM callback updated; API and controller authenticated GET probes passed.'
