"""Review and test outcomes per author model, from the audit log (no LLM call). A log of what happened, not a ranking: tasks differ in difficulty."""

from __future__ import annotations

from typing import Any

from devorch.usage import _plain

UNKNOWN = "알 수 없음"  # same text as authorship.Author.label; also used for tasks logged before the author was recorded
COLUMNS = ("tasks", "reviewed", "review_ok", "tested", "test_ok", "committed")


def summarize_authors(events: list[dict[str, Any]], include_mock: bool = False) -> dict[str, dict[str, int]]:
    """{model: counts}. Only the FIRST real review and the FIRST test run of a task count: later rounds measure the fixing, not the first attempt.
    A review counts only if a real reviewer was called (LOW tasks have none; mock reviewers always agree)."""
    runs: dict[str, dict[str, Any]] = {}
    for e in events:
        kind, d = e["event"], e["data"]
        if kind == "mcp:analyze_task":
            runs[e["run_id"]] = {"author": _plain(d.get("author") or UNKNOWN), "real": False, "review": None, "test": None, "committed": False}
            continue
        run = runs.get(e["run_id"])
        if run is None:
            continue
        if kind == "llm_call" and d.get("role") != "implementation" and (include_mock or d.get("model") != "mock"):
            run["real"] = True
        elif kind == "mcp:request_review" and run["review"] is None and run["real"] and d.get("status") and not d.get("missing_reviews"):
            run["review"] = d["status"] != "NOT_READY"
        elif kind == "mcp:run_tests" and run["test"] is None and d.get("status") in ("passed", "failed"):
            run["test"] = d["status"] == "passed"
        elif kind == "mcp:apply_changes" and d.get("status") == "committed":
            run["committed"] = True
    out: dict[str, dict[str, int]] = {}
    for run in runs.values():
        t = out.setdefault(run["author"], dict.fromkeys(COLUMNS, 0))
        t["tasks"] += 1
        t["committed"] += run["committed"]
        for key, name in (("review", "reviewed"), ("test", "tested")):
            if run[key] is not None:
                t[name] += 1
                t[f"{key}_ok"] += run[key]
    return dict(sorted(out.items(), key=lambda kv: (-kv[1]["tasks"], kv[0])))


def render_authors(table: dict[str, dict[str, int]]) -> str:
    if not table:
        return "기록된 작업이 없습니다."
    lines = ["작성 모델별 결과 (첫 시도 기준)"]
    for name, t in table.items():
        review = f"{t['review_ok']}/{t['reviewed']}" if t["reviewed"] else "-"
        test = f"{t['test_ok']}/{t['tested']}" if t["tested"] else "-"
        lines.append(f"  {name}\n      작업 {t['tasks']}   첫 리뷰 통과 {review}   첫 테스트 통과 {test}   커밋 {t['committed']}")
    lines.append("  ※ 모델 순위가 아닙니다. 작업마다 난이도가 다르고, 모델 이름은 에이전트가 말한 값이며, 테스트 환경 문제로 실패한 것도 섞입니다.")
    return "\n".join(lines)
