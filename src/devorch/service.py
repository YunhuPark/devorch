"""ControlPlane: the stateful service behind the MCP tools.

Flow (the client agent writes the code in its own working tree; DevOrch controls what may land):

    analyze_task → [client edits files] → request_review → run_tests → (human approve) → apply_changes

Every gate is bound to the SHA of the exact diff that was reviewed. If the diff changes, the review,
test result and approval for the old diff stop counting.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sys
from pathlib import Path
from typing import Any

from devorch.audit import AuditLogger
from devorch.config import Policy, devorch_dir, load_config, load_policy, load_test_env
from devorch.core.analyzer.impact_analyzer import analyze_impact
from devorch.core.analyzer.risk_engine import assess_risk
from devorch.core.analyzer import static_security, test_weakening
from devorch.core.analyzer.diff_reassess import reassess_from_diff
from devorch.core.analyzer.task_analyzer import analyze_task
from devorch.core.evaluator.evaluator import evaluate
from devorch.core.execution.sandbox import load_sandbox
from devorch.core.execution.executor import ExecutionError, Executor
from devorch.core.execution.patch import PatchError, validate_diff
from devorch.core.orchestrator.engine import WorkflowRun
from devorch.core.orchestrator.review import REVIEWER_SYSTEM, budget_preflight, build_review_prompt, run_reviews
from devorch.core.orchestrator.state import State
from devorch.core.router.authorship import Author, clean_model, identify
from devorch.core.router.cost_model import estimate_call, merge_prices, prices_from_config, prices_from_registry
from devorch.core.router.model_router import plan_routing
from devorch.git.manager import GitError, GitManager
from devorch.models import Finding, RiskLevel
from devorch.providers.base import ProviderRegistry
from devorch.providers.factory import build_registry
from devorch.providers.mock import MockProvider
from devorch.security import policy_guard
from devorch.security.path_guard import resolve_inside
from devorch.security.secret_redactor import has_secret_literal, redact
from devorch.store import TaskRecord, TaskStore

# READY must never read as "safe": it only says the configured reviewers found nothing that blocks. How well AI reviewers find real bugs
# has only been measured on seeded defects, not on real code (HANDOFF.md).
READY_CAVEAT = (
    "READY 는 '지정된 리뷰어가 차단할 문제를 찾지 못했다'는 뜻이지 안전 보증이 아닙니다. AI 리뷰어가 실제 코드의 버그를 얼마나 찾는지는 "
    "아직 검증되지 않았으니(인위적으로 심은 결함으로만 측정), 중요한 변경은 사람이 직접 확인하세요."
)
SANDBOX_WARNING = (
    "이 변경은 사람의 승인이 필요한데 테스트가 이 컴퓨터에서 직접 실행됩니다(샌드박스 none). 신뢰할 수 없는 에이전트라면 그 테스트 코드가 서명 키를 읽어 "
    "스스로 승인할 수 있습니다(재현됨). 신뢰할 수 없는 에이전트와 쓸 때는 config.yaml 의 project.sandbox 로 docker 를 설정하세요(docker 에서는 막힘을 확인)."
)
MAX_REVIEW_DIFF_BYTES = 200_000
MAX_TEST_OUTPUT = 2000


class ControlPlaneError(RuntimeError):
    """Bad input / unusable state. Surfaced to the MCP client as a tool error."""


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)")


def secret_locations(diff: str) -> list[str]:
    """``path:line`` of the ADDED lines that look like credentials (never the text itself), for the refusal message."""
    out: list[str] = []
    path, line_no = "?", 0
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[4:].removeprefix("b/").strip()
        elif (m := _HUNK.match(line)):
            line_no = int(m.group(1))
        elif line.startswith("+"):
            if has_secret_literal(line[1:]):
                out.append(f"{path}:{line_no}")
            line_no += 1
        elif line.startswith(" "):
            line_no += 1
    return out


def approve_command(root: Path, task_id: str) -> str:
    """The command the user pastes into their terminal. It names the interpreter running THIS server (the `devorch` launcher failed on one Windows
    setup, see HANDOFF) and passes -p, because the user's shell is usually not inside the project folder: a bare `devorch approve <id>` found no task."""
    py = sys.executable
    prefix = "& " if os.name == "nt" else ""  # PowerShell needs the call operator to run a quoted path
    return f'{prefix}"{py}" -m devorch approve {task_id} -p "{root}"'


def policy_accept_command(root: Path) -> str:
    """Same shape as approve_command: a command the human pastes into their terminal."""
    prefix = "& " if os.name == "nt" else ""
    return f'{prefix}"{sys.executable}" -m devorch policy accept -p "{root}"'


def finish_command(root: Path, task_id: str) -> str:
    """Same shape as approve_command: a command the user can paste (this interpreter, -p, PowerShell call operator on Windows)."""
    prefix = "& " if os.name == "nt" else ""
    return f'{prefix}"{sys.executable}" -m devorch finish {task_id} --merge -p "{root}"'


def sha_of(diff: str) -> str:
    return hashlib.sha256(diff.encode("utf-8")).hexdigest()[:16]


def _finding(f: Finding) -> dict[str, Any]:
    return {"severity": f.severity.value, "source": f.source, "category": f.category, "title": f.title, "detail": f.detail, "file": f.file}


