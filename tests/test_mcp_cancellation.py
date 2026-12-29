"""A cancelled test retry must invalidate its previously persisted pass."""

import asyncio

import pytest
from test_mcp import LOW_TASK, edit, make_plane, nothing_committed
from test_mcp import repo as repo


@pytest.mark.parametrize("phase", ["apply", "test"])
async def test_cancelled_retry_saves_failed_state_and_clears_previous_test_pass(repo, monkeypatch, phase):
    plane = make_plane(repo)
    tid = plane.analyze_task(LOW_TASK)["task_id"]
    edit(repo)
    assert (await plane.request_review(tid))["status"] == "READY"
    assert (await plane.run_tests(tid))["status"] == "passed"
    assert plane.store.load(tid).tested_sha is not None

    started = asyncio.Event()

    async def block(run):
        started.set()
        await asyncio.Event().wait()

    original = getattr(plane.executor, phase)
    monkeypatch.setattr(plane.executor, phase, block)
    task = asyncio.create_task(plane.run_tests(tid))
    try:
        await asyncio.wait_for(started.wait(), 5)
        # Read from disk, as a later MCP call would: in-memory invalidation alone is insufficient.
        pending = plane.store.load(tid)
        assert pending.tested_sha is None
        assert pending.tested_tree is None
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    saved = plane.store.load(tid)
    assert saved.tested_sha is None and saved.tested_tree is None
    assert saved.run.state.value == "FAILED"
    assert "취소" in saved.run.test_summary
    assert (await plane.apply_changes(tid))["status"] == "blocked"
    assert nothing_committed(repo)
    monkeypatch.setattr(plane.executor, phase, original)
    assert (await plane.run_tests(tid))["status"] == "passed"
    assert plane.store.load(tid).run.state.value == "PLANNED"
