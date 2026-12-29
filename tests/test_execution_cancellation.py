"""Cancellation must stop owned work and propagate, never become a passing result."""

import asyncio
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from devorch.audit import AuditLogger
from devorch.config import Policy
from devorch.core.execution import sandbox as sb
from devorch.core.execution import test_runner as tr
from devorch.core.orchestrator.engine import WorkflowEngine
from devorch.providers.base import LLMProvider, ProviderRegistry
from devorch.providers.mock import MockProvider


class PendingProcess:
    pid = 12345
    returncode = None

    def __init__(self):
        self.started = asyncio.Event()
        self.kill = Mock()
        self.wait = AsyncMock(side_effect=self.finish)

    async def finish(self):
        self.returncode = -9
        return -9

    async def communicate(self):
        self.started.set()
        await asyncio.Event().wait()


async def cancel_started(task, started):
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await asyncio.wait_for(task, 5)
    return cancelled.value


async def test_host_cancellation_stops_tree_reaps_process_and_closes_job(tmp_path, monkeypatch):
    proc = PendingProcess()
    job = Mock()
    kill_tree = AsyncMock()
    monkeypatch.setattr(tr, "resolve_executable", lambda *args: sys.executable)
    monkeypatch.setattr(tr.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    monkeypatch.setattr(tr.Job, "attach", lambda pid: job)
    monkeypatch.setattr(tr, "_kill_tree", kill_tree)
    task = asyncio.create_task(tr.run_tests("python -m pytest", tmp_path, ["python -m pytest"], 30))
    await cancel_started(task, proc.started)
    kill_tree.assert_awaited_once_with(proc, job)
    proc.wait.assert_awaited_once()
    job.close.assert_called_once()


async def test_real_host_process_is_reaped_before_cancellation_returns(tmp_path, monkeypatch):
    script = tmp_path / "wait.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    real_create = asyncio.create_subprocess_exec
    created = asyncio.Event()
    processes = []

    async def track(*args, **kwargs):
        proc = await real_create(*args, **kwargs)
        if not processes:  # Windows cleanup also starts taskkill; track only the owned test process.
            processes.append(proc)
            monkeypatch.setattr(proc, "wait", AsyncMock(wraps=proc.wait))
            created.set()
        return proc

    monkeypatch.setattr(tr.asyncio, "create_subprocess_exec", track)
    command = f'"{sys.executable}" wait.py'
    task = asyncio.create_task(tr.run_tests(command, tmp_path, [command], 30))
    try:
        await cancel_started(task, created)
        processes[0].wait.assert_awaited()
        assert processes[0].returncode is not None
    finally:
        # The negative control must not leave a real process behind on the old implementation.
        if processes and processes[0].returncode is None:
            await tr._kill_tree(processes[0])
            await processes[0].wait()


@pytest.mark.parametrize("trigger", ["cancel", "timeout"])
async def test_docker_probe_cleans_up_its_cli_process(monkeypatch, trigger):
    proc = PendingProcess()
    monkeypatch.setattr(sb.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    if trigger == "cancel":
        await cancel_started(asyncio.create_task(sb._docker("info")), proc.started)
    else:
        assert await sb._docker("info", timeout=0.01) == (124, "timeout")
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()


@pytest.mark.parametrize("trigger", ["cancel", "timeout"])
async def test_docker_probe_handles_a_process_that_exits_just_before_kill(monkeypatch, trigger):
    proc = PendingProcess()
    proc.kill.side_effect = ProcessLookupError()
    monkeypatch.setattr(sb.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    if trigger == "cancel":
        await cancel_started(asyncio.create_task(sb._docker("info")), proc.started)
    else:
        assert await sb._docker("info", timeout=0.01) == (124, "timeout")
    proc.wait.assert_awaited_once()


@pytest.mark.parametrize("trigger", ["cancel", "timeout"])
@pytest.mark.parametrize("cleanup", ["ok", "error", "nonzero"])
async def test_container_cleanup_and_cli_reaping_even_if_removal_fails(tmp_path, monkeypatch, trigger, cleanup):
    proc = PendingProcess()
    create = AsyncMock(return_value=proc)
    remove = AsyncMock(return_value=(1, "not removed") if cleanup == "nonzero" else (0, ""))
    if cleanup == "error":
        remove.side_effect = OSError("docker unavailable during cleanup")
    monkeypatch.setattr(sb.shutil, "which", lambda name: "docker")
    monkeypatch.setattr(sb, "container_user", lambda cfg: (1000, 1000))
    monkeypatch.setattr(sb.asyncio, "create_subprocess_exec", create)
    monkeypatch.setattr(sb, "_docker", remove)
    cfg = sb.SandboxConfig(mode="docker", image="synthetic:1")
    task = asyncio.create_task(sb.run_tests_docker(
        "python -m pytest", tmp_path, ["python -m pytest"], 0.01 if trigger == "timeout" else 30, cfg
    ))
    if trigger == "cancel":
        error = await cancel_started(task, proc.started)
        if cleanup != "ok":
            assert any("정리" in note for note in error.__notes__)
    else:
        result = await task
        assert result.ok is False
        if cleanup != "ok":
            assert "정리 실패" in result.reason
    argv = create.call_args.args
    name = argv[argv.index("--name") + 1]
    remove.assert_awaited_once_with("rm", "-f", name)
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()


class MemoryAudit(AuditLogger):
    def __init__(self):
        super().__init__(None)
        self.records = []

    def log(self, *args, **kwargs):
        record = super().log(*args, **kwargs)
        self.records.append(record)
        return record


@pytest.mark.parametrize("phase", ["provider", "approval", "test"])
async def test_cancelled_workflow_records_terminal_failure_and_never_commits(tmp_path, phase):
    started = asyncio.Event()

    async def block(*args):
        started.set()
        await asyncio.Event().wait()

    class WaitingProvider(LLMProvider):
        name = "claude"

        async def generate(self, request):
            return await block()

    providers = ProviderRegistry()
    providers.register(WaitingProvider() if phase == "provider" else MockProvider("claude", ["implementation"]))
    providers.register(MockProvider("openai", ["[]"]))
    providers.register(MockProvider("gemini", ["[]"]))
    audit = MemoryAudit()
    commit = AsyncMock()
    engine = WorkflowEngine(
        tmp_path, Policy(), providers, audit=audit,
        approver=block if phase == "approval" else lambda run: True,
        test_hook=block if phase == "test" else lambda run: True,
        commit_hook=commit,
    )
    task = asyncio.create_task(engine.run("로그인 JWT 인증 추가"))
    await cancel_started(task, started)
    assert audit.records[-1]["event"] == "state"
    assert audit.records[-1]["data"]["to"] == "FAILED"
    assert "취소" in audit.records[-1]["data"]["reason"]
    commit.assert_not_awaited()
