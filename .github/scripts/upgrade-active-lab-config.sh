#!/usr/bin/env bash
# One-time upgrade from the reviewed ACTIVE LAB revision. Keep every admitted
# operation on the old singleton controller until the public Service is fenced.
set -euo pipefail
umask 077
mode=${1:?expected --plan or --apply}
[[ $mode == --plan || $mode == --apply ]]
script=$(cd "$(dirname "$0")" && pwd)
ns=ailab-operation
release=lab-config-server
previous_source=509958d80b117b22ccc23faac10c223f8da3a818
previous_digest=sha256:3c8e0fb5294008bd482488d9a241da3531189b6750b895533f073aa7c744cb16
source_mount=100.100.100.100:/294t/dcloud/share/user-share
repo=dguailab/config-server-exp
[[ ${SOURCE_SHA:?} =~ ^[0-9a-f]{40}$ && ${IMAGE_DIGEST:?} =~ ^sha256:[0-9a-f]{64}$ ]]
[[ $(git -C proposed rev-parse HEAD) == "$SOURCE_SHA" ]]
k=(kubectl -n "$ns")
h=(helm -n "$ns")
[[ $(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}') == https://192.168.1.198:6443 ]]
work=$(mktemp -d)
phase=preflight
revision=
gate_revision=
oldchart="$work/previous/config-server/Chart"
newchart=proposed/config-server/Chart
selector='{"app.kubernetes.io/component":"api","app.kubernetes.io/instance":"lab-config-server","app.kubernetes.io/name":"containerssh-config-server"}'
closed=$(jq -cS '.+{"provi.dgu.ac.kr/upgrade-gate":"closed"}' <<<"$selector")
crons=("$release-gpu-check" "$release-krb5-reconcile")

svc_selector() { "${k[@]}" get service "$release" -o json | jq -cS '.spec.selector'; }
fenced() {
  [[ $(svc_selector) == "$closed" ]] || return 1
  "${k[@]}" get endpointslices.discovery.k8s.io -l "kubernetes.io/service-name=$release" -o json |
    jq -e 'all(.items[]; ((.endpoints // []) | length)==0)' >/dev/null
}
snapshot() {
  kubectl get pods --all-namespaces -o json | jq -cS --arg ns "$ns" --arg r "$release" '
    [.items[]|select(
      (.metadata.namespace==$ns and .metadata.labels["app.kubernetes.io/instance"]!=$r
       and all(.metadata.ownerReferences[]?; .kind!="Job"))
      or .metadata.labels.username!=null or .spec.priorityClassName=="ailab-user-workload" or .metadata.labels.app=="ailab-guest")
      | [.metadata.namespace,.metadata.name,.metadata.uid,.spec.nodeName,.status.phase,
         ([(.status.initContainerStatuses[]?,.status.containerStatuses[]?,.status.ephemeralContainerStatuses[]?)
           | [.name,.containerID,.ready,.restartCount]]|sort)]]|sort'
  kubectl get services --all-namespaces -o json | jq -cS '
    [.items[]|select(.metadata.labels.username!=null)|[.metadata.namespace,.metadata.name,.metadata.uid,.spec]]|sort'
  "${k[@]}" get pvc -o json | jq -cS '[.items[]|[.metadata.name,.metadata.uid,.spec.volumeName,.status.phase]]|sort'
}
idle() {
  # This is the same read-only operation-ledger query as the canonical deploy.sh.
  # Query the DB Pod directly so recovery stays possible if a controller cannot start.
  local result
  # The mysql password is expanded by the container shell.
  # shellcheck disable=SC2016
  result=$(printf '%s\n' "SELECT COUNT(*) FROM operation_log s WHERE s.job_id=s.id AND s.phase='START' AND NOT EXISTS (SELECT 1 FROM operation_log e WHERE e.request_id=s.request_id AND e.action=s.action AND e.id>s.id AND e.phase IN ('SUCCESS','FAIL','UNKNOWN'));" |
    "${k[@]}" exec -i deployment/lab-config-mysql -- sh -ceu \
    'exec mysql --protocol=socket -uroot -p"$MYSQL_ROOT_PASSWORD" --batch --skip-column-names operation_state_db') || return 1
  [[ $result == 0 ]]
}
wait_for() {
  local i
  for ((i=0;i<150;i++)); do if "$@"; then return 0; fi; sleep 4; done
  echo "[ERROR] timed out waiting for $1" >&2
  return 1
}
api_gone() {
  local pods
  pods=$("${k[@]}" get pods -l "app.kubernetes.io/instance=$release,app.kubernetes.io/component=api" -o name) || return 1
  [[ -z $pods ]]
}
cron_absent() {
  local object
  object=$("${k[@]}" get cronjob "$1" --ignore-not-found -o name) || return 1
  [[ -z $object ]]
}
jobs_done() {
  "${k[@]}" get jobs -o json | jq -e --arg p "$release-" --slurpfile ids "$work/job-uids.json" '
    all(.items[]|select((.metadata.name|startswith($p+"gpu-check-") or startswith($p+"krb5-reconcile-"))
      or (.metadata.uid as $id | $ids[0]|index($id)!=null));
      any(.status.conditions[]?; (.type=="Complete" or .type=="Failed") and .status=="True"))' >/dev/null || return 1
  "${k[@]}" get pods -o json | jq -e --arg p "$release-" --slurpfile ids "$work/job-uids.json" '
    all(.items[]|select(any(.metadata.ownerReferences[]?; .kind=="Job" and
      ((.name|startswith($p+"gpu-check-") or startswith($p+"krb5-reconcile-"))
       or (.uid as $id | $ids[0]|index($id)!=null))));
      .status.phase=="Succeeded" or .status.phase=="Failed")' >/dev/null
}
retire_crons() {
  # A standard Helm removal would garbage-collect in-flight Jobs. Orphan the
  # two schedulers first and wait for every child to finish on its original image.
  # Keep their Job records for diagnosis. Never delete a Job or its Pod here.
  local cron cron_json uid
  local uids=()
  for cron in "${crons[@]}"; do
    cron_json=$("${k[@]}" get cronjob "$cron" --ignore-not-found -o json) || return 1
    if [[ -n $cron_json ]]; then
      uid=$(jq -er --arg r "$release" 'select(.metadata.labels["app.kubernetes.io/instance"]==$r)|.metadata.uid' <<<"$cron_json") || return 1
      uids+=("$uid")
    else
      uids+=("")
    fi
  done
  "${k[@]}" get jobs -o json | jq --arg a "${uids[0]}" --arg b "${uids[1]}" '
    [.items[]|select(any(.metadata.ownerReferences[]?;.kind=="CronJob" and (.uid==$a or .uid==$b)))|.metadata.uid]' > "$work/current-jobs.json" || return 1
  jq -s 'add | unique' "$work/job-uids.json" "$work/current-jobs.json" > "$work/merged-jobs.json" || return 1
  mv "$work/merged-jobs.json" "$work/job-uids.json" || return 1
  local i
  for i in "${!crons[@]}"; do
    [[ -n ${uids[$i]} ]] || continue
    jq -n --arg uid "${uids[$i]}" '{kind:"DeleteOptions",apiVersion:"v1",propagationPolicy:"Orphan",preconditions:{uid:$uid}}' |
      kubectl delete --raw "/apis/batch/v1/namespaces/$ns/cronjobs/${crons[$i]}" -f - >/dev/null || return 1
  done
  for cron in "${crons[@]}"; do wait_for cron_absent "$cron" || return 1; done
  wait_for jobs_done
}
probe() {
  "${k[@]}" exec -i "deployment/$release" -- python - < proposed/ops/cluster-config/phase7b_dependency_probe.py
}
health() {
  local mode=$1
  "${k[@]}" exec "deployment/$release" -- python -c \
    'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8000/health",timeout=5).read().decode())' |
    jq -e --argjson canary "$mode" '.status=="OK" and .cluster_id=="LAB" and
      .read_only==false and .maintenance==false and .canary_only==$canary' >/dev/null
}
workloads() {
  local image=$1 dep
  for dep in "$release" "$release-controller"; do
    "${k[@]}" rollout status "deployment/$dep" --timeout=5m || return 1
    "${k[@]}" get deploy "$dep" -o json | jq -e --arg img "$image" '
      .status.availableReplicas==1 and .spec.replicas==1 and [.spec.template.spec.containers[].image]==[$img]' >/dev/null || return 1
  done
  "${k[@]}" get deploy "$release-controller" -o json | jq -e '.spec.strategy.type=="Recreate"' >/dev/null
}
active_crons() {
  "${k[@]}" get cronjob "${crons[@]}" -o json | jq -e --arg img "$1" '
    (.items|length)==2 and all(.items[]; .spec.suspend==false and
    [.spec.jobTemplate.spec.template.spec.containers[].image]==[$img])' >/dev/null
}
public_health() {
  # Connect through the production Service. The runner's RBAC need not grant services/proxy.
  "${k[@]}" exec "deployment/$release" -- python -c \
    'import urllib.request; print(urllib.request.urlopen("http://lab-config-server:80/health",timeout=5).read().decode())' |
    jq -e '.status=="OK" and .cluster_id=="LAB" and .canary_only==false and .read_only==false and .maintenance==false' >/dev/null
}
rollback() {
  case "$phase" in
    gating)
      # Only the original image could have accepted work during this step.
      ;;
    draining|canary|ready|opening)
      if ! fenced; then
        echo "[ERROR] LAB Service is open or unknown. Inspect admissions before restoring an older controller." >&2
        return 1
      fi
      # Recreate the *fenced* source first. The original ACTIVE release is
      # reopened only after the old singleton is ready and all prior work has ended.
      retire_crons && wait_for idle || return 1
      "${h[@]}" rollback "$release" "$gate_revision" --wait --timeout 12m || return 1
      wait_for fenced && wait_for api_gone && wait_for idle || return 1
      "${k[@]}" rollout status "deployment/$release-controller" --timeout=5m || return 1
      ;;
    *) return 0 ;;
  esac
  "${h[@]}" rollback "$release" "$revision" --wait --timeout 12m || return 1
  workloads "$repo@$previous_digest" && active_crons "$repo@$previous_digest" && public_health || return 1
  probe > "$work/restored-probe.txt" && cmp -s "$work/pre-probe.txt" "$work/restored-probe.txt" || return 1
  snapshot > "$work/restored.json" && cmp -s "$work/protected.json" "$work/restored.json"
}
cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  if ((rc!=0)); then
    if ! rollback; then echo '[ERROR] LAB recovery needs operator verification.' >&2; fi
  fi
  rm -rf -- "$work"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
