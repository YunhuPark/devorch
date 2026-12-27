"""Agent / Model Router — maps a risk level (plus policy rules) to a verification plan."""

from __future__ import annotations

from collections.abc import Iterable

from devorch.config import Policy
from devorch.core.policy.approval_policy import approval_required
from devorch.core.router.authorship import Author, independent_reviewers
from devorch.core.router.cost_model import (
    DEFAULT_DIFF_CHARS_PER_FILE,
    Prices,
    assumed_prompt_counts,
    estimate_counts,
    estimate_implementation,
)
from devorch.models import (
    CostLine,
    ImpactReport,
    RiskAssessment,
    RiskLevel,
    RoutingPlan,
    RoutingStep,
    TaskAnalysis,
    TaskType,
)

PURPOSES = {
    "implementation": "코드 구현 / 최종 통합",
    "review": "코드 리뷰",
    "security": "보안 리뷰",
    "architecture": "아키텍처 리뷰",
}

VERIFICATION_LEVELS = ["BASIC", "STANDARD", "STRICT", "STRICT+HUMAN"]


def _estimate(
    policy: Policy,
    steps: list[RoutingStep],
    task_text: str = "",
    n_direct_files: int = 1,
    prices: Prices | None = None,
    implementation_counts: tuple[int, int] | None = None,
) -> tuple[float, float, list[CostLine], list[str]]:
    """Cost = reviewer calls by tokens x price where a price is configured, flat fallback otherwise (and always for the
    implementation step, which has never been measured). Returns (cost, latency, per-step breakdown, notes); the
    low/high bounds are the sums of the per-step ranges (``CostLine.usd_low/usd_high``)."""
    cost_table = policy.estimates.get("cost_usd", {})
    lat_table = policy.estimates.get("latency_s", {})
    chars_per_file = policy.estimates.get("assumed", {}).get("diff_chars_per_file", DEFAULT_DIFF_CHARS_PER_FILE)
    a_chars, n_chars = assumed_prompt_counts(task_text, n_direct_files, chars_per_file)
    lines: list[CostLine] = []
    unmeasured: set[str] = set()
    impl_tokens = False
    for s in steps:
        fixed = cost_table.get(s.provider, 0.0)
        flat = CostLine(role=s.role, provider=s.provider, usd=fixed, usd_low=fixed, usd_high=fixed, basis="기본 고정값")
        if s.role == "implementation":
            e = estimate_implementation(s.provider, *implementation_counts, prices, max_output_tokens=policy.limits.implementation_max_tokens) if implementation_counts else None
            if e is None or e.usd is None:
                lines.append(flat)  # no price or no prompt size: the old flat default, never measured
            else:
                impl_tokens = True
                lines.append(
                    CostLine(
                        role=s.role, provider=s.provider, usd=round(e.usd, 6), usd_low=round(e.usd_low, 6), usd_high=round(e.usd_high, 6),
                        basis="토큰×단가(구현: 출력은 가정)", input_tokens=e.input_tokens, output_tokens=e.output_tokens,
                    )
                )
            continue
        e = estimate_counts(s.provider, a_chars, n_chars, prices, max_output_tokens=policy.limits.review_max_tokens)
        if e.usd is None:
            lines.append(flat)
            continue
        if not e.measured:
            unmeasured.add(s.provider)
        basis = "토큰×단가" if e.measured else "토큰×단가(미측정 가정)"
        lines.append(
            CostLine(
                role=s.role, provider=s.provider, usd=round(e.usd, 6), usd_low=round(e.usd_low, 6), usd_high=round(e.usd_high, 6),
                basis=basis, input_tokens=e.input_tokens, output_tokens=e.output_tokens,
            )
        )
    impl = next((s for s in steps if s.role == "implementation"), None)
    impl_lat = lat_table.get(impl.provider, 0.0) if impl else 0.0
    # reviewers run in parallel
    review_lat = max((lat_table.get(s.provider, 0.0) for s in steps if s.role != "implementation"), default=0.0)

    notes: list[str] = []
    token_based = [x for x in lines if x.basis.startswith("토큰")]
    if token_based:
        notes.append(
            "비용 추정 근거: 리뷰어 호출은 토큰×단가 — 입력은 실제 diff 4건과 벤치마크로 확인(±5~10%), 출력(생각 토큰 포함)은 편차가 커서 범위(낮음~높음)로 표시. "
            "구현 단계와 단가가 없는 provider는 기본 고정값(실측 아님, 범위 없음). "
            f"diff 크기는 아직 없어서 직접 영향 파일 {max(1, n_direct_files)}개 × {chars_per_file:.0f}자로 가정함 — 실제 diff 크기에 따라 달라지고 약 1만 2천 토큰보다 큰 diff는 검증되지 않았음."
        )
        if unmeasured:
            notes.append(f"{', '.join(sorted(unmeasured))}: 토큰 계수를 측정한 적이 없어 가정값을 씀(미측정).")
        if impl_tokens:
            notes.append(
                "구현 단계: 입력은 실제 파일 내용 크기로 계산하고 출력(diff 길이)은 가정한 범위입니다 — 실측은 작은 수정 1건(입력 265 / 출력 182 토큰)뿐이라 큰 변경의 출력은 검증되지 않았음."
            )
    else:
        notes.append("비용/시간은 policy.estimates의 기본 고정값 기반(실측 아님, 작은 diff의 리뷰 호출 기준으로는 약 7~8배 큼). 단가를 설정하면 토큰×단가로 계산함")
    return round(sum(x.usd for x in lines), 6), round(impl_lat + review_lat, 1), lines, notes


