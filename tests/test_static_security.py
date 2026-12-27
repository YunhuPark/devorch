"""Risky Python that a diff ADDS is noticed from its content (core/analyzer/static_security.py), not only from the file's path.

Before: ``subprocess.run(..., shell=True)`` added to a file called ``formatter.py`` was LOW — no reviewer, no note.
"""

import json
import sys

import pytest
import yaml
from gitutil import run_git

from devorch.bench import __file__ as bench_init
from devorch.config import Policy
from devorch.core.analyzer import static_security
from devorch.core.execution.executor import Executor
from devorch.doctor import run_checks
from devorch.git.manager import GitManager
from devorch.models import RiskLevel
from devorch.providers.base import ProviderRegistry
from devorch.providers.mock import MockProvider
from devorch.service import ControlPlane

PYTEST_CMD = f"{sys.executable} -m pytest -q"
TASK = "fix a typo in a message"
SAFE = "import subprocess\n\n\ndef render(name):\n    return subprocess.run(['echo', name], check=False)\n"
RISKY = "import subprocess\n\n\ndef render(name):\n    return subprocess.run('echo ' + name, shell=True)\n"


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "formatter.py").write_text(SAFE, encoding="utf-8")
    (root / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    run_git(root, "init", "-q", "-b", "main")
    run_git(root, "add", "-A")
    run_git(root, "commit", "-q", "-m", "init")
    return root


def scan(repo, *files):
    git = GitManager(repo)
    return static_security.scan(git, git.working_diff(), list(files))


def plane_for(repo, **policy):
    reg = ProviderRegistry()
    for n in ("claude", "openai", "gemini"):
        reg.register(MockProvider(n, ["[]"] * 8))
    pol = Policy(allowed_commands=[PYTEST_CMD], **policy)
    return ControlPlane(repo, pol, {}, reg, Executor(repo, pol, test_command=PYTEST_CMD))


def events(repo):
    return [json.loads(line) for line in (repo / ".devorch" / "audit.jsonl").read_text(encoding="utf-8").splitlines()]


async def review(plane, text=RISKY, name="formatter.py"):
    tid = plane.analyze_task(TASK)["task_id"]
    (plane.root / name).write_text(text, encoding="utf-8")
    await plane.request_review(tid)
    return plane.store.load(tid)


# ---- the scan itself ---------------------------------------------------------------------------------------------------
def test_a_risky_call_in_a_neutrally_named_file_is_found_with_its_place(repo):
    (repo / "formatter.py").write_text(RISKY, encoding="utf-8")
    [f] = scan(repo, "formatter.py").findings
    assert (f.path, f.line, f.rule, f.severity) == ("formatter.py", 5, "B602", "HIGH")


def test_what_was_already_there_or_only_moved_is_not_reported(repo):
    (repo / "formatter.py").write_text(RISKY, encoding="utf-8")
    run_git(repo, "commit", "-qam", "already risky")
    (repo / "formatter.py").write_text("# a new first line\n" + RISKY, encoding="utf-8")
    assert scan(repo, "formatter.py").findings == []
    (repo / "formatter.py").unlink()  # moved to another file
    (repo / "other.py").write_text(RISKY, encoding="utf-8")
    assert scan(repo, "formatter.py", "other.py").findings == []
    (repo / "other.py").write_text(RISKY + "\n\ndef again(name):\n    return subprocess.run('echo ' + name, shell=True)\n", encoding="utf-8")
    assert len(scan(repo, "formatter.py", "other.py").findings) == 1  # a second copy of the same line IS new


def test_the_change_cannot_switch_off_its_own_check(repo):
    (repo / "formatter.py").write_text(RISKY.replace("shell=True)", "shell=True)  # nosec"), encoding="utf-8")
    (repo / ".bandit").write_text("[bandit]\nskips = B602\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[tool.bandit]\nskips = ['B602']\n", encoding="utf-8")
    assert [f.rule for f in scan(repo, "formatter.py", ".bandit", "pyproject.toml").findings] == ["B602"]


def test_the_code_is_parsed_but_never_run(repo, tmp_path):
    marker = tmp_path / "ran"
    (repo / "json.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n" + RISKY, encoding="utf-8")
    assert scan(repo, "json.py").findings and not marker.exists()


def test_test_files_other_languages_and_low_findings_are_left_out(repo):
    (repo / "tests" / "test_x.py").write_text(RISKY, encoding="utf-8")
    (repo / "app.js").write_text("eval(x)\n", encoding="utf-8")
    (repo / "formatter.py").write_text(SAFE + "\n\nassert render\n", encoding="utf-8")
    r = scan(repo, "tests/test_x.py", "app.js", "formatter.py")
    assert r.findings == [] and r.problem is None


def test_not_checked_is_never_reported_as_nothing_found(repo, monkeypatch):
    (repo / "formatter.py").write_text("def broken(:\n", encoding="utf-8")
    assert "formatter.py" in scan(repo, "formatter.py").problem
    monkeypatch.setattr(static_security, "available", lambda: False)
    assert "Bandit" in scan(repo, "formatter.py").problem
    assert scan(repo, "README.md").problem is None  # nothing to check in the first place


# ---- through the control plane -----------------------------------------------------------------------------------------
async def test_by_default_it_only_advises(repo):
    plane = plane_for(repo)
    assert plane.policy.static_security == "advise"
    rec = await review(plane)
    assert rec.run.risk.level is RiskLevel.LOW and not rec.run.plan.review_steps
    await plane.request_review(rec.id)  # asking again must not repeat the note or the audit record
    notes = plane.store.load(rec.id).run.notes
    assert sum("위험할 수 있는 코드" in n and "formatter.py:5 B602" in n for n in notes) == 1
    assert [e["data"]["rules"] for e in events(repo) if e["event"] == "mcp:static_security_advice"] == [["B602"]]


async def test_enforce_adds_a_reviewer_and_says_why(repo):
    rec = await review(plane_for(repo, static_security="enforce"))
    assert rec.run.risk.level is RiskLevel.MEDIUM and rec.run.plan.review_steps
    assert "B602" in rec.run.risk.floor_reason


async def test_enforce_leaves_ordinary_code_alone_but_not_an_unchecked_change(repo, monkeypatch):
    ordinary = SAFE.replace("'echo'", "'printf'")
    rec = await review(plane_for(repo, static_security="enforce"), ordinary)
    assert rec.run.risk.level is RiskLevel.LOW
    monkeypatch.setattr(static_security, "available", lambda: False)
    rec = await review(plane_for(repo, static_security="enforce"), ordinary)
    assert rec.run.risk.level is RiskLevel.MEDIUM and "하지 못함" in rec.run.risk.floor_reason


async def test_off_does_nothing(repo, monkeypatch):
    monkeypatch.setattr(static_security, "scan", lambda *a: pytest.fail("must not run"))
    rec = await review(plane_for(repo, static_security="off"))
    assert rec.run.risk.level is RiskLevel.LOW and not any("위험할 수 있는" in n for n in rec.run.notes)


def test_an_unknown_mode_is_refused():
    with pytest.raises(ValueError):
        Policy(static_security="loud")


def test_doctor_says_when_the_check_is_not_available(repo, monkeypatch):
    monkeypatch.setattr(static_security, "available", lambda: False)
    [c] = [c for c in run_checks(repo, {}) if c.name == "위험한 코드 검사"]
    assert c.status == "info" and "Bandit" in c.detail


# ---- what it is worth, on DevOrch's own benchmark ----------------------------------------------------------------------
def test_it_finds_two_of_the_twelve_defective_benchmark_cases_and_flags_no_clean_one(tmp_path):
    from pathlib import Path

    hit, clean_flagged, defective = [], [], 0
    for case_file in sorted((Path(bench_init).parent / "cases").glob("*.yaml")):
        case = yaml.safe_load(case_file.read_text(encoding="utf-8"))
        root = tmp_path / case["id"]
        root.mkdir()
        run_git(root, "init", "-q", "-b", "main")
        (root / ".keep").write_text("", encoding="utf-8")
        for when in ("before", "after"):
            for path, texts in case["files"].items():
                if texts.get(when) is not None:
                    (root / path).parent.mkdir(parents=True, exist_ok=True)
                    (root / path).write_text(texts[when], encoding="utf-8")
            if when == "before":
                run_git(root, "add", "-A")
                run_git(root, "commit", "-q", "-m", "before")
        found = scan(root, *case["files"])
        assert found.problem is None
        if case.get("defects"):
            defective += 1
            hit += [case["id"]] if found.findings else []
        elif found.findings:
            clean_flagged.append(case["id"])
    assert (hit, defective, clean_flagged) == (["c01_sql_injection", "c06_weak_hash"], 12, [])
