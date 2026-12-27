"""Who wrote the change, and which reviewers are therefore not independent of the author.

In the MCP flow DevOrch does not write the code, so it used to assume the policy's ``implementation`` provider did: a change written by a GPT model was
reviewed by OpenAI without anyone noticing. Models of one company may share blind spots (an assumption — DevOrch has NOT measured that a reviewer from
another company finds more).

Two hints, neither of them proof: the model name the agent declares, and the client program that connected. They can only change WHO reviews. Risk level,
tests and human approval never depend on them, so a false claim cannot loosen a gate. If the hints disagree, both companies are avoided.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

_VENDORS = {
    "claude": re.compile(r"claude|anthropic", re.I),
    "openai": re.compile(r"\bgpt|openai|codex|chatgpt|(?<![a-z0-9])o[1-9](?![a-z0-9])", re.I),
    "gemini": re.compile(r"gemini|gemma", re.I),
}
MAX_MODEL_CHARS = 80


@dataclass(frozen=True)
class Author:
    model: str = ""  # as declared, cleaned; "" = not declared
    vendors: tuple[str, ...] = ()  # providers to keep away from the review; empty = unknown
    source: str = "unknown"  # declared | client | mismatch | unknown

    @property
    def label(self) -> str:
        if self.source == "mismatch":
            return f"{self.model} (접속 프로그램과 다름)"
        return self.model or (f"{self.vendors[0]} (접속 프로그램으로 추정)" if self.source == "client" else "알 수 없음")


def vendor_of(name: str | None) -> str | None:
    """Our provider name for a model/client name; None if unknown or if it names more than one company."""
    hits = [v for v, rx in _VENDORS.items() if rx.search(name or "")]
    return hits[0] if len(hits) == 1 else None


def clean_model(name: str | None) -> str:
    """The declared name made safe to store and print (it comes from the agent, i.e. from whatever that agent was reading)."""
    return "".join(c for c in str(name or "") if c.isprintable()).strip()[:MAX_MODEL_CHARS]


def identify(declared: str | None, client: str | None = None) -> Author:
    model = clean_model(declared)
    said, seen = vendor_of(model), vendor_of(client)
    if said and seen and said != seen:
        return Author(model, (said, seen), "mismatch")
    if said:
        return Author(model, (said,), "declared")
    if seen:
        return Author(model, (seen,), "client")
    return Author(model)


def independent_reviewers(roles: dict[str, str], author: Author, candidates: Iterable[str]) -> tuple[dict[str, str], list[str]]:
    """(roles, notes): reviewers from the author's company replaced by one of ``candidates``, preferring a provider that does not review yet.

    A reviewer that cannot be replaced stays (a same-company review beats none) and the note says so."""
    if not author.vendors:
        return dict(roles), []
    out, notes = dict(roles), []
    pool = [c for c in dict.fromkeys(candidates) if c not in author.vendors]
    for role, provider in roles.items():
        if role == "implementation" or provider not in author.vendors:
            continue
        busy = {p for r, p in out.items() if r not in ("implementation", role)}
        new = next((c for c in pool if c not in busy), pool[0] if pool else None)
        if new is None:
            notes.append(f"독립성 주의: {role} 리뷰어({provider})가 작성 모델과 같은 회사입니다. 바꿀 수 있는 다른 회사 리뷰어가 없어 그대로 진행합니다")
            continue
        out[role] = new
        notes.append(f"작성 모델({author.label})과 같은 회사라서 {role} 리뷰어를 바꿈: {provider} → {new}" + (" (다른 역할과 같은 모델이라 리뷰어끼리는 독립이 아님)" if new in busy else ""))
    return out, notes