normalize() { "${k[@]}" create --dry-run=client -f - -o json | jq -csS '[.[]|if .kind=="List" then .items[] else . end]|sort_by(.kind,.metadata.name)'; }
latest() { "${h[@]}" history "$release" --max 1 -o json | jq -er '.[]|select(.status=="deployed")|.revision'; }
revision=$(latest)
"${h[@]}" get values "$release" --revision "$revision" -o json > "$work/values.json"
jq -e '.cluster.id=="lab" and .verifyMode=="full" and .lab.lifecycleDependenciesReady==true and
       .api.readOnly==false and .api.maintenance==false and .api.canaryOnly==false and .controller.enabled==true and .controller.replicas==1 and
       .cronjobs.gpuCheck.enabled and .cronjobs.krb5Reconcile.enabled and (.cronjobs.gpuCheck.suspend!=true) and (.cronjobs.krb5Reconcile.suspend!=true) and
       (.phase7b.excludedNodes|sort)==["lab10","lab5"] and
       .kubeShare.claimName=="lab-config-ledger" and .imageStore.claimName=="lab-config-image-store" and
       .nfs.server=="100.100.100.100" and .nfs.userSharePath=="/294t/dcloud/share/user-share" and
       .infra.adminBeInternalUrl=="http://192.168.1.199:30083"' "$work/values.json" >/dev/null
