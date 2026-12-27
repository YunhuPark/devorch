"""The reviewer should not come from the company whose model wrote the change (core/router/authorship.py), and that must never loosen a gate."""

import json

import pytest
from mcp.client import Client
from mcp.types import Implementation
from test_mcp import HIGH_TASK, LOW_TASK, edit, make_plane, repo  # noqa: F401  (repo is a fixture)
from typer.testing import CliRunner

from devorch.authors import render_authors, summarize_authors
from devorch.cli.main import app
from devorch.config import Policy
from devorch.core.router.authorship import Author, clean_model, identify, independent_reviewers, vendor_of
from devorch.mcp_server import build_server
from devorch.providers.base import ProviderRegistry
from devorch.providers.mock import MockProvider
from devorch.security import policy_guard


@pytest.mark.parametrize("name,vendor", [
    ("claude-opus-5-6", "claude"), ("Claude Code", "claude"), ("gpt-5.1-codex", "openai"), ("o3-mini", "openai"), ("codex", "openai"),
    ("gemini-3.5-flash", "gemini"), ("deepseek-v4", None), ("cursor", None), ("", None), (None, None), ("foo3", None), ("gpt or claude", None),
])
def test_vendor_of(name, vendor):
    assert vendor_of(name) == vendor


def test_identify_combines_the_claim_with_the_connected_program():
    assert identify("gpt-5", "cursor") == Author("gpt-5", ("openai",), "declared")
    assert identify("", "claude-code") == Author("", ("claude",), "client")
    assert identify("gpt-5", "claude-code") == Author("gpt-5", ("openai", "claude"), "mismatch")  # avoid both: a false claim must not win a self-review
    assert identify("deepseek-v4", "cursor") == Author("deepseek-v4", (), "unknown")


def test_the_declared_name_is_cleaned():
    assert clean_model("gpt\x1b[31m-5\n") == "gpt[31m-5" and len(clean_model("x" * 500)) == 80


def test_a_same_company_reviewer_is_replaced_preferring_one_that_is_not_busy():
    roles = {"implementation": "openai", "security": "openai", "architecture": "gemini"}
    out, notes = independent_reviewers(roles, identify("gpt-5"), ["openai", "gemini", "claude"])
    assert out == {**roles, "security": "claude"} and "openai → claude" in notes[0]
    out, notes = independent_reviewers(roles, identify("gpt-5"), ["openai", "gemini"])  # only a busy one is left: still better than a self-review
    assert out["security"] == "gemini" and "독립이 아님" in notes[0]
    out, notes = independent_reviewers(roles, identify("gpt-5"), ["openai"])  # nobody else: keep the review and say so
    assert out == roles and notes[0].startswith("독립성 주의")
    assert independent_reviewers(roles, identify("who-knows"), ["claude"]) == (roles, [])


def reviewers(plane, task, **kw):
    a = plane.analyze_task(task, **kw)
    return [r["provider"] for r in a["required_reviews"]], a


def test_the_gates_are_identical_for_every_author(repo):  # noqa: F811
    seen = set()
    for model in ("", "claude-opus-5-6", "gpt-5", "gemini-3.5-pro", "deepseek-v4"):
        for task in (LOW_TASK, HIGH_TASK):
            who, a = reviewers(make_plane(repo), task, author_model=model)
            seen.add((task, a["risk"]["level"], a["run_tests"], a["requires_human_approval"], len(who)))
    assert len(seen) == 2  # one combination per task, whatever the author


def test_high_risk_work_by_each_company_gets_reviewers_from_the_others(repo):  # noqa: F811
    for model, own in (("claude-opus-5-6", "claude"), ("gpt-5", "openai"), ("gemini-3.5-pro", "gemini")):
        who, a = reviewers(make_plane(repo), HIGH_TASK, author_model=model)
        assert own not in who and len(set(who)) == 2 and a["author"]["review_independence"] == "independent"


def test_critical_work_still_gets_two_different_companies_besides_the_author(repo):  # noqa: F811
    a = make_plane(repo).analyze_task(HIGH_TASK, level="critical", author_model="gpt-5")
    assert {r["provider"] for r in a["required_reviews"]} == {"claude", "gemini"}


def test_a_critical_plan_does_not_count_the_author_as_an_independent_reviewer(repo):  # noqa: F811
    plane = make_plane(repo)
    base = Policy().rules
    plane.policy = Policy(rules={**base, "critical": {"implementation": "claude", "security": "openai"}})
    a = plane.analyze_task(HIGH_TASK, level="critical", author_model="gpt-5")
    # claude replaces openai and DOES count now (it is only the policy's nominal implementer), so one more reviewer is enough
    assert [(r["role"], r["provider"]) for r in a["required_reviews"]] == [("security", "claude"), ("architecture", "gemini")]


def test_a_company_without_a_usable_key_is_never_chosen(repo):  # noqa: F811
    plane = make_plane(repo)
    reg = ProviderRegistry()
    for name in ("openai", "gemini"):
        reg.register(MockProvider(name, ["[]"]))
    plane.providers = reg
    assert set(reviewers(plane, HIGH_TASK, author_model="gpt-5")[0]) == {"gemini"}