class ControlPlane:
    def __init__(
        self,
        root: Path,
        policy: Policy,
        config: dict[str, Any],
        providers: ProviderRegistry,
        executor: Executor,
        store: TaskStore | None = None,
        audit: AuditLogger | None = None,
        provider_notes: dict[str, str] | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self._security_scan: tuple[str, static_security.ScanResult] | None = None  # (diff sha, result) of the last content check
        self.policy, self.config, self.providers, self.executor = policy, config, providers, executor
        self.store = store or TaskStore(self.root)
        self.audit = audit or AuditLogger(devorch_dir(self.root) / "audit.jsonl")
        self.provider_notes = provider_notes or {}
        self.policy_state: policy_guard.PolicyState | None = None  # set by from_project; None = not checked (direct construction, e.g. tests)
        self._policy_loaded: dict[str, str | None] | None = None  # hashes of the files this server actually loaded (None = not checked)

    @classmethod
    def from_project(cls, root: Path, mock: bool = False, skip_tests: bool = False) -> "ControlPlane":
        root = Path(root).resolve()
        policy, config = load_policy(root), load_config(root)
        notes: dict[str, str] = {}
        if mock:
            providers = ProviderRegistry()
            for name in ("claude", "openai", "gemini"):
                providers.register(MockProvider(name, ["[]"]))
        else:
            providers, notes = build_registry(config)
        executor = Executor(
            root,
            policy,
            test_command=(config.get("project") or {}).get("test_command"),
            skip_tests=skip_tests,
            blocked_env={c.get("api_key_env") for c in (config.get("providers") or {}).values() if c.get("api_key_env")},
            sandbox=load_sandbox(config),
            test_env=load_test_env(config),
        )
        plane = cls(root, policy, config, providers, executor, provider_notes=notes)
        plane.policy_state = policy_guard.check(root)
        plane._policy_loaded = policy_guard.current_hashes(root)
        return plane

    def _refresh_policy_state(self) -> policy_guard.PolicyState | None:
        """Re-check on every call (cheap: two small files). Beyond "accepted?": this server runs on the policy/config it LOADED, so files that differ
        from what it loaded are never in effect here — whether or not they were accepted since — and the server must be restarted to use them."""
        if self.policy_state is None or self._policy_loaded is None:
            return None  # direct construction (tests/library): not checked
        st = policy_guard.check(self.root)
        if st.ok and policy_guard.current_hashes(self.root) != self._policy_loaded:
            st = policy_guard.PolicyState(
                "changed",
                "정책·설정 파일이 이 서버가 시작된 뒤에 바뀌었습니다. 이 서버는 시작할 때 읽은 내용으로 동작하므로, 바뀐 내용을 쓰려면 서버를 다시 시작해야 합니다"
                "(IDE 에서는 /mcp 로 devorch 를 다시 연결). 의도하지 않은 변경이면 사람이 `devorch policy status` 로 확인하세요.",
                [n for n, h in policy_guard.current_hashes(self.root).items() if h != self._policy_loaded.get(n)],
            )
        self.policy_state = st
        return st

    def _require_accepted_policy(self) -> None:
        """The tools that change state refuse to run on a policy/config no human accepted (see security/policy_guard.py)."""
        st = self._refresh_policy_state()
        if st is None or st.ok:
            return
        how = "" if st.status == "changed" and "다시 시작" in (st.problem or "") else f" 사람이 터미널에서 직접 확인·승인해야 합니다(에이전트는 이 명령을 실행하지 않습니다): {policy_accept_command(self.root)}"
        raise ControlPlaneError(f"{st.problem}{how}")

    # ---------------------------------------------------------------- helpers
    def _prices(self) -> dict[str, dict[str, float]]:
        """Configured per-Mtok prices; a registered adapter's own prices take precedence over config.yaml."""
        return merge_prices(prices_from_config(self.config), prices_from_registry(self.providers))

    def _author(self, record: TaskRecord) -> Author:
        return identify(record.author_model, record.author_client)

    def _plan(self, analysis: Any, risk: Any, impact: Any, author: Author) -> Any:
        return plan_routing(analysis, risk, impact, self.policy, prices=self._prices(), author=author, available=self.providers.names())

    @staticmethod
    def _author_info(author: Author, plan: Any) -> dict[str, Any]:
        """Who wrote it (as far as we can tell) and whether the reviewers are from another company. Never affects a gate."""
        same = sorted({s.provider for s in plan.review_steps} & set(author.vendors)) if plan else []
        if not (plan and plan.review_steps):
            independence = "no_reviewer"
        elif not author.vendors:
            independence = "unknown"
        else:
            independence = "same_company" if same else "independent"
        notes = [n for n in (plan.notes if plan else []) if n.startswith(("작성 모델", "독립성 주의"))]
        if author.source == "mismatch":
            notes.append(f"에이전트가 말한 모델({author.model})과 접속한 프로그램의 회사({author.vendors[1]})가 다릅니다. 두 회사 모두 리뷰어에서 피합니다")
        elif independence == "unknown":
            notes.append("작성 모델을 알 수 없어 리뷰어가 같은 회사인지 확인하지 못했습니다")
        return {"model": author.label, "source": author.source, "review_independence": independence, "notes": notes}

    def _estimate_review(self, record: TaskRecord, steps, log: bool = True) -> dict[str, Any]:
        """Cost of the reviews about to run, from the REAL prompts (so the actual diff size is counted). usd is None if any
        reviewer has no price — unknown, never 0. Logged so estimates can later be compared with the actual cost."""
        prices = self._prices()
        budget = self.policy.limits.review_max_tokens
        ests = [estimate_call(s.provider, REVIEWER_SYSTEM + build_review_prompt(record.run, s), prices, max_output_tokens=budget) for s in steps]
        known = not any(e.usd is None for e in ests)
        info = {
            "estimated_usd": round(sum(e.usd for e in ests), 6) if known else None,
            "estimated_low_usd": round(sum(e.usd_low for e in ests), 6) if known else None,
            "estimated_high_usd": round(sum(e.usd_high for e in ests), 6) if known else None,
            "input_tokens": sum(e.input_tokens for e in ests), "output_tokens": sum(e.output_tokens for e in ests), "calls": len(ests),
        }
        if log:
            self._log(record, "review_estimate", **info)
        return info

    def _load(self, task_id: str) -> TaskRecord:
        try:
            return self.store.load(task_id)
        except ValueError as e:
            raise ControlPlaneError(str(e)) from e

    def _log(self, record: TaskRecord, event: str, **data: Any) -> None:
        self.audit.log(record.id, f"mcp:{event}", data)

    def _require_git(self) -> None:
        try:
            self.executor.ensure_ready()
        except ExecutionError as e:
            raise ControlPlaneError(str(e)) from e

    def _capture_diff(self, record: TaskRecord, diff: str | None = None) -> str:
        """Snapshot the diff into the record (the working tree vs HEAD, or ``diff`` if one is handed in — the CLI's
        ``review --git-range/--diff-file``). Same validation either way. Returns the diff SHA."""
        if diff is None:
            self._require_git()
            try:
                diff = self.executor.git.working_diff()
            except GitError as e:
                raise ControlPlaneError(f"diff를 만들지 못함: {e}") from e
        if not diff.strip():
            raise ControlPlaneError("변경 사항이 없습니다. 먼저 작업 트리의 코드를 수정하세요.")
        try:
            validate_diff(diff)
        except PatchError as e:
            raise ControlPlaneError(f"diff 검증 실패: {e}") from e
        if has_secret_literal(diff):
            where = secret_locations(diff)
            shown = ", ".join(where[:5]) + (f" 외 {len(where) - 5}곳" if len(where) > 5 else "")
            raise ControlPlaneError(
                "diff에 credential 형태의 문자열이 있어 외부 LLM으로 보내지 않습니다"
                + (f" — 위치: {shown}" if where else "")
                + ". 제거하고 다시 시도하세요. (테스트용 가짜 키도 진짜 키와 구별되지 않아 거부됩니다 — 테스트에서는 키를 실행 중에 조립하세요. 예: \"sk-\" + \"x\" * 30)"
            )
        if len(diff.encode("utf-8")) > MAX_REVIEW_DIFF_BYTES:
            raise ControlPlaneError(f"diff가 너무 큽니다(>{MAX_REVIEW_DIFF_BYTES // 1000}KB). 작업을 나눠서 진행하세요.")

        sha = sha_of(diff)
        if sha != record.diff_sha:
            # a different diff invalidates everything derived from the old one
            if record.run.commit:
                record.run.branch = record.run.commit = None  # keep the committed branch for the user
                record.run.state = State.PLANNED
            elif record.run.worktree or record.run.branch:
                self.executor.discard(record.run)
            record.reviewed_sha = record.tested_sha = record.tested_tree = None
            record.run.evaluation, record.run.findings = None, []
        record.diff, record.diff_sha = diff, sha
        record.run.implementation = diff
        self._reassess_from_diff(record)
        return sha

    def _sandbox_warning(self, plan: Any) -> str | None:
        """Shown wherever a human approval is involved while the tests run unsandboxed on this machine."""
        if plan is not None and plan.requires_human_approval and plan.run_tests and not self.executor.sandbox.enabled:
            return SANDBOX_WARNING
        return None

    def _sandbox_required_problem(self, plan: Any) -> str | None:
        """policy.approval.require_sandbox_for_approval: refuse to RUN the agent's tests unsandboxed for a change that needs a human approval."""
        if self.policy.approval.require_sandbox_for_approval and self._sandbox_warning(plan) is not None:
            return (
                "정책(approval.require_sandbox_for_approval)이 켜져 있어, 사람 승인이 필요한 변경의 테스트는 Docker 샌드박스에서만 실행합니다. "
                "config.yaml 의 project.sandbox 를 설정하거나(`devorch sandbox` 로 점검) 정책에서 이 옵션을 끄세요. 아무것도 실행하지 않았습니다."
            )
        return None

    def _reassess_from_diff(self, record: TaskRecord) -> None:
        """Raise-only re-assessment against the files the diff really touches (core/analyzer/diff_reassess.py). The first analysis saw only the
        task description; the gates (tests, reviewers, human approval) must not depend on it alone."""
        run = record.run
        if not (run.analysis and run.risk and run.impact and run.plan):
            return
        analysis, risk, impact, reasons = reassess_from_diff(
            run.analysis, run.risk, run.impact, validate_diff(record.diff),
            protected=[(p.pattern, p.min_level) for p in self.policy.protected_paths],
            diff=record.diff, detect_weakened_tests=self.policy.test_weakening == "enforce",
            security_concern=self._check_static_security(record),
        )
        self._advise_on_weakened_tests(record)
        if not reasons:
            self._ask_human_about_deleted_tests(record)
            return
        before = run.plan
        run.analysis, run.risk, run.impact = analysis, risk, impact
        run.plan = self._plan(analysis, risk, impact, self._author(record))
        self.store.save(record)
        self._log(
            record, "diff_reassessed", reasons=reasons, risk=risk.level.value,
            run_tests=[before.run_tests, run.plan.run_tests],
            reviewers=[[f"{s.role}:{s.provider}" for s in before.review_steps], [f"{s.role}:{s.provider}" for s in run.plan.review_steps]],
            approval=[before.requires_human_approval, run.plan.requires_human_approval],
        )
        self._ask_human_about_deleted_tests(record)  # after the re-plan, which would drop it

    def _ask_human_about_deleted_tests(self, record: TaskRecord) -> None:
        """Default mode ("advise"): one narrow case still stops for a human — whole test files vanish while the code they tested stays. Without this the
        test step could be passed by deleting the failing test (reproduced on a real project 2026-12-27). It asks for an approval only: no reviewer is
        added, so it costs nothing. "enforce" already raises this case to HIGH; "off" is the owner's explicit choice and is respected."""
        plan = record.run.plan
        if self.policy.test_weakening != "advise" or plan is None:
            return
        files = test_weakening.orphaned_test_deletions(record.diff)
        if not files:
            return
        shown = ", ".join(files[:3]) + (f" 외 {len(files) - 3}개" if len(files) > 3 else "")
        reason = f"소스 파일은 지우지 않고 테스트 파일만 사라짐({shown}) → 사람 승인 필요"
        if reason in plan.approval_reasons:
            return
        plan.requires_human_approval = True
        plan.approval_reasons.append(reason)
        self.store.save(record)
        self._log(record, "deleted_tests_need_approval", files=files)

    def _advise_on_weakened_tests(self, record: TaskRecord) -> None:
        """Default mode ("advise"): say so when the diff looks like it weakens tests, but do NOT raise the risk level. Measured on 4,840 real commits the signals
        were right for only ~2-8% of the flagged ones (docs/TEST_WEAKENING_EVAL.md), so raising reviewers/approvals on them by default would mostly be noise."""
        if self.policy.test_weakening != "advise":
            return
        signals = test_weakening.detect(record.diff)
        if not signals:
            return
        note = "테스트 약화 의심(조언일 뿐 위험도는 올리지 않음 — 확인해 보세요): " + "; ".join(s.detail for s in signals)
        if note not in record.run.notes:
            record.run.notes.append(note)
            self.store.save(record)
            self._log(record, "test_weakening_advice", signals=[s.kind for s in signals])

    def _check_static_security(self, record: TaskRecord) -> str | None:
        """Risky Python that the diff adds. "advise" leaves a note and returns None; "enforce" returns the reason to raise the risk — also when the check
        could not be done, because "not checked" must not look like "nothing found"."""
        mode = self.policy.static_security
        if mode == "off":
            return None
        if self._security_scan is None or self._security_scan[0] != record.diff_sha:  # the same diff is captured several times per task
            result = static_security.scan(GitManager(self.root), record.diff, validate_diff(record.diff))
            self._security_scan = (record.diff_sha or "", result)
        result = self._security_scan[1]
        if result.problem:
            return f"위험한 코드 검사(static_security)를 하지 못함: {result.problem}" if mode == "enforce" else None
        if not result.findings:
            return None
        shown = "; ".join(f.detail() for f in result.findings[:3]) + (f" 외 {len(result.findings) - 3}개" if len(result.findings) > 3 else "")
        if mode == "enforce":
            return f"위험할 수 있는 코드가 추가됨({shown})"
        note = f"위험할 수 있는 코드 추가(조언일 뿐 위험도는 올리지 않음 — 확인해 보세요): {shown}"
        if note not in record.run.notes:
            record.run.notes.append(note)
            self.store.save(record)
            self._log(record, "static_security_advice", rules=[f.rule for f in result.findings])
        return None

    def _gate_status(self, record: TaskRecord) -> dict[str, Any]:
        run, plan = record.run, record.run.plan
        assert plan
        ev = run.evaluation
        return {
            "reviewed": record.reviewed_sha is not None and record.reviewed_sha == record.diff_sha,
            "evaluation": ev.status if ev else None,
            "tests": "passed" if record.tested_sha == record.diff_sha and record.diff_sha else ("not_required" if not plan.run_tests else "not_run"),
            "approval": self._approval_state(record),
        }

    def _approval_state(self, record: TaskRecord) -> str:
        plan = record.run.plan
        if plan is None or not plan.requires_human_approval:
            return "not_required"
        ap = self.store.load_approval(record.id)
        if ap is None or ap.diff_sha != record.diff_sha:
            return "pending" if ap is None else "stale"  # stale = approval was for a different diff
        return "approved" if ap.approved else "rejected"

    # ------------------------------------------------------------------ tools
    def inspect_project(self) -> dict[str, Any]:
        git: dict[str, Any]
        try:
            self.executor.git.ensure_ready()
            git = {"ready": True, "head": self.executor.git.head(), "dirty": self.executor.git.is_dirty()}
        except GitError as e:
            git = {"ready": False, "problem": str(e)}
        self._refresh_policy_state()
        p = self.policy
        return {
            "root": str(self.root),
            "git": git,
            "providers": {"available": self.providers.names(), "unavailable": self.provider_notes},
            "policy": {
                "rules": p.rules,
                "human_approval_at": p.approval.require_human_approval_at,
                "approval_areas": p.approval.require_for_areas,
                "critical_required_reviewers": p.critical.required_reviewers,
                "max_review_rounds": p.limits.max_retries + 1,
            },
            "test_command": self.executor.test_command or "(자동 감지)",
            "policy_accepted": None if self.policy_state is None else self.policy_state.status,
            **({"policy_problem": self.policy_state.problem, "policy_how_to_accept": policy_accept_command(self.root)}
               if self.policy_state is not None and not self.policy_state.ok else {}),
        }

    def analyze_task(self, task: str, level: str | None = None, author_model: str = "", client_name: str = "") -> dict[str, Any]:
        """``level`` (CLI only, never an MCP argument) can RAISE the automatically assessed risk level, never lower it."""
        self._require_accepted_policy()
        try:
            analysis = analyze_task(task)
        except ValueError as e:
            raise ControlPlaneError(str(e)) from e
        impact = analyze_impact(self.root, analysis)
        risk = assess_risk(analysis, impact)
        if level is not None:
            try:
                wanted = RiskLevel(level.strip().lower())
            except ValueError as e:
                raise ControlPlaneError(f"level 은 {' | '.join(l.value for l in RiskLevel)} 중 하나여야 합니다.") from e
            if wanted.rank < risk.level.rank:
                raise ControlPlaneError(f"자동 평가({risk.level.value})보다 위험 수준을 낮출 수 없습니다. 높이는 것만 가능합니다.")
            if wanted is not risk.level:
                risk = risk.model_copy(update={"level": wanted, "floor_reason": f"사용자 지정 위험 수준({wanted.value}) — 자동 평가는 {risk.level.value}"})
        model, client = clean_model(author_model), clean_model(client_name)
        author = identify(model, client)
        plan = self._plan(analysis, risk, impact, author)
        run = WorkflowRun(task_text=task.strip(), state=State.PLANNED, analysis=analysis, impact=impact, risk=risk, plan=plan)
        record = TaskRecord(run=run, author_model=model, author_client=client)
        self.store.save(record)
        self._log(record, "analyze_task", task=run.task_text, risk=risk.level.value, author=author.label, author_source=author.source, client=client)

        reviewers = [{"role": s.role, "provider": s.provider} for s in plan.review_steps]
        # Here the client agent writes the code in its own tree; DevOrch's own LLM calls are the reviews only (and the cost cap counts
        # only those). The plan's implementation step is not DevOrch spend, so it stays out of the totals instead of inflating them.
        spend = [line for line in plan.cost_breakdown if line.role != "implementation"]
        return {
            "task_id": run.id,
            "task_type": analysis.task_type.value,
            "areas": [a.value for a in analysis.areas],
            "risk": {"level": risk.level.value, "score": risk.score, "floor_reason": risk.floor_reason},
            "impact": {
                "direct_files": impact.direct_files[:20],
                "indirect_files": impact.indirect_files[:20],
                "security_impact": impact.security_impact,
                "database_impact": impact.database_impact,
                "notes": impact.notes,
            },
            "author": self._author_info(author, plan),
            "required_reviews": reviewers,
            "run_tests": plan.run_tests,
            "requires_human_approval": plan.requires_human_approval,
            "approval_reasons": plan.approval_reasons,
            "verification_level": plan.verification_level,
            "estimated_cost_usd": round(sum(x.usd for x in spend), 6),
            "estimated_cost_range_usd": [round(sum(x.usd_low for x in spend), 6), round(sum(x.usd_high for x in spend), 6)],
            "cost_breakdown": [line.model_dump() for line in spend],
            "cost_notes": [n for n in plan.notes if n.startswith("비용")]
            + ["DevOrch가 호출하는 리뷰어 비용만 합산합니다. 구현은 클라이언트(에이전트)가 하므로 그 비용은 포함되지 않습니다(DevOrch가 측정하지 않음)."],
            "sandbox_warning": self._sandbox_warning(plan),
            "next_step": "작업 트리에서 코드를 구현한 뒤 devorch_request_review 를 호출하세요.",
        }

    def get_risk(self, task_id: str) -> dict[str, Any]:
        run = self._load(task_id).run
        assert run.risk
        return {
            "task_id": run.id,
            "level": run.risk.level.value,
            "score": run.risk.score,
            "floor_reason": run.risk.floor_reason,
            "factors": [{"name": f.name, "points": f.points, "reason": f.reason} for f in run.risk.factors],
        }

    def get_impact(self, task_id: str) -> dict[str, Any]:
        run = self._load(task_id).run
        assert run.impact
        i = run.impact
        return {
            "task_id": run.id,
            "files_scanned": i.files_scanned,
            "direct_files": i.direct_files,
            "indirect_files": [{"file": f, "depth": i.indirect_depth.get(f)} for f in i.indirect_files],
            "security_impact": i.security_impact,
            "database_impact": i.database_impact,
            "notes": i.notes,
        }

    def get_diff(self, task_id: str) -> dict[str, Any]:
        record = self._load(task_id)
        sha = self._capture_diff(record)
        self.store.save(record)
        self._log(record, "get_diff", diff_sha=sha)
        return {"task_id": record.id, "diff_sha": sha, "files": validate_diff(record.diff), "diff": record.diff}

    def preview_review(self, task_id: str, diff: str | None = None) -> dict[str, Any]:
        """What a review would involve, with NO LLM call: the diff (validated), the reviewers, and the cost estimate."""
        self._require_accepted_policy()
        record = self._load(task_id)
        sha = self._capture_diff(record, diff)  # may raise the plan (see _reassess_from_diff), so read the plan afterwards
        self.store.save(record)
        plan = record.run.plan
        assert plan
        steps = plan.review_steps
        est = self._estimate_review(record, steps, log=False)
        return {
            "task_id": record.id,
            "diff_sha": sha,
            "diff_bytes": len(record.diff.encode("utf-8")),
            "files": validate_diff(record.diff),
            "risk": record.run.risk.level.value if record.run.risk else None,
            "reviewers": [f"{s.role}:{s.provider}" for s in steps],
            "missing_providers": sorted({s.provider for s in steps} - set(self.providers.names())),
            **est,
        }

    async def request_review(self, task_id: str, diff: str | None = None) -> dict[str, Any]:
        self._require_accepted_policy()
        record = self._load(task_id)
        sha = self._capture_diff(record, diff)  # first: it may raise the plan (more reviewers, tests, approval) from the real diff
        run, plan = record.run, record.run.plan
        assert plan
        steps = plan.review_steps
        max_rounds = self.policy.limits.max_retries + 1

        missing = sorted({s.provider for s in steps} - set(self.providers.names()))
        if missing:
            detail = "; ".join(f"{m}: {self.provider_notes.get(m, '등록되지 않음')}" for m in missing)
            raise ControlPlaneError(f"리뷰에 필요한 provider를 사용할 수 없습니다 — {detail}")
        cap = self.policy.limits.max_cost_usd
        if (problem := budget_preflight(self.providers, {s.provider for s in steps}, cap)) is not None:
            raise ControlPlaneError(problem)

        ev = run.evaluation
        if record.reviewed_sha == sha and ev is not None and not ev.missing_reviews:
            self.store.save(record)
            return self._review_result(record, cached=True)

        if record.review_rounds >= max_rounds:
            return {
                "task_id": record.id,
                "status": "blocked",
                "reason": f"리뷰 라운드 한도({max_rounds}회)에 도달했습니다. 사람이 직접 검토하거나 작업을 다시 시작하세요.",
            }

        estimate = self._estimate_review(record, steps)
        if cap is not None and estimate["estimated_usd"] is not None and run.total_cost_usd + estimate["estimated_usd"] > cap:
            raise ControlPlaneError(
                f"예상 리뷰 비용 ${estimate['estimated_usd']:.4f} (범위 ${estimate['estimated_low_usd']:.4f}~${estimate['estimated_high_usd']:.4f}) 가 "
                f"남은 비용 상한 ${max(0.0, cap - run.total_cost_usd):.4f} (limits.max_cost_usd=${cap})을 넘을 것으로 보여 호출하지 않았습니다. 상한을 올리거나 변경을 나누세요."
            )
        record.review_rounds += 1
        required = [s.role for s in steps]
        findings: list[Finding] = []
        completed: list[str] = []
        if steps:
            findings, completed = await run_reviews(run, steps, self.providers, self.audit, label=f"review {record.review_rounds}: ", max_cost_usd=cap, max_tokens=self.policy.limits.review_max_tokens)
        run.findings = findings
        run.evaluation = evaluate(findings, required, completed)
        record.reviewed_sha = sha
        self.store.save(record)
        self._log(record, "request_review", diff_sha=sha, round=record.review_rounds, summary=run.evaluation.summary, status=run.evaluation.status, missing_reviews=run.evaluation.missing_reviews)
        return self._review_result(record, cached=False, estimate=estimate)

    def _review_result(self, record: TaskRecord, cached: bool, estimate: dict[str, Any] | None = None) -> dict[str, Any]:
        run = record.run
        ev = run.evaluation
        assert ev
        if ev.status == "NOT_READY" and ev.blocking:
            nxt = "차단 이슈를 수정한 뒤 devorch_request_review 를 다시 호출하세요."
        elif ev.status == "NOT_READY":
            nxt = "필수 리뷰가 완료되지 않았습니다(호출 실패 또는 응답 파싱 실패). 같은 diff로 devorch_request_review 를 다시 호출하세요."
        elif run.plan and run.plan.run_tests:
            nxt = "devorch_run_tests 를 호출하세요."
        else:
            nxt = "devorch_apply_changes 를 호출하세요."
        return {
            "task_id": record.id,
            "diff_sha": record.diff_sha,
            "status": ev.status,
            "caveat": READY_CAVEAT if ev.status in ("READY", "READY_WITH_WARNINGS") else None,
            "cached": cached,
            "blocking": [_finding(f) for f in ev.blocking],
            "warnings": [_finding(f) for f in ev.warnings],
            "missing_reviews": ev.missing_reviews,
            "rounds_used": record.review_rounds,
            "rounds_max": self.policy.limits.max_retries + 1,
            "cost_usd": None if run.cost_unknown else round(run.total_cost_usd, 4),
            # estimated BEFORE the calls from the real prompt size and the configured prices (None = a reviewer has no price)
            "estimated_review_cost_usd": estimate["estimated_usd"] if estimate else None,
            "estimated_review_cost_range_usd": [estimate["estimated_low_usd"], estimate["estimated_high_usd"]] if estimate and estimate["estimated_usd"] is not None else None,
            "usage": run.usage,  # tokens per provider, cumulative over this task's LLM calls
            "reviewers": [f"{s.role}:{s.provider}" for s in (run.plan.review_steps if run.plan else [])],
            "author": self._author_info(self._author(record), run.plan),
            "notes": run.notes[-5:],
            "next_step": nxt,
        }

    def _check_ready_for_tests(self, record: TaskRecord) -> dict[str, Any] | None:
        ev = record.run.evaluation
        if not record.diff_sha:
            return {"status": "blocked", "reason": "diff가 없습니다. devorch_request_review 를 먼저 호출하세요."}
        if record.reviewed_sha != record.diff_sha or ev is None:
            return {"status": "blocked", "reason": "현재 diff에 대한 리뷰가 없습니다. devorch_request_review 를 먼저 호출하세요."}
        if ev.status == "NOT_READY":
            return {"status": "blocked", "reason": "리뷰가 NOT_READY 입니다. 차단 이슈를 해결하고 다시 리뷰받기 전에는 코드를 실행하지 않습니다."}
        return None

    async def run_tests(self, task_id: str) -> dict[str, Any]:
        self._require_accepted_policy()
        record = self._load(task_id)
        run, plan = record.run, record.run.plan
        assert plan
        if run.commit:
            return {"task_id": record.id, "status": "already_committed", "branch": run.branch, "commit": run.commit}
        if (blocked := self._check_ready_for_tests(record)) is not None:
            return {"task_id": record.id, **blocked}
        if not plan.run_tests:
            return {"task_id": record.id, "status": "skipped", "reason": "이 작업 유형은 테스트가 필요하지 않습니다."}
        if (problem := self._sandbox_required_problem(plan)) is not None:
            self._log(record, "run_tests", status="blocked_no_sandbox")
            return {"task_id": record.id, "status": "blocked", "reason": problem}

        self.executor.discard(run)  # always test from a clean worktree
        record.tested_sha = record.tested_tree = None
        run.state = State.PLANNED  # a cancelled attempt may be retried through the same existing gates
        run.test_summary = run.test_output = ""
        self.store.save(record)  # invalidate a previous pass on disk BEFORE any cancellable work
        try:
            try:
                await self.executor.apply(run)
            except ExecutionError as e:
                self.store.save(record)
                self._log(record, "run_tests", status="apply_failed", reason=str(e))
                return {"task_id": record.id, "status": "apply_failed", "reason": str(e)}
            ok = await self.executor.test(run)
        except asyncio.CancelledError:
            run.state = State.FAILED
            run.test_summary = "테스트 실행이 취소됨"
            self.store.save(record)
            self._log(record, "run_tests", status="cancelled", summary=run.test_summary)
            raise

        record.tested_sha = record.diff_sha if ok else None
        # what was tested is the worktree's CONTENT now; if it changes before the commit, the tests no longer vouch for it
        record.tested_tree = self.executor.tree_hash(run) if ok else None
        self.store.save(record)
        self._log(record, "run_tests", status="passed" if ok else "failed", summary=run.test_summary)
        return {
            "task_id": record.id,
            "status": "passed" if ok else "failed",
            "summary": run.test_summary or "(테스트 생략)",
            "output_tail": redact(run.test_output)[-MAX_TEST_OUTPUT:],
            "next_step": "devorch_apply_changes 를 호출하세요." if ok else "실패 원인을 수정한 뒤 devorch_request_review → devorch_run_tests 를 다시 진행하세요.",
        }

    async def apply_changes(self, task_id: str) -> dict[str, Any]:
        self._require_accepted_policy()
        record = self._load(task_id)
        run, plan = record.run, record.run.plan
        assert plan
        if run.commit and run.state is State.COMPLETED:
            return {"task_id": record.id, "status": "already_committed", "branch": run.branch, "commit": run.commit}
        if (blocked := self._check_ready_for_tests(record)) is not None:
            return {"task_id": record.id, **blocked}

        if plan.run_tests:
            if record.tested_sha != record.diff_sha:
                return {"task_id": record.id, "status": "blocked", "reason": "현재 diff에 대해 통과한 테스트가 없습니다. devorch_run_tests 를 먼저 호출하세요."}
            if not (run.worktree and Path(run.worktree).is_dir()):
                return {"task_id": record.id, "status": "blocked", "reason": "테스트한 worktree가 사라졌습니다. devorch_run_tests 를 다시 호출하세요."}
            if not record.tested_tree or self.executor.tree_hash(run) != record.tested_tree:
                self._log(record, "apply_changes", status="blocked_worktree_changed")
                return {
                    "task_id": record.id,
                    "status": "blocked",
                    "reason": "테스트한 worktree 의 내용이 테스트 이후 바뀌었거나 확인할 수 없습니다. 검토·테스트·승인은 바뀌기 전 내용에 대한 것이라 커밋하지 않습니다. devorch_run_tests 를 다시 호출하세요.",
                }

        approval = self._approval_state(record)
        if approval != "not_required":
            if approval == "rejected":
                self.executor.discard(run)  # drop the tested-but-rejected worktree and its empty branch
                record.tested_sha = None
                self.store.save(record)
                self._log(record, "apply_changes", status="rejected_by_human")
                return {"task_id": record.id, "status": "blocked", "reason": "사람이 이 변경을 거부했습니다."}
            if approval != "approved":
                return {
                    "task_id": record.id,
                    "status": "approval_required",
                    "reason": "stale: 이전 diff에 대한 승인이라 무효입니다." if approval == "stale" else "이 변경은 사람의 승인이 필요합니다.",
                    "note": "승인 파일이 있지만 서명이 맞지 않아 무시했습니다(DevOrch 밖에서 만들어진 파일). 사람의 승인은 `devorch approve` 로만 유효합니다." if self.store.approval_file_rejected(record.id) else None,
                    "approval_reasons": plan.approval_reasons,
                    "sandbox_warning": self._sandbox_warning(plan),
                    "how_to_approve": f"사용자가 직접 터미널에서 다음을 실행해야 합니다(에이전트는 승인할 수 없습니다): {approve_command(self.root, record.id)}"
                    + ("   [PowerShell 기준 — cmd.exe 에서는 맨 앞의 '& ' 를 빼세요]" if os.name == "nt" else ""),
                }

        try:
            if not plan.run_tests:
                self.executor.discard(run)
                await self.executor.apply(run)
            run.approved = True if plan.requires_human_approval else None
            await self.executor.commit(run)
        except ExecutionError as e:
            self.store.save(record)
            self._log(record, "apply_changes", status="failed", reason=str(e))
            return {"task_id": record.id, "status": "failed", "reason": str(e)}

        run.state = State.COMPLETED
        self.store.save(record)
        self._log(record, "apply_changes", status="committed", branch=run.branch, commit=run.commit, diff_sha=record.diff_sha)
        return {
            "task_id": record.id,
            "status": "committed",
            "branch": run.branch,
            "commit": run.commit,
            "note": "검토·테스트된 diff가 별도 브랜치에 커밋되었습니다. 현재 브랜치와 작업 트리는 변경되지 않았습니다. "
            "사용자가 터미널에서 `how_to_finish` 를 실행하면 작업 폴더에 남은 에이전트의 미커밋 수정을 정리하고 현재 브랜치에 합칩니다. "
            "실행 전에 무엇을 할지 보여 주고 묻습니다. 사용자가 더 고친 파일이 있거나 그 사이 브랜치가 바뀌었으면 아무것도 건드리지 않습니다. 직접 합치려면 --merge 를 빼고 실행한 뒤 `merge_command` 를 쓰세요.",
            "how_to_finish": finish_command(self.root, record.id)
            + ("   [PowerShell 기준 — cmd.exe 에서는 맨 앞의 '& ' 를 빼세요]" if os.name == "nt" else ""),
            "merge_command": f"git merge {run.branch}",
        }

    # ------------------------------------------------------------------ finish
    def finish_preview(self, task_id: str) -> dict[str, Any]:
        """What ``finish`` would do, without changing anything. Only a COMMITTED task can be finished; a file is only ever discarded from the working
        tree when its content is exactly what DevOrch committed to the task branch (then nothing is lost: the branch has it)."""
        record = self._load(task_id)
        run = record.run
        if not (run.commit and run.branch):
            return {"task_id": record.id, "status": "blocked", "reason": "이 작업은 아직 커밋되지 않았습니다. 정리할 것이 없습니다."}
        git = self.executor.git
        restore: list[dict[str, Any]] = []
        already_clean: list[str] = []
        changed_since: list[str] = []
        for rel in validate_diff(record.diff):
            resolve_inside(self.root, rel)
            working, head, branch = git.file_hash(rel), git.blob_hash("HEAD", rel), git.blob_hash(run.branch, rel)
            if working == head:
                already_clean.append(rel)  # the working tree already matches HEAD for this path
            elif working == branch:
                restore.append({"path": rel, "in_head": head is not None})
            else:
                changed_since.append(rel)  # differs from what was committed: someone edited it after DevOrch's commit
        status = "blocked" if changed_since else ("nothing_to_clean" if not restore else "ready")
        out: dict[str, Any] = {"task_id": record.id, "status": status, "branch": run.branch, "will_restore": [r["path"] for r in restore],
                               "already_clean": already_clean, "changed_since_commit": changed_since, "merge_command": f"git merge {run.branch}"}
        if changed_since:
            out["reason"] = "커밋된 내용과 다른 파일이 있어(그 뒤에 수정됨) 아무것도 건드리지 않습니다: " + ", ".join(changed_since)
        out["_restore"] = restore
        return out

    def finish(self, task_id: str) -> dict[str, Any]:
        """Discard the agent's leftover uncommitted edits from the working tree (see finish_preview for the safety rule). All or nothing."""
        plan = self.finish_preview(task_id)
        restore = plan.pop("_restore", [])
        if plan["status"] != "ready":
            return plan
        record = self._load(task_id)
        for item in restore:
            self.executor.git.discard_working_copy(item["path"], item["in_head"])
        self._log(record, "finish", restored=[r["path"] for r in restore], branch=plan["branch"])
        return {**plan, "status": "cleaned", "restored": [r["path"] for r in restore]}

    def merge_preview(self, task_id: str) -> dict[str, Any]:
        """What ``finish --merge`` would do, without changing anything. ``can_merge`` only when the current branch would become EXACTLY the reviewed and
        tested commit: it still stands where the task started. If it moved on, the combination was never tested, so the merge is left to the user."""
        plan = self.finish_preview(task_id)
        if "branch" not in plan:  # never committed
            return {**plan, "can_merge": False}
        run, git = self._load(task_id).run, self.executor.git
        current, commit = git.current_branch(), git.commit_of(run.commit)
        plan.update(current=current, commit=run.commit, can_merge=False, merged=False)
        if commit is None or git.commit_of(f"refs/heads/{run.branch}") != commit:  # first: without the branch the file check below cannot be trusted
            plan["reason"] = f"브랜치 {run.branch} 가 없거나, 검토·테스트한 커밋({run.commit}) 뒤에 바뀌었습니다. 직접 확인한 뒤 합치세요."
            return plan
        if plan["status"] == "blocked":
            return plan
        if current is None:
            why = "지금 브랜치 위에 있지 않습니다(detached HEAD). 합칠 브랜치로 옮긴 뒤 다시 실행하세요."
        elif current == run.branch:
            why = f"지금 작업 브랜치({current}) 위에 있습니다. 합칠 브랜치(예: main)로 옮긴 뒤 다시 실행하세요."
        elif git.is_ancestor(commit, "HEAD"):
            plan["merged"] = True
            return plan
        elif git.commit_of("HEAD") != git.commit_of(f"{commit}^"):
            why = f"작업을 시작한 뒤 {current} 이(가) 바뀌었습니다. 합친 결과는 테스트된 적이 없으니 직접 합치고 테스트하세요: {plan['merge_command']}"
        else:
            plan["can_merge"] = True
            return plan
        plan["reason"] = why
        return plan

    def finish_and_merge(self, task_id: str) -> dict[str, Any]:
        """``finish`` and then fast-forward the current branch. Everything that can refuse is checked before the first file is touched."""
        plan = self.merge_preview(task_id)
        if not (plan["can_merge"] or plan.get("merged")):
            return {**plan, "status": "blocked"}
        cleaned = self.finish(task_id)
        if cleaned["status"] == "blocked":
            return {**plan, **cleaned}
        if plan["merged"]:
            return {**plan, "status": "already_merged"}
        try:
            self.executor.git.fast_forward(plan["commit"])
        except GitError as e:
            return {**plan, "status": "merge_failed", "reason": f"작업 폴더는 정리했지만 합치지 못했습니다(내용은 브랜치 {plan['branch']} 에 그대로 있음): {e}"}
        self._log(self._load(task_id), "merged", branch=plan["branch"], into=plan["current"], commit=plan["commit"])
        return {**plan, "status": "merged", "merged": True}

    # ---------------------------------------------------------------- resources
    def policy_summary(self) -> dict[str, Any]:
        return self.inspect_project()["policy"]

    def task_summary(self, task_id: str) -> dict[str, Any]:
        record = self._load(task_id)
        run = record.run
        return {
            "task_id": record.id,
            "task": run.task_text,
            "risk": run.risk.level.value if run.risk else None,
            "diff_sha": record.diff_sha,
            "rounds": record.review_rounds,
            "gates": self._gate_status(record),
            "branch": run.branch,
            "commit": run.commit,
        }