tag=$(jq -er .image.tag "$work/values.json")
digest=$(jq -er .image.digest "$work/values.json")
[[ $(svc_selector) == "$selector" ]]
workloads "$repo@$digest"
active_crons "$repo@$digest"
public_health
if [[ $tag == "$SOURCE_SHA" && $digest == "$IMAGE_DIGEST" ]]; then
  jq -e --arg source "$source_mount" '.nfs.homeMountSource==$source' "$work/values.json" >/dev/null
  echo 'Target LAB release already deployed.'
  exit 0
fi
[[ $tag == "$previous_source" && $digest == "$previous_digest" ]]
git -C proposed merge-base --is-ancestor "$tag" "$SOURCE_SHA"
mkdir "$work/previous"
git -C proposed archive "$tag" config-server/Chart | tar -x -C "$work/previous"
cp -a "$oldchart" "$work/gate-chart"
cp -a "$newchart" "$work/closed-chart"
for chart in "$work/gate-chart" "$work/closed-chart"; do
  sed -i '/^  selector:$/a\    provi.dgu.ac.kr/upgrade-gate: closed' "$chart/templates/service.yaml"
done
sed -i 's/^  replicas: 1$/  replicas: 0/' "$work/gate-chart/templates/deployment.yaml"
new=(--set-string "image.tag=$SOURCE_SHA" --set-string "image.digest=$IMAGE_DIGEST" --set-string "nfs.homeMountSource=$source_mount")
canary=(--set api.canaryOnly=true --set cronjobs.gpuCheck.enabled=false --set cronjobs.krb5Reconcile.enabled=false
        --set cronjobs.gpuCheck.suspend=true --set cronjobs.krb5Reconcile.suspend=true)
