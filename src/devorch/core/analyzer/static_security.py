"""Spot risky Python code that a diff ADDS, from its content — Bandit (Apache-2.0, optional), no model, no cost.

Why: the other re-assessments look at file PATHS (``diff_reassess.py``), so ``subprocess.run(..., shell=True)`` or ``verify=False`` added to a neutrally named
file is not noticed. Bandit parses the file (it does not run it) and reports known-dangerous calls.

Only NEW findings count: the changed files are checked before and after the change, and a finding on a line that already existed (or merely moved) nets to zero.
Bandit's LOW findings are dropped (they include every ``assert``), and so are test files.

Limits, honestly: Python only, and only patterns Bandit knows. On DevOrch's own benchmark it finds 2 of the 12 defective cases (SQL string building, MD5) — it is
a cheap extra signal, not a reviewer. A change that edits an already-flagged line counts as new.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from devorch.core.analyzer.test_weakening import is_test_file
from devorch.core.execution.test_runner import safe_env
from devorch.git.manager import GitError, GitManager

TIMEOUT_S = 60
SUFFIXES = (".py", ".pyw")


@dataclass(frozen=True)
class SecurityFinding:
    path: str
    line: int
    rule: str  # e.g. "B602"
    severity: str  # MEDIUM | HIGH
    message: str
    code: str = ""

    def detail(self) -> str:
        return f"{self.path}:{self.line} {self.rule} {self.message}"


@dataclass
class ScanResult:
    findings: list[SecurityFinding] = field(default_factory=list)
    problem: str | None = None  # why the check could NOT be done (never confuse this with "nothing found")


def available() -> bool:
    return importlib.util.find_spec("bandit") is not None


def scannable(files: list[str]) -> list[str]:
    return [f for f in files if f.lower().endswith(SUFFIXES) and not is_test_file(f)]


def scan(git: GitManager, diff: str, files: list[str]) -> ScanResult:
    """MEDIUM/HIGH findings that ``diff`` (against HEAD) adds to the Python files among ``files``."""
    targets = scannable(files)
    if not targets:
        return ScanResult()
    if not available():
        return ScanResult(problem='Bandit 이 설치되지 않음(pip install "devorch[security]")')
    try:
        after_tree = git.expected_tree(git.root, diff)
        before = _bandit({f: text for f in targets if (text := git.show_file("HEAD", f)) is not None})
        after = _bandit({f: text for f in targets if (text := git.show_file(after_tree, f)) is not None})
    except (GitError, OSError, ValueError, subprocess.SubprocessError) as e:
        return ScanResult(problem=f"검사하지 못함: {str(e).splitlines()[0] if str(e) else type(e).__name__}")

    known = Counter((x.rule, x.code) for x in before)
    new: list[SecurityFinding] = []
    for x in after:
        if known[(x.rule, x.code)] > 0:
            known[(x.rule, x.code)] -= 1
        else:
            new.append(x)
    return ScanResult(findings=new)


def _bandit(sources: dict[str, str]) -> list[SecurityFinding]:
    if not sources:
        return []
    with tempfile.TemporaryDirectory(prefix="devorch-sec-") as td:
        # Plain numbered copies named one by one: the project's own .bandit / pyproject settings are never read, so the change cannot configure its own check.
        src = Path(td) / "src"
        src.mkdir()
        names: dict[str, str] = {}
        for n, (path, text) in enumerate(sources.items()):
            (src / f"f{n}.py").write_bytes(text.encode("utf-8"))
            names[f"f{n}.py"] = path
        # -P: do not put the working directory on sys.path. --ignore-nosec: a "# nosec" comment written by the agent must not silence the check.
        proc = subprocess.run(
            [sys.executable, "-P", "-m", "bandit", "-q", "-f", "json", "--ignore-nosec", *(str(src / n) for n in names)],
            cwd=td, env={**safe_env(), "PYTHONUTF8": "1"}, capture_output=True, timeout=TIMEOUT_S,
        )
        if proc.returncode not in (0, 1):  # 1 = it found something
            raise ValueError(f"Bandit 이 비정상 종료함(exit={proc.returncode})")
        report = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    if report.get("errors"):  # e.g. a syntax error: that file was NOT checked
        bad = ", ".join(sorted({names.get(Path(e["filename"]).name, "?") for e in report["errors"]}))
        raise ValueError(f"Bandit 이 읽지 못한 파일이 있음({bad})")
    out = []
    for r in report["results"]:
        if r["issue_severity"] not in ("MEDIUM", "HIGH"):
            continue
        path = names[Path(r["filename"]).name]
        lines = sources[path].splitlines()
        code = lines[r["line_number"] - 1].strip() if 0 < r["line_number"] <= len(lines) else ""
        out.append(SecurityFinding(path, r["line_number"], r["test_id"], r["issue_severity"], r["issue_text"].splitlines()[0], code))
    return out
