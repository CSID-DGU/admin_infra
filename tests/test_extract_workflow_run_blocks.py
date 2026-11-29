from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
EXTRACTOR = ROOT / ".github" / "scripts" / "extract-workflow-run-blocks.rb"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


class WorkflowRunBlockExtractorTests(unittest.TestCase):
    def run_extractor(self, workflow_sources, output_dir=None, repeated_inputs=()):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        workflows = []
        for name, source in workflow_sources.items():
            workflow = directory / name
            workflow.write_text(source, encoding="utf-8")
            workflows.append(workflow)
        destination = output_dir or directory / "scripts"
        completed = subprocess.run(
            [
                "ruby",
                str(EXTRACTOR),
                "--output-dir",
                str(destination),
                *(str(workflow) for workflow in workflows),
                *(str(directory / name) for name in repeated_inputs),
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        return completed, destination

    def test_variable_indentation_quoted_keys_and_scalars_are_extracted(self):
        completed, destination = self.run_extractor(
            {
                "workflow.yaml": """defaults:
    run:
      shell: sh
jobs:
    test:
        runs-on: ubuntu-24.04
        steps:
        - name: literal with quoted run key
          'run': |
            value=\"${{ github.sha }}\"
            echo \"$value\"
        - name: folded with quoted shell key
          \"shell\": bash
          \"run\": >
            echo folded
            true
        - run: echo plain
            && echo continuation
        - name: skipped static non-shell
          shell: python
          run: print('not shell')
"""
            }
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        scripts = sorted(destination.glob("*.sh"))
        self.assertEqual(len(scripts), 3)
        bash_scripts = [script for script in scripts if script.name.endswith("--bash.sh")]
        sh_scripts = [script for script in scripts if script.name.endswith("--sh.sh")]
        self.assertEqual(len(bash_scripts), 1)
        self.assertEqual(len(sh_scripts), 2)
        self.assertTrue(bash_scripts[0].read_text().startswith("set -eo pipefail\n"))
        self.assertTrue(all(script.read_text().startswith("set -e\n") for script in sh_scripts))
        combined = "\n".join(script.read_text() for script in scripts)
        self.assertNotIn("${{", combined)
        self.assertRegex(combined, r'value="_+"')
        self.assertIn("echo plain && echo continuation", combined)

    def test_flow_style_step_is_extracted(self):
        completed, destination = self.run_extractor(
            {
                "flow.yaml": """jobs:
  test:
    runs-on: ubuntu-24.04
    steps: [{name: flow, shell: sh, run: 'echo flow'}]
"""
            }
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        scripts = list(destination.glob("*--sh.sh"))
        self.assertEqual(len(scripts), 1)
        self.assertIn("echo flow", scripts[0].read_text())

    def test_multiline_expression_neutralization_matches_actionlint(self):
        completed, destination = self.run_extractor(
            {
                "multiline-expression.yaml": """jobs:
  test:
    runs-on: ubuntu-24.04
    steps:
      - run: |
          printf '%s\\n' "${{
            github.ref
          }}"
"""
            }
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        scripts = list(destination.glob("*--bash.sh"))
        self.assertEqual(len(scripts), 1)
        extracted = scripts[0].read_text()
        self.assertNotIn("${{", extracted)
        self.assertNotIn("github.ref", extracted)
        self.assertEqual(extracted.count("\n"), 3)
        self.assertRegex(extracted, r'printf .+ "_+"')

    def test_job_default_overrides_workflow_default_and_windows_is_skipped(self):
        completed, destination = self.run_extractor(
            {
                "defaults.yaml": """defaults:
  run:
    shell: sh
jobs:
  inherited-sh:
    runs-on: ubuntu-24.04
    steps:
      - run: echo sh
  overridden-bash:
    runs-on: ubuntu-24.04
    defaults:
      run:
        shell: bash --noprofile --norc -eo pipefail {0}
    steps:
      - run: echo bash
""",
                "windows.yaml": """jobs:
  windows-default:
    runs-on: windows-2025
    steps:
      - run: Write-Output skipped
"""
            }
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        scripts = sorted(destination.glob("*.sh"))
        self.assertEqual(len(scripts), 2)
        self.assertEqual(sum(script.name.endswith("--bash.sh") for script in scripts), 1)
        self.assertEqual(sum(script.name.endswith("--sh.sh") for script in scripts), 1)

    def test_dynamic_inherited_shell_fails_and_other_workflow_cannot_mask_it(self):
        completed, destination = self.run_extractor(
            {
                "safe.yaml": """jobs:
  safe:
    runs-on: ubuntu-24.04
    steps:
      - run: echo safe
""",
                "unsafe.yaml": """defaults:
  run:
    shell: ${{ matrix.shell }}
jobs:
  unsafe:
    runs-on: ubuntu-24.04
    steps:
      - run: echo must-not-be-masked
""",
            }
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("cannot be dynamic", completed.stderr)
        self.assertTrue(destination.exists())
        self.assertEqual(list(destination.iterdir()), [])

    def test_safe_name_collision_uses_distinct_no_clobber_destinations(self):
        source = """jobs:
  test:
    runs-on: ubuntu-24.04
    steps:
      - run: echo safe
"""
        completed, destination = self.run_extractor(
            {"foo@bar.yml": source, "foo_bar.yml": source}
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        scripts = sorted(destination.glob("*.sh"))
        self.assertEqual(len(scripts), 2)
        self.assertNotEqual(scripts[0].name, scripts[1].name)

    def test_duplicate_input_cannot_clobber_an_output(self):
        source = """jobs:
  test:
    runs-on: ubuntu-24.04
    steps:
      - run: echo safe
"""
        completed, destination = self.run_extractor(
            {"duplicate.yml": source}, repeated_inputs=("duplicate.yml",)
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("output destination collision", completed.stderr)
        self.assertEqual(list(destination.iterdir()), [])

    def test_duplicate_mapping_key_is_rejected(self):
        completed, _ = self.run_extractor(
            {
                "duplicate.yaml": """jobs:
  test:
    runs-on: ubuntu-24.04
    steps:
      - run: echo first
        'run': echo second
"""
            }
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("duplicate mapping key", completed.stderr)

    def test_yaml_11_boolean_like_job_ids_remain_distinct(self):
        completed, destination = self.run_extractor(
            {
                "boolean-like-keys.yaml": """jobs:
  yes: {runs-on: ubuntu-24.04, steps: [{run: echo yes}]}
  true: {runs-on: ubuntu-24.04, steps: [{run: echo true}]}
  on: {runs-on: ubuntu-24.04, steps: [{run: echo on}]}
  off: {runs-on: ubuntu-24.04, steps: [{run: echo off}]}
  no: {runs-on: ubuntu-24.04, steps: [{run: echo no}]}
  false: {runs-on: ubuntu-24.04, steps: [{run: echo false}]}
"""
            }
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        scripts = sorted(destination.glob("*--bash.sh"))
        self.assertEqual(len(scripts), 6)
        combined = "\n".join(script.read_text() for script in scripts)
        for job_id in ("yes", "true", "on", "off", "no", "false"):
            self.assertIn(f"echo {job_id}", combined)

    def test_yaml_alias_is_rejected(self):
        completed, _ = self.run_extractor(
            {
                "alias.yaml": """jobs:
  test:
    runs-on: ubuntu-24.04
    steps:
      - &shared
        run: echo first
      - *shared
"""
            }
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("YAML aliases are unsupported", completed.stderr)

    def test_empty_shell_scalar_is_rejected_without_traceback(self):
        completed, _ = self.run_extractor(
            {
                "empty.yaml": """jobs:
  test:
    runs-on: ubuntu-24.04
    steps:
      - shell:
        run: echo unreachable
"""
            }
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("shell must not be empty", completed.stderr)
        self.assertNotIn("Traceback", completed.stderr)

    def test_missing_jobs_is_rejected_without_backtrace(self):
        completed, _ = self.run_extractor(
            {"missing-jobs.yaml": "name: missing jobs\n"}
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("jobs is required", completed.stderr)
        self.assertNotIn("Traceback", completed.stderr)

    def test_ci_dispatches_shellcheck_by_extracted_dialect(self):
        source = CI_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("*--bash.sh) dialect='bash' ;;", source)
        self.assertIn("*--sh.sh) dialect='sh' ;;", source)
        self.assertIn('--shell "$dialect"', source)

    def test_nonempty_output_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "scripts"
            destination.mkdir()
            (destination / "unexpected").write_text("occupied", encoding="utf-8")
            completed, _ = self.run_extractor(
                {
                    "workflow.yaml": """jobs:
  test:
    runs-on: ubuntu-24.04
    steps:
      - run: echo safe
"""
                },
                destination,
            )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("output directory is not empty", completed.stderr)

    def test_all_repository_workflows_extract_to_valid_dialect_shell(self):
        workflows = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
        self.assertTrue(workflows)
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "scripts"
            completed = subprocess.run(
                [
                    "ruby",
                    str(EXTRACTOR),
                    "--output-dir",
                    str(destination),
                    *(str(workflow) for workflow in workflows),
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            scripts = sorted(destination.glob("*.sh"))
            self.assertGreater(len(scripts), 0)
            self.assertGreater(max(script.stat().st_size for script in scripts), 65536)
            for script in scripts:
                if script.name.endswith("--bash.sh"):
                    dialect = "bash"
                elif script.name.endswith("--sh.sh"):
                    dialect = "sh"
                else:
                    self.fail(f"missing shell dialect suffix: {script}")
                syntax = subprocess.run(
                    [dialect, "-n", str(script)],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                self.assertEqual(syntax.returncode, 0, f"{script}: {syntax.stderr}")


if __name__ == "__main__":
    unittest.main()
