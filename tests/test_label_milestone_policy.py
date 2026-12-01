import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import label_milestone_policy as p  # noqa: E402


def ms(number, title, created, state="open"):
    return {"number": number, "title": title, "created_at": created, "state": state}


MILESTONES = [
    ms(58, "unreleased", "2026-11-18T13:25:51Z"),
    ms(57, "v4.x", "2026-10-16T23:11:19Z"),
    ms(50, "old", "2026-01-01T00:00:00Z", state="closed"),
]


class ExpectedLabels(unittest.TestCase):
    def check(self, title, want, body=""):
        self.assertEqual(p.expected_labels(title, body), want, title)

    def test_prefix_table(self):
        for title, label in [
            ("FEAT: x", "feature"), ("feature: x", "feature"),
            ("ENH: x", "enhancement"), ("PERF: x", "enhancement"),
            ("TYP: x", "enhancement"), ("CLN: x", "enhancement"),
            ("BUG: x", "bug"), ("fix: x", "bug"),
            ("DOC: x", "documentation"), ("docs: x", "documentation"),
            ("TST: x", "testing"), ("test: x", "testing"),
            ("BLD: x", "build"), ("build: x", "build"),
            ("REF: x", "refactor"), ("refactor: x", "refactor"),
        ]:
            self.check(title, [label])

    def test_scope_breaking_and_brackets(self):
        self.check("feat(rag): x", ["feature"])
        self.check("FIX(web)!: x", ["bug"])
        self.check("[BUG] x", ["bug"])
        self.check("[feat] x", ["feature"])
        self.check("BUG: [ENH] x", ["bug", "enhancement"])

    def test_no_label(self):
        self.check("ci: x", [])
        self.check("chore(deps): x", [])
        self.check("update readme", [])
        self.check("see this: fix", [])
        self.check("", [])
        self.check("fix x: y", [])  # prefix has a space, not a type

    def test_gpu(self):
        self.check("feat: CUDA support", ["feature", "gpu"])
        self.check("x", ["gpu"], body="needs a GPU")
        self.check("x", ["gpu"], body="cupy and cudf")
        self.check("x", [], body=None)


class PlanItem(unittest.TestCase):
    def item(self, title, labels=(), milestone=None, body=""):
        return {"title": title, "body": body, "milestone": milestone,
                "labels": [{"name": n} for n in labels]}

    def test_adds_and_attaches_earliest_open_milestone(self):
        plan = p.plan_item(self.item("FEAT: x"), MILESTONES, is_pr=True)
        self.assertEqual(plan["add"], ["feature"])
        self.assertEqual(plan["milestone"], 57)  # created first; closed one ignored

    def test_existing_milestone_and_labels_untouched(self):
        plan = p.plan_item(self.item("FEAT: x", ["feature"], milestone={"number": 9}),
                           MILESTONES, is_pr=True)
        self.assertEqual((plan["add"], plan["remove"], plan["milestone"]), ([], [], None))

    def test_removes_stale_policy_labels_only(self):
        plan = p.plan_item(self.item("FIX: x", ["feature", "gpu", "help wanted"]),
                           MILESTONES, is_pr=True)
        self.assertEqual(plan["add"], ["bug"])
        self.assertEqual(plan["remove"], ["feature"])  # gpu and unrelated labels stay

    def test_skip_removal_applies_to_issues_only(self):
        it = self.item("FIX: x", ["feature"])
        self.assertEqual(p.plan_item(it, MILESTONES, is_pr=False, skip_removal_on_issues=True)["remove"], [])
        self.assertEqual(p.plan_item(it, MILESTONES, is_pr=True, skip_removal_on_issues=True)["remove"], ["feature"])
        self.assertEqual(p.plan_item(it, MILESTONES, is_pr=False)["remove"], ["feature"])

    def test_no_open_milestone_or_disabled(self):
        self.assertIsNone(p.plan_item(self.item("x"), [], is_pr=True)["milestone"])
        self.assertIsNone(p.plan_item(self.item("x"), MILESTONES, is_pr=True, attach_milestone=False)["milestone"])


