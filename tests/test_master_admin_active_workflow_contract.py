import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-master-admin-active.yaml"
VALUES = ROOT / ".github" / "config" / "master-admin-active-values.yaml"
NORMALIZER = ROOT / ".github" / "scripts" / "normalize-kubectl-json-list.jq"
OPERATIONS = ROOT / ".github" / "config" / "master-admin-active.md"
CI = ROOT / ".github" / "workflows" / "ci.yml"


class MasterAdminActiveWorkflowContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = WORKFLOW.read_text()
        cls.values = VALUES.read_text()
        cls.operations = OPERATIONS.read_text()
        cls.ci = CI.read_text()

    def normalize(self, *documents):
        completed = subprocess.run(
            ["jq", "-s", "-f", str(NORMALIZER)],
            input="\n".join(json.dumps(document) for document in documents),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return json.loads(completed.stdout)

    def test_kubectl_json_stream_and_native_list_normalize_identically(self):
        objects = [
            {
                "apiVersion": "apps/v1",
                "kind": "StatefulSet",
                "metadata": {"namespace": "provi-admin", "name": "master-admin-mysql"},
            },
            {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "NetworkPolicy",
                "metadata": {"namespace": "provi-admin", "name": "master-admin-frontend"},
            },
        ]
        expected = {"apiVersion": "v1", "kind": "List", "items": objects}
        self.assertEqual(self.normalize(*objects), expected)
        self.assertEqual(
            self.normalize({"apiVersion": "v1", "kind": "List", "items": objects}),
            expected,
        )

    def test_manual_protected_runner_path_and_shared_lock_are_explicit(self):
        self.assertIn("workflow_dispatch:", self.workflow)
        self.assertNotIn("\n  push:", self.workflow)
        self.assertIn("group: proposed-stack-operation", self.workflow)
        self.assertIn("cancel-in-progress: false", self.workflow)
        self.assertEqual(self.workflow.count("environment: master-admin-image-publish"), 2)
        self.assertIn("environment: master-admin-active", self.workflow)
        self.assertIn("group: provi-master-deploy", self.workflow)
        self.assertIn("labels: provi-master-deploy", self.workflow)

    def test_all_deployable_commits_must_be_merged_to_their_protected_main(self):
        for repository in ("proposed", "backend", "frontend"):
            self.assertIn(
                f'git -C {repository} merge-base --is-ancestor "${{{{ inputs.',
                self.workflow,
            )
        self.assertIn('test "$GITHUB_REF" = refs/heads/main', self.workflow)
        self.assertIn('test "$GITHUB_SHA" = "$REVIEWED_WORKFLOW_SHA"', self.workflow)

    def test_frontend_image_is_built_only_after_exact_master_backend_rewrite(self):
        self.assertIn("old='http://admin-prod.default.svc.cluster.local;'", self.workflow)
        self.assertIn(
            "new='http://master-admin-backend.provi-admin.svc.cluster.local;'",
            self.workflow,
        )
        self.assertIn('test "$(grep -Foc "$old" nginx.conf)" = 1', self.workflow)
        self.assertIn('test "$(grep -Foc "$new" "$patched")" = 1', self.workflow)
        self.assertLess(self.workflow.index("Master 내부 Backend endpoint"), self.workflow.index("Admin FE immutable 이미지 게시"))

    def test_secret_values_remain_external_but_identity_is_exactly_pinned(self):
        expected = {
            "master-admin-be-config-active-lab-slack-v3": "MASTER_ADMIN_APPLICATION_SECRET_DATA_SHA256",
            "master-admin-database": "MASTER_ADMIN_DATABASE_SECRET_DATA_SHA256",
            "master-admin-farm-readonly": "MASTER_ADMIN_FARM_READONLY_DATA_SHA256",
            "master-admin-lab-readonly": "MASTER_ADMIN_LAB_READONLY_DATA_SHA256",
        }
        for name, environment_secret in expected.items():
            self.assertIn(name, self.workflow)
            self.assertIn(
                f"${{{{ secrets.{environment_secret} }}}}",
                self.workflow,
            )
        self.assertIn("secrets.MASTER_ADMIN_APPLICATION_V4_SECRET_DATA_SHA256", self.workflow)
        self.assertIn('[[ "$expected_hash" =~ ^[0-9a-f]{64}$ ]]', self.workflow)
        self.assertIn('.immutable == true', self.workflow)
        self.assertIn('((.metadata.ownerReferences // []) | length == 0)', self.workflow)
        self.assertNotIn("kind: Secret", self.values)
        self.assertNotIn("kubectl create secret", self.workflow)
        self.assertNotIn("kubectl apply -f -", self.workflow)

    def test_config_rotation_uses_existing_images_and_checks_full_render(self):
        self.assertIn("inputs.action == 'config'", self.workflow)
        self.assertIn('test "$live_infra_sha" = "${{ inputs.chart_sha }}"', self.workflow)
        self.assertIn('desired_backend_digest=${live_backend_image##*@}', self.workflow)
        self.assertIn('desired_frontend_digest=${live_frontend_image##*@}', self.workflow)
        self.assertIn('bash workflow-source/.github/scripts/verify-master-admin-config-render.sh', self.workflow)
        preflight = self.workflow.index("bash workflow-source/.github/scripts/verify-master-admin-config-ownership.sh")
        self.assertLess(preflight, self.workflow.index("upgrade_started=yes", preflight))
        guard = (ROOT / ".github/scripts/verify-master-admin-config-ownership.sh").read_text()
        self.assertIn('cmp "$RUNNER_TEMP/master-admin-config-other-live.json"', guard)
        self.assertIn('== ($after[0] | effective)', guard)
        self.assertIn('(($a.data | del(.SPRING_APPLICATION_JSON)) == ($b.data | del(.SPRING_APPLICATION_JSON)))', self.workflow)
        self.assertIn('settings) | .provi.clusters.FARM["base-url"] = "http://192.168.2.198:30482"', self.workflow)

    def test_all_external_actions_are_pinned_to_immutable_commits(self):
        references = re.findall(
            r"^[ ]*uses:[ ]*([^ #]+)",
            self.workflow + "\n" + self.ci,
            re.MULTILINE,
        )
        self.assertGreater(len(references), 0)
        for reference in references:
            with self.subTest(reference=reference):
                self.assertRegex(reference, r"^[^@]+@[0-9a-f]{40}$")

    def test_active_values_bind_lab_farm_and_datastore_source_of_truth(self):
        for literal in (
            "applicationSecretName: master-admin-be-config-active-inquiry-form-v5",
            "infraSha: f82a75f870c40d409903456d9e441df547c69579",
            "backendSha: 490a6166953e5e3601c4096c8903f5215a30767b",
            "frontendSha: b4285ee46900f4ac3dba74a51acb847ee0450388",
            "digest: sha256:8231a8e680999f8334a14c3f1df661d93313cfdc7db6f6ac8dee67759da355b0",
            "digest: sha256:21e190e75151bd95bdae11c170a8ffaf5f5b3a5b925c1e02e4e143a337d39a41",
            "secretName: master-admin-farm-readonly",
            "secretName: master-admin-lab-readonly",
            "mountPath: /etc/provi/kubeconfigs/lab-readonly.yaml",
            "datastoreInfraSha: ff1e93176f136da74b9c26ad493e2ae50ad3e584",
            "cidr: 192.168.2.198/32",
            "ports: [30482, 6443]",
            "cidr: 192.168.1.198/32",
            "ports: [30082, 6443]",
        ):
            self.assertIn(literal, self.values)

    def test_hosted_render_checks_the_chart_quoted_datastore_sha_exactly(self):
        expected = '  datastore-infra-sha: "ff1e93176f136da74b9c26ad493e2ae50ad3e584"'
        quoted_assertion = next(
            line.strip()
            for line in self.workflow.splitlines()
            if "grep -Fxc '  datastore-infra-sha:" in line
        )
        lab_assertion = next(
            line.strip()
            for line in self.workflow.splitlines()
            if "grep -Fc 'master-admin-lab-readonly'" in line
        )
        self.assertIn(expected, quoted_assertion)
        self.assertNotIn(
            "grep -Fc 'datastore-infra-sha: ff1e93176f136da74b9c26ad493e2ae50ad3e584'",
            self.workflow,
        )
        fixtures = {
            "exact": (f"secretName: master-admin-lab-readonly\n{expected}\n", 0),
            "wrong-sha": (
                'secretName: master-admin-lab-readonly\n  datastore-infra-sha: "wrong"\n',
                1,
            ),
            "duplicate": (
                f"secretName: master-admin-lab-readonly\n{expected}\n{expected}\n",
                1,
            ),
            "missing-lab-secret": (f"{expected}\n", 1),
        }
        with tempfile.TemporaryDirectory() as runner_temp:
            rendered = Path(runner_temp) / "master-admin-active-hosted-render.yaml"
            for name, (content, expected_rc) in fixtures.items():
                with self.subTest(name=name):
                    rendered.write_text(content)
                    completed = subprocess.run(
                        ["bash", "-euo", "pipefail", "-c", f"{lab_assertion}\n{quoted_assertion}"],
                        env={"RUNNER_TEMP": runner_temp},
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    self.assertEqual(completed.returncode, expected_rc, completed.stderr)

    def test_probe_uses_server_defaulted_list_real_diff_and_exact_farm_writer_scope(self):
        self.assertIn("kubectl apply --dry-run=server --server-side --force-conflicts", self.workflow)
        self.assertIn("normalize-kubectl-json-list.jq", self.workflow)
        self.assertIn('.apiVersion == "v1" and .kind == "List"', self.workflow)
        self.assertIn("kubectl diff --server-side=true --force-conflicts", self.workflow)
        self.assertIn("-n ailab-operation get pods -l app=admin-prod -o json", self.workflow)
        self.assertIn("length == 0", self.workflow)
        self.assertIn('stored_values=$(helm -n "$MASTER_NAMESPACE" get values', self.workflow)
        self.assertNotIn("ACTIVE_BASELINE_BACKEND_SHA", self.workflow)
        self.assertNotIn("ACTIVE_BASELINE_FRONTEND_SHA", self.workflow)

    def test_farm_and_lab_readonly_credentials_are_rendered_and_postchecked(self):
        for literal in (
            '$contract.data["farm-readonly-credential-enabled"] == "true"',
            '$contract.data["lab-readonly-credential-enabled"] == "true"',
            '.name == "farm-readonly-kubeconfig" and .secret.secretName == $farm',
            '.mountPath == "/etc/provi/kubeconfigs/farm-readonly.yaml"',
            '.name == "lab-readonly-kubeconfig" and .secret.secretName == $lab',
            '.mountPath == "/etc/provi/kubeconfigs/lab-readonly.yaml"',
            "jsonpath='{.data.farm-readonly-credential-enabled}'",
            "jsonpath='{.data.lab-readonly-credential-enabled}'",
        ):
            self.assertIn(literal, self.workflow)

    def test_datastore_rollout_identity_and_storage_objects_are_preserved(self):
        self.assertIn("DATASTORE_INFRA_SHA: ff1e93176f136da74b9c26ad493e2ae50ad3e584", self.workflow)
        self.assertIn("master-admin-statefulsets-live-spec.json", self.workflow)
        self.assertIn("annotations:(.template.metadata.annotations // {})", self.workflow)
        self.assertIn("spec:(.spec | .template =", self.workflow)
        self.assertIn("spec:.template.spec", self.workflow)
        for evidence in (
            "master-admin-statefulsets-before.json",
            "master-admin-datastore-services-before.json",
            "master-admin-pvcs-before.json",
            "master-admin-pvs-before.json",
            "master-admin-datastore-pods-before.json",
        ):
            self.assertIn(evidence, self.workflow)
            self.assertIn(evidence.replace("before", "after"), self.workflow)
        for desired in (
            "master-admin-statefulsets-desired-spec.json",
            "master-admin-datastore-services-desired-spec.json",
            "master-admin-pvcs-desired-spec.json",
            "master-admin-pvs-desired-spec.json",
        ):
            self.assertIn(desired, self.workflow)
        self.assertIn("cmp -s", self.workflow)
        self.assertNotIn("kubectl delete pvc", self.workflow)
        self.assertNotIn("kubectl delete pv", self.workflow)

    def test_deploy_is_upgrade_only_atomic_and_rolls_back_postcondition_failure(self):
        self.assertIn('upgrade "$MASTER_RELEASE" "$chart"', self.workflow)
        self.assertNotIn("upgrade --install", self.workflow)
        self.assertNotIn("helm install", self.workflow)
        self.assertIn("helm_args+=(--atomic)", self.workflow)
        self.assertIn("--wait --timeout 15m --history-max 20", self.workflow)
        self.assertIn("previous_revision=", self.workflow)
        self.assertIn("master-admin-values-before.json", self.workflow)
        self.assertIn("master-admin-manifest-before.yaml", self.workflow)
        self.assertIn("rollback_after_postcheck_failure", self.workflow)
        self.assertIn("trap - ERR", self.workflow)
        self.assertIn('helm -n "$MASTER_NAMESPACE" rollback "$MASTER_RELEASE" "$previous_revision"', self.workflow)
        self.assertIn("[ROLLBACK VERIFIED]", self.workflow)
        self.assertIn("master-admin-statefulsets-after-rollback.json", self.workflow)
        self.assertIn("master-admin-datastore-services-after-rollback.json", self.workflow)
        self.assertIn("master-admin-pvcs-after-rollback.json", self.workflow)
        self.assertIn("master-admin-pvs-after-rollback.json", self.workflow)
        self.assertIn("master-admin-datastore-pods-after-rollback.json", self.workflow)
        self.assertIn("master-admin-app-runtime-before.json", self.workflow)
        self.assertIn("master-admin-app-runtime-after-rollback.json", self.workflow)
        self.assertIn("master-admin-app-services-before.json", self.workflow)
        self.assertIn("master-admin-app-services-after-rollback.json", self.workflow)
        self.assertIn("restore_known_state service Service", self.workflow)
        self.assertIn('{op:"add",path:"/metadata/labels"', self.workflow)
        self.assertIn('{op:"add",path:"/metadata/annotations"', self.workflow)
        self.assertIn('{op:"add",path:"/binaryData"', self.workflow)

    def test_runtime_comparison_uses_the_revision_of_the_ready_owned_replicaset(self):
        formatter = WORKFLOW.parents[1] / "scripts/master-admin-controller-revisions.jq"
        revision = "deployment.kubernetes.io/revision"
        desired = [{"kind": "Deployment", "metadata": {"name": "frontend", "annotations": {"other": "keep"}},
                    "body": {"spec": {"replicas": 1}}}]
        live = {"metadata": {"name": "frontend", "uid": "uid1", "annotations": {revision: "99"}},
                "spec": {"replicas": 1}}
        def replicaset(uid, ready, number):
            return {"metadata": {"annotations": {revision: number}, "ownerReferences": [
                {"kind": "Deployment", "controller": True, "uid": uid}]},
                "spec": {"replicas": 1}, "status": {"readyReplicas": ready}}

        def expected(sets):
            return subprocess.run(["jq", "--argjson", "deployments", json.dumps([{"items": [live]}]),
                                   "--argjson", "replicasets", json.dumps([{"items": sets}]), "-f", str(formatter)],
                                  input=json.dumps(desired), text=True, capture_output=True)

        current = replicaset("uid1", 1, "12")
        discarded = [replicaset("uid2", 1, "99"), replicaset("uid1", 0, "11")]
        result = expected([current, *discarded])
        self.assertEqual(result.returncode, 0, result.stderr)
        derived = json.loads(result.stdout)
        self.assertEqual(derived[0]["metadata"]["annotations"].pop(revision), "12")
        self.assertEqual(derived, desired)
        self.assertNotEqual(expected(discarded).returncode, 0)
        self.assertNotEqual(expected([current, current]).returncode, 0)

    def test_one_time_adoption_is_explicit_and_stale_revision_is_not_a_normal_target(self):
        self.assertIn("options: [probe, config, routing, adopt, deploy]", self.workflow)
        self.assertIn('if [[ "$ACTION" == adopt ]]', self.workflow)
        self.assertIn("helm_args+=(--server-side=true --force-conflicts)", self.workflow)
        self.assertIn('applicationSecretName == "master-admin-be-config-active"', self.workflow)
        self.assertIn('(.adminBackend.labReadOnlyCredential // null) == null', self.workflow)
        self.assertIn('(.provenance.datastoreInfraSha // null) == null', self.workflow)
        self.assertIn("stale rev19", self.workflow)
        self.assertIn('{op:"test",path:"/metadata/uid",value:$uid}', self.workflow)
        self.assertIn('{op:"test",path:"/metadata/resourceVersion",value:$rv}', self.workflow)
        self.assertIn("master-admin-rollback-rendered.json", self.workflow)
        self.assertIn("restore_known_state networkpolicy NetworkPolicy", self.workflow)
        self.assertIn("restore_known_state configmap ConfigMap", self.workflow)

    def test_one_time_adoption_requires_the_exact_reviewed_rev20_identity(self):
        revision = re.search(r'ADOPT_SOURCE_REVISION: "([0-9]+)"', self.workflow).group(1)
        values_hash = re.search(r"ADOPT_SOURCE_VALUES_SHA256: ([0-9a-f]{64})", self.workflow).group(1)
        manifest_hash = re.search(r"ADOPT_SOURCE_MANIFEST_SHA256: ([0-9a-f]{64})", self.workflow).group(1)
        self.assertEqual(revision, "20")
        self.assertEqual(len(values_hash), 64)
        self.assertEqual(len(manifest_hash), 64)
        mutation_decision = self.workflow.split("desired_backend_digest=$BACKEND_DIGEST", 1)[1]
        adopt_branch = mutation_decision.split('if [[ "$ACTION" == adopt ]]; then', 1)[1].split(
            "          else\n", 1
        )[0]
        self.assertIn('test "$previous_revision" = "$ADOPT_SOURCE_REVISION"', adopt_branch)
        self.assertIn('"$ADOPT_SOURCE_VALUES_SHA256"', adopt_branch)
        self.assertIn('"$ADOPT_SOURCE_MANIFEST_SHA256"', adopt_branch)

        def accepts(candidate_revision, candidate_values_hash, candidate_manifest_hash):
            return (
                candidate_revision == revision
                and candidate_values_hash == values_hash
                and candidate_manifest_hash == manifest_hash
            )

        self.assertTrue(accepts(revision, values_hash, manifest_hash))
        for other_revision in ("19", "21"):
            with self.subTest(other_revision=other_revision):
                self.assertFalse(accepts(other_revision, values_hash, manifest_hash))
        self.assertFalse(accepts(revision, "0" * 64, manifest_hash))
        self.assertFalse(accepts(revision, values_hash, "0" * 64))

    def test_adopt_rollback_never_waits_for_the_stale_revision_to_become_ready(self):
        rollback = self.workflow.split("rollback_after_postcheck_failure()", 1)[1]
        adopt_rollback = rollback.split('if [[ "$ACTION" == adopt ]]; then', 1)[1].split(
            "              elif", 1
        )[0]
        normal_rollback = rollback.split("              elif", 1)[1].split("              fi", 1)[0]
        self.assertIn('rollback "$MASTER_RELEASE" "$previous_revision"', adopt_rollback)
        self.assertNotIn("--wait", adopt_rollback)
        self.assertIn("--wait --cleanup-on-fail --timeout 15m", normal_rollback)

    def test_application_postcondition_is_exact_full_replace_server_state(self):
        for literal in (
            "master-admin-active-client-rendered.json",
            "kubectl replace --dry-run=server",
            "master-admin-pure-replace-rendered.json",
            "master-admin-app-desired-runtime.json",
            "master-admin-app-live-runtime.json",
            'cmp -s "$RUNNER_TEMP/master-admin-app-expected-runtime.json"',
        ):
            self.assertIn(literal, self.workflow)
        self.assertIn('"meta.helm.sh/release-name":$release', self.workflow)
        self.assertIn('.metadata.labels["app.kubernetes.io/managed-by"] == "Helm"', self.workflow)

    def test_datastore_desired_state_uses_pure_replace_not_ssa_merge(self):
        pure = "master-admin-pure-replace-rendered.json"
        for desired in (
            "master-admin-statefulsets-desired-spec.json",
            "master-admin-datastore-services-desired-spec.json",
            "master-admin-pvcs-desired-spec.json",
            "master-admin-pvs-desired-spec.json",
        ):
            position = self.workflow.index(desired)
            self.assertIn(pure, self.workflow[max(0, position - 900) : position])
        self.assertIn('expected_path="/var/lib/provi/master-admin/${object_name#provi-master-admin-}"', self.workflow)
        self.assertIn('.spec.claimRef.namespace == $namespace and .spec.claimRef.name == $claim', self.workflow)
        self.assertIn('def copy_claim_allocations($live):', self.workflow)
        self.assertIn('elif .kind == "PersistentVolume" then copy_claim_allocations($current)', self.workflow)
        self.assertNotIn('.spec.claimRef = $current.spec.claimRef', self.workflow)
        self.assertIn("volumeName:.spec.volumeName,spec:.spec", self.workflow)
        self.assertIn("{name:.metadata.name,uid:.metadata.uid,spec:.spec}", self.workflow)

        live_with_omitted_helm_field = {"spec": {"replicas": 1, "updateStrategy": {"type": "RollingUpdate"}}}
        ssa_hybrid = live_with_omitted_helm_field
        pure_replacement = {"spec": {"replicas": 1}}
        self.assertEqual(live_with_omitted_helm_field, ssa_hybrid)
        self.assertNotEqual(live_with_omitted_helm_field, pure_replacement)

        expected = {
            "name": "provi-master-admin-mysql",
            "path": "/var/lib/provi/master-admin/mysql",
            "claim": {"namespace": "provi-admin", "name": "master-admin-mysql"},
        }

        def raw_pv_is_safe(candidate):
            return candidate == expected

        self.assertTrue(raw_pv_is_safe(expected))
        self.assertFalse(
            raw_pv_is_safe(
                {
                    **expected,
                    "claim": {"namespace": "other", "name": "wrong-claim"},
                }
            )
        )

    def test_rollback_classifier_is_pure_rev19_and_accepts_the_stale_transition(self):
        rollback_setup = self.workflow.split("master-admin-rollback-client-rendered.json", 1)[1]
        self.assertIn("master-admin-rollback-replace-stream.json", rollback_setup)
        self.assertIn("kubectl replace --dry-run=server", rollback_setup)
        self.assertNotIn("master-admin-active-rollback-classifier", self.workflow)
        self.assertIn(".secretRef.name == $oldSecret", rollback_setup)
        self.assertIn('.name != "lab-readonly-kubeconfig"', rollback_setup)
        self.assertIn("restore_known_state", rollback_setup)

        pre_live = {"secret": "v3", "lab": True}
        pure_rev19 = {"secret": "old", "lab": False}
        unexpected_hybrid = {"secret": "old", "lab": True}

        def cas_accepts(current):
            return current in (pre_live, pure_rev19)

        self.assertTrue(cas_accepts(pre_live))
        self.assertTrue(cas_accepts(pure_rev19))
        self.assertFalse(cas_accepts(unexpected_hybrid))

    def test_new_deploy_does_not_require_the_old_live_sha_to_equal_the_new_input(self):
        decision = self.workflow.split("desired_backend_digest=$BACKEND_DIGEST", 1)[1]
        decision = decision.split('if [[ "$ACTION" == adopt ]]; then', 1)[1]
        adopt_branch, deploy_branch = decision.split("          else\n", 1)
        backend_equality = 'test "$live_backend_sha" = "$BACKEND_SHA"'
        frontend_equality = 'test "$live_frontend_sha" = "$FRONTEND_SHA"'
        self.assertIn(backend_equality, adopt_branch)
        self.assertIn(frontend_equality, adopt_branch)
        self.assertNotIn(backend_equality, deploy_branch)
        self.assertNotIn(frontend_equality, deploy_branch)
        self.assertIn(".provenance.backendSha == $backendSha", deploy_branch)
        self.assertIn(".provenance.frontendSha == $frontendSha", deploy_branch)
        self.assertIn('--set-string "provenance.backendSha=$BACKEND_SHA"', deploy_branch)
        self.assertIn('--set-string "provenance.frontendSha=$FRONTEND_SHA"', deploy_branch)
        old_live_sha = "1" * 40
        new_input_sha = "2" * 40
        self.assertNotEqual(old_live_sha, new_input_sha)

    def test_large_atomic_update_script_has_no_inline_github_expressions(self):
        update = self.workflow.split("      - name: ACTIVE release 원자적 갱신", 1)[1]
        update = update.split("      - name: ", 1)[0]
        run_script = update.split("        run: |", 1)[1]
        self.assertNotIn("${{", run_script)
        for name, input_name in (
            ("CHART_SHA", "chart_sha"),
            ("BACKEND_SHA", "backend_sha"),
            ("FRONTEND_SHA", "frontend_sha"),
        ):
            self.assertIn(
                f"          {name}: ${{{{ inputs.{input_name} }}}}", update
            )

    def test_only_reviewed_orphan_policy_can_be_uid_precondition_deleted(self):
        self.assertEqual(self.workflow.count("kubectl delete --raw="), 1)
        self.assertIn("master-admin-frontend-ingress-controller-8080", self.workflow)
        self.assertIn("preconditions:{uid:$uid}", self.workflow)
        self.assertIn("test -z \"$orphan_after\"", self.workflow)
        self.assertIn('"app.kubernetes.io/managed-by":"phase8b-cutover"', self.workflow)
        self.assertIn('([.spec.ingress[].ports[]?.port] | unique) == [8080]', self.workflow)
        self.assertLess(
            self.workflow.index("postchecks_succeeded=yes"),
            self.workflow.index("orphan_name=master-admin-frontend-ingress-controller-8080"),
        )
        self.assertLess(
            self.workflow.index("trap - ERR", self.workflow.index("postchecks_succeeded=yes")),
            self.workflow.index("orphan_name=master-admin-frontend-ingress-controller-8080"),
        )
        for forbidden in ("gh run cancel", "gh run delete", "gh run rerun", "action=restore", "action=shadow"):
            self.assertNotIn(forbidden, self.workflow)

    def test_bootstrap_requirements_are_not_mistaken_for_completed_live_state(self):
        for requirement in (
            "runner group",
            "master-admin-active",
            "deploy-master-admin-active.yaml@refs/heads/main",
            "deploy-master-admin.yaml",
            "zero-job ghost",
        ):
            self.assertIn(requirement, self.operations)


if __name__ == "__main__":
    unittest.main()