def test_an_unknown_author_changes_nothing_but_is_reported(repo):  # noqa: F811
    who, a = reviewers(make_plane(repo), HIGH_TASK)
    assert who == ["openai", "gemini"] and a["author"]["review_independence"] == "unknown" and a["author"]["notes"]
    assert reviewers(make_plane(repo), LOW_TASK, author_model="gpt-5")[1]["author"]["review_independence"] == "no_reviewer"


def test_only_companies_named_in_the_policy_receive_code(repo):  # noqa: F811
    plane = make_plane(repo)
    rule = {"implementation": "openai", "review": "openai"}
    plane.policy = Policy(rules={k: rule for k in ("low", "medium", "high", "critical")}, default_roles={"review": "openai", "security": "openai", "architecture": "openai"})
    who, a = reviewers(plane, HIGH_TASK, author_model="gpt-5")  # claude and gemini are callable, but the owner never named them
    assert set(who) == {"openai"} and a["author"]["review_independence"] == "same_company"
    assert any("독립성 주의" in n for n in a["author"]["notes"])


def test_the_owner_can_switch_it_off_and_that_shows_up_when_accepting_the_policy(repo, tmp_path):  # noqa: F811
    plane = make_plane(repo)
    plane.policy = plane.policy.model_copy(update={"avoid_same_vendor_review": False})
    assert reviewers(plane, HIGH_TASK, author_model="gpt-5")[0] == ["openai", "gemini"]
    d = repo / ".devorch"
    (d / "policy.yaml").write_text("version: 1\n", encoding="utf-8")
    policy_guard.accept(repo)
    (d / "policy.yaml").write_text("version: 1\navoid_same_vendor_review: false\n", encoding="utf-8")
    assert any("avoid_same_vendor_review" in line for line in policy_guard.risky_changes(repo))


async def test_the_swapped_reviewer_is_the_one_called_and_survives_a_replan(repo):  # noqa: F811
    plane = make_plane(repo)
    tid = plane.analyze_task("README 오타 수정", author_model="gpt-5")["task_id"]  # docs task ...
    (repo / "auth").mkdir()
    (repo / "auth" / "token.py").write_text("x = 1\n", encoding="utf-8")  # ... that touches a security path: the plan is rebuilt from the diff
    edit(repo)
    r = await plane.request_review(tid)
    assert r["reviewers"] and not any(x.endswith(":openai") for x in r["reviewers"])
    assert set(r["usage"]) == {x.split(":")[1] for x in r["reviewers"]} and r["author"]["model"] == "gpt-5"


async def test_over_mcp_the_client_program_is_noticed(repo):  # noqa: F811
    async def ask(client, **args):
        async with Client(build_server(make_plane(repo)), client_info=Implementation(name=client, version="1")) as c:
            return (await c.call_tool("devorch_analyze_task", {"task": HIGH_TASK, **args})).structured_content

    a = await ask("codex")
    assert a["author"]["source"] == "client" and "openai" not in [r["provider"] for r in a["required_reviews"]]
    a = await ask("claude-code", author_model="gpt-5")
    assert a["author"]["source"] == "mismatch" and {r["provider"] for r in a["required_reviews"]} == {"gemini"}


# ---- outcomes per author ---------------------------------------------------------------------------------------------------------------
def ev(run, event, **data):
    return {"run_id": run, "event": event, "data": data}


def test_only_first_attempts_with_a_real_reviewer_are_counted():
    events = [
        ev("a", "mcp:analyze_task", author="gpt-5"), ev("a", "llm_call", role="review", model="m"),
        ev("a", "mcp:request_review", status="NOT_READY"), ev("a", "mcp:request_review", status="READY"),
        ev("a", "mcp:run_tests", status="failed"), ev("a", "mcp:run_tests", status="passed"), ev("a", "mcp:apply_changes", status="committed"),
        ev("b", "mcp:analyze_task", author="gpt-5"), ev("b", "llm_call", role="review", model="mock"),
        ev("b", "mcp:request_review", status="READY"), ev("b", "mcp:run_tests", status="passed"),
        ev("c", "mcp:analyze_task"), ev("c", "mcp:run_tests", status="apply_failed"),
        ev("d", "mcp:analyze_task", author="gpt-5"), ev("d", "llm_call", role="review", model="m"), ev("d", "mcp:request_review", status="NOT_READY", missing_reviews=["review"]),
    ]
    t = summarize_authors(events)
    assert t["gpt-5"] == {"tasks": 3, "reviewed": 1, "review_ok": 0, "tested": 2, "test_ok": 1, "committed": 1}
    assert t["알 수 없음"]["tested"] == 0
    assert summarize_authors(events, include_mock=True)["gpt-5"]["reviewed"] == 2
    assert "순위가 아닙니다" in render_authors(t) and "기록된 작업이 없습니다" in render_authors({})


def test_the_cli_reads_the_project_log_and_never_prints_control_characters(repo):  # noqa: F811
    make_plane(repo).analyze_task(LOW_TASK, author_model="gpt-5\x1b[2J")
    out = CliRunner().invoke(app, ["authors", "-p", str(repo)])
    assert out.exit_code == 0 and "gpt-5" in out.output and "\x1b" not in out.output
    assert json.loads(CliRunner().invoke(app, ["authors", "-p", str(repo), "--json"]).output)["gpt-5[2J"]["tasks"] == 1