class MilestoneClosed(unittest.TestCase):
    def test_moves_non_stale_to_earliest_open(self):
        issues = [{"number": 1, "labels": []},
                  {"number": 2, "labels": [{"name": "stale"}]},
                  {"number": 3, "labels": [{"name": "bug"}]}]
        open_ms = [ms(57, "v4.x", "2026-10-16T00:00:00Z"), ms(58, "u", "2026-11-18T00:00:00Z"),
                   ms(40, "closing", "2020-01-01T00:00:00Z")]
        plan = p.plan_milestone_closed(issues, open_ms, closed_number=40)
        self.assertEqual((plan["target"], plan["move"], plan["skipped_stale"]), (57, [1, 3], [2]))

    def test_no_open_milestone_is_noop(self):
        plan = p.plan_milestone_closed([{"number": 1, "labels": []}], [], closed_number=40)
        self.assertEqual((plan["target"], plan["move"]), (None, []))

    def test_closed_milestone_never_the_target(self):
        plan = p.plan_milestone_closed([{"number": 1, "labels": []}],
                                       [ms(40, "closing", "2020-01-01T00:00:00Z")], closed_number=40)
        self.assertIsNone(plan["target"])


class Misc(unittest.TestCase):
    def test_parse_numbers(self):
        self.assertEqual(p.parse_numbers("3-5, 9"), [3, 4, 5, 9])

    def test_event_target(self):
        self.assertEqual(p.event_target("pull_request_target", {"pull_request": {"number": 7}}), ("item", 7))
        self.assertEqual(p.event_target("issues", {"issue": {"number": 8}}), ("item", 8))
        self.assertEqual(p.event_target("milestone", {"milestone": {"number": 3}}), ("milestone-closed", 3))

    def test_dry_run_never_writes(self):
        gh = p.GitHub("o/r", None, dry_run=True)
        gh._req = lambda *a, **k: self.fail("network call in dry-run write")
        self.assertTrue(gh.write("POST", "/issues/1/labels", {"labels": ["bug"]}))


if __name__ == "__main__":
    unittest.main()


class FakeGH(p.GitHub):
    """Adapter-level fake: serves paged milestones and records writes."""

    def __init__(self, pages, milestone_states=None):
        super().__init__("o/r", None, dry_run=False)
        self.pages, self.writes, self.states = pages, [], milestone_states or {}
        self.issues = {}

    def _req(self, method, path, data=None):
        if method != "GET":
            self.writes.append((method, path, data))
            return None, {}
        if "/milestones?" in path:
            m = re.search(r"[?&]page=(\d+)", path)
            n = int(m.group(1)) if m else 1
            link = f'<{p.API}/repos/o/r/milestones?state=open&per_page=100&page={n + 1}>; rel="next"' if n < len(self.pages) else ""
            return self.pages[n - 1], {"Link": link}
        if "/milestones/" in path:
            return {"state": self.states.get(int(path.rsplit("/", 1)[1]), "open")}, {}
        if "/issues?milestone=" in path:
            num = int(path.split("milestone=")[1].split("&")[0])
            return self.issues.get(num, []), {}
        raise AssertionError(path)


class Adapter(unittest.TestCase):
    def test_earliest_milestone_on_later_page_is_found(self):
        gh = FakeGH([[ms(2, "new", "2026-05-01T00:00:00Z")], [ms(1, "oldest", "2020-01-01T00:00:00Z")]])
        self.assertEqual(p.earliest_milestone(gh.get_all("/milestones?state=open"))["number"], 1)

    def test_close_reconciles_when_destination_closed_mid_run(self):
        gh = FakeGH([[ms(2, "B", "2026-01-01T00:00:00Z")]], milestone_states={2: "closed"})
        gh.issues = {1: [{"number": 10, "labels": []}], 2: []}
        p.run_milestone_closed(gh, 1)
        patches = [w for w in gh.writes if w[0] == "PATCH"]
        self.assertTrue(patches and patches[0][2] == {"milestone": 2})
        self.assertGreater(len(patches), 1)  # re-ran for A and B; bounded by depth

    def test_close_without_race_moves_once(self):
        gh = FakeGH([[ms(2, "B", "2026-01-01T00:00:00Z")]])
        gh.issues = {1: [{"number": 10, "labels": []}]}
        p.run_milestone_closed(gh, 1)
        self.assertEqual(len([w for w in gh.writes if w[0] == "PATCH"]), 1)
