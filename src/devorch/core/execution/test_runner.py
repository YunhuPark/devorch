"""Runs an allowlisted test command inside a worktree.

NOT a sandbox: the process still has the user's network and filesystem access.
What it does guarantee: no shell, allowlist check, timeout (process group
killed), output cap, and API keys / tokens stripped from the environment.
A Docker sandbox is a later phase.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from devorch.core.execution.winjob import Job
from devorch.security.command_policy import check_command, split_command

OUTPUT_TAIL_CHARS = 4000
_NPM_PLACEHOLDER = "no test specified"  # what `npm init` writes; it always fails
_SKIP_DIRS = {".git", ".devorch", ".venv", "venv", "node_modules", "dist", "build", "__pycache__"}
_POSIX_KILL_ROUNDS = 3
_POSIX_KILL_GAP_S = 0.01
_SENSITIVE_ENV = re.compile(r"(?i)(api[_-]?key|secret|token|password|passwd|credential|authorization)")


@dataclass
class TestResult:
    __test__ = False  # not a pytest class

    ok: bool
    command: str
    exit_code: int | None
    output_tail: str
    reason: str = ""

    def summary(self) -> str:
        if self.reason:
            return self.reason
        return f"`{self.command}` exit={self.exit_code}"


def npm_scripts(root: Path) -> dict[str, str]:
    """``scripts`` of package.json ({} if there is none or it is not valid)."""
    try:
        data = json.loads((Path(root) / "package.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return {k: v for k, v in scripts.items() if isinstance(v, str)} if isinstance(scripts, dict) else {}


def _files(folder: Path, suffixes: tuple[str, ...]) -> Iterator[Path]:
    for base, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        yield from (Path(base) / n for n in names if n.endswith(suffixes))


def _has_file(folder: Path, suffixes: tuple[str, ...]) -> bool:
    return next(_files(folder, suffixes), None) is not None


def _pytest_command(root: Path) -> str:
    """``pytest`` does not put the project folder on the import path, ``python -m pytest`` does. A project whose modules sit in the root and whose tests
    sit in ``tests/`` needs that, unless it says so itself (a root conftest.py, or a ``pythonpath`` setting)."""
    if (root / "conftest.py").exists() or not (root / "tests").is_dir() or shutil.which("python") is None:
        return "pytest"
    modules = [p for p in root.glob("*.py") if p.name != "setup.py" and not p.name.startswith("test_") and not p.name.endswith("_test.py")]
    settings = (root / n for n in ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"))
    if not modules or any("pythonpath" in p.read_text(encoding="utf-8", errors="ignore") for p in settings if p.is_file()):
        return "pytest"
    return "python -m pytest"


def _uses_node_test(root: Path) -> bool:
    for folder in ("tests", "test"):
        for p in _files(root / folder, (".test.js", ".test.mjs", ".test.cjs")):
            if re.search(r"""["']node:test["']""", p.read_text(encoding="utf-8", errors="ignore")):
                return True
    return False


def detect_test_command(root: Path) -> str | None:
    """Best guess, or None. A wrong guess is worse than none: it fails every change while ``devorch doctor`` says OK."""
    root = Path(root)
    scripts = npm_scripts(root)
    if _NPM_PLACEHOLDER not in scripts.get("test", _NPM_PLACEHOLDER):
        return "npm test"
    if "test:unit" in scripts:  # the only other name we trust: test:e2e and friends may need browsers, servers or keys
        return "npm run test:unit"
    if (
        (root / "pytest.ini").exists()
        or (root / "conftest.py").exists()
        or any(root.glob("test_*.py"))
        or any(root.glob("*_test.py"))
        or _has_file(root / "tests", (".py",))  # a tests/ folder of .js files is not a pytest project
    ):
        return _pytest_command(root)
    if (root / "pyproject.toml").exists() and "pytest" in (root / "pyproject.toml").read_text(encoding="utf-8", errors="ignore"):
        return _pytest_command(root)
    if _uses_node_test(root):
        return "node --test"
    if (root / "pom.xml").exists():
        return "mvn test"
    if (root / "gradlew").exists():
        return "./gradlew test"
    if (root / "build.gradle").exists() or (root / "build.gradle.kts").exists():
        return "gradle test"
    return None


def safe_env(extra_blocked: set[str] | None = None) -> dict[str, str]:
    blocked = extra_blocked or set()
    return {k: v for k, v in os.environ.items() if k not in blocked and not _SENSITIVE_ENV.search(k)}


def resolve_executable(name: str, cwd: Path, env: Mapping[str, str], windows: bool | None = None) -> str | None:
    """Full path of the program to run, or None if it can't be found.

    POSIX: returned unchanged (exec resolves PATH). Windows: CreateProcess only auto-appends ``.exe``, so ``npm``/``mvn``/``gradle``
    (``.cmd``/``.bat`` launchers) were never found and every JS/Java test run failed. The search honours PATHEXT, skips the
    current directory and any relative PATH entry (a ``npm.cmd`` the AI wrote into the worktree must never win), and a relative
    ``./gradlew`` may only resolve inside ``cwd``. Argument injection into the batch file is blocked by ``check_command``.
    """
    win = (os.name == "nt") if windows is None else windows
    if not win:
        return name
    exts = [e for e in (env.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";") if e]
    suffix_ok = Path(name).suffix.upper() in {e.upper() for e in exts}
    candidates = ([name] if suffix_ok else []) + [name + e for e in exts]
    p_name = Path(name)
    if p_name.is_absolute():
        return next((str(Path(c)) for c in candidates if Path(c).is_file()), None)
    if "/" in name or "\\" in name:
        root = Path(cwd).resolve()
        for c in candidates:
            p = (root / c).resolve()
            if p.is_file() and root in p.parents:
                return str(p)
        return None
    for entry in (env.get("PATH") or env.get("Path") or "").split(os.pathsep):
        if not entry or not Path(entry).is_absolute():
            continue
        for c in candidates:
            p = Path(entry) / c
            if p.is_file():
                return str(p)
    return None


def _new_group_kwargs() -> dict:
    """Put the test process in its own group/session so a timeout can take its children down too."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


async def _kill_tree(proc: asyncio.subprocess.Process, job: Job | None = None) -> None:
    """Kill the process and its descendants (best effort; the process itself is always killed)."""
    if os.name == "nt":
        if job is not None:
            job.terminate()  # atomic: also catches processes created while a tree walk would be running
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(proc.pid), "/T", "/F",
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=10)
        except (OSError, asyncio.TimeoutError):
            pass
        try:
            proc.kill()  # taskkill missing/failed, or only the child tree was left
        except ProcessLookupError:
            pass
        return
    # One killpg can miss a process that is mid-fork at that instant (seen on macOS CI with a test that keeps forking), so send it again
    # shortly after. NOT airtight: asyncio reaps the leader right after the kill (measured on Linux), so once the group is empty its id
    # is free. We stop at the first "no such group" and keep the window tiny (<= ~20 ms) because the only thing a repeat could hit
    # wrongly is an unrelated process that was handed exactly this pid and became a group leader within those milliseconds — pids are
    # allocated cyclically, so that needs the whole pid space to wrap in that time (not seen, not measured on macOS).
    for attempt in range(_POSIX_KILL_ROUNDS):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            return
        if attempt < _POSIX_KILL_ROUNDS - 1:
            await asyncio.sleep(_POSIX_KILL_GAP_S)


async def run_tests(
    command: str,
    cwd: Path,
    allowed: list[str],
    timeout_s: float,
    extra_blocked_env: set[str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> TestResult:
    ok, why = check_command(command, allowed)
    if not ok:
        return TestResult(False, command, None, "", f"테스트 명령이 정책에 의해 거부됨: {why}")

    argv = split_command(command)
    env = safe_env(extra_blocked_env)
    env.update(extra_env or {})  # project.test_env: explicit dummy values, added AFTER the key-looking host variables were stripped
    exe = resolve_executable(argv[0], Path(cwd), env)
    if exe is None:
        return TestResult(False, command, None, "", f"실행 파일을 찾을 수 없음: {argv[0]}")
    argv[0] = exe
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **_new_group_kwargs(),
        )
    except FileNotFoundError:
        return TestResult(False, command, None, "", f"실행 파일을 찾을 수 없음: {argv[0]}")
    except OSError as e:  # e.g. PermissionError — the tests did not run, which must never read as "passed"
        return TestResult(False, command, None, "", f"테스트 명령을 실행하지 못함: {e}")

    job = Job.attach(proc.pid)  # None off Windows or if it fails: _kill_tree then falls back to taskkill
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:
        await _kill_tree(proc, job)
        await proc.wait()
        return TestResult(False, command, None, "", f"테스트가 {timeout_s:.0f}초 내에 끝나지 않아 중단됨")
    except asyncio.CancelledError:
        await _kill_tree(proc, job)
        await proc.wait()
        raise
    finally:
        if job is not None:
            job.close()  # also ends background processes the tests left running

    text = out.decode("utf-8", errors="replace")
    return TestResult(proc.returncode == 0, command, proc.returncode, text[-OUTPUT_TAIL_CHARS:])
