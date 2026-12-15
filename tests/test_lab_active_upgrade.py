import copy
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github/scripts"
spec = importlib.util.spec_from_file_location("lab_active", SCRIPTS / "lab-active-manifests.py")
lab = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lab)
SCRIPT = (SCRIPTS / "upgrade-active-lab-config.sh").read_text()


def env(name, value):
    return {"name": name, "value": value}


def release(image):
    result = {}
    for key in (lab.API, lab.CONTROLLER, *lab.CRONS):
        kind, name = key
        entries = [
            env("IMAGE_HELPER_IMAGE", image),
            env("INFRA_NODES_JSON", json.dumps(lab.OLD_WORKERS, separators=(",", ":"))),
        ]
        if key != lab.CRONS[0]:
            entries.extend([
                env("INFRA_AD_DC_NODES_JSON", json.dumps(lab.OLD_DIRECTORY, separators=(",", ":"))),
                env("KRB5_KDC_HOSTS", lab.OLD_KDC),
            ])
            entries += [env(k, "false" if k == "CONFIG_API_CANARY_ONLY" else "reviewed")
                        for k in sorted(lab.GPU_ENV_ADDITIONS) if k not in {entry["name"] for entry in entries}]
        template = {"spec": {"containers": [{"name": "config", "image": image, "env": entries}]}}
        workload = {"replicas": 1, "template": template}
        if kind == "CronJob":
            workload = {"suspend": False, "jobTemplate": {"spec": {"template": template}}}
        result[key] = {"kind": kind, "metadata": {"name": name}, "spec": workload}
    result["Service", lab.RELEASE] = {"kind": "Service", "metadata": {"name": lab.RELEASE},
                                      "spec": {"selector": {"app": lab.RELEASE}}}
    result[lab.KRB5_CONFIG] = {
        "kind": "ConfigMap", "metadata": {"name": lab.KRB5_CONFIG[1]},
        "data": {"krb5.conf": f"kdc = {lab.OLD_KDC}\nadmin_server = {lab.OLD_KDC}\n"},
    }
    result[lab.PHASE7B_CONTRACT] = {
        "kind": "ConfigMap", "metadata": {"name": lab.PHASE7B_CONTRACT[1]},
        "data": {"storageHost": "storage", "excludedNodes": "lab5,lab10"},
    }
    return result


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.values = {
            "api": {"canarySecretName": "known-secret", "canaryTokenKey": "token"},
            "phase7b": {"excludedNodes": ["lab5", "lab10"],
                        "canary": {"username": "lab-canary", "cleanupNode": "lab4"}},
            "cluster": {"ssh": {"nodes": copy.deepcopy(lab.OLD_WORKERS)},
                        "adSsh": {"nodes": copy.deepcopy(lab.OLD_DIRECTORY)}},
            "krb5": {"kdcHosts": [lab.OLD_KDC], "adminServer": lab.OLD_KDC},
            "image": {"tag": "0" * 40, "digest": "sha256:" + "0" * 64},
            "nfs": {},
        }
        self.target_values = copy.deepcopy(self.values)
        self.target_values["cluster"]["ssh"]["nodes"] = copy.deepcopy(lab.TARGET_WORKERS)
        self.target_values["cluster"]["adSsh"]["nodes"] = copy.deepcopy(lab.TARGET_DIRECTORY)
        self.target_values["krb5"] = {"kdcHosts": [lab.TARGET_KDC], "adminServer": lab.TARGET_KDC}
        self.target_values["phase7b"]["excludedNodes"] = []
        self.target_values["image"] = {"tag": "1" * 40, "digest": "sha256:" + "1" * 64}
        self.target_values["nfs"]["homeMountSource"] = "source"
        self.path.joinpath("values.json").write_text(json.dumps(self.values))
        self.path.joinpath("target-values.json").write_text(json.dumps(self.target_values))
        base, target = release("old"), release("new")
        for key in (lab.API, lab.CONTROLLER, *lab.CRONS):
            entries = lab.container(target[key])["env"]
            if key == lab.CRONS[0]:
                common = lab.environment(lab.container(target[lab.API]))
                entries.extend(copy.deepcopy(common[k]) for k in sorted(lab.GPU_ENV_ADDITIONS)
                               if k not in {entry["name"] for entry in entries})
            changed = lab.environment(lab.container(target[key]))
            changed["INFRA_NODES_JSON"]["value"] = json.dumps(
                lab.TARGET_WORKERS, separators=(",", ":"), sort_keys=True)
            changed["INFRA_AD_DC_NODES_JSON"]["value"] = json.dumps(
                lab.TARGET_DIRECTORY, separators=(",", ":"), sort_keys=True)
            changed["KRB5_KDC_HOSTS"]["value"] = lab.TARGET_KDC
            entries.extend([env("DECS_EXPECTED_HOME_SOURCE", "source"), env("EXCLUDED_PLACEMENT_NODES", "")])
        target[lab.KRB5_CONFIG]["data"]["krb5.conf"] = (
            f"kdc = {lab.TARGET_KDC}\nadmin_server = {lab.TARGET_KDC}\n")
        target[lab.PHASE7B_CONTRACT]["data"].update({
            "directoryUser": "lab-directory-helper", "directoryName": "lab-ad1",
            "directoryHost": lab.TARGET_KDC, "directoryPort": "22", "excludedNodes": "",
        })
        canary = lab.gated(target)
        for key in lab.CRONS:
            del canary[key]
        for key in (lab.API, lab.CONTROLLER):
            c = lab.container(canary[key])
            lab.environment(c)["CONFIG_API_CANARY_ONLY"]["value"] = "true"
            c["env"] += [env("PHASE7B_CANARY_USERNAME", "lab-canary"),
                         env("PHASE7B_CANARY_CLEANUP_NODE", "lab4"),
                         {"name": "CONFIG_API_CANARY_TOKEN", "valueFrom": {
                             "secretKeyRef": {"name": "known-secret", "key": "token"}}}]
        self.manifests = {"old": base, "stored": copy.deepcopy(base), "gate": lab.gated(base, True),
                          "target": target, "canary": canary, "ready": lab.gated(target)}

    def validate(self):
        for name, objects in self.manifests.items():
            self.path.joinpath(name + ".json").write_text(json.dumps(list(objects.values())))
        lab.validate(self.path, "old", "new", "source")

    def test_reviewed_upgrade(self):
        self.validate()

    def test_initial_fence_keeps_old_controller_and_cron(self):
        self.manifests["gate"][lab.CRONS[0]]["spec"]["suspend"] = True
        with self.assertRaisesRegex(ValueError, "admission/drain"):
            self.validate()

    def test_canary_rejects_writers_or_service_exposure(self):
        self.manifests["canary"][lab.CRONS[1]] = self.manifests["target"][lab.CRONS[1]]
        with self.assertRaisesRegex(ValueError, "canary revision"):
            self.validate()

    def test_cannot_widen_gpu_access_by_inheriting_unreviewed_api_values(self):
        for stage in ("target", "ready", "canary", "old", "stored", "gate"):
            lab.container(self.manifests[stage][lab.API])["env"].append(env("EXTRA_SECRET", "sensitive"))
        for stage in ("target", "ready"):
            lab.container(self.manifests[stage][lab.CRONS[0]])["env"].append(env("EXTRA_SECRET", "sensitive"))
        with self.assertRaisesRegex(ValueError, "gpu-check environment"):
            self.validate()

    def test_controller_mount_and_rbac_changes_fail(self):
        for stage in ("target", "ready", "canary"):
            self.manifests[stage][lab.CONTROLLER]["spec"]["template"]["spec"]["volumes"] = [{"name": "unexpected"}]
        with self.assertRaisesRegex(ValueError, "unreviewed change"):
            self.validate()

    def test_additive_configmap_data_is_rejected(self):
        for stage in ("target", "ready", "canary"):
            self.manifests[stage][lab.PHASE7B_CONTRACT]["data"]["unexpected"] = "drift"
        with self.assertRaisesRegex(ValueError, "unreviewed change"):
            self.validate()

    def test_target_values_additive_drift_is_rejected(self):
        self.target_values["unexpected"] = {"enabled": True}
        self.path.joinpath("target-values.json").write_text(json.dumps(self.target_values))
        with self.assertRaisesRegex(ValueError, "target values"):
            self.validate()

    def test_target_worker_inventory_must_be_exact(self):
        self.target_values["cluster"]["ssh"]["nodes"].append(
            {"name": "lab11", "host": "192.0.2.11", "port": 8091})
        self.path.joinpath("target-values.json").write_text(json.dumps(self.target_values))
        with self.assertRaisesRegex(ValueError, "target values"):
            self.validate()

    def test_old_directory_profile_must_be_exact(self):
        self.values["cluster"]["adSsh"]["nodes"][0]["host"] = "192.0.2.12"
        self.path.joinpath("values.json").write_text(json.dumps(self.values))
        with self.assertRaisesRegex(ValueError, "old directory"):
            self.validate()


class SteadyManifestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.values = {
            "api": {"canarySecretName": "known-secret", "canaryTokenKey": "token"},
            "phase7b": {"canary": {"username": "lab-canary", "cleanupNode": "lab4"}},
            "image": {"tag": "0" * 40, "digest": "sha256:" + "0" * 64},
            "nfs": {"homeMountSource": "source"},
        }
        self.target_values = copy.deepcopy(self.values)
        self.target_values["image"] = {
            "tag": "1" * 40,
            "digest": "sha256:" + "1" * 64,
        }
        self.path.joinpath("values.json").write_text(json.dumps(self.values))
        self.path.joinpath("target-values.json").write_text(json.dumps(self.target_values))

        old = release("old")
        for kind, name in lab.CANARY_DISABLED_RESOURCES:
            old[kind, name] = {"kind": kind, "metadata": {"name": name}, "spec": {}}
        target = copy.deepcopy(old)
        for key in (lab.API, lab.CONTROLLER, *lab.CRONS):
            candidate = lab.container(target[key])
            candidate["image"] = "new"
            lab.environment(candidate)["IMAGE_HELPER_IMAGE"]["value"] = "new"
        canary = lab.gated(target)
        for key in (*lab.CRONS, *lab.CANARY_DISABLED_RESOURCES):
            del canary[key]
        for key in (lab.API, lab.CONTROLLER):
            candidate = lab.container(canary[key])
            environment = lab.environment(candidate)
            environment["CONFIG_API_CANARY_ONLY"]["value"] = "true"
            environment["PHASE7B_CANARY_USERNAME"] = {
                "name": "PHASE7B_CANARY_USERNAME", "value": "lab-canary"}
            environment["PHASE7B_CANARY_CLEANUP_NODE"] = {
                "name": "PHASE7B_CANARY_CLEANUP_NODE", "value": "lab4"}
            environment["CONFIG_API_CANARY_TOKEN"] = {
                "name": "CONFIG_API_CANARY_TOKEN", "valueFrom": {
                    "secretKeyRef": {"name": "known-secret", "key": "token"}}}
            candidate["env"] = list(environment.values())
        self.manifests = {
            "old": old,
            "stored": copy.deepcopy(old),
            "gate": lab.gated(old, True),
            "target": target,
            "canary": canary,
            "ready": lab.gated(target),
        }

    def validate(self):
        for name, objects in self.manifests.items():
            self.path.joinpath(name + ".json").write_text(json.dumps(list(objects.values())))
        lab.validate_steady(self.path, "old", "new", "source")

    def test_only_image_change_is_allowed(self):
        self.validate()

    def test_non_image_value_change_is_rejected(self):
        self.target_values["phase7b"]["unexpected"] = True
        self.path.joinpath("target-values.json").write_text(json.dumps(self.target_values))
        with self.assertRaisesRegex(ValueError, "non-image change"):
            self.validate()

    def test_non_image_environment_change_is_rejected(self):
        for stage in ("target", "ready", "canary"):
            for key in (lab.API, lab.CONTROLLER, *lab.CRONS):
                if key in self.manifests[stage]:
                    lab.container(self.manifests[stage][key])["env"].append(
                        {"name": "UNREVIEWED", "value": "1"})
        with self.assertRaisesRegex(ValueError, "environment changed"):
            self.validate()

    def test_live_manifest_must_match_target_chart_with_live_values(self):
        self.manifests["stored"][lab.API]["metadata"]["unexpected"] = "drift"
        with self.assertRaisesRegex(ValueError, "stored release differs"):
            self.validate()


