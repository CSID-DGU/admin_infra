import json
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-master-admin.yaml"
RULES_VALIDATOR = ROOT / ".github" / "scripts" / "phase5g2b-reader-effective-rules-validator.jq"
MONITORING_VALIDATOR = ROOT / ".github" / "scripts" / "phase5g2b-monitoring-render-validator.sh"
MONITORING_IMAGE_PINS = ROOT / ".github" / "config" / "master-monitoring-image-pins.yaml"

PROPOSED_SHA = "ff1e93176f136da74b9c26ad493e2ae50ad3e584"
FRONTEND_SHA = "bb1c5f80c9313619d7897c3a25a96032d2b2f6e4"
BACKEND_SHA = "d9be83b8fe699ba034fa5b3d5f50ce945d61c980"

MONITORING_RENDER_FIXTURE = """---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: alertmanagers.monitoring.coreos.com
spec:
  group: monitoring.coreos.com
  names:
    kind: Alertmanager
    plural: alertmanagers
  scope: Namespaced
  versions:
    - name: v1
      served: true
      storage: true
      schema:
        openAPIV3Schema:
          type: object
          properties:
            spec:
              type: object
              properties:
                hostPort:
                  type: integer
                hostNetwork:
                  type: boolean
                image:
                  type: string
---
apiVersion: v1
kind: Service
metadata:
  name: master-monitoring
spec:
  type: ClusterIP
  ports:
    - port: 9090
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: master-monitoring-operator
spec:
  template:
    spec:
      hostNetwork: false
      initContainers:
        - name: busybox
          image: docker.io/library/busybox:1.31.1@sha256:95cf004f559831017cdf4628aaf1bb30133677be8702a8c5f2994629f637a209
      containers:
        - name: grafana
          image: docker.io/grafana/grafana:12.3.0@sha256:70d9599b186ce287be0d2c5ba9a78acb2e86c1a68c9c41449454d0fc3eeb84e8
        - name: sidecar
          image: quay.io/kiwigrid/k8s-sidecar:2.1.2@sha256:716b0b33ff2dc938a3f2bc64e5ea791d81fb09760bcd27cec1eb896968d6e134
        - name: operator
          image: quay.io/prometheus-operator/prometheus-operator:v0.87.1@sha256:6dbbbbeca6d7b94aa30723bfaa55262e41b9f8c15304c484611c696503840aac
          args:
            - --prometheus-config-reloader=quay.io/prometheus-operator/prometheus-config-reloader:v0.87.1@sha256:257ce3543e8f45c059dab488bcf897d8cc598cabd78afba12f41d6dbe36e22d2
            - --thanos-default-base-image=quay.io/thanos/thanos:v0.40.1@sha256:aae7b2b030ed00d88abd8c5a357d08b46f22151ca0d50d9c796223fa332389c8
        - name: node-exporter
          image: quay.io/prometheus/node-exporter:v1.10.2@sha256:337ff1d356b68d39cef853e8c6345de11ce7556bb34cda8bd205bcf2ed30b565
        - name: kube-state-metrics
          image: registry.k8s.io/kube-state-metrics/kube-state-metrics:v2.17.0@sha256:2bbc915567334b13632bf62c0a97084aff72a36e13c4dabd5f2f11c898c5bacd
---
apiVersion: monitoring.coreos.com/v1
kind: Prometheus
metadata:
  name: master-monitoring-prometheus
spec:
  image: quay.io/prometheus/prometheus:v3.8.0@sha256:d936808bdea528155c0154a922cd42fd75716b8bb7ba302641350f9f3eaeba09
---
apiVersion: monitoring.coreos.com/v1
kind: Alertmanager
metadata:
  name: master-monitoring-alertmanager
spec:
  image: quay.io/prometheus/alertmanager:v0.29.0@sha256:88743b63b3e09ea6e31e140ced5bf45f4a8e82c617c2a963f78841f4995ad1d7
---
apiVersion: batch/v1
kind: Job
metadata:
  name: master-monitoring-admission-create
  annotations:
    "helm.sh/hook": pre-install,pre-upgrade
spec:
  template:
    spec:
      containers:
        - name: create
          image: ghcr.io/jkroepke/kube-webhook-certgen:1.7.3@sha256:c7f925cc3ec386e11b7393f941a8844786311fd2328943fe3e7c744c373ed864
---
apiVersion: batch/v1
kind: Job
metadata:
  name: master-monitoring-admission-patch
  annotations:
    "helm.sh/hook": post-install,post-upgrade
spec:
  template:
    spec:
      containers:
        - name: patch
          image: ghcr.io/jkroepke/kube-webhook-certgen:1.7.3@sha256:c7f925cc3ec386e11b7393f941a8844786311fd2328943fe3e7c744c373ed864
"""