render() { local name=$1 chart=$2; shift 2; "${h[@]}" template "$release" "$chart" -f "$work/values.json" "$@" | normalize > "$work/$name.json"; }
"${h[@]}" get manifest "$release" --revision "$revision" | normalize > "$work/stored.json"
render old "$oldchart"
render gate "$work/gate-chart"
render target "$newchart" "${new[@]}"
render canary "$work/closed-chart" "${new[@]}" "${canary[@]}"
render ready "$work/closed-chart" "${new[@]}"
python3 "$script/lab-active-manifests.py" "$work" "$repo@$digest" "$repo@$IMAGE_DIGEST" "$source_mount"
snapshot > "$work/protected.json"
probe > "$work/pre-probe.txt"
grep -Fxq 'PHASE7B_DEPENDENCY_PROBE=success' "$work/pre-probe.txt"
kubectl auth can-i delete cronjobs -n "$ns" --quiet
idle
printf '[]\n' > "$work/job-uids.json"
if [[ $mode == --plan ]]; then echo "LAB active upgrade plan verified at revision $revision (no writes)."; exit 0; fi
apply_stage() {
  local stage=$1 chart=$2
  shift 2
  "${h[@]}" upgrade "$release" "$chart" --reset-values -f "$work/values.json" "$@" --server-side=true --wait --timeout 12m
  "${h[@]}" get manifest "$release" | normalize > "$work/effective.json"
  cmp "$work/$stage.json" "$work/effective.json" >/dev/null
}
[[ $(latest) == "$revision" && $(svc_selector) == "$selector" ]]
phase=gating
apply_stage gate "$work/gate-chart"
gate_revision=$(latest)
wait_for fenced
wait_for api_gone
phase=draining
retire_crons
wait_for idle
phase=canary
apply_stage canary "$work/closed-chart" "${new[@]}" "${canary[@]}"
wait_for fenced
workloads "$repo@$IMAGE_DIGEST"
health true
wait_for jobs_done
wait_for idle
probe > "$work/post-probe.txt"
cmp -s "$work/pre-probe.txt" "$work/post-probe.txt"
phase=ready
apply_stage ready "$work/closed-chart" "${new[@]}"
wait_for fenced
workloads "$repo@$IMAGE_DIGEST"
health false
active_crons "$repo@$IMAGE_DIGEST"
probe > "$work/ready-probe.txt"
cmp -s "$work/pre-probe.txt" "$work/ready-probe.txt"
snapshot > "$work/ready.json"
cmp -s "$work/protected.json" "$work/ready.json"
phase=opening
apply_stage target "$newchart" "${new[@]}"
[[ $(svc_selector) == "$selector" ]]
public_health
"${h[@]}" get values "$release" -o json | jq -e --slurpfile was "$work/values.json" --arg tag "$SOURCE_SHA" --arg digest "$IMAGE_DIGEST" --arg source "$source_mount" '
  .==($was[0]|.image.tag=$tag|.image.digest=$digest|.nfs.homeMountSource=$source)' >/dev/null
snapshot > "$work/final.json"
cmp -s "$work/protected.json" "$work/final.json"
phase=committed
echo 'LAB Config Server active upgrade verified.'
