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
        entries = [env("IMAGE_HELPER_IMAGE", image)]
        if key != lab.CRONS[0]:
            entries += [env(k, "false" if k == "CONFIG_API_CANARY_ONLY" else "reviewed")
                        for k in sorted(lab.GPU_ENV_ADDITIONS)]
        template = {"spec": {"containers": [{"name": "config", "image": image, "env": entries}]}}
        workload = {"replicas": 1, "template": template}
        if kind == "CronJob":
            workload = {"suspend": False, "jobTemplate": {"spec": {"template": template}}}
        result[key] = {"kind": kind, "metadata": {"name": name}, "spec": workload}
    result["Service", lab.RELEASE] = {"kind": "Service", "metadata": {"name": lab.RELEASE},
                                      "spec": {"selector": {"app": lab.RELEASE}}}
    return result


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.values = {"api": {"canarySecretName": "known-secret", "canaryTokenKey": "token"},
                       "phase7b": {"canary": {"username": "lab-canary", "cleanupNode": "lab4"}}}
        self.path.joinpath("values.json").write_text(json.dumps(self.values))
        base, target = release("old"), release("new")
        for key in (lab.API, lab.CONTROLLER, *lab.CRONS):
            entries = lab.container(target[key])["env"]
            entries.extend([env("DECS_EXPECTED_HOME_SOURCE", "source"), env("EXCLUDED_PLACEMENT_NODES", "lab5,lab10")])
            if key == lab.CRONS[0]:
                common = lab.environment(lab.container(target[lab.API]))
                entries.extend(copy.deepcopy(common[k]) for k in sorted(lab.GPU_ENV_ADDITIONS))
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
probe() { true; }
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
