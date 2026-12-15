#!/usr/bin/env python3
"""Bound LAB release deltas, including each intermediate Helm revision."""
import copy
import json
import re
import sys
from pathlib import Path

RELEASE = "lab-config-server"
API = ("Deployment", RELEASE)
CONTROLLER = ("Deployment", RELEASE + "-controller")
CRONS = [("CronJob", RELEASE + "-" + n) for n in ("gpu-check", "krb5-reconcile")]
CANARY_DISABLED_RESOURCES = [
    ("ClusterRole", RELEASE + "-disk-stats"),
    ("ClusterRoleBinding", RELEASE + "-disk-stats"),
    ("Secret", RELEASE + "-disk-stats-token"),
    ("ServiceAccount", RELEASE + "-disk-stats"),
]
KRB5_CONFIG = ("ConfigMap", RELEASE + "-krb5")
PHASE7B_CONTRACT = ("ConfigMap", RELEASE + "-phase7b-contract")
OLD_KDC = "100.100.100.102"
TARGET_KDC = "192.168.1.197"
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
OLD_DIRECTORY = [{"name": "lab-directory-1", "host": "192.168.1.12", "port": 8082}]
TARGET_DIRECTORY = [{"name": "lab-ad1", "host": TARGET_KDC, "port": 22}]
# The GPU cron adopted main.py's standard environment in the reviewed chart.
GPU_ENV_ADDITIONS = set("""
ACCOUNT_PREFIX CONFIG_API_CANARY_ONLY CONFIG_API_MAINTENANCE CONFIG_API_READ_ONLY
DB_HOST DB_NAME DB_PASSWORD DB_PORT DB_USER HOME_MOUNT_ROOT_TEMPLATE INFRA_AD_DC_NODES_JSON
INFRA_AD_SSH_COMMAND_PROFILE INFRA_AD_SSH_KEY_PATH INFRA_AD_SSH_USER INFRA_SSH_COMMAND_PROFILE
INFRA_SSH_KEY_PATH INFRA_SSH_USER KRB5_KDC_HOSTS KRB5_REALM LOG_DB_HOST LOG_DB_NAME
LOG_DB_PASSWORD LOG_DB_PORT LOG_DB_USER NAS_IDMAP_DOMAIN NAS_SSH_COMMAND_PROFILE NAS_SSH_HOST
NAS_SSH_KEY_PATH NAS_SSH_PORT NAS_SSH_USER NFS_SERVER NFS_USER_SHARE_PATH NODEPORT_MAX
NODEPORT_MIN POD_NFS_MOUNT_ROOT PROMETHEUS_URL REDIS_DB REDIS_HOST REDIS_PORT SHARED_GID_MAX
SHARED_GID_MIN SUDO_ALLOWED_COMMANDS UID_MAX UID_MIN VERIFY_MODE
""".split())


def check(condition, message):
    if not condition:
        raise ValueError(message)


def first_difference(left, right, path="$"):
    """Return only the first differing path so diagnostics never print values."""
    if type(left) is not type(right):
        return path
    if isinstance(left, dict):
        if set(left) != set(right):
            missing = sorted(set(left) - set(right), key=str)
            extra = sorted(set(right) - set(left), key=str)
            return f"{path}.keys(missing={missing},extra={extra})"
        for key in sorted(left):
            difference = first_difference(left[key], right[key], f"{path}.{key}")
            if difference:
                return difference
        return None
    if isinstance(left, list):
        if len(left) != len(right):
            return path
        for index, (left_item, right_item) in enumerate(zip(left, right)):
            difference = first_difference(left_item, right_item, f"{path}[{index}]")
            if difference:
                return difference
        return None
    return None if left == right else path


def indexed(entries):
    objects = {(o["kind"], o["metadata"]["name"]): o for o in entries}
    check(len(objects) == len(entries), "duplicate chart resource")
    return objects


def gated(objects, stop_api=False):
    result = copy.deepcopy(objects)
    result["Service", RELEASE]["spec"]["selector"]["provi.dgu.ac.kr/upgrade-gate"] = "closed"
    if stop_api:
        result[API]["spec"]["replicas"] = 0
    return result


def container(obj):
    spec = obj["spec"]
    if obj["kind"] == "CronJob":
        spec = spec["jobTemplate"]["spec"]
    containers = spec["template"]["spec"]["containers"]
    check(len(containers) == 1, "unexpected workload containers")
    return containers[0]


