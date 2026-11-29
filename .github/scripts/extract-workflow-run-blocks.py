#!/usr/bin/env python3
"""Extract bash-compatible GitHub Actions ``run`` scripts without PyYAML.

The repository intentionally keeps some large inline safety scripts in the
workflow so the workflow contract tests can bind the exact deploy boundary.
actionlint's ShellCheck bridge can deadlock on those large blocks, while
ShellCheck itself completes normally.  This narrow parser extracts only
step-level ``run`` scalars and fails closed on unsupported YAML scalar forms.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys


STEP_START = re.compile(r"^ {6}-(?: (.*))?$")
STEP_START_KEY = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*):(?: (.*))?$")
STEP_KEY = re.compile(r"^ {8}([A-Za-z][A-Za-z0-9_-]*):(?: (.*))?$")
BLOCK_HEADER = re.compile(r"^[|][+-]?$")
EXPRESSION = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)
ACTIONLINT_SHELLCHECK_PREFIX = "set -eo pipefail\n"


def decode_inline_scalar(value: str, source: Path, line_number: int) -> str:
    if not value:
        raise ValueError(f"{source}:{line_number}: empty inline run scalar")
    if value.startswith("'"):
        if len(value) < 2 or not value.endswith("'"):
            raise ValueError(f"{source}:{line_number}: malformed single-quoted run scalar")
        return value[1:-1].replace("''", "'")
    if value.startswith('"'):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"{source}:{line_number}: unsupported double-quoted run scalar: {error}"
            ) from error
        if not isinstance(decoded, str):
            raise ValueError(f"{source}:{line_number}: run scalar is not a string")
        return decoded
    if value.startswith((">", "&", "*", "!", "[", "{", "?")):
        raise ValueError(f"{source}:{line_number}: unsupported run scalar form")
    return value


def neutralize_expressions(script: str) -> str:
    def replace(match: re.Match[str]) -> str:
        return "".join("\n" if char == "\n" else "_" for char in match.group(0))

    return EXPRESSION.sub(replace, script)


def step_chunks(lines: list[str]) -> list[tuple[int, list[str]]]:
    starts = [index for index, line in enumerate(lines) if STEP_START.match(line)]
    chunks: list[tuple[int, list[str]]] = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        chunks.append((start, lines[start:end]))
    return chunks


def extract_step_run(source: Path, start: int, chunk: list[str]) -> str | None:
    shell = "bash"
    run_index: int | None = None
    run_value: str | None = None
    for index, line in enumerate(chunk):
        stripped_line = line.rstrip("\n")
        if index == 0:
            step_start = STEP_START.fullmatch(stripped_line)
            assert step_start is not None
            first_entry = step_start.group(1) or ""
            if not first_entry:
                continue
            match = STEP_START_KEY.fullmatch(first_entry)
            if not match:
                raise ValueError(
                    f"{source}:{start + 1}: unsupported step scalar form"
                )
        else:
            match = STEP_KEY.fullmatch(stripped_line)
        if not match:
            continue
        key, value = match.groups()
        if key == "shell":
            shell_words = (value or "").strip().split()
            if not shell_words:
                raise ValueError(f"{source}:{start + index + 1}: empty shell scalar")
            shell = shell_words[0]
            if "${{" in shell:
                raise ValueError(
                    f"{source}:{start + index + 1}: dynamic shell scalar is unsupported"
                )
        elif key == "run":
            if run_index is not None:
                raise ValueError(f"{source}:{start + index + 1}: duplicate run key")
            run_index = index
            run_value = (value or "").strip()

    if run_index is None:
        return None
    if shell not in {"bash", "sh"}:
        return None
    assert run_value is not None
    if not BLOCK_HEADER.fullmatch(run_value):
        return decode_inline_scalar(run_value, source, start + run_index + 1) + "\n"

    content: list[str] = []
    for offset, line in enumerate(chunk[run_index + 1 :], start=run_index + 1):
        if line.strip() == "":
            content.append("\n")
            continue
        indentation = len(line) - len(line.lstrip(" "))
        if indentation <= 8:
            break
        if indentation < 10:
            raise ValueError(
                f"{source}:{start + offset + 1}: invalid run block indentation"
            )
        content.append(line[10:])
    if not content or not "".join(content).strip():
        raise ValueError(f"{source}:{start + run_index + 1}: empty run block")
    return "".join(content)


def safe_name(path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", path.name)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("workflows", nargs="+", type=Path)
    arguments = parser.parse_args()

    output_dir = arguments.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    if output_dir.is_symlink() or not output_dir.is_dir():
        raise ValueError(f"unsafe output directory: {output_dir}")
    if any(output_dir.iterdir()):
        raise ValueError(f"output directory is not empty: {output_dir}")

    extracted = 0
    for workflow in arguments.workflows:
        if workflow.is_symlink() or not workflow.is_file():
            raise ValueError(f"unsafe workflow input: {workflow}")
        lines = workflow.read_text(encoding="utf-8").splitlines(keepends=True)
        for step_number, (start, chunk) in enumerate(step_chunks(lines), start=1):
            script = extract_step_run(workflow, start, chunk)
            if script is None:
                continue
            extracted += 1
            destination = output_dir / (
                f"{safe_name(workflow)}-step-{step_number:03d}-run.sh"
            )
            destination.write_text(
                ACTIONLINT_SHELLCHECK_PREFIX + neutralize_expressions(script),
                encoding="utf-8",
            )

    if extracted == 0:
        raise ValueError("no bash-compatible run scripts were extracted")
    print(f"extracted_bash_run_script_count={extracted}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as error:
        print(f"extract-workflow-run-blocks: {error}", file=sys.stderr)
        raise SystemExit(1)
