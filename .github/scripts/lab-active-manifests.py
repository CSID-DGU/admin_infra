#!/usr/bin/env python3
"""Bound the one-time LAB release delta, including each intermediate Helm revision."""
import copy
import json
import sys
from pathlib import Path

RELEASE = "lab-config-server"
API = ("Deployment", RELEASE)
CONTROLLER = ("Deployment", RELEASE + "-controller")
CRONS = [("CronJob", RELEASE + "-" + n) for n in ("gpu-check", "krb5-reconcile")]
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
    for key in CRONS:
        del expected[key]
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
    check(expected == canary, "unexpected change in canary revision")


def validate(work, old_image, image, source):
    def read(name):
        return indexed(json.loads((work / (name + ".json")).read_text()))

    old, target = read("old"), read("target")
    check(old == read("stored"), "stored release differs from the pinned chart and values")
    check(old.keys() == target.keys(), "resource set changed")
    check(gated(old, stop_api=True) == read("gate"), "unexpected admission/drain changes")
    check(gated(target) == read("ready"), "unexpected gated active revision")
    validate_canary(target, read("canary"), json.loads((work / "values.json").read_text()))
    expected = copy.deepcopy(old)
    api_env = environment(container(target[API]))
    for key in (API, CONTROLLER, *CRONS):
        c, candidate = container(expected[key]), container(target[key])
        check(c["image"] == old_image and candidate["image"] == image, "unexpected workload image")
        env = environment(c)
        check(env["IMAGE_HELPER_IMAGE"]["value"] == old_image, "unexpected helper image")
        env["IMAGE_HELPER_IMAGE"]["value"] = image
        for name, value in (("DECS_EXPECTED_HOME_SOURCE", source), ("EXCLUDED_PLACEMENT_NODES", "lab5,lab10")):
            env[name] = {"name": name, "value": value}
        if key == CRONS[0]:
            for name in GPU_ENV_ADDITIONS:
                check(name not in env, "unexpected previous GPU environment")
                env[name] = api_env[name]
        check(env == environment(candidate), "unexpected change to " + key[1] + " environment")
        c["image"], c["env"] = image, candidate["env"]
    check(expected == target, "unreviewed change in final release")


if __name__ == "__main__":
    validate(Path(sys.argv[1]), *sys.argv[2:5])