class ScriptContractTest(unittest.TestCase):
    def test_worker_dependent_probe_is_not_reachable(self):
        for forbidden in ("phase7b_dependency_probe.py", "lab-node-v1", "audit-runtime"):
            self.assertNotIn(forbidden, SCRIPT)

    def test_management_probe_keeps_the_storage_control_path(self):
        self.assertIn('os.environ["NAS_SSH_HOST"]', SCRIPT)
        self.assertIn('os.environ["NAS_SSH_PORT"]', SCRIPT)
        self.assertIn('"lab-storage-v1"', SCRIPT)

    def test_active_nfs_server_uses_the_canonical_storage_name(self):
        self.assertIn('.nfs.server=="lab-storage.lab.decs.internal"', SCRIPT)
        self.assertNotIn('.nfs.server=="100.100.100.100"', SCRIPT)

    def test_already_target_state_is_not_certified_as_a_successful_rerun(self):
        branch = SCRIPT[SCRIPT.index('if [[ $tag == "$SOURCE_SHA"'):SCRIPT.index(
            'jq -e --argjson workers')]
        self.assertIn("cannot certify a prior partial run", branch)
        self.assertIn("exit 1", branch)
        self.assertNotIn("exit 0", branch)

    def test_new_ad_and_kdc_are_proven_before_plan_or_any_apply(self):
        semantic = 'ad_kdc_semantic_probe target > "$work/pre-semantic-probe.txt"'
        plan_exit = 'if [[ $mode == --plan ]]'
        first_apply = 'apply_stage gate "$work/gate-chart" "$work/values.json"'
        self.assertIn(semantic, SCRIPT)
        self.assertLess(SCRIPT.index(semantic), SCRIPT.index(plan_exit))
        self.assertLess(SCRIPT.index(semantic), SCRIPT.index(first_apply))

    def test_legacy_exclusion_env_is_absent_but_target_is_empty(self):
        self.assertIn('or "EXCLUDED_PLACEMENT_NODES" in os.environ', SCRIPT)
        self.assertIn('os.environ.get("EXCLUDED_PLACEMENT_NODES") != ""', SCRIPT)

    def test_semantic_identity_uses_runtime_uid_range_and_exact_principal(self):
        self.assertIn('uid_min = int(os.environ["UID_MIN"])', SCRIPT)
        self.assertIn('uid_max = int(os.environ["UID_MAX"])', SCRIPT)
        self.assertIn('lab-directory-v1 await-replicated {name} {uid}', SCRIPT)
        self.assertNotIn('lab-directory-v1 verify-existing', SCRIPT)
        self.assertIn('principals != {f"{name}@LAB.DECS.INTERNAL"}', SCRIPT)
        self.assertNotIn('10000 <= uid < 20000', SCRIPT)

    def test_semantic_probe_redacts_unexpected_exceptions(self):
        self.assertIn('sys.excepthook = redacted_exception', SCRIPT)
        self.assertIn('PHASE7B_AD_KDC_SEMANTIC_PROBE=failed', SCRIPT)