def valid_reader_rules_review():
    return {
        "apiVersion": "authorization.k8s.io/v1",
        "kind": "SelfSubjectRulesReview",
        "metadata": {},
        "spec": {},
        "status": {
            "incomplete": False,
            "resourceRules": [
                {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list"]},
                {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
                {"apiGroups": [""], "resources": ["events"], "verbs": ["list"]},
                {
                    "apiGroups": ["authorization.k8s.io"],
                    "resources": ["selfsubjectaccessreviews", "selfsubjectrulesreviews"],
                    "verbs": ["create"],
                },
                {
                    "apiGroups": ["authentication.k8s.io"],
                    "resources": ["selfsubjectreviews"],
                    "verbs": ["create"],
                },
            ],
            "nonResourceRules": [
                {"nonResourceURLs": ["/api", "/api/*", "/version"], "verbs": ["get"]}
            ],
        },
    }


class Phase5G2BMasterAdminWorkflowContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = WORKFLOW.read_text()

    def validator_accepts(self, fixture):
        completed = subprocess.run(
            [
                "jq",
                "-e",
                "-f",
                str(RULES_VALIDATOR),
            ],
            input=json.dumps(fixture),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        return completed.returncode == 0

    def monitoring_validator_accepts(self, rendered):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            render_path = directory / "rendered.yaml"
            render_path.write_text(rendered)
            completed = subprocess.run(
                [
                    "bash",
                    str(MONITORING_VALIDATOR),
                    str(render_path),
                    str(directory / "live-images.txt"),
                    str(directory / "operator-args.txt"),
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            return completed.returncode == 0

    def run_restore_workload_inventory(self, overrides=None, failing_resource=None):
        """Execute the exact workflow inventory loop against a fake kubectl."""
        gate = self.source.split("require_fresh_restore_storage()", 1)[1].split(
            "assert_namespace_not_exposed()", 1
        )[0]
        start = gate.index("            workload_count=0")
        terminal = '            test "$workload_count" = "0"'
        end = gate.index(terminal, start) + len(terminal)
        inventory = textwrap.dedent(gate[start:end])

        resources = {
            "pods": {"apiVersion": "v1", "kind": "List", "items": []},
            "deployments.apps": {"apiVersion": "v1", "kind": "List", "items": []},
            "statefulsets.apps": {"apiVersion": "v1", "kind": "List", "items": []},
            "daemonsets.apps": {"apiVersion": "v1", "kind": "List", "items": []},
            "replicasets.apps": {"apiVersion": "v1", "kind": "List", "items": []},
            "replicationcontrollers": {"apiVersion": "v1", "kind": "List", "items": []},
            "jobs.batch": {"apiVersion": "v1", "kind": "List", "items": []},
            "cronjobs.batch": {"apiVersion": "v1", "kind": "List", "items": []},
        }
        resources.update(overrides or {})

        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            fixture_dir = directory / "fixtures"
            fixture_dir.mkdir()
            for name, fixture in resources.items():
                if fixture is not None:
                    (fixture_dir / name).write_text(json.dumps(fixture))
            if failing_resource:
                (fixture_dir / f"{failing_resource}.exit").write_text("42\n")

            kubectl = directory / "kubectl"
            kubectl.write_text(
                """#!/usr/bin/env bash
set -eu
test "$#" = 6
test "$1" = -n
test "$2" = "$MASTER_NAMESPACE"
test "$3" = get
test "$5" = -o
test "$6" = json
resource=$4
printf '%s\\n' "$resource" >> "$FIXTURE_DIR/calls"
if test -f "$FIXTURE_DIR/$resource.exit"; then
  cat "$FIXTURE_DIR/$resource" 2>/dev/null || true
  exit "$(cat "$FIXTURE_DIR/$resource.exit")"
fi
cat "$FIXTURE_DIR/$resource"
"""
            )
            kubectl.chmod(0o755)
            script = "\n".join(
                (
                    "set -euo pipefail",
                    "restore_inventory() {",
                    "  local workload_count resource_json resource_count resource",
                    textwrap.indent(inventory, "  "),
                    "}",
                    "restore_inventory",
                )
            )
            env = os.environ.copy()
            env.update(
                {
                    "FIXTURE_DIR": str(fixture_dir),
                    "MASTER_NAMESPACE": "provi-master",
                    "PATH": f"{directory}:{env['PATH']}",
                }
            )
            completed = subprocess.run(
                ["bash", "-c", script],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                check=False,
            )
            calls = (fixture_dir / "calls").read_text().splitlines()
            return completed, calls, list(resources)

    def test_only_probe_restore_shadow_can_be_dispatched(self):
        self.assertIn("options: [probe, restore, shadow]", self.source)
        self.assertNotIn("options: [probe, restore, shadow,", self.source)
        self.assertNotIn("cutover_receipt_sha256:", self.source)
        self.assertNotIn("rollback_revision:", self.source)
        self.assertNotIn("            activate)", self.source)
        self.assertNotIn("            rollback)", self.source)
        self.assertNotIn("--set-string dataMode=ACTIVE", self.source)
        self.assertNotIn("--set-string runtimeMode=ACTIVE", self.source)
        self.assertNotIn("--set activation.confirmSingleWriter=true", self.source)
        self.assertNotIn("--set ingress.enabled=true", self.source)

    def test_merge_alone_cannot_dispatch_the_workflow(self):
        trigger = self.source.split("permissions:", 1)[0]
        self.assertIn("workflow_dispatch:", trigger)
        self.assertNotIn("push:", trigger)
        self.assertNotIn("pull_request:", trigger)

    def test_dispatch_is_bound_to_the_reviewed_immutable_branch_and_environment(self):
        trigger = self.source.split("permissions:", 1)[0]
        source_validation = self.source.split(
            "- name: 입력의 상호배타 경계 검증", 1
        )[1].split("- name: Master Admin chart 소스 체크아웃", 1)[0]
        execute = self.source.split("\n  execute:\n", 1)[1]
        privileged_boundary = execute.split(
            "- name: provi-master 제한 runner와 단일 노드 경계 검증", 1
        )[1].split("- name: 체크아웃과 RESTORE/SHADOW chart 계약 검증", 1)[0]
        self.assertIn("reviewed_head_sha:", trigger)
        reviewed_input = trigger.split("reviewed_head_sha:", 1)[1]
        self.assertIn("required: true", reviewed_input)
        self.assertIn("REVIEWED_HEAD_SHA: ${{ inputs.reviewed_head_sha }}", source_validation)
        self.assertIn('[[ "$REVIEWED_HEAD_SHA" =~ ^[0-9a-f]{40}$ ]]', source_validation)
        self.assertIn('test "$GITHUB_SHA" = "$REVIEWED_HEAD_SHA"', source_validation)
        self.assertIn(
            'test "$GITHUB_REF" = "refs/heads/phase8a-master-admin-reviewed-r7"',
            source_validation,
        )
        self.assertIn("github.sha == inputs.reviewed_head_sha", execute)
        self.assertIn("environment: phase8a-master-admin", execute)
        self.assertIn('test "$GITHUB_SHA" = "$REVIEWED_HEAD_SHA"', privileged_boundary)
        self.assertIn(
            'test "$GITHUB_REF" = "refs/heads/phase8a-master-admin-reviewed-r7"',
            privileged_boundary,
        )
        self.assertEqual(
            self.source.count("refs/heads/phase8a-master-admin-reviewed-r7"),
            4,
        )
        self.assertNotIn(
            "refs/heads/phase8a-master-admin-reviewed-r6",
            self.source,
        )
        self.assertNotIn(
            "refs/heads/phase8a-master-admin-reviewed-r4",
            self.source,
        )
        self.assertNotIn(
            "refs/heads/phase8a-master-admin-reviewed-r3",
            self.source,
        )
        self.assertNotIn(
            "refs/heads/phase8a-master-admin-reviewed\n",
            self.source,
        )

    def test_shared_operation_concurrency_is_exact(self):
        self.assertIn("group: proposed-stack-operation", self.source)
        self.assertIn("cancel-in-progress: false", self.source)

    def test_receipt_inputs_are_fail_closed_by_action(self):
        validation = self.source.split("- name: 입력의 상호배타 경계 검증", 1)[1].split(
            "- name: Master Admin chart 소스 체크아웃", 1
        )[0]
        self.assertIn("probe|restore)", validation)
        self.assertIn("shadow)", validation)
        self.assertIn('test -z "$MYSQL_RECEIPT_SHA256"', validation)
        self.assertIn('test -z "$REDIS_RECEIPT_SHA256"', validation)
        self.assertIn('[[ "$MYSQL_RECEIPT_SHA256" =~ ^[0-9a-f]{64}$ ]]', validation)
        self.assertIn('[[ "$REDIS_RECEIPT_SHA256" =~ ^[0-9a-f]{64}$ ]]', validation)

    def test_all_three_sources_are_hard_pinned_and_reverified(self):
        for sha, repository, variable in (
            (PROPOSED_SHA, "CSID-DGU/admin_infra-proposed", "REVIEWED_PROPOSED_SHA"),
            (FRONTEND_SHA, "CSID-DGU/admin_fe", "REVIEWED_FRONTEND_SHA"),
            (BACKEND_SHA, "CSID-DGU/admin_be", "REVIEWED_BACKEND_SHA"),
        ):
            with self.subTest(repository=repository):
                self.assertIn(f"repository: {repository}", self.source)
                self.assertIn(f"ref: {sha}", self.source)
                self.assertIn(f"{variable}: {sha}", self.source)
                self.assertIn(f'= "${variable}"', self.source)
        for forbidden in ("inputs.proposed_ref", "inputs.fe_ref", "inputs.be_ref"):
            self.assertNotIn(forbidden, self.source)

    def test_builds_are_hosted_and_only_shadow_builds_images(self):
        boundaries = {"backend-image": "frontend-image", "frontend-image": "execute"}
        for job, next_job in boundaries.items():
            block = self.source.split(f"\n  {job}:\n", 1)[1].split(f"\n  {next_job}:\n", 1)[0]
            self.assertIn("if: inputs.action == 'shadow'", block)
            self.assertIn("runs-on: ubuntu-24.04", block)
            self.assertNotIn("provi-master-deploy", block)
        self.assertIn("./gradlew build", self.source)
        self.assertIn("org.opencontainers.image.revision=", self.source)

    def test_image_repositories_are_fixed_and_never_secret_derived_job_outputs(self):
        self.assertIn(
            "BACKEND_IMAGE_REPOSITORY: docker.io/dguailab/admin-prod-master",
            self.source,
        )
        self.assertIn(
            "FRONTEND_IMAGE_REPOSITORY: docker.io/dguailab/ailab-frontend-master",
            self.source,
        )
        for job, next_job, repository in (
            ("backend-image", "frontend-image", "BACKEND_IMAGE_REPOSITORY"),
            ("frontend-image", "execute", "FRONTEND_IMAGE_REPOSITORY"),
        ):
            with self.subTest(job=job):
                block = self.source.split(f"\n  {job}:\n", 1)[1].split(
                    f"\n  {next_job}:\n", 1
                )[0]
                outputs = block.split("    outputs:\n", 1)[1].split(
                    "    steps:\n", 1
                )[0]
                self.assertNotIn("repository:", outputs)
                self.assertIn(f"tags: ${{{{ env.{repository} }}}}", block)
                self.assertIn('test "$DOCKER_USERNAME" = "dguailab"', block)
                self.assertNotIn("steps.image.outputs.repository", block)
                self.assertNotIn('echo "repository=$DOCKER_USERNAME', block)

        execute = self.source.split("\n  execute:\n", 1)[1]
        self.assertIn(
            "BACKEND_REPOSITORY: ${{ env.BACKEND_IMAGE_REPOSITORY }}", execute
        )
        self.assertIn(
            "FRONTEND_REPOSITORY: ${{ env.FRONTEND_IMAGE_REPOSITORY }}", execute
        )
        self.assertNotIn("needs.backend-image.outputs.repository", execute)
        self.assertNotIn("needs.frontend-image.outputs.repository", execute)

    def test_exact_master_runner_kubeconfig_and_current_workflow_are_pinned(self):
        execute = self.source.split("  execute:", 1)[1]
        self.assertIn("group: provi-master-deploy", execute)
        self.assertIn("labels: provi-master-deploy", execute)
        self.assertIn("repository: CSID-DGU/admin_infra", execute)
        self.assertIn("ref: ${{ github.sha }}", execute)
        self.assertIn('test "$(git -C workflow-source rev-parse HEAD)" = "$GITHUB_SHA"', execute)
        self.assertIn('test "$(hostname)" = "CSID-DGU-Desktop"', execute)
        self.assertIn('test "$(id -un)" = "svmanager"', execute)
        self.assertIn("KUBECONFIG: /etc/kubernetes/provi-master-ci-deployer.conf", execute)
        self.assertIn('test "$(kubectl config current-context)" = "provi-master"', execute)
        self.assertIn('= "https://192.168.2.199:6443"', execute)

    def test_farm_credential_uses_fail_closed_effective_rule_review(self):
        validator = RULES_VALIDATOR.read_text()
        self.assertIn("SelfSubjectRulesReview", self.source)
        self.assertIn("selfsubjectrulesreviews", self.source)
        self.assertIn("phase5g2b-reader-effective-rules-validator.jq", self.source)
        self.assertIn(".status.incomplete == false", validator)
        self.assertIn('all(.apiGroups[]; . != "*")', validator)
        self.assertIn('all(.resources[]; . != "*")', validator)
        self.assertIn('all(.verbs[]; . != "*")', validator)
        self.assertIn("resourceNames", validator)
        self.assertIn("(.spec == {})", validator)
        self.assertNotIn("expected_namespace", validator)
        self.assertTrue(self.validator_accepts(valid_reader_rules_review()))

    def test_ssrr_request_is_exact_validated_before_posting_the_same_file(self):
        boundary = self.source.split("require_precreated_secrets()", 1)[1].split(
            "require_fresh_restore_storage()", 1
        )[0]
        request_path = (
            'farm_ssrr_request="$RUNNER_TEMP/'
            'farm-reader-self-subject-rules-review-request.json"'
        )
        response_path = (
            'farm_ssrr_response="$RUNNER_TEMP/'
            'farm-reader-self-subject-rules-review-response.json"'
        )
        exact_request_check = '. == {'
        post_same_file = '-f "$farm_ssrr_request" > "$farm_ssrr_response"'
        response_validation = '"$farm_ssrr_response" >/dev/null'
        exact_request_input = '"$farm_ssrr_request" >/dev/null'
        for expected in (
            request_path,
            response_path,
            'jq -n --arg namespace "$FARM_NAMESPACE"',
            'spec: {namespace: $expected_namespace}',
            exact_request_check,
            post_same_file,
            response_validation,
            exact_request_input,
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, boundary)
        self.assertLess(boundary.index(exact_request_check), boundary.index(post_same_file))
        self.assertLess(boundary.index(exact_request_input), boundary.index(post_same_file))
        self.assertLess(boundary.index(post_same_file), boundary.index(response_validation))

    def test_effective_rule_validator_requires_canonical_empty_response_spec(self):
        echoed_request_spec = valid_reader_rules_review()
        echoed_request_spec["spec"] = {"namespace": "ailab-operation"}
        missing_spec = valid_reader_rules_review()
        missing_spec.pop("spec")
        nonempty_spec = valid_reader_rules_review()
        nonempty_spec["spec"] = {"unexpected": True}
        for label, fixture in (
            ("echoed-request-spec", echoed_request_spec),
            ("missing-spec", missing_spec),
            ("nonempty-spec", nonempty_spec),
        ):
            with self.subTest(label=label):
                self.assertFalse(self.validator_accepts(fixture))

    def test_effective_rule_validator_rejects_incomplete_wildcard_and_extras(self):
        mutations = []
        incomplete = valid_reader_rules_review()
        incomplete["status"]["incomplete"] = True
        mutations.append(("incomplete", incomplete))
        evaluation_error = valid_reader_rules_review()
        evaluation_error["status"]["evaluationError"] = "rules are incomplete"
        mutations.append(("evaluation-error", evaluation_error))
        wildcard_api_group = valid_reader_rules_review()
        wildcard_api_group["status"]["resourceRules"][0]["apiGroups"] = ["*"]
        mutations.append(("wildcard-api-group", wildcard_api_group))
        wildcard_verb = valid_reader_rules_review()
        wildcard_verb["status"]["resourceRules"][0]["verbs"].append("*")
        mutations.append(("wildcard-verb", wildcard_verb))
        wildcard_resource = valid_reader_rules_review()
        wildcard_resource["status"]["resourceRules"][0]["resources"].append("*")
        mutations.append(("wildcard-resource", wildcard_resource))
        resource_names = valid_reader_rules_review()
        resource_names["status"]["resourceRules"][0]["resourceNames"] = ["one-pod"]
        mutations.append(("resourceNames", resource_names))
        pods_exec = valid_reader_rules_review()
        pods_exec["status"]["resourceRules"].append(
            {"apiGroups": [""], "resources": ["pods/exec"], "verbs": ["create"]}
        )
        mutations.append(("pods-exec", pods_exec))
        extra_watch = valid_reader_rules_review()
        extra_watch["status"]["resourceRules"][0]["verbs"].append("watch")
        mutations.append(("extra-watch", extra_watch))
        nonresource_wildcard = valid_reader_rules_review()
        nonresource_wildcard["status"]["nonResourceRules"][0]["nonResourceURLs"].append("*")
        mutations.append(("nonresource-wildcard", nonresource_wildcard))
        extra_nonresource = valid_reader_rules_review()
        extra_nonresource["status"]["nonResourceRules"][0]["nonResourceURLs"].append("/metrics")
        mutations.append(("extra-nonresource", extra_nonresource))
        missing_required = valid_reader_rules_review()
        missing_required["status"]["resourceRules"] = missing_required["status"]["resourceRules"][1:]
        mutations.append(("missing-required", missing_required))
        for label, fixture in mutations:
            with self.subTest(label=label):
                self.assertFalse(self.validator_accepts(fixture))

    def test_defense_in_depth_denies_source_exec_and_writes(self):
        for denied in (
            "auth can-i get secrets",
            "auth can-i create pods ",
            "auth can-i create pods/exec",
            "auth can-i create pods/attach",
            "auth can-i create pods/portforward",
            "auth can-i update pods/ephemeralcontainers",
            "auth can-i create jobs.batch",
            "auth can-i delete pods",
            "auth can-i patch deployments.apps",
            "auth can-i impersonate users",
            "auth can-i get nodes",
            "auth can-i list pods -n default",
        ):
            with self.subTest(denied=denied):
                self.assertIn(denied, self.source)

    def test_restore_requires_fresh_release_pvs_pvcs_and_exact_retained_storageclass(self):
        restore = self.source.rsplit("            restore)", 1)[1].split("            shadow)", 1)[0]
        gate = self.source.split("require_fresh_restore_storage()", 1)[1].split(
            "assert_namespace_not_exposed()", 1
        )[0]
        self.assertNotIn("helm list --all", gate)
        self.assertNotRegex(gate, r"(?m)^\s*helm list(?:\s|\\|$)")
        self.assertIn('helm status "$MASTER_RELEASE" --namespace "$MASTER_NAMESPACE" -o json', gate)
        self.assertIn("grep -Fxq 'Error: release: not found'", gate)
        self.assertIn('-l "owner=helm,name=${MASTER_RELEASE}"', gate)
        for forbidden_status_flag in (
            "--deployed",
            "--failed",
            "--pending",
            "--superseded",
            "--uninstalled",
            "--uninstalling",
        ):
            with self.subTest(forbidden_status_flag=forbidden_status_flag):
                self.assertNotIn(forbidden_status_flag, gate)
        self.assertIn('--namespace "$MASTER_NAMESPACE"', gate)
        for name in (
            "master-admin-mysql",
            "master-admin-redis",
            "master-admin-backup",
            "provi-master-admin-mysql",
            "provi-master-admin-redis",
            "provi-master-admin-backup",
            "provi-master-admin-local",
        ):
            self.assertIn(name, gate)
        self.assertIn("--ignore-not-found -o name", gate)
        self.assertIn('if ! retained_pvcs="$(kubectl', gate)
        self.assertIn('if ! retained_pvs="$(kubectl', gate)
        self.assertIn('test -z "$retained_pvcs"', gate)
        self.assertIn('test -z "$retained_pvs"', gate)
        self.assertNotIn('test -z "$(kubectl', gate)
        self.assertIn('kubectl get storageclass provi-master-admin-local -o json', gate)
        self.assertIn('meta.helm.sh/release-name', gate)
        self.assertIn('meta.helm.sh/release-namespace', gate)
        self.assertIn('.metadata.uid | test("^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")', gate)
        self.assertIn('.metadata.resourceVersion | test("^[0-9]+$")', gate)
        self.assertIn('storageclass.kubernetes.io/is-default-class', gate)
        self.assertIn('storageclass.beta.kubernetes.io/is-default-class', gate)
        self.assertIn('.provisioner == "kubernetes.io/no-provisioner"', gate)
        self.assertIn('.reclaimPolicy == "Retain"', gate)
        self.assertIn('.volumeBindingMode == "WaitForFirstConsumer"', gate)
        self.assertIn('RETAINED_STORAGECLASS_ATTESTATION', self.source)
        self.assertIn('/var/lib/provi-phase8a-attestations/attempt4-retained-storageclass.attestation', self.source)
        self.assertIn('root:root:555', gate)
        self.assertIn('root:root:444:1', gate)
        self.assertIn('source_restore_run_id', gate)
        self.assertIn('source_failed_marker_sha256', gate)
        self.assertIn('recovery_marker_sha256', gate)
        self.assertIn('[[ "$recovery_marker_sha256" =~ ^[0-9a-f]{64}$ ]]', gate)
        self.assertIn('test "$(wc -l < "$attestation")" = "11"', gate)
        self.assertIn('storageclass_uid', gate)
        self.assertIn('storageclass_resource_version', gate)
        self.assertIn('storageclass_canonical_sha256', gate)
        self.assertIn('[[ "$storageclass_uid" =~ ^[0-9a-f]{8}-', gate)
        self.assertIn('[[ "$storageclass_resource_version" =~ ^[0-9]+$ ]]', gate)
        self.assertIn('[[ "$storageclass_canonical_sha256" =~ ^[0-9a-f]{64}$ ]]', gate)
        self.assertNotIn('v~/^[0-9a-f]{8}', gate)
        self.assertNotIn('v~/^[0-9a-f]{64}', gate)
        self.assertIn("jq -S -c '.'", gate)
        self.assertIn('test "$live_canonical_sha256" = "$storageclass_canonical_sha256"', gate)
        self.assertIn('kubectl get pvc -A -o json', gate)
        self.assertIn('kubectl get pv -o json', gate)
        self.assertIn('if ! retained_pvc_refs="$(kubectl get pvc -A -o json | jq -er', gate)
        self.assertIn('if ! retained_pv_refs="$(kubectl get pv -o json | jq -er', gate)
        self.assertIn('test "$retained_pvc_refs" = "0"', gate)
        self.assertIn('test "$retained_pv_refs" = "0"', gate)
        self.assertIn('test "$helm_secret_count" = "0"', gate)
        self.assertIn('test "$helm_configmap_count" = "0"', gate)
        self.assertIn("workload_count=0", gate)
        self.assertIn('if ! resource_json="$(kubectl -n "$MASTER_NAMESPACE" get "$resource" -o json)"', gate)
        self.assertIn('test -z "$resource_json"', gate)
        self.assertIn('(.kind | endswith("List"))', gate)
        self.assertIn('((.items | type) == "array")', gate)
        self.assertIn('[[ "$resource_count" =~ ^[0-9]+$ ]]', gate)
        self.assertIn('workload_count=$((workload_count + resource_count))', gate)
        self.assertNotIn(
            "pods,deployments.apps,statefulsets.apps,daemonsets.apps,replicasets.apps,replicationcontrollers,jobs.batch,cronjobs.batch",
            gate,
        )
        self.assertNotIn("sudo", self.source)
        self.assertNotIn("crictl", self.source)
        self.assertIn('api-resources --verbs=list --namespaced=true -o name', gate)
        self.assertIn('A listable API hostPath overlaps the Master Admin storage root', gate)
        self.assertNotIn('test "$(helm', gate)
        storageclass_gate = gate.split(
            "kubectl get storageclass provi-master-admin-local", 1
        )[1].split("jq -e", 1)[0]
        self.assertNotIn("--ignore-not-found", storageclass_gate)
        self.assertNotIn("--take-ownership", restore)
        self.assertLess(
            restore.index("require_fresh_restore_storage"),
            restore.index('helm upgrade --install "$MASTER_RELEASE"'),
        )

    def test_restore_workload_inventory_accepts_only_all_empty_lists(self):
        completed, calls, resources = self.run_restore_workload_inventory()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(calls, resources)

        one_workload = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "one"}}
        completed, calls, _ = self.run_restore_workload_inventory(
            {"pods": {"apiVersion": "v1", "kind": "List", "items": [one_workload]}}
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(calls[-1], "cronjobs.batch")

    def test_restore_workload_inventory_fails_closed_on_query_and_json_anomalies(self):
        malformed_cases = (
            ("zero-byte-success", {"pods": None}),
            ("status-object", {"pods": {"apiVersion": "v1", "kind": "Status"}}),
            ("non-list-kind", {"pods": {"apiVersion": "v1", "kind": "Pod", "items": []}}),
            ("non-array-items", {"pods": {"apiVersion": "v1", "kind": "List", "items": {}}}),
        )
        for label, overrides in malformed_cases:
            with self.subTest(label=label):
                completed, calls, _ = self.run_restore_workload_inventory(overrides)
                self.assertNotEqual(completed.returncode, 0)
                self.assertEqual(calls, ["pods"])

        # kubectl can emit an empty List while still returning non-zero after
        # an API connection failure.  The command status must win over stdout.
        completed, calls, _ = self.run_restore_workload_inventory(
            failing_resource="pods"
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(calls, ["pods"])

    def test_restore_checks_exact_rendered_targets_and_fresh_host_consumers(self):
        restore = self.source.rsplit("            restore)", 1)[1].split(
            "            shadow)", 1
        )[0]
        exact_gate = self.source.split(
            "assert_exact_rendered_restore_targets_absent()", 1
        )[1].split("rendered_monitoring_crd_identities()", 1)[0]
        host_gate = self.source.split(
            "require_unprivileged_host_storage_consumers()", 1
        )[1].split(
            "assert_exact_rendered_restore_targets_absent()", 1
        )[0]
        self.assertIn("master-admin-restore.yaml", exact_gate)
        self.assertIn("kubectl create --dry-run=client", exact_gate)
        self.assertIn('kubectl get -f "$rendered" --ignore-not-found -o name', exact_gate)
        self.assertIn("storageclass.storage.k8s.io/provi-master-admin-local", exact_gate)
        for identity in (
            "service/master-admin-mysql",
            "service/master-admin-redis",
            "service/master-admin-backend",
            "service/master-admin-frontend",
        ):
            self.assertIn(identity, exact_gate)
        self.assertIn("findmnt -rn -o FSROOT,TARGET", host_gate)
        self.assertIn('test "$fsroot" = / && test "$target" = /', host_gate)
        self.assertIn("/proc/[0-9]*", host_gate)
        self.assertIn('"$process/cwd" "$process/root"', host_gate)
        self.assertIn('"$process"/fd/*', host_gate)
        self.assertIn(
            'done < <(cat -- "$process/maps" 2>/dev/null || :)', host_gate
        )
        self.assertNotIn('done < "$process/maps"', host_gate)
        self.assertNotIn('test -r "$process/maps"', host_gate)
        self.assertEqual(restore.count("require_fresh_host_storage_consumers"), 2)
        self.assertLess(
            restore.rindex("require_fresh_host_storage_consumers"),
            restore.index('helm upgrade --install "$MASTER_RELEASE"'),
        )

    def test_procfs_maps_actual_open_failure_is_nonfatal_under_strict_shell(self):
        completed = subprocess.run(
            [
                "bash",
                "-c",
                r'''
set -Eeuo pipefail
cat() {
  printf '%s\n' '7f000000-7f001000 r--p 00000000 00:00 0 /var/lib/provi/master-admin/mysql/data'
  return 13
}
maps_path=''
while IFS= read -r maps_line; do
  maps_path=$(awk '{for(i=1;i<=5;i++) $i=""; sub(/^[[:space:]]+/,""); print}' <<<"$maps_line")
done < <(cat -- /proc/1/maps 2>/dev/null || :)
printf '%s\n' "$maps_path"
''',
            ],
            check=False,
            text=True,
            capture_output=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(
            completed.stdout.strip(),
            "/var/lib/provi/master-admin/mysql/data",
        )

    def test_absence_queries_do_not_hide_kubectl_failures(self):
        self.assertNotIn('test -z "$(kubectl', self.source)
        self.assertIn('if ! resource_objects="$(kubectl -n "$MASTER_NAMESPACE"', self.source)
        self.assertIn('if ! resource_objects="$(kubectl -n "$MONITORING_NAMESPACE"', self.source)
        self.assertIn('if ! restore_ingresses="$(kubectl -n "$MASTER_NAMESPACE"', self.source)

    def test_restore_is_initial_only_writable_datastore_with_no_apps(self):
        restore = self.source.rsplit("            restore)", 1)[1].split("            shadow)", 1)[0]
        for expected in (
            "--set-string dataMode=RESTORE",
            "--set-string runtimeMode=SHADOW",
            "--set adminBackend.replicas=0",
            "--set adminFrontend.replicas=0",
            "--set ingress.enabled=false",
            "--set mysql.readOnly=false",
            "--set redis.readOnly=false",
            "--set activation.confirmSingleWriter=false",
            "assert_namespace_not_exposed",
        ):
            self.assertIn(expected, restore)
        self.assertIn("require_no_master_quarantine", restore)
        self.assertIn("arm_restore_transaction_traps", restore)
        self.assertNotIn("--rollback-on-failure", restore)
        self.assertNotIn("kubectl delete", restore)
        self.assertNotIn("helm uninstall", restore)

    def test_shadow_forces_read_only_and_no_external_exposure(self):
        shadow = self.source.rsplit("\n            shadow)", 1)[1].split("\n            *)", 1)[0]
        for expected in (
            "--set-string dataMode=SHADOW",
            "--set-string runtimeMode=SHADOW",
            "--set ingress.enabled=false",
            "--set mysql.readOnly=true",
            "--set redis.readOnly=true",
            "--set activation.confirmSingleWriter=false",
            "assert_namespace_not_exposed",
        ):
            self.assertIn(expected, shadow)
        safe_upgrade = shadow.split('helm upgrade "$MASTER_RELEASE" "$chart"', 1)[1].split(
            "capture_shadow_safe_baseline", 1
        )[0]
        final_upgrade = shadow.split('helm upgrade --install "$MASTER_RELEASE"', 1)[1]
        self.assertIn("--set adminBackend.replicas=0", safe_upgrade)
        self.assertIn("--set adminFrontend.replicas=0", safe_upgrade)
        self.assertNotIn("--rollback-on-failure", safe_upgrade)
        self.assertIn("--rollback-on-failure", final_upgrade)
        self.assertIn("--set adminBackend.replicas=1", final_upgrade)
        self.assertIn("--set adminFrontend.replicas=1", final_upgrade)
        self.assertIn("assert_live_shadow_apps_ready", shadow)
        self.assertIn("capture_shadow_transaction_baseline", shadow)
        self.assertIn("capture_shadow_safe_baseline", shadow)
        self.assertIn("assert_live_shadow_safe", shadow)
        safe_assertion = self.source.split("assert_live_shadow_safe()", 1)[1].split(
            "wait_ready_pods()", 1
        )[0]
        self.assertIn(".spec.replicas == 0", safe_assertion)
        self.assertIn("(.status.readyReplicas // 0) == 0", safe_assertion)
        self.assertIn("(.status.availableReplicas // 0) == 0", safe_assertion)
        self.assertIn("shadow_transaction_open=yes", shadow)
        self.assertIn("arm_shadow_transaction_traps", shadow)
        self.assertIn('mysql.expectedReceiptSha256="$MYSQL_RECEIPT_SHA256"', shadow)
        self.assertIn('redis.expectedReceiptSha256="$REDIS_RECEIPT_SHA256"', shadow)
        self.assertNotIn("kubectl delete", shadow)
        self.assertNotIn("helm uninstall", shadow)
        self.assertLess(
            shadow.index('helm upgrade "$MASTER_RELEASE" "$chart"'),
            shadow.index("capture_shadow_safe_baseline"),
        )
        self.assertLess(
            shadow.index("capture_shadow_safe_baseline"),
            shadow.index('helm upgrade --install "$MONITORING_RELEASE"'),
        )
        self.assertLess(
            shadow.index("capture_shadow_safe_baseline"),
            shadow.index('helm upgrade --install "$MASTER_RELEASE"'),
        )

    def test_restore_and_shadow_postchecks_are_transactional(self):
        restore_cleanup = self.source.split(
            "cleanup_failed_restore_transaction()", 1
        )[1].split("cleanup_failed_shadow_transaction()", 1)[0]
        shadow_cleanup = self.source.split(
            "cleanup_failed_shadow_transaction()", 1
        )[1].split("require_fresh_restore_storage()", 1)[0]
        final_checks = self.source.rsplit("          case \"$ACTION\" in", 1)[1]
        self.assertIn("quarantine_master_transaction", restore_cleanup)
        self.assertIn('"$restore_quarantine_marker" restore-transaction-failed', restore_cleanup)
        self.assertIn("Preserve it for forensics", restore_cleanup)
        self.assertNotIn("helm uninstall", restore_cleanup)
        self.assertNotIn("kubectl delete", restore_cleanup)
        self.assertIn("restore_release_baseline", shadow_cleanup)
        self.assertIn('test "$shadow_master_safe_established" = yes', shadow_cleanup)
        self.assertIn("shadow-safe-promotion-failed", shadow_cleanup)
        self.assertIn("shadow-safe-rollback-failed", shadow_cleanup)
        self.assertIn('test "$shadow_monitoring_mutation_started" = yes', shadow_cleanup)
        self.assertIn("quarantine_monitoring_transaction", shadow_cleanup)
        self.assertIn('helm rollback "$release" "$revision"', self.source)
        self.assertNotIn("helm uninstall", shadow_cleanup)
        self.assertNotIn("cleanup_monitoring_storage_delta", self.source)
        self.assertNotIn("cleanup_monitoring_crd_delta_last", self.source)
        traps = self.source.split("arm_restore_transaction_traps()", 1)[1].split(
            "require_fresh_restore_storage()", 1
        )[0]
        for signal, status in (("HUP", "129"), ("INT", "130"), ("TERM", "143")):
            self.assertIn(
                f"trap 'cleanup_failed_restore_transaction {status}' {signal}", traps
            )
            self.assertIn(
                f"trap 'cleanup_failed_shadow_transaction {status}' {signal}", traps
            )
        self.assertIn("restore_transaction_open", traps)
        self.assertIn("shadow_transaction_open", traps)
        self.assertIn(" EXIT", traps)
        self.assertIn("timeout-minutes: 180", self.source)
        self.assertIn("test \"$(kubectl --request-timeout=20s get --raw=/readyz)\" = \"ok\"", final_checks)
        self.assertLess(
            final_checks.index("get --raw=/readyz"),
            final_checks.index("restore_transaction_open=no"),
        )
        self.assertLess(
            final_checks.index("get --raw=/readyz"),
            final_checks.index("shadow_transaction_open=no"),
        )
        self.assertIn("trap - ERR EXIT HUP INT TERM", final_checks)

    def test_render_and_live_exposure_assertions_are_exhaustive(self):
        for expected in (
            "assert_render_not_exposed",
            "assert_namespace_not_exposed",
            "master-admin-backend\\tClusterIP\\tcluster",
            "master-admin-frontend\\tClusterIP\\tcluster",
            "master-admin-mysql\\tClusterIP\\theadless",
            "master-admin-redis\\tClusterIP\\theadless",
            '(.spec.type // "ClusterIP") == "ClusterIP"',
            "externalIPs",
            "nodePort",
            "loadBalancerIP",
            "loadBalancerClass",
            "hostNetwork",
            "hostPort",
            "Ingress|Gateway|HTTPRoute|GRPCRoute|TCPRoute|TLSRoute|UDPRoute|Route",
            "ingresses.networking.k8s.io",
            "gateways.gateway.networking.k8s.io",
            "httproutes.gateway.networking.k8s.io",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, self.source)

    def test_shadow_installs_separate_pinned_master_monitoring_release(self):
        self.assertIn("MONITORING_NAMESPACE: provi-monitoring", self.source)
        self.assertIn("MONITORING_RELEASE: master-monitoring", self.source)
        self.assertIn("MONITORING_CHART_VERSION: 80.2.2", self.source)
        self.assertIn(
            "MONITORING_CHART_SHA256: 33896f603cdbbcaad03ee618cda2da61ce6549b469582682a85d715ae4aea1d3",
            self.source,
        )
        self.assertIn("sha256sum --check --strict", self.source)
        self.assertIn('helm upgrade --install "$MONITORING_RELEASE"', self.source)
        monitoring_install = self.source.rsplit(
            'helm upgrade --install "$MONITORING_RELEASE"', 1
        )[1].split("monitoring_live_values=", 1)[0]
        self.assertNotIn("--rollback-on-failure", monitoring_install)
        self.assertNotIn("--create-namespace", monitoring_install)
        self.assertEqual(
            self.source.count("--set prometheus-node-exporter.hostNetwork=false"), 2
        )
        self.assertEqual(
            self.source.count("--set prometheus-node-exporter.hostPID=false"), 2
        )
        self.assertEqual(
            self.source.count(
                "--values workflow-source/.github/config/master-monitoring-image-pins.yaml"
            ),
            2,
        )
        self.assertIn("phase5g2b-monitoring-render-validator.sh", self.source)
        self.assertIn("assert_monitoring_namespace_not_exposed", self.source)
        monitoring_assertion = self.source.split(
            "assert_monitoring_namespace_not_exposed()", 1
        )[1].split("live_values()", 1)[0]
        self.assertIn("MONITORING_RELEASE-prometheus-node-exporter", monitoring_assertion)
        self.assertIn(".spec.template.spec.hostNetwork == false", monitoring_assertion)
        self.assertIn(".spec.template.spec.hostPID == false", monitoring_assertion)
        self.assertIn("hostPort", monitoring_assertion)
        self.assertIn("ingresses.networking.k8s.io", monitoring_assertion)

    def test_monitoring_crds_and_retained_storage_are_forensically_quarantined(self):
        render = self.source.split(
            "- name: 고정된 monitoring chart 준비 및 checksum 검증", 1
        )[1].split("- name: Master Admin 경계 실행", 1)[0]
        quarantine = self.source.split("quarantine_monitoring_transaction()", 1)[1].split(
            "cleanup_failed_restore_transaction()", 1
        )[0]
        self.assertIn("--include-crds", render)
        self.assertIn('test "$(wc -l < "$destination")" = 10', self.source)
        for inventory in (
            "monitoring_crd_inventory",
            "monitoring_owned_inventory",
            "monitoring_pvc_inventory",
            "monitoring_pv_inventory",
        ):
            self.assertIn(inventory, quarantine)
        self.assertIn("master-monitoring-failure-quarantine", self.source)
        self.assertIn('test ! -s "$shadow_monitoring_crd_baseline"', self.source)
        self.assertIn("quarantined-stopped-storage-preserved", quarantine)
        self.assertIn("crd_baseline_sha256", quarantine)
        self.assertIn("pvc_current_sha256", quarantine)
        self.assertIn("pv_current_sha256", quarantine)
        self.assertIn("prepare_monitoring_transaction_namespace", self.source)
        self.assertIn("provi.dgu.ac.kr/transaction-run-id", self.source)
        self.assertNotIn("helm uninstall", self.source)
        self.assertNotRegex(
            self.source,
            r"kubectl(?:\s+-n\s+[^\n]+)?\s+delete\s+(?:pvc|pv|persistentvolume|persistentvolumeclaim|namespace|customresourcedefinition)",
        )

    def test_monitoring_first_install_has_fresh_host_and_capacity_gates(self):
        trigger = self.source.split("permissions:", 1)[0]
        validation = self.source.split("- name: 입력의 상호배타 경계 검증", 1)[1].split(
            "- name: Master Admin chart 소스 체크아웃", 1
        )[0]
        attestation = self.source.split(
            "require_root_monitoring_storage_attestation()", 1
        )[1].split("require_fresh_monitoring_storage()", 1)[0]
        gate = self.source.split("require_fresh_monitoring_storage()", 1)[1].split(
            "prepare_monitoring_transaction_namespace()", 1
        )[0]
        host_gate = self.source.split(
            "require_unprivileged_host_storage_consumers()", 1
        )[1].split("assert_exact_rendered_restore_targets_absent()", 1)[0]
        shadow = self.source.rsplit("\n            shadow)", 1)[1].split("\n            *)", 1)[0]
        self.assertEqual(
            self.source.count("--set-string prometheus.prometheusSpec.retention=24h"),
            2,
        )
        self.assertEqual(
            self.source.count("--set-string prometheus.prometheusSpec.retentionSize=8GiB"),
            2,
        )
        self.assertIn('.prometheus.prometheusSpec.retention == "24h"', self.source)
        self.assertIn('.prometheus.prometheusSpec.retentionSize == "8GiB"', self.source)
        self.assertIn("monitoring_storage_attestation_sha256:", trigger)
        self.assertIn(
            "MONITORING_STORAGE_ATTESTATION_SHA256: ${{ inputs.monitoring_storage_attestation_sha256 }}",
            validation,
        )
        self.assertIn(
            '[[ "$MONITORING_STORAGE_ATTESTATION_SHA256" =~ ^[0-9a-f]{64}$ ]]',
            validation,
        )
        self.assertIn(
            "MONITORING_STORAGE_INTENT: /var/lib/provi-phase8a-attestations/shadow-monitoring-storage.intent",
            self.source,
        )
        self.assertIn(
            'shadow-monitoring-storage-run-${GITHUB_RUN_ID}.attestation', attestation
        )
        self.assertIn('require_exact_attestation_keys "$intent" 14', attestation)
        self.assertIn('require_exact_attestation_keys "$run_attestation" 37', attestation)
        self.assertIn(
            'echo "$MONITORING_STORAGE_ATTESTATION_SHA256  $intent"', attestation
        )
        for expected in (
            "root:root:555",
            "root:root:444:1",
            "reviewed_workflow_sha256",
            "reviewed_ref",
            "reviewed_head_sha",
            "executor_setup_marker_sha256",
            "executor_setup_manifest_sha256",
            "docker_exact_baseline_sha256",
            "github_run_id",
            "github_run_attempt",
            "monitoring_storage_empty",
            "monitoring_mount_overlap_count",
            "monitoring_process_consumer_count",
            "monitoring_capacity_sample_sha256",
            "monitoring_node_sample_sha256",
            "docker_sample_sha256",
            "host_memory_sample_sha256",
            "master_node_sample_sha256",
            "prometheus_cap_bytes",
            "projected_storage_bytes",
            "minimum_remaining_percent",
            "minimum_mem_available_kib",
            "minimum_mem_available_percent",
            "node_disk_pressure",
            "node_memory_pressure",
            "node_pid_pressure",
        ):
            with self.subTest(attestation_field=expected):
                self.assertIn(expected, attestation)
        for expected in (
            "require_root_monitoring_storage_attestation",
            "df -P -B1 /var/lib",
            "df -P -i /var/lib",
            'test "$available_bytes" -ge 42949672960',
            'test "$available_inodes" -ge 1000000',
            'test "$available_memory_kib" -ge 16777216',
            '"DiskPressure", "MemoryPressure", "PIDPressure"',
            "provi-master-monitoring-local",
            "provi-master-monitoring-prometheus",
            "provi-master-monitoring-grafana",
            "require_fresh_monitoring_host_storage_consumers",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, gate)
        self.assertEqual(gate.count("require_fresh_monitoring_host_storage_consumers"), 2)
        self.assertNotIn('realpath -m -- "$requested_root"', host_gate)
        for forbidden in (
            'find "/var/lib/provi/master-monitoring',
            'stat "/var/lib/provi/master-monitoring',
            'realpath "/var/lib/provi/master-monitoring',
            'find "$root/prometheus"',
            'find "$root/grafana"',
            'stat -Lc \'%u:%g:%a\' "$root/prometheus"',
            'stat -Lc \'%u:%g:%a\' "$root/grafana"',
        ):
            with self.subTest(forbidden_direct_root_traversal=forbidden):
                self.assertNotIn(forbidden, self.source)
        self.assertLess(
            shadow.index("require_fresh_monitoring_storage"),
            shadow.index('helm upgrade "$MASTER_RELEASE" "$chart"'),
        )
        self.assertLess(
            shadow.index("require_fresh_monitoring_storage"),
            shadow.index('helm upgrade --install "$MONITORING_RELEASE"'),
        )

    def test_monitoring_images_and_operator_defaults_are_exactly_digest_pinned(self):
        pins = MONITORING_IMAGE_PINS.read_text()
        validator = MONITORING_VALIDATOR.read_text()
        self.assertIn("MONITORING_IMAGE_VALUES_SHA256: 9cc6b513ca6d0897549f2c06cc3bd4d09a0040574f0cd2addaad899eabf9acae", self.source)
        self.assertIn("testFramework:\n    enabled: false", pins)
        for digest in (
            "70d9599b186ce287be0d2c5ba9a78acb2e86c1a68c9c41449454d0fc3eeb84e8",
            "95cf004f559831017cdf4628aaf1bb30133677be8702a8c5f2994629f637a209",
            "716b0b33ff2dc938a3f2bc64e5ea791d81fb09760bcd27cec1eb896968d6e134",
            "2bbc915567334b13632bf62c0a97084aff72a36e13c4dabd5f2f11c898c5bacd",
            "337ff1d356b68d39cef853e8c6345de11ce7556bb34cda8bd205bcf2ed30b565",
            "6dbbbbeca6d7b94aa30723bfaa55262e41b9f8c15304c484611c696503840aac",
            "257ce3543e8f45c059dab488bcf897d8cc598cabd78afba12f41d6dbe36e22d2",
            "c7f925cc3ec386e11b7393f941a8844786311fd2328943fe3e7c744c373ed864",
            "aae7b2b030ed00d88abd8c5a357d08b46f22151ca0d50d9c796223fa332389c8",
            "88743b63b3e09ea6e31e140ced5bf45f4a8e82c617c2a963f78841f4995ad1d7",
            "d936808bdea528155c0154a922cd42fd75716b8bb7ba302641350f9f3eaeba09",
        ):
            with self.subTest(digest=digest):
                self.assertIn(digest, pins)
                self.assertIn(digest, self.source + validator)

    def test_monitoring_render_validator_is_offline_and_fail_closed(self):
        validator = MONITORING_VALIDATOR.read_text()
        self.assertNotIn("kubectl", validator)
        self.assertNotIn("jq", validator)
        self.assertIn("CustomResourceDefinition)", validator)
        self.assertTrue(self.monitoring_validator_accepts(MONITORING_RENDER_FIXTURE))
        unsafe_variants = {
            "nodeport": MONITORING_RENDER_FIXTURE.replace(
                "  type: ClusterIP", "  type: NodePort", 1
            ),
            "host-network": MONITORING_RENDER_FIXTURE.replace(
                "      hostNetwork: false", "      hostNetwork: true", 1
            ),
            "host-port": MONITORING_RENDER_FIXTURE.replace(
                "          image: quay.io/prometheus/node-exporter",
                "          hostPort: 9100\n          image: quay.io/prometheus/node-exporter",
                1,
            ),
            "tag-only-image": MONITORING_RENDER_FIXTURE.replace(
                "@sha256:70d9599b186ce287be0d2c5ba9a78acb2e86c1a68c9c41449454d0fc3eeb84e8",
                "",
                1,
            ),
            "tag-only-operator-default": MONITORING_RENDER_FIXTURE.replace(
                "@sha256:aae7b2b030ed00d88abd8c5a357d08b46f22151ca0d50d9c796223fa332389c8",
                "",
                1,
            ),
        }
        for label, rendered in unsafe_variants.items():
            with self.subTest(label=label):
                self.assertFalse(self.monitoring_validator_accepts(rendered))

    def test_cleanup_is_limited_to_exact_transaction_targets_and_no_ssh(self):
        for forbidden in (
            "kubeadm reset",
            "rm -rf",
            "appleboy/ssh-action",
            "K8S_PRIVATE_KEY",
            "ssh ",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.source)
        delete_lines = [
            line.strip()
            for line in self.source.splitlines()
            if line.strip().startswith("kubectl ") and " delete " in line
        ]
        self.assertTrue(delete_lines)
        self.assertTrue(all(" delete pod " in line for line in delete_lines), delete_lines)
        self.assertNotIn("helm uninstall", self.source)
        self.assertNotIn("delete_exact_rendered_targets", self.source)
        self.assertIn("kubectl create --dry-run=client", self.source)
        self.assertIn('done < "$shadow_monitoring_crd_identities"', self.source)

    def test_external_actions_are_pinned_to_full_commits(self):
        for line in self.source.splitlines():
            if "uses: actions/" in line or "uses: docker/" in line:
                action_ref = line.split("uses:", 1)[1].strip().split()[0]
                self.assertRegex(action_ref, r"^[^@]+@[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
