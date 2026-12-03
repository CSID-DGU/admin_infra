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
source_mount=lab-storage.lab.decs.internal:/294t/dcloud/share/user-share
repo=dguailab/config-server-exp
old_workers='[{"name":"lab1","host":"192.168.1.11","port":8081},{"name":"lab2","host":"192.168.1.12","port":8082},{"name":"lab3","host":"192.168.1.13","port":8083},{"name":"lab4","host":"192.168.1.14","port":8084},{"name":"lab6","host":"192.168.1.16","port":8086},{"name":"lab7","host":"192.168.1.17","port":8087},{"name":"lab8","host":"192.168.1.18","port":8088},{"name":"lab9","host":"192.168.1.19","port":8089}]'
target_workers='[{"name":"lab1","host":"192.168.1.11","port":8081},{"name":"lab2","host":"192.168.1.12","port":8082},{"name":"lab3","host":"192.168.1.13","port":8083},{"name":"lab4","host":"192.168.1.14","port":8084},{"name":"lab5","host":"192.168.1.15","port":8085},{"name":"lab6","host":"192.168.1.16","port":8086},{"name":"lab7","host":"192.168.1.17","port":8087},{"name":"lab8","host":"192.168.1.18","port":8088},{"name":"lab9","host":"192.168.1.19","port":8089},{"name":"lab10","host":"192.168.1.110","port":8090}]'
old_directory='[{"name":"lab-directory-1","host":"192.168.1.12","port":8082}]'
target_directory='[{"name":"lab-ad1","host":"192.168.1.197","port":22}]'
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
  # Workers may be powered off during this one-time management-plane migration.
  # Preserve their API objects without opening an SSH/runtime dependency on them.
  kubectl get nodes -o json | jq -cS '
    [.items[]|[.metadata.name,.metadata.uid,.metadata.labels,.spec.podCIDR,
      (.spec.podCIDRs // []),(.spec.taints // []),(.spec.unschedulable // false)]]|sort'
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
# The general Phase 7-B probe intentionally audits every worker over SSH. All LAB
# workers are currently being rebuilt, so this exact old->new migration instead
# proves only management/control-plane dependencies and never contacts a worker.
management_probe() {
  local profile=$1
  "${k[@]}" exec -i "deployment/$release" -- env "PROVI_EXPECTED_PROFILE=$profile" python - <<'PY'
import json
import os
import re
import socket
import subprocess
import sys
from urllib.parse import urlparse

OLD_WORKERS = [
    {"name": "lab1", "host": "192.168.1.11", "port": 8081},
    {"name": "lab2", "host": "192.168.1.12", "port": 8082},
    {"name": "lab3", "host": "192.168.1.13", "port": 8083},
    {"name": "lab4", "host": "192.168.1.14", "port": 8084},
    {"name": "lab6", "host": "192.168.1.16", "port": 8086},
    {"name": "lab7", "host": "192.168.1.17", "port": 8087},
    {"name": "lab8", "host": "192.168.1.18", "port": 8088},
    {"name": "lab9", "host": "192.168.1.19", "port": 8089},
]
TARGET_WORKERS = OLD_WORKERS[:4] + [
    {"name": "lab5", "host": "192.168.1.15", "port": 8085},
] + OLD_WORKERS[4:] + [
    {"name": "lab10", "host": "192.168.1.110", "port": 8090},
]

def redacted_exception(_kind, _value, _traceback):
    print("PHASE7B_MANAGEMENT_PROBE=failed", file=sys.stderr)

sys.excepthook = redacted_exception

def require_socket(label, host, port):
    try:
        with socket.create_connection((host, int(port)), timeout=5):
            pass
    except OSError as exc:
        raise RuntimeError(f"{label} endpoint is unreachable") from exc

def require_url(label, value):
    parsed = urlparse(value)
    if not parsed.hostname:
        raise RuntimeError(f"{label} URL is invalid")
    require_socket(label, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))

def ssh_probe(host, port, user, key, profile):
    result = subprocess.run([
        "ssh", "-i", key, "-o", "BatchMode=yes", "-o", "GSSAPIAuthentication=no",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "UserKnownHostsFile=/etc/ssh-known-hosts/known_hosts",
        "-o", "ConnectTimeout=5", "-p", str(port), f"{user}@{host}", f"{profile} probe",
    ], capture_output=True, text=True, timeout=20)
    if result.returncode or not re.fullmatch(r"probe=ok", result.stdout.strip()):
        raise RuntimeError(f"{profile} probe failed")

profile = os.environ["PROVI_EXPECTED_PROFILE"]
nodes = json.loads(os.environ["INFRA_NODES_JSON"])
directory = json.loads(os.environ["INFRA_AD_DC_NODES_JSON"])
if profile == "old":
    if nodes != OLD_WORKERS or directory != [{"name":"lab-directory-1","host":"192.168.1.12","port":8082}]:
        raise RuntimeError("old helper inventory changed")
    if os.environ["KRB5_KDC_HOSTS"] != "100.100.100.102" or "EXCLUDED_PLACEMENT_NODES" in os.environ:
        raise RuntimeError("old KDC/exclusion profile changed")
elif profile == "target":
    if nodes != TARGET_WORKERS or directory != [{"name":"lab-ad1","host":"192.168.1.197","port":22}]:
        raise RuntimeError("target helper inventory changed")
    if os.environ["KRB5_KDC_HOSTS"] != "192.168.1.197" or os.environ.get("EXCLUDED_PLACEMENT_NODES") != "":
        raise RuntimeError("target KDC/exclusion profile changed")
else:
    raise RuntimeError("invalid expected profile")

require_socket("database", os.environ["DB_HOST"], os.environ["DB_PORT"])
require_socket("log database", os.environ["LOG_DB_HOST"], os.environ["LOG_DB_PORT"])
require_socket("redis", os.environ["REDIS_HOST"], os.environ["REDIS_PORT"])
require_url("Admin BE", os.environ["ADMIN_BE_INTERNAL_URL"])
require_url("Prometheus", os.environ["PROMETHEUS_URL"])
for path in ("/kube_share", "/image-store"):
    if not os.path.isdir(path) or not os.access(path, os.R_OK | os.X_OK):
        raise RuntimeError("required management volume is unavailable")
ssh_probe(os.environ["NAS_SSH_HOST"], os.environ["NAS_SSH_PORT"],
          os.environ["NAS_SSH_USER"], os.environ["NAS_SSH_KEY_PATH"], "lab-storage-v1")
if profile == "target":
    require_socket("KDC", "192.168.1.197", 88)
    ssh_probe("192.168.1.197", 22, os.environ["INFRA_AD_SSH_USER"],
              os.environ["INFRA_AD_SSH_KEY_PATH"], "lab-directory-v1")
print("PHASE7B_MANAGEMENT_PROBE=success")
PY
}

# Select one existing ledger identity from the configured UID range whose keytab
# already exists. The legacy `verify-existing` action accepts only imported
# 1xxxx identities, while the live LAB ledger contains native 2xxxx identities;
# use the read-only `await-replicated` action to prove the selected name/UID on
# every DNS-advertised DC, then prove the same principal by obtaining a TGT. The
# identity, Secret name, principal and keytab bytes never leave the Pod or appear
# in stdout. `old` uses an explicit temporary .197 client profile; `target`
# additionally requires the deployed /etc/krb5.conf to be exact.
ad_kdc_semantic_probe() {
  local profile=$1
  "${k[@]}" exec -i "deployment/$release" -- env "PROVI_EXPECTED_PROFILE=$profile" python - <<'PY'
import base64
import os
import pathlib
import re
import subprocess
import sys
import tempfile

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

profile = os.environ["PROVI_EXPECTED_PROFILE"]
if profile not in {"old", "target"}:
    raise SystemExit(1)

def redacted_exception(_kind, _value, _traceback):
    print("PHASE7B_AD_KDC_SEMANTIC_PROBE=failed", file=sys.stderr)

sys.excepthook = redacted_exception

def records(path, fields):
    result = []
    with open(path, encoding="utf-8") as stream:
        for raw in stream:
            parts = raw.rstrip("\n").split(":")
            if len(parts) >= fields:
                result.append(parts)
    return result

passwd = records("/kube_share/passwd", 4)
groups = records("/kube_share/group", 3)
uid_min = int(os.environ["UID_MIN"])
uid_max = int(os.environ["UID_MAX"])
if uid_min <= 0 or (uid_max != 0 and uid_max < uid_min):
    raise SystemExit(1)

def in_account_range(value):
    return value >= uid_min and (uid_max == 0 or value <= uid_max)

groups_by_gid = {}
for row in groups:
    try:
        groups_by_gid.setdefault(int(row[2]), []).append(row[0])
    except ValueError:
        pass

parsed_passwd = []
for row in passwd:
    try:
        parsed_passwd.append((row, int(row[2]), int(row[3])))
    except ValueError:
        pass

config.load_incluster_config()
api = client.CoreV1Api()
candidate = None
for row, uid, gid in sorted(parsed_passwd, key=lambda value: value[0][0]):
    name = row[0]
    matching = groups_by_gid.get(gid, [])
    same_uid = [entry for entry, entry_uid, _entry_gid in parsed_passwd if entry_uid == uid]
    same_gid = [entry for entry, _entry_uid, entry_gid in parsed_passwd if entry_gid == gid]
    if not (re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", name)
            and in_account_range(uid) and in_account_range(gid)
            and len(matching) == 1 and re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", matching[0])
            and len(same_uid) == 1 and len(same_gid) == 1):
        continue
    try:
        secret = api.read_namespaced_secret(f"krb5-keytab-{name}", os.environ["NAMESPACE"])
        data = secret.data or {}
        encoded = data.get("krb5.keytab")
        if not (secret.metadata.name == f"krb5-keytab-{name}" and secret.type == "Opaque"
                and set(data) == {"krb5.keytab"} and encoded):
            raise SystemExit(1)
        candidate = (name, uid, gid, matching[0], base64.b64decode(encoded, validate=True))
        break
    except ApiException as error:
        if error.status == 404:
            continue
        raise
if candidate is None:
    raise SystemExit(1)

name, uid, gid, group, keytab = candidate
ssh = subprocess.run([
    "ssh", "-i", os.environ["INFRA_AD_SSH_KEY_PATH"], "-o", "BatchMode=yes",
    "-o", "GSSAPIAuthentication=no", "-o", "StrictHostKeyChecking=yes",
    "-o", "UserKnownHostsFile=/etc/ssh-known-hosts/known_hosts", "-o", "ConnectTimeout=5",
    "-p", "22", f'{os.environ["INFRA_AD_SSH_USER"]}@192.168.1.197',
    f"lab-directory-v1 await-replicated {name} {uid}",
], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=70)
expected_replication = rf"decs_ad_replicated username={re.escape(name)} dcs=[1-9][0-9]*"
if ssh.returncode or not re.fullmatch(expected_replication, ssh.stdout.strip()):
    raise SystemExit(1)

explicit = """[libdefaults]
 default_realm = LAB.DECS.INTERNAL
 dns_lookup_realm = false
 dns_lookup_kdc = false
[realms]
 LAB.DECS.INTERNAL = {
  kdc = 192.168.1.197
  admin_server = 192.168.1.197
 }
[domain_realm]
 .lab.decs.internal = LAB.DECS.INTERNAL
 lab.decs.internal = LAB.DECS.INTERNAL
"""
with tempfile.TemporaryDirectory(prefix="provi-ad-kdc-probe-") as directory:
    root = pathlib.Path(directory)
    keytab_path, config_path, cache_path = root / "keytab", root / "krb5.conf", root / "ccache"
    keytab_path.write_bytes(keytab)
    config_path.write_text(explicit, encoding="utf-8")
    os.chmod(keytab_path, 0o600)
    os.chmod(config_path, 0o600)
    if profile == "target":
        deployed = pathlib.Path("/etc/krb5.conf").read_text(encoding="utf-8")
        # The manifest validator proves the rendered ConfigMap changed only at the
        # two reviewed endpoints. Bind the mounted runtime file to the same exact
        # semantic profile before obtaining a TGT.
        deployed_lines = [line.strip() for line in deployed.splitlines()
                          if line.strip() and not line.lstrip().startswith(("#", ";"))]
        expected_lines = [line.strip() for line in explicit.splitlines() if line.strip()]
        if deployed_lines != expected_lines:
            raise SystemExit(1)
        config_path = pathlib.Path("/etc/krb5.conf")
    env = {**os.environ, "KRB5_CONFIG": str(config_path), "KRB5CCNAME": f"FILE:{cache_path}"}
    listed = subprocess.run(["klist", "-k", str(keytab_path)], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, timeout=20)
    principals = {line.split()[1] for line in listed.stdout.splitlines()[3:] if len(line.split()) >= 2}
    if listed.returncode or principals != {f"{name}@LAB.DECS.INTERNAL"}:
        raise SystemExit(1)
    commands = [
        ["kinit", "-k", "-t", str(keytab_path), f"{name}@LAB.DECS.INTERNAL"],
        ["klist", "-s"],
    ]
    try:
        for command in commands:
            result = subprocess.run(command, env=env, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=20)
            if result.returncode:
                raise SystemExit(1)
    finally:
        subprocess.run(["kdestroy"], env=env, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=20, check=False)
        if keytab_path.exists():
            keytab_path.write_bytes(b"\0" * len(keytab))
print("PHASE7B_AD_KDC_SEMANTIC_PROBE=success")
PY
}

target_dependencies() {
  management_probe target
  ad_kdc_semantic_probe target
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
  management_probe old > "$work/restored-probe.txt" && cmp -s "$work/pre-probe.txt" "$work/restored-probe.txt" || return 1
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
  echo '[ERROR] Target image is already deployed; this one-time path cannot certify a prior partial run.' >&2
  echo '[ERROR] Inspect the live release with the read-only probe before any further action.' >&2
  exit 1
fi
[[ $tag == "$previous_source" && $digest == "$previous_digest" ]]
jq -e --argjson workers "$old_workers" --argjson directory "$old_directory" '
  .cluster.ssh.nodes==$workers and .cluster.adSsh.nodes==$directory and
  .krb5.kdcHosts==["100.100.100.102"] and .krb5.adminServer=="100.100.100.102" and
  .phase7b.excludedNodes==["lab5","lab10"]' "$work/values.json" >/dev/null
git -C proposed merge-base --is-ancestor "$tag" "$SOURCE_SHA"
mkdir "$work/previous"
git -C proposed archive "$tag" config-server/Chart | tar -x -C "$work/previous"
cp -a "$oldchart" "$work/gate-chart"
cp -a "$newchart" "$work/closed-chart"
for chart in "$work/gate-chart" "$work/closed-chart"; do
  sed -i '/^  selector:$/a\    provi.dgu.ac.kr/upgrade-gate: closed' "$chart/templates/service.yaml"
done
sed -i 's/^  replicas: 1$/  replicas: 0/' "$work/gate-chart/templates/deployment.yaml"
jq --arg tag "$SOURCE_SHA" --arg digest "$IMAGE_DIGEST" --arg source "$source_mount" \
  --argjson workers "$target_workers" --argjson directory "$target_directory" '
  .image.tag=$tag |
  .image.digest=$digest |
  .nfs.homeMountSource=$source |
  .cluster.ssh.nodes=$workers |
  .cluster.adSsh.nodes=$directory |
  .krb5.kdcHosts=["192.168.1.197"] |
  .krb5.adminServer="192.168.1.197" |
  .phase7b.excludedNodes=[]' "$work/values.json" > "$work/target-values.json"
canary=(--set api.canaryOnly=true --set cronjobs.gpuCheck.enabled=false --set cronjobs.krb5Reconcile.enabled=false
        --set cronjobs.gpuCheck.suspend=true --set cronjobs.krb5Reconcile.suspend=true)
render() { local name=$1 chart=$2 values=$3; shift 3; "${h[@]}" template "$release" "$chart" -f "$values" "$@" | normalize > "$work/$name.json"; }
"${h[@]}" get manifest "$release" --revision "$revision" | normalize > "$work/stored.json"
render old "$oldchart" "$work/values.json"
render gate "$work/gate-chart" "$work/values.json"
render target "$newchart" "$work/target-values.json"
render canary "$work/closed-chart" "$work/target-values.json" "${canary[@]}"
render ready "$work/closed-chart" "$work/target-values.json"
python3 "$script/lab-active-manifests.py" "$work" "$repo@$digest" "$repo@$IMAGE_DIGEST" "$source_mount"
snapshot > "$work/protected.json"
management_probe old > "$work/pre-probe.txt"
grep -Fxq 'PHASE7B_MANAGEMENT_PROBE=success' "$work/pre-probe.txt"
ad_kdc_semantic_probe old > "$work/pre-semantic-probe.txt"
grep -Fxq 'PHASE7B_AD_KDC_SEMANTIC_PROBE=success' "$work/pre-semantic-probe.txt"
kubectl auth can-i delete cronjobs -n "$ns" --quiet
idle
printf '[]\n' > "$work/job-uids.json"
if [[ $mode == --plan ]]; then echo "LAB active upgrade plan verified at revision $revision (no writes)."; exit 0; fi
apply_stage() {
  local stage=$1 chart=$2 values=$3
  shift 3
  "${h[@]}" upgrade "$release" "$chart" --reset-values -f "$values" "$@" --server-side=true --wait --timeout 12m
  "${h[@]}" get manifest "$release" | normalize > "$work/effective.json"
  cmp "$work/$stage.json" "$work/effective.json" >/dev/null
}
[[ $(latest) == "$revision" && $(svc_selector) == "$selector" ]]
phase=gating
apply_stage gate "$work/gate-chart" "$work/values.json"
gate_revision=$(latest)
wait_for fenced
wait_for api_gone
phase=draining
retire_crons
wait_for idle
phase=canary
apply_stage canary "$work/closed-chart" "$work/target-values.json" "${canary[@]}"
wait_for fenced
workloads "$repo@$IMAGE_DIGEST"
health true
target_dependencies > "$work/post-probe.txt"
grep -Fxq 'PHASE7B_MANAGEMENT_PROBE=success' "$work/post-probe.txt"
grep -Fxq 'PHASE7B_AD_KDC_SEMANTIC_PROBE=success' "$work/post-probe.txt"
wait_for jobs_done
wait_for idle
phase=ready
apply_stage ready "$work/closed-chart" "$work/target-values.json"
wait_for fenced
workloads "$repo@$IMAGE_DIGEST"
health false
active_crons "$repo@$IMAGE_DIGEST"
target_dependencies > "$work/ready-probe.txt"
cmp -s "$work/post-probe.txt" "$work/ready-probe.txt"
snapshot > "$work/ready.json"
cmp -s "$work/protected.json" "$work/ready.json"
phase=opening
apply_stage target "$newchart" "$work/target-values.json"
[[ $(svc_selector) == "$selector" ]]
public_health
"${h[@]}" get values "$release" -o json | jq -cS . > "$work/live-final-values.json"
jq -cS . "$work/target-values.json" > "$work/expected-final-values.json"
cmp "$work/expected-final-values.json" "$work/live-final-values.json" >/dev/null
snapshot > "$work/final.json"
cmp -s "$work/protected.json" "$work/final.json"
phase=committed
echo 'LAB Config Server active upgrade verified.'