def plan_routing(
    analysis: TaskAnalysis,
    risk: RiskAssessment,
    impact: ImpactReport | None,
    policy: Policy,
    prices: Prices | None = None,
    implementation_counts: tuple[int, int] | None = None,
    author: Author | None = None,
    available: Iterable[str] = (),
) -> RoutingPlan:
    """``author``/``available`` (MCP flow, where the client agent writes the code): who wrote it, and which providers can be called right now."""
    level = risk.level
    roles = dict(policy.rules[level.value])
    notes: list[str] = []

    if author is not None and author.vendors:
        roles["implementation"] = author.vendors[0]
    implementer = roles["implementation"]
    authors = set(author.vendors) if author is not None and author.vendors else {implementer}

    # Policy: security-sensitive work needs an external security review.
    sec_areas = set(policy.security.security_areas)
    touches_security = any(a.value in sec_areas for a in analysis.areas) or bool(impact and impact.security_impact)
    if policy.security.require_external_review and touches_security and "security" not in roles:
        provider = policy.default_roles.get("security", "openai")
        roles["security"] = provider
        notes.append("보안 민감 작업 → 외부 보안 리뷰 추가(policy.security.require_external_review)")

    def swap_same_company() -> None:
        nonlocal roles
        if author is None or not policy.avoid_same_vendor_review:
            return
        # Only companies the owner already named in the policy: code must not go to one they never chose, even if its key happens to be set.
        named = [p for rule in policy.rules.values() for p in rule.values()] + list(policy.default_roles.values())
        usable = set(available)
        roles, swapped = independent_reviewers(roles, author, [p for p in named if p in usable])
        notes.extend(n for n in swapped if n not in notes)

    swap_same_company()

    # Policy: critical work needs N independent reviewers (distinct providers, not the implementer).
    if level is RiskLevel.CRITICAL:
        needed = policy.critical.required_reviewers

        def independent() -> set[str]:
            return {p for r, p in roles.items() if r != "implementation" and p not in authors}

        for role in ("security", "architecture", "review"):
            if len(independent()) >= needed:
                break
            if role not in roles:
                roles[role] = policy.default_roles.get(role, "openai")
                swap_same_company()
        if len(independent()) < needed:
            notes.append(
                f"critical은 독립 리뷰어 {needed}명이 필요하지만 정책상 {len(independent())}명만 구성 가능"
                " — policy.yaml의 rules/default_roles를 확인하세요"
            )

    order = ["implementation", "review", "security", "architecture"]
    ordered = sorted(roles.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else len(order))
    steps = [RoutingStep(role=r, provider=p, purpose=PURPOSES.get(r, r)) for r, p in ordered]

    needs_approval, reasons = approval_required(level, analysis, impact, policy)

    reviewers = [s for s in steps if s.role != "implementation"]
    if not reviewers:
        verification = VERIFICATION_LEVELS[0]
    elif len({s.provider for s in reviewers}) == 1 and len(reviewers) == 1:
        verification = VERIFICATION_LEVELS[1]
    else:
        verification = VERIFICATION_LEVELS[2]
    if needs_approval:
        verification = VERIFICATION_LEVELS[3] if reviewers else "BASIC+HUMAN"

    cost, latency, breakdown, cost_notes = _estimate(
        policy, steps, task_text=analysis.text, n_direct_files=len(impact.direct_files) if impact else 1, prices=prices,
        implementation_counts=implementation_counts,
    )
    notes += cost_notes

    return RoutingPlan(
        level=level,
        steps=steps,
        requires_human_approval=needs_approval,
        approval_reasons=reasons,
        run_tests=analysis.task_type is not TaskType.DOCS,
        verification_level=verification,
        estimated_cost_usd=cost,
        estimated_cost_low_usd=round(sum(x.usd_low for x in breakdown), 6),
        estimated_cost_high_usd=round(sum(x.usd_high for x in breakdown), 6),
        estimated_latency_s=latency,
        cost_breakdown=breakdown,
        notes=notes,
    )