def environment(c):
    env = {e["name"]: e for e in c["env"]}
    check(len(env) == len(c["env"]), "duplicate workload environment entry")
    return env


def validate_canary(target, canary, values):
    expected = gated(target)
    for key in (*CRONS, *CANARY_DISABLED_RESOURCES):
        expected.pop(key, None)
    for key in (API, CONTROLLER):
        c = container(expected[key])
        env = environment(c)
        token = values["api"]
        profile = values["phase7b"]["canary"]
        env["CONFIG_API_CANARY_ONLY"]["value"] = "true"
        for name, value in (("PHASE7B_CANARY_USERNAME", profile["username"]),
                            ("PHASE7B_CANARY_CLEANUP_NODE", profile["cleanupNode"])):
            env[name] = {"name": name, "value": value}
        env["CONFIG_API_CANARY_TOKEN"] = {
            "name": "CONFIG_API_CANARY_TOKEN", "valueFrom": {
                "secretKeyRef": {"name": token["canarySecretName"], "key": token["canaryTokenKey"]}}}
        candidate = container(canary[key])
        check(env == environment(candidate), "unexpected canary environment")
        c["env"] = candidate["env"]
    check(expected == canary,
          "unexpected change in canary revision at " + str(first_difference(expected, canary)))


def validate_values(old, target, source):
    check(old["cluster"]["ssh"]["nodes"] == OLD_WORKERS, "old worker inventory changed")
    check(old["cluster"]["adSsh"]["nodes"] == OLD_DIRECTORY, "old directory endpoint changed")
    check(old["krb5"]["kdcHosts"] == [OLD_KDC] and old["krb5"]["adminServer"] == OLD_KDC,
          "old KDC profile changed")
    check(old["phase7b"]["excludedNodes"] == ["lab5", "lab10"], "old exclusions changed")
    expected = copy.deepcopy(old)
    # The workflow separately binds these fields to SOURCE_SHA/IMAGE_DIGEST.
    check(re.fullmatch(r"[0-9a-f]{40}", target["image"]["tag"]), "target image tag is invalid")
    check(re.fullmatch(r"sha256:[0-9a-f]{64}", target["image"]["digest"]), "target image digest is invalid")
    expected["image"]["tag"] = target["image"]["tag"]
    expected["image"]["digest"] = target["image"]["digest"]
    expected["nfs"]["homeMountSource"] = source
    expected["cluster"]["ssh"]["nodes"] = TARGET_WORKERS
    expected["cluster"]["adSsh"]["nodes"] = TARGET_DIRECTORY
    expected["krb5"]["kdcHosts"] = [TARGET_KDC]
    expected["krb5"]["adminServer"] = TARGET_KDC
    expected["phase7b"]["excludedNodes"] = []
    check(expected == target, "target values contain an unreviewed change")