class RecoveryTest(unittest.TestCase):
    def run_rollback(self, gate, fail_drain=False):
        body = SCRIPT[SCRIPT.index("rollback() {"):SCRIPT.index("cleanup() {")]
        with tempfile.TemporaryDirectory() as work:
            Path(work, "protected.json").write_text("")
            Path(work, "pre-probe.txt").write_text("")
            result = subprocess.run(
                ["bash", "-eu", "-c", body + '''
phase=opening
closed=closed
gate_revision=19
revision=18
release=lab-config-server
repo=config
previous_digest=old
h=(helm_mock)
k=(kubectl_mock)
gate_mode="$2"
drain_status="$3"
fenced() { test "$gate_mode" = closed; }
retire_crons() { echo drain; return "$drain_status"; }
wait_for() { echo "wait $1"; }
helm_mock() { echo "$*"; }
kubectl_mock() { true; }
workloads() { true; }
active_crons() { true; }
public_health() { true; }
management_probe() { true; }
snapshot() { true; }
work="$1"
rollback
''', "_", work, gate, "1" if fail_drain else "0"],
                text=True, capture_output=True)
            return result

    def test_never_roll_back_after_service_opens(self):
        r = self.run_rollback("open")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("rollback ", r.stdout)

    def test_failed_drain_does_not_roll_back(self):
        r = self.run_rollback("closed", fail_drain=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("rollback ", r.stdout)

    def test_closed_service_returns_through_fenced_source(self):
        r = self.run_rollback("closed")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(r.stdout.index("wait idle"), r.stdout.index("rollback lab-config-server 19"))
        self.assertLess(r.stdout.index("wait api_gone"), r.stdout.index("rollback lab-config-server 18"))


class JobDrainTest(unittest.TestCase):
    def test_fail_closed_until_jobs_and_their_pods_finish(self):
        body = SCRIPT[SCRIPT.index("jobs_done() {"):SCRIPT.index("retire_crons() {")]
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)
            path.joinpath("job-uids.json").write_text(json.dumps(["legacy"]))
            name = "lab-config-server-gpu-check-42"
            job = {"metadata": {"uid": "legacy", "name": name}, "status": {"conditions": []}}
            pod = {"metadata": {"ownerReferences": [{"kind": "Job", "uid": "legacy", "name": name}]},
                   "status": {"phase": "Running"}}

            def drained():
                (path / "jobs.json").write_text(json.dumps({"items": [job]}))
                (path / "pods.json").write_text(json.dumps({"items": [pod]}))
                result = subprocess.run(["bash", "-eu", "-c", body + '''
work="$1"
release=lab-config-server
k=(kubectl_mock)
kubectl_mock() { cat "$work/$2.json"; }
jobs_done
''', "_", work], capture_output=True)
                return result.returncode == 0

            self.assertFalse(drained())
            job["status"]["conditions"] = [{"type": "Complete", "status": "True"}]
            self.assertFalse(drained())
            pod["status"]["phase"] = "Succeeded"
            self.assertTrue(drained())
