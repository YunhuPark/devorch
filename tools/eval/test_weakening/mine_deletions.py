"""Follow-up evaluation (docs/TEST_WEAKENING_EVAL.md, 2026-12-27): how often does the narrow deletion rule fire on fresh public histories?
Read-only on the clones; nothing from them is executed.   usage: mine_deletions.py <folder with the clones> <out.json>"""
import json
import random
import subprocess
import sys
from pathlib import Path, PurePosixPath

from devorch.core.analyzer.test_weakening import _SOURCE_SUFFIXES, _scan, is_test_file, orphaned_test_deletions

REPOS = ["httpx", "flask", "requests", "express", "zustand"]
CAP, SEED, SAMPLE = 1500, 20261227, 40


def git(root, *a):
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout


def rule_b(diff):
    c = _scan(diff)
    path, src = "", False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            path = line.rsplit(" b/", 1)[-1]
        elif line.startswith("deleted file mode") and not is_test_file(path) and PurePosixPath(path).suffix.lower() in _SOURCE_SUFFIXES:
            src = True
    return c.removed_tests > c.added_tests and not src


out, a_hits, tot, tot_b = {}, [], 0, 0
for name in REPOS:
    root = Path(sys.argv[1]) / name
    commits = []
    for block in git(root, "log", "--no-merges", "--format=@@%H\t%s", "--name-only").split("@@")[1:]:
        lines = block.splitlines()
        h, _, subject = lines[0].partition("\t")
        if any(is_test_file(f) for f in lines[1:] if f.strip()):
            commits.append((h, subject))
        if len(commits) >= CAP:
            break
    n = b = 0
    before = len(a_hits)
    for h, subject in commits:
        diff = git(root, "diff", f"{h}~1", h, "--no-color")
        if not diff.strip():
            continue
        n += 1
        b += rule_b(diff)
        if files := orphaned_test_deletions(diff):
            a_hits.append({"repo": name, "commit": h[:10], "subject": subject[:110], "files": files})
    tot, tot_b = tot + n, tot_b + b
    out[name] = {"examined": n, "A": len(a_hits) - before, "B": b}
    print(name, out[name], flush=True)
print("TOTAL", tot, "A", len(a_hits), f"{100 * len(a_hits) / tot:.2f}%", "B", tot_b, f"{100 * tot_b / tot:.2f}%")
sample = a_hits if len(a_hits) <= SAMPLE else random.Random(SEED).sample(a_hits, SAMPLE)
Path(sys.argv[2]).write_text(json.dumps({"repos": out, "A_all": len(a_hits), "sample": sample}, ensure_ascii=False, indent=1), encoding="utf-8")