def validate(work, old_image, image, source):
    def read(name):
        return indexed(json.loads((work / (name + ".json")).read_text()))

    old_values = json.loads((work / "values.json").read_text())
    target_values = json.loads((work / "target-values.json").read_text())
    validate_values(old_values, target_values, source)
    old, target = read("old"), read("target")
    check(old == read("stored"), "stored release differs from the pinned chart and values")
    check(old.keys() == target.keys(), "resource set changed")
    check(gated(old, stop_api=True) == read("gate"), "unexpected admission/drain changes")
    check(gated(target) == read("ready"), "unexpected gated active revision")
    validate_canary(target, read("canary"), target_values)
    expected = copy.deepcopy(old)
    api_env = environment(container(target[API]))
    for key in (API, CONTROLLER, *CRONS):
        c, candidate = container(expected[key]), container(target[key])
        check(c["image"] == old_image and candidate["image"] == image, "unexpected workload image")
        env = environment(c)
        check(env["IMAGE_HELPER_IMAGE"]["value"] == old_image, "unexpected helper image")
        check("DECS_EXPECTED_HOME_SOURCE" not in env, "unexpected old home source")
        check("EXCLUDED_PLACEMENT_NODES" not in env, "unexpected old exclusion environment")
        if key != CRONS[0]:
            check(json.loads(env["INFRA_NODES_JSON"]["value"]) == OLD_WORKERS,
                  "unexpected old worker environment")
            check(json.loads(env["INFRA_AD_DC_NODES_JSON"]["value"]) == OLD_DIRECTORY,
                  "unexpected old directory environment")
            check(env["KRB5_KDC_HOSTS"]["value"] == OLD_KDC, "unexpected old KDC environment")
        env["IMAGE_HELPER_IMAGE"]["value"] = image
        if key == CRONS[0]:
            for name in GPU_ENV_ADDITIONS:
                check(name not in env, "unexpected previous GPU environment")
                env[name] = api_env[name]
        for name, value in (
            ("DECS_EXPECTED_HOME_SOURCE", source),
            ("EXCLUDED_PLACEMENT_NODES", ""),
            ("INFRA_NODES_JSON", json.dumps(TARGET_WORKERS, separators=(",", ":"), sort_keys=True)),
            ("INFRA_AD_DC_NODES_JSON", json.dumps(TARGET_DIRECTORY, separators=(",", ":"), sort_keys=True)),
            ("KRB5_KDC_HOSTS", TARGET_KDC),
        ):
            env[name] = {"name": name, "value": value}
        check(env == environment(candidate), "unexpected change to " + key[1] + " environment")
        c["image"], c["env"] = image, candidate["env"]

    old_krb5 = expected[KRB5_CONFIG]["data"]["krb5.conf"]
    check(old_krb5.count(OLD_KDC) == 2 and TARGET_KDC not in old_krb5,
          "old rendered KDC ConfigMap changed")
    expected[KRB5_CONFIG]["data"]["krb5.conf"] = old_krb5.replace(OLD_KDC, TARGET_KDC)
    contract = expected[PHASE7B_CONTRACT]["data"]
    check(contract.get("excludedNodes") == "lab5,lab10", "old rendered exclusions changed")
    contract.update({
        "directoryUser": "lab-directory-helper",
        "directoryName": "lab-ad1",
        "directoryHost": TARGET_KDC,
        "directoryPort": "22",
        "excludedNodes": "",
    })
    check(expected == target, "unreviewed change in final release")


def validate_steady(work, old_image, image, source):
    """Allow an ACTIVE upgrade to change only the pinned application image."""
    def read(name):
        return indexed(json.loads((work / (name + ".json")).read_text()))

    old_values = json.loads((work / "values.json").read_text())
    target_values = json.loads((work / "target-values.json").read_text())
    check(old_values["nfs"]["homeMountSource"] == source,
          "active home mount source changed")
    expected_values = copy.deepcopy(old_values)
    check(re.fullmatch(r"[0-9a-f]{40}", target_values["image"]["tag"]),
          "target image tag is invalid")
    check(re.fullmatch(r"sha256:[0-9a-f]{64}", target_values["image"]["digest"]),
          "target image digest is invalid")
    expected_values["image"]["tag"] = target_values["image"]["tag"]
    expected_values["image"]["digest"] = target_values["image"]["digest"]
    check(expected_values == target_values,
          "steady target values contain a non-image change")

    old, target = read("old"), read("target")
    check(old == read("stored"),
          "stored release differs from the target chart rendered with live values")
    check(old.keys() == target.keys(), "steady resource set changed")
    check(gated(old, stop_api=True) == read("gate"),
          "unexpected steady admission/drain changes")
    check(gated(target) == read("ready"),
          "unexpected steady gated active revision")
    validate_canary(target, read("canary"), target_values)

    expected = copy.deepcopy(old)
    for key in (API, CONTROLLER, *CRONS):
        current = container(expected[key])
        candidate = container(target[key])
        check(current["image"] == old_image and candidate["image"] == image,
              "unexpected steady workload image")
        current_env = environment(current)
        candidate_env = environment(candidate)
        check(current_env["IMAGE_HELPER_IMAGE"]["value"] == old_image,
              "unexpected steady helper image")
        current["image"] = image
        current_env["IMAGE_HELPER_IMAGE"]["value"] = image
        current["env"] = candidate["env"]
        check(current_env == candidate_env,
              "steady workload environment changed beyond the helper image")
    check(expected == target,
          "steady release contains a non-image manifest change")


if __name__ == "__main__":
    validator = validate_steady if len(sys.argv) == 6 and sys.argv[5] == "steady" else validate
    validator(Path(sys.argv[1]), *sys.argv[2:5])
