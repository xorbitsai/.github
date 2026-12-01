#!/usr/bin/env python3
"""Label and milestone policy for xorbitsai repositories.

Stdlib only. Replaces the label/milestone behaviour of the retired XprobeBot
(``bot/github/editor.py`` and ``bot/github/milestone.py`` in xorbitsai/bot).

Modes
-----
``item``              Apply the policy to one issue or pull request.
``milestone-closed``  Move open items of a closed milestone to the earliest
                      open milestone.

Item data is always re-fetched through the API, so the script never trusts
(or interpolates) event payload text. It never checks out or runs PR code.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, Iterable, List, Optional, Tuple

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")

# Same table as the old bot, plus the long conventional-commit spellings
# (docs/test/build/refactor). Matching is case-insensitive.
PREFIX_TO_LABELS: Dict[str, str] = {
    "FEAT": "feature",
    "FEATURE": "feature",
    "ENH": "enhancement",
    "BUG": "bug",
    "FIX": "bug",
    "DOC": "documentation",
    "DOCS": "documentation",
    "TST": "testing",
    "TEST": "testing",
    "BLD": "build",
    "BUILD": "build",
    "PERF": "enhancement",
    "TYP": "enhancement",
    "CLN": "enhancement",
    "REF": "refactor",
    "REFACTOR": "refactor",
}
# Labels owned by the title-prefix policy. Only these are ever removed.
# `gpu` is add-only, as in the old bot.
POLICY_LABELS = sorted(set(PREFIX_TO_LABELS.values()))
GPU_WORDS = ("gpu", "cuda", "cupy", "cudf")
_CONVENTIONAL = re.compile(r"^([a-zA-Z]+)(?:\([^)]*\))?!?$")


def expected_labels(title: str, body: Optional[str]) -> List[str]:
    """Labels the title/body call for, de-duplicated, in a stable order."""
    title = title or ""
    out: List[str] = []
    if ":" in title:
        prefix_part = title.split(":", 1)[0].strip()
        m = _CONVENTIONAL.match(prefix_part)
        prefix = m.group(1).upper() if m else prefix_part.upper()
        if label := PREFIX_TO_LABELS.get(prefix):
            out.append(label)
    start, end = title.find("["), title.find("]")
    if start != -1 and end > start:
        if label := PREFIX_TO_LABELS.get(title[start + 1 : end].strip().upper()):
            out.append(label)
    for text in (title, body or ""):
        low = text.lower()
        if any(w in low for w in GPU_WORDS):
            out.append("gpu")
            break
    return list(dict.fromkeys(out))


def earliest_milestone(milestones: Iterable[dict]) -> Optional[dict]:
    """Earliest-created open milestone, or None."""
    open_ms = [m for m in milestones if m.get("state", "open") == "open"]
    return min(open_ms, key=lambda m: (m["created_at"], m["number"]), default=None)


def plan_item(
    item: dict,
    milestones: Iterable[dict],
    *,
    is_pr: bool,
    skip_removal_on_issues: bool = False,
    attach_milestone: bool = True,
) -> dict:
    """Pure function: what to add/remove/attach for one item."""
    current = [l["name"] for l in item.get("labels", [])]
    expected = expected_labels(item.get("title"), item.get("body"))
    add = [l for l in expected if l not in current]
    remove = [l for l in POLICY_LABELS if l in current and l not in expected]
    if skip_removal_on_issues and not is_pr:
        remove = []
    milestone = None
    if attach_milestone and not item.get("milestone"):
        milestone = earliest_milestone(milestones)
    return {
        "add": add,
        "remove": remove,
        "milestone": milestone["number"] if milestone else None,
        "milestone_title": milestone["title"] if milestone else None,
    }


def plan_milestone_closed(
    issues: Iterable[dict], milestones: Iterable[dict], closed_number: int
) -> dict:
    """Pure function: which open items move to which open milestone."""
    target = earliest_milestone(m for m in milestones if m["number"] != closed_number)
    if target is None:
        return {"target": None, "move": [], "skipped_stale": []}
    move, stale = [], []
    for it in issues:
        names = [l["name"] for l in it.get("labels", [])]
        (stale if "stale" in names else move).append(it["number"])
    return {"target": target["number"], "target_title": target["title"], "move": move, "skipped_stale": stale}


class GitHub:
    def __init__(self, repo: str, token: Optional[str], dry_run: bool):
        self.repo, self.token, self.dry_run = repo, token, dry_run

    def _req(self, method: str, path: str, data: Optional[dict] = None):
        url = path if path.startswith("http") else f"{API}/repos/{self.repo}{path}"
        req = urllib.request.Request(url, method=method)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, body, timeout=30) as resp:
            raw = resp.read()
            return (json.loads(raw) if raw else None), resp.headers

    def get(self, path: str):
        return self._req("GET", path)[0]

    def get_all(self, path: str) -> list:
        out, url = [], f"{API}/repos/{self.repo}{path}"
        url += ("&" if "?" in path else "?") + "per_page=100"
        while url:
            page, headers = self._req("GET", url)
            out.extend(page)
            m = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("Link", ""))
            url = m.group(1) if m else None
        return out

    def write(self, method: str, path: str, data: Optional[dict] = None) -> bool:
        """Write call. Failures warn instead of failing the job."""
        if self.dry_run:
            return True
        try:
            self._req(method, path, data)
            return True
        except urllib.error.HTTPError as e:
            if method == "DELETE" and e.code == 404:  # label already gone
                return True
            print(f"::warning::{method} {path} failed: HTTP {e.code} {e.read()[:200]!r}")
            return False


def milestone_state(gh: GitHub, number: int) -> str:
    return gh.get(f"/milestones/{number}").get("state", "open")


def attach_milestone(gh: GitHub, number: int, planned: Optional[int]) -> Optional[int]:
    """Attach `planned` to the item and converge if it closed meanwhile.

    After the write the destination is re-read. If it closed in the meantime
    (late successful write), its items are migrated; if the write was rejected
    because it closed, the earliest open milestone is re-selected. Returns the
    milestone number the item was last assigned to, if any.
    """
    tried: Optional[int] = None
    for _ in range(5):
        if planned is None:
            return tried
        tried = planned
        ok = gh.write("PATCH", f"/issues/{number}", {"milestone": planned})
        if gh.dry_run:
            return planned
        if ok:
            if milestone_state(gh, planned) != "open":  # landed on a closed one
                run_milestone_closed(gh, planned)
            return planned
        nxt = earliest_milestone(gh.get_all("/milestones?state=open"))
        planned = nxt["number"] if nxt and nxt["number"] != planned else None
    return tried


def run_item(gh: GitHub, number: int, args) -> dict:
    item = gh.get(f"/issues/{number}")  # works for issues and PRs
    is_pr = "pull_request" in item
    milestones = gh.get_all("/milestones?state=open")
    plan = plan_item(
        item,
        milestones,
        is_pr=is_pr,
        skip_removal_on_issues=args.skip_removal_on_issues,
        attach_milestone=args.attach_milestone,
    )
    plan.update(number=number, kind="pr" if is_pr else "issue", title=item["title"])
    if plan["add"]:
        gh.write("POST", f"/issues/{number}/labels", {"labels": plan["add"]})
    for name in plan["remove"]:
        gh.write("DELETE", f"/issues/{number}/labels/{urllib.parse.quote(name, safe='')}")
    if plan["milestone"] is not None:
        attach_milestone(gh, number, plan["milestone"])
    return plan


MAX_RECONCILE_STEPS = 50  # safety bound; each step consumes one closed milestone


def run_milestone_closed(gh: GitHub, closed_number: int) -> dict:
    """Move open non-stale items out of a closed milestone, converging even if
    destinations close while we work: after each move the destination is
    re-read, and a closed destination (late arrivals) and the source (rejected
    writes) are scanned again, iteratively and without a fixed depth."""
    first_plan: Optional[dict] = None
    pending = [closed_number]
    seen_steps = 0
    while pending and seen_steps < MAX_RECONCILE_STEPS:
        seen_steps += 1
        source = pending.pop()
        milestones = gh.get_all("/milestones?state=open")
        issues = gh.get_all(f"/issues?milestone={source}&state=open")  # includes PRs
        plan = plan_milestone_closed(issues, milestones, source)
        first_plan = first_plan or plan
        if plan["target"] is None:
            print("no open milestone; nothing to move")
            continue
        for number in plan["move"]:
            gh.write("PATCH", f"/issues/{number}", {"milestone": plan["target"]})
        if gh.dry_run or not plan["move"]:
            continue
        if milestone_state(gh, plan["target"]) != "open":
            print(f"destination {plan['target']} closed mid-run; reconciling")
            pending += [source, plan["target"]]
    return first_plan or {"target": None, "move": [], "skipped_stale": []}


def parse_numbers(spec: str) -> List[int]:
    out: List[int] = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return out


def event_target(event_name: str, payload: dict) -> Tuple[str, int]:
    """(mode, number) from a webhook payload; only numbers are taken from it."""
    if event_name == "milestone":
        return "milestone-closed", int(payload["milestone"]["number"])
    obj = payload.get("pull_request") or payload.get("issue")
    return "item", int(obj["number"])


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    p.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME"))
    p.add_argument("--event-path", default=os.environ.get("GITHUB_EVENT_PATH"))
    p.add_argument("--numbers", help="manual item numbers, e.g. 6235-6250,6300 (instead of an event)")
    p.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    p.add_argument("--skip-removal-on-issues", action="store_true")
    p.add_argument("--no-attach-milestone", dest="attach_milestone", action="store_false")
    args = p.parse_args(argv)
    if not args.repo:
        p.error("--repo (or GITHUB_REPOSITORY) is required")
    gh = GitHub(args.repo, os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"), args.dry_run)

    if args.numbers:
        jobs = [("item", n) for n in parse_numbers(args.numbers)]
    else:
        with open(args.event_path) as f:
            jobs = [event_target(args.event_name, json.load(f))]
    for mode, number in jobs:
        plan = run_item(gh, number, args) if mode == "item" else run_milestone_closed(gh, number)
        print(("[dry-run] " if args.dry_run else "") + json.dumps(plan, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
