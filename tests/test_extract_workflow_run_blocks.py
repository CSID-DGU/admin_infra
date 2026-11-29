from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
EXTRACTOR = ROOT / ".github" / "scripts" / "extract-workflow-run-blocks.py"


class WorkflowRunBlockExtractorTests(unittest.TestCase):
    def run_extractor(self, workflow_source, output_dir=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        workflow = directory / "workflow.yaml"
        workflow.write_text(workflow_source, encoding="utf-8")
        destination = output_dir or directory / "scripts"
        completed = subprocess.run(
            [
                "python3",
                str(EXTRACTOR),
                "--output-dir",
                str(destination),
                str(workflow),
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        return completed, destination

    def test_extracts_supported_bash_and_sh_scalars_and_skips_other_shells(self):
        completed, destination = self.run_extractor(
            """jobs:
  test:
    steps:
      - name: literal
        shell: bash
        run: |
          set -euo pipefail
          value=\"${{ github.sha }}\"
          echo \"$value\"
      - name: quoted
        shell: sh
        run: 'echo ''single quoted'''
      - name: double quoted
        run: \"echo double\\ntrue\"
      - run: echo plain
      - name: skipped
        shell: python
        run: print('not shell')
"""
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        scripts = sorted(destination.glob("*-run.sh"))
        self.assertEqual(len(scripts), 4)
        self.assertTrue(
            all(
                script.read_text(encoding="utf-8").startswith("set -eo pipefail\n")
                for script in scripts
            )
        )
        combined = "\n".join(script.read_text(encoding="utf-8") for script in scripts)
        self.assertNotIn("${{", combined)
        self.assertRegex(combined, r'value="_+"')
        self.assertIn("echo 'single quoted'", combined)
        for script in scripts:
            syntax = subprocess.run(
                ["bash", "-n", str(script)],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(syntax.returncode, 0, syntax.stderr)

    def test_rejects_unsupported_folded_run_scalar(self):
        completed, _ = self.run_extractor(
            """jobs:
  test:
    steps:
      - name: folded
        shell: bash
        run: >
          echo unsafe ambiguity
"""
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("unsupported run scalar form", completed.stderr)

    def test_rejects_empty_shell_scalar_without_traceback(self):
        completed, _ = self.run_extractor(
            """jobs:
  test:
    steps:
      - name: empty shell
        shell:
        run: echo unreachable
"""
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("empty shell scalar", completed.stderr)
        self.assertNotIn("Traceback", completed.stderr)

    def test_rejects_dynamic_shell_scalar(self):
        completed, _ = self.run_extractor(
            """jobs:
  test:
    steps:
      - name: dynamic shell
        shell: ${{ matrix.shell }}
        run: echo ambiguous
"""
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("dynamic shell scalar is unsupported", completed.stderr)

    def test_rejects_duplicate_run_key(self):
        completed, _ = self.run_extractor(
            """jobs:
  test:
    steps:
      - name: duplicate
        run: echo first
        run: echo second
"""
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("duplicate run key", completed.stderr)

    def test_rejects_nonempty_output_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "scripts"
            destination.mkdir()
            (destination / "unexpected").write_text("occupied", encoding="utf-8")
            completed, _ = self.run_extractor(
                """jobs:
  test:
    steps:
      - run: echo safe
""",
                destination,
            )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("output directory is not empty", completed.stderr)

    def test_all_repository_workflows_extract_to_valid_shell(self):
        workflows = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
        self.assertTrue(workflows)
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "scripts"
            completed = subprocess.run(
                [
                    "python3",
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
            scripts = sorted(destination.glob("*-run.sh"))
            self.assertGreater(len(scripts), 0)
            self.assertGreater(max(script.stat().st_size for script in scripts), 65536)
            for script in scripts:
                syntax = subprocess.run(
                    ["bash", "-n", str(script)],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                self.assertEqual(syntax.returncode, 0, f"{script}: {syntax.stderr}")


if __name__ == "__main__":
    unittest.main()
