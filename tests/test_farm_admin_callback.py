import json
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = ROOT / ".github/scripts/farm-admin-callback-manifest.jq"
RELEASE = "config-server-operation"
OLD = "http://admin-prod.ailab-operation"
NEW = "http://192.168.2.199:31083"


def workloads(url):
    out = []
    for kind, name in [("Deployment", RELEASE), ("Deployment", RELEASE + "-controller"),
                       ("CronJob", RELEASE + "-gpu-check"), ("CronJob", RELEASE + "-krb5-reconcile")]:
        env = [{"name": "CLUSTER_ID", "value": "FARM"}, {"name": "ADMIN_BE_INTERNAL_URL", "value": url}]
        pod = {"spec": {"containers": [{"name": "worker", "image": "existing:sha", "env": env}]}}
        spec = {"template": pod} if kind == "Deployment" else {"jobTemplate": {"spec": {"template": pod}}}
        if name == RELEASE:
            spec["replicas"] = 1
        out.append({"kind": kind, "metadata": {"name": name}, "spec": spec})
    return out + [{"kind": "Service", "metadata": {"name": "containerssh-config-service"}}]


def transform(source, gate=False, replicas=1):
    return subprocess.run(
        ["jq", "-e", "--arg", "old", OLD, "--arg", "new", NEW, "--arg", "r", RELEASE,
         "--argjson", "gate", json.dumps(gate), "--argjson", "replicas", str(replicas), "-f", str(VALIDATOR)], text=True, input=json.dumps(source), capture_output=True,
    )


class FarmAdminCallbackTest(unittest.TestCase):
    def test_exact_resource_transform(self):
        result = transform(workloads(OLD))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), workloads(NEW))

    def test_gate_only_changes_service_selector_and_api_count(self):
        result = transform(workloads(OLD), gate=True, replicas=0)
        expected = workloads(NEW)
        expected[0]["spec"]["replicas"] = 0
        expected[-1]["spec"] = {"selector": {"provi.dgu.ac.kr/callback-maintenance": "paused"}}
        self.assertEqual(json.loads(result.stdout), expected)

    def test_missing_target_or_unrecognized_source_fails(self):
        self.assertNotEqual(transform(workloads(OLD)[1:]).returncode, 0)
        self.assertNotEqual(transform(workloads("http://unexpected")).returncode, 0)

    def test_config_branch_is_pinned_and_separate_from_normal_image_promotion(self):
        workflow = (ROOT / ".github/workflows/deploy-farm-config-server.yaml").read_text()
        self.assertIn('test "$SOURCE_REF" = v3.3.115', workflow)
        self.assertIn('test "$sha" = 16bfd987b7443a4f67275de8e412479f73a27010', workflow)
        self.assertIn("if: inputs.action == 'upgrade'", workflow)
        self.assertIn("exec bash workflow-source/.github/scripts/rotate-farm-admin-callback.sh --apply", workflow)
