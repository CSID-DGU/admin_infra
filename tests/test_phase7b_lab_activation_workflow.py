import unittest
from pathlib import Path


WORKFLOW = (
    Path(__file__).resolve().parents[1]
    / ".github/workflows/deploy-lab-config-server.yaml"
)


class LabActivationWorkflowTest(unittest.TestCase):
    def test_activate_builds_image_and_runs_only_on_restricted_lab_runner(self):
        source = WORKFLOW.read_text()
        assert "options: [probe, upgrade, activate, active-upgrade]" in source
        assert "inputs.action == 'upgrade' || inputs.action == 'activate'" in source
        assert "group: provi-lab-mgmt-deploy" in source
        assert "labels: provi-lab-mgmt-deploy" in source
        assert 'test "$(hostname)" = "lab-mgmt"' in source


    def test_activate_passes_only_reviewed_digests_not_secret_values(self):
        source = WORKFLOW.read_text()
        assert "vars.LAB_PHASE7B_PROFILE_SHA256" in source
        assert "vars.LAB_PHASE7B_EXCLUDED_BASELINE_SHA256" in source
        assert '--profile-sha256 "$LAB_PHASE7B_PROFILE_SHA256"' in source
        assert '--excluded-baseline-sha256 "$LAB_PHASE7B_EXCLUDED_BASELINE_SHA256"' in source
        assert "EXPECTED_IMAGE_DIGEST: ${{ inputs.expected_image_digest }}" in source
        assert 'test "$IMAGE_DIGEST" = "$EXPECTED_IMAGE_DIGEST"' in source
        activate_block = source.split('if [ "$ACTION" = "activate" ]; then', 1)[1]
        assert "secrets." not in activate_block
        assert "kubectl create secret" not in source
        assert "kubectl delete secret" not in source


    def test_activate_is_release_tag_and_exact_source_bound(self):
        source = WORKFLOW.read_text()
        assert 'activate|active-upgrade)' in source
        assert '[[ "$SOURCE_REF" =~ ^v[0-9]+\\.[0-9]+\\.[0-9]+$ ]]' in source
        assert 'test "$tag_commit" = "$sha"' in source
        assert 'test "$IMAGE_TAG" = "$SOURCE_SHA"' in source


    def test_activate_digest_is_checked_before_the_restricted_runner_is_assigned(self):
        source = WORKFLOW.read_text()
        assert "  image_contract:" in source
        assert "needs: [source, image, image_contract]" in source
        assert "needs.image_contract.result == 'success'" in source
        contract = source.split("  image_contract:", 1)[1].split("\n  deploy:", 1)[0]
        assert "runs-on: ubuntu-24.04" in contract
        assert "BUILT_IMAGE_DIGEST: ${{ needs.image.outputs.image_digest }}" in contract
        assert 'test "$BUILT_IMAGE_DIGEST" = "$EXPECTED_IMAGE_DIGEST" || {' in contract
        assert "provi-lab-mgmt-deploy" not in contract
        assert source.index("  image_contract:") < source.index("      group: provi-lab-mgmt-deploy")


    def test_active_upgrade_runs_read_only_plan_before_apply(self):
        source = WORKFLOW.read_text()
        plan = "upgrade-active-lab-config.sh --plan"
        apply = "upgrade-active-lab-config.sh --apply"
        assert plan in source
        assert apply in source
        assert source.index(plan) < source.index(apply)
