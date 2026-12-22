"""The repository screen, gate by gate.

Every fixture here is a repository that actually failed a hand screen on
2026-09-03: OpenBB on freshness, freqtrade on a single recurring collaborator,
ccxt on generated Python, hummingbot on a compiler. See
https://github.com/wolfgang-aura/Mailman/issues/35.
"""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

from mailman.cli import main
from mailman.screen import (
    direct_push_share,
    forbids_duplicate_pull_requests,
    load_screen,
    render_screen,
    requires_issue_label,
    requires_prior_discussion,
    screen_repository,
    screen_shortlist,
)


def _days_ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def _pull(number: int, *, author: str, merged_days_ago: int | None) -> dict:
    return {
        "number": number,
        "title": f"fix {number}",
        "user": {"login": author, "type": "User"},
        "author_association": "CONTRIBUTOR",
        "merged_at": None if merged_days_ago is None else _days_ago(merged_days_ago),
        "closed_at": _days_ago(merged_days_ago or 1),
        "state": "closed",
        "head": {"ref": f"fix-{number}"},
        "body": "",
    }


def _issue(
    number: int, *, days_old: int = 3, assignee: object = None, labels: object = None
) -> dict:
    return {
        "number": number,
        "title": f"bug {number}",
        "created_at": _days_ago(days_old),
        "assignee": assignee,
        "labels": labels or [],
        "comments": 0,
    }


def _labeled(name: str, actor: str) -> dict:
    return {
        "event": "labeled",
        "actor": {"login": actor, "type": "User"},
        "label": {"name": name},
        "created_at": _days_ago(1),
    }


def _cross_reference(number: int, *, state: str, merged: bool = False) -> dict:
    return {
        "event": "cross-referenced",
        "source": {
            "issue": {
                "html_url": f"https://github.com/example/project/pull/{number}",
                "state": state,
                "pull_request": {"merged_at": _days_ago(1) if merged else None},
            }
        },
    }


def _outside_pull(
    number: int,
    *,
    opened_days_ago: int,
    author: str = "carol",
    association: str = "CONTRIBUTOR",
    account_type: str = "User",
    merged: bool = False,
    closed: bool = False,
) -> dict:
    """A pull request as `pulls?state=all` lists it, decided three days after opening."""
    decided = merged or closed
    decided_at = _days_ago(max(opened_days_ago - 3, 0)) if decided else None
    return {
        "number": number,
        "title": f"fix {number}",
        "user": {"login": author, "type": account_type},
        "author_association": association,
        "created_at": _days_ago(opened_days_ago),
        "merged_at": decided_at if merged else None,
        "closed_at": decided_at,
        "state": "closed" if decided else "open",
        "head": {"ref": f"fix-{number}"},
        "body": "",
    }


def _response(
    days_ago: int,
    *,
    login: str = "maint",
    association: str = "MEMBER",
    account_type: str = "User",
    field: str = "submitted_at",
) -> dict:
    """One review or comment row, stamped in whichever field its endpoint uses."""
    return {
        "user": {"login": login, "type": account_type},
        "author_association": association,
        field: _days_ago(days_ago),
        "body": "looking",
    }


#: Three outside pull requests in the window, each reviewed a day after it
#: opened. The default fixture is responsive so that every other gate's test
#: still passes on it.
RESPONSIVE_PULLS = [
    _outside_pull(101, opened_days_ago=30, merged=True),
    _outside_pull(102, opened_days_ago=20, merged=True),
    _outside_pull(103, opened_days_ago=10),
]
RESPONSIVE_REVIEWS = {101: [_response(29)], 102: [_response(19)], 103: [_response(9)]}


def _contents(text: str) -> dict:
    return {
        "encoding": "base64",
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    }


class _Result:
    def __init__(self, stdout: str, exit_code: int = 0) -> None:
        self.stdout = stdout
        self.stderr = ""
        self.exit_code = exit_code
        self.timed_out = False

    def to_dict(self) -> dict:
        return {"exit_code": self.exit_code}


HEALTHY_WORKFLOW = "jobs:\n  test:\n    steps:\n      - run: pytest -q\n"
PUBLISH_WORKFLOW = "jobs:\n  publish:\n    steps:\n      - run: twine upload dist/*\n"


class FakePages:
    """Answer the https pages the policy gate follows, from canned HTML."""

    def __init__(self, pages: dict[str, str] | None = None) -> None:
        self.pages = pages or {}
        self.fetched: list[str] = []

    def __call__(self, url: str, timeout_seconds: float) -> _Result:
        self.fetched.append(url)
        body = self.pages.get(url)
        if body is None:
            return _Result("", exit_code=1)
        return _Result(body)


class FakeGitHub:
    """Answer the paths the screen asks for, from a dict of canned payloads."""

    def __init__(self, **overrides) -> None:
        self.closed_pulls = overrides.pop(
            "closed_pulls",
            [
                _pull(1, author="alice", merged_days_ago=2),
                _pull(2, author="bob", merged_days_ago=20),
            ],
        )
        self.open_pulls = overrides.pop("open_pulls", [])
        #: What `pulls?state=all` lists, which the responsiveness gate reads.
        self.all_pulls = overrides.pop("all_pulls", RESPONSIVE_PULLS)
        #: Reviews and inline review comments per pull request number.
        self.reviews = overrides.pop("reviews", RESPONSIVE_REVIEWS)
        self.review_comments = overrides.pop("review_comments", {})
        self.commits = overrides.pop(
            "commits", [{"sha": f"c{index}"} for index in range(12)]
        )
        #: The shas the repository pushed straight to the default branch, which
        #: the API answers for by naming no pull request.
        self.direct_pushes = set(overrides.pop("direct_pushes", ()))
        self.issues = overrides.pop("issues", [_issue(10), _issue(11)])
        self.issue_comments = overrides.pop("issue_comments", {})
        #: Timeline events per issue number: labels and cross-references.
        self.timelines = overrides.pop("timelines", {})
        self.languages = overrides.pop("languages", {"Python": 100000})
        self.workflows = overrides.pop(
            "workflows", {"ci.yml": HEALTHY_WORKFLOW}
        )
        self.root = overrides.pop("root", [{"name": "pyproject.toml"}])
        self.policies = overrides.pop("policies", {})
        self.assignment_matches = overrides.pop("assignment_matches", 0)
        self.assignment_pulls = overrides.pop("assignment_pulls", [])
        #: Open issues and pull requests with "policy" in the title. #220.
        self.policy_proposals = overrides.pop("policy_proposals", [])
        #: Commit status contexts per head sha. Mailman #440.
        self.statuses = overrides.pop("statuses", {})
        self.check_runs = overrides.pop("check_runs", {})
        self.meta = overrides.pop(
            "meta",
            {
                "full_name": "example/project",
                "stargazers_count": 4200,
                "default_branch": "main",
                "archived": False,
                "created_at": _days_ago(1500),
                "fork": False,
            },
        )
        self.missing_workflows = overrides.pop("missing_workflows", False)
        #: Who merged recent pull requests, answered to the GraphQL query.
        #: None answers it with `meta`, which names nobody.
        self.mergers = overrides.pop("mergers", None)
        assert not overrides, f"unexpected fixture keys: {sorted(overrides)}"
        self.asked: list[str] = []

    def __call__(self, arguments, **keywords):
        path = arguments[-1]
        self.asked.append(path)
        return _Result(json.dumps(self._payload(path)))

    def _payload(self, path: str):
        if path.startswith("query=") and self.mergers is not None:
            nodes = [
                {"mergedBy": {"login": login, "__typename": kind}}
                for login, kind in self.mergers
            ]
            return {"data": {"repository": {"pullRequests": {"nodes": nodes}}}}
        base = path.split("?", 1)[0]
        if "/commits/" in base and base.endswith("/status"):
            sha = base.rsplit("/", 2)[-2]
            return {"statuses": [{"context": c} for c in self.statuses.get(sha, [])]}
        if "/commits/" in base and base.endswith("/check-runs"):
            sha = base.rsplit("/", 2)[-2]
            return {"check_runs": [{"name": n} for n in self.check_runs.get(sha, [])]}
        if base == "search/issues" and "policy" in path:
            return {
                "total_count": len(self.policy_proposals),
                "items": self.policy_proposals,
            }
        if base == "search/issues":
            return {
                "total_count": self.assignment_matches,
                "items": self.assignment_pulls,
            }
        if base.endswith("/languages"):
            return self.languages
        if "/contents/.github/workflows/" in base:
            name = base.rsplit("/", 1)[-1]
            return _contents(self.workflows.get(name, ""))
        if base.endswith("/contents/.github/workflows"):
            if self.missing_workflows:
                return {"message": "Not Found"}
            return [{"name": name} for name in self.workflows]
        if "/contents/" in base:
            relative = base.split("/contents/", 1)[1]
            # "owner/repo:path" answers for that repository alone.
            repository = base.split("/contents/", 1)[0].split("repos/", 1)[-1]
            if f"{repository}:{relative}" in self.policies:
                return _contents(self.policies[f"{repository}:{relative}"])
            if relative in self.policies:
                return _contents(self.policies[relative])
            inside = [key for key in self.policies if key.startswith(relative + "/")]
            if inside:
                return [
                    {"name": key[len(relative) + 1 :], "path": key, "type": "file"}
                    for key in inside
                    if "/" not in key[len(relative) + 1 :]
                ]
            return {"message": "Not Found"}
        if base.endswith("/contents"):
            return self.root
        if "/commits/" in base and base.endswith("/pulls"):
            sha = base.rsplit("/", 2)[-2]
            return [] if sha in self.direct_pushes else [{"number": 1}]
        if base.endswith("/commits"):
            return self.commits if "page=1" in path or "page=" not in path else []
        if base.endswith("/reviews"):
            number = int(base.rsplit("/", 2)[-2])
            return self.reviews.get(number, [])
        if "/pulls/" in base and base.endswith("/comments"):
            number = int(base.rsplit("/", 2)[-2])
            return self.review_comments.get(number, [])
        if "/pulls" in base:
            if "state=all" in path:
                rows = self.all_pulls
            else:
                rows = self.open_pulls if "state=open" in path else self.closed_pulls
            return rows if "page=1" in path or "page=" not in path else []
        if base.endswith("/timeline"):
            number = int(base.rsplit("/", 2)[-2])
            return self.timelines.get(number, []) if "page=1" in path or "page=" not in path else []
        if "/comments" in base:
            # repos/<slug>/issues/<number>/comments, one thread per call.
            number = int(base.rsplit("/", 2)[-2])
            return self.issue_comments.get(number, [])
        if "/issues" in base:
            return self.issues if "page=1" in path or "page=" not in path else []
        return self.meta


def _named(record: dict, name: str) -> dict:
    """Look a gate up by name. Positions shift whenever a gate is added."""
    return next(gate for gate in record["gates"] if gate["name"] == name)


def _screen(
    root: Path, gh: FakeGitHub, pages: FakePages | None = None, **keywords
) -> dict:
    return screen_repository(
        "https://github.com/example/project.git",
        data_root=root,
        executable="gh",
        working_directory=root,
        _execute=gh,
        _fetch=pages or FakePages(),
        **keywords,
    )


class ScreenTests(unittest.TestCase):
    def test_a_healthy_repository_passes_every_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            record = _screen(root, FakeGitHub())

            self.assertTrue(record["success"])
            self.assertEqual(record["verdict"], "pass")
            self.assertEqual(record["failed_gates"], [])
            self.assertEqual(load_screen(root, "example/project"), record)
        self.assertIn("worth a run", render_screen(record))

    def test_a_renamed_repository_is_screened_under_its_current_name(self) -> None:
        # pandera-dev/pandera redirects to unionai-oss/pandera, and issue
        # search answered 422 for the old name. Mailman #301.
        meta = {"full_name": "renamed/project", "stargazers_count": 4200,
                "default_branch": "main", "archived": False,
                "created_at": _days_ago(1500), "fork": False}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gh = FakeGitHub(meta=meta)
            record = _screen(root, gh)
            stored = load_screen(root, "renamed/project")

        self.assertEqual(record["repository"], "renamed/project")
        self.assertEqual(record["renamed_from"], "example/project")
        self.assertIsNotNone(stored)
        self.assertEqual(gh.asked[0], "repos/example/project")
        self.assertFalse([path for path in gh.asked[1:] if "example" in path])

    def test_a_repository_already_refused_skips_the_costly_gates(self) -> None:
        # 2026-09-29: 11 of 23 screens failed pure-python, policy or host and
        # still paid ~150 reads each for saturation and responsiveness.
        with tempfile.TemporaryDirectory() as temporary:
            healthy = FakeGitHub()
            _screen(Path(temporary), healthy)
        with tempfile.TemporaryDirectory() as temporary:
            refused = FakeGitHub(languages={"TypeScript": 900000, "Python": 100000})
            record = _screen(Path(temporary), refused)

        self.assertEqual(record["verdict"], "fail")
        self.assertEqual(record["failed_gates"], ["pure-python"])
        for name in ("saturation", "direct-push", "responsiveness"):
            gate = _named(record, name)
            self.assertTrue(gate["data"]["skipped"])
            self.assertFalse(gate["blocking"])
            self.assertIn("pure-python", gate["detail"])
        self.assertLess(len(refused.asked), len(healthy.asked))

    def test_the_screen_records_who_merges_in_one_graphql_call(self) -> None:
        # Mailman #203: marimo's mscolnick merges with a private membership,
        # so GitHub calls him CONTRIBUTOR. The screen stores the mergers for
        # every later maintainer check.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gh = FakeGitHub(
                mergers=[
                    ("mscolnick", "User"),
                    ("renovate", "Bot"),
                    ("akshayka", "User"),
                ]
            )
            record = _screen(root, gh)
            stored = load_screen(root, "example/project")

        self.assertEqual(record["maintainer_logins"], ["akshayka", "mscolnick"])
        self.assertTrue(record["maintainer_logins_read"])
        self.assertEqual(stored["maintainer_logins"], ["akshayka", "mscolnick"])
        queries = [path for path in gh.asked if path.startswith("query=")]
        self.assertEqual(len(queries), 1)
        self.assertIn('owner: "example", name: "project"', queries[0])

    def test_a_refused_repository_reads_mergers_once_for_freshness(self) -> None:
        # Freshness needs the mergers to tell private-member staff from
        # outsiders (#239), so the one GraphQL read happens before any gate.
        with tempfile.TemporaryDirectory() as temporary:
            gh = FakeGitHub(
                languages={"TypeScript": 900000, "Python": 100000},
                mergers=[("mscolnick", "User")],
            )
            record = _screen(Path(temporary), gh)

        self.assertEqual(record["verdict"], "fail")
        self.assertEqual(record["maintainer_logins"], ["mscolnick"])
        queries = [path for path in gh.asked if path.startswith("query=")]
        self.assertEqual(len(queries), 1)

    def test_repeated_assignment_bot_closures_reject_the_repository(self) -> None:
        marker = {
            "user": {"login": "policy[bot]", "type": "Bot"},
            "body": "<!-- require-issue-link --> Closed because you are not assigned.",
        }
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    assignment_matches=637,
                    assignment_pulls=[{"number": 91}],
                    issue_comments={91: [marker]},
                ),
            )

        self.assertEqual(record["verdict"], "fail")
        self.assertIn("assignment", record["failed_gates"])
        gate = _named(record, "assignment")
        self.assertEqual(gate["data"]["marker"], "require-issue-link")
        self.assertEqual(gate["data"]["verified_occurrences"], 1)
        self.assertIn("#91", gate["detail"])

    def test_a_workflow_that_closes_unassigned_pull_requests_rejects(self) -> None:
        # pydantic/pydantic-ai#8164 and #7146 were closed by pr-guard.yml,
        # which the screen passed on 2026-09-14 because no marker matched.
        guard = (
            "name: PR Guard\n"
            "on: pull_request_target\n"
            "jobs:\n"
            "  guard:\n"
            "    steps:\n"
            "      - run: |\n"
            "          # Contributors should discuss and be assigned an issue before\n"
            "          # opening a PR. Issue and bot authors are exempt from this requirement.\n"
            "          gh pr comment $PR --body 'please wait to be assigned before opening a PR.'\n"
            "          gh pr close $PR\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(workflows={"ci.yml": HEALTHY_WORKFLOW, "pr-guard.yml": guard}),
            )

        self.assertEqual(record["verdict"], "fail")
        self.assertIn("assignment", record["failed_gates"])
        gate = _named(record, "assignment")
        self.assertEqual(gate["data"]["workflow_rule"]["workflow"], "pr-guard.yml")
        self.assertTrue(gate["data"]["workflow_rule"]["issue_author_exempt"])
        self.assertIn("pr-guard.yml", gate["detail"])
        self.assertIn("issue authors", gate["detail"])

    def test_a_workflow_requiring_an_approval_command_is_recorded_not_failed(
        self,
    ) -> None:
        # huggingface/peft triage_prs.yml. Mailman #417.
        triage = (
            "name: Triage PRs\n"
            "# Outside PRs must link an open issue approved by a maintainer with\n"
            '# "/peft-triage: approved" on its own line.\n'
            "# PRs without approval are closed with an explanation.\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    workflows={"ci.yml": HEALTHY_WORKFLOW, "triage_prs.yml": triage}
                ),
            )

        self.assertNotIn("triage-approval", record["failed_gates"])
        gate = _named(record, "triage-approval")
        self.assertEqual(gate["data"]["command"], "/peft-triage: approved")
        self.assertIn("triage_prs.yml", gate["detail"])

    def test_loose_search_hits_without_the_exact_marker_do_not_reject(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    assignment_matches=3,
                    assignment_pulls=[{"number": 91}],
                    issue_comments={
                        91: [{"user": {"type": "Bot"}, "body": "issue link"}]
                    },
                ),
            )

        self.assertNotIn("assignment", record["failed_gates"])

    def test_a_repository_with_no_recent_outside_merge_fails_first(self) -> None:
        # OpenBB-finance/OpenBB: 72.6k stars. Its last outside merge was six
        # weeks back when screened, inside today's 365-day window, so the
        # fixture puts the latest merge past it.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[
                        _pull(1, author="alice", merged_days_ago=380),
                        _pull(2, author="bob", merged_days_ago=400),
                    ]
                ),
            )

        self.assertEqual(record["verdict"], "fail")
        self.assertIn("freshness", record["failed_gates"])
        freshness = _named(record, "freshness")
        self.assertEqual(freshness["data"]["merges_in_window"], 0)
        self.assertIn("no outside human merge", freshness["detail"])

    def test_outside_merges_four_months_back_are_an_open_door(self) -> None:
        # Sixty days left 96 of 679 screens failing on freshness alone; two
        # strangers merged 100 and 130 days ago is a door that opens, and
        # their authors count even though both are past ninety days.
        # https://github.com/wolfgang-aura/Mailman/issues/317
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[
                        _pull(1, author="alice", merged_days_ago=100),
                        _pull(2, author="bob", merged_days_ago=130),
                    ]
                ),
            )
        freshness = _named(record, "freshness")

        self.assertNotIn("freshness", record["failed_gates"])
        self.assertEqual(freshness["data"]["window_days"], 365)
        self.assertEqual(freshness["data"]["pattern_days"], 365)
        self.assertEqual(freshness["data"]["distinct_outside_authors"], 2)

    def test_one_recurring_collaborator_is_not_an_open_door(self) -> None:
        # freqtrade/freqtrade merged yesterday, and every outside merge for
        # three years belongs to the same person.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[
                        _pull(1, author="solo", merged_days_ago=1),
                        _pull(2, author="solo", merged_days_ago=9),
                        _pull(3, author="solo", merged_days_ago=30),
                    ]
                ),
            )
        freshness = _named(record, "freshness")

        self.assertEqual(record["verdict"], "fail")
        self.assertIn("freshness", record["failed_gates"])
        self.assertEqual(freshness["data"]["distinct_outside_authors"], 1)
        self.assertEqual(freshness["data"]["top_author"], "solo")
        self.assertIn("recurring collaborator", freshness["detail"])

    def test_one_dominant_author_with_a_trickle_still_fails(self) -> None:
        # A second name appearing once does not make a repository open.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[
                        _pull(n, author="solo", merged_days_ago=n)
                        for n in range(1, 10)
                    ]
                    + [_pull(99, author="visitor", merged_days_ago=40)]
                ),
            )
        freshness = _named(record, "freshness")

        self.assertIn("freshness", record["failed_gates"])
        self.assertEqual(freshness["data"]["distinct_outside_authors"], 2)
        self.assertGreaterEqual(freshness["data"]["top_author_share"], 0.8)
        self.assertIn("trickle", freshness["detail"])

    def test_one_prolific_author_among_many_merged_strangers_passes(self) -> None:
        # pypa/pipx on 2026-09-29: one account wrote 82% of 137 outside merges
        # in ninety days, and 22 other authors were merged too. That is not a
        # trickle. https://github.com/wolfgang-aura/Mailman/issues/270
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[
                        _pull(n, author="prolific", merged_days_ago=1 + n % 80)
                        for n in range(1, 46)
                    ]
                    + [
                        _pull(100 + n, author=f"visitor{n}", merged_days_ago=2 + n)
                        for n in range(6)
                    ]
                ),
            )
        freshness = _named(record, "freshness")

        self.assertGreaterEqual(freshness["data"]["top_author_share"], 0.8)
        self.assertNotIn("freshness", record["failed_gates"])

    def test_a_window_carried_by_one_frequent_author_fails(self) -> None:
        # freqtrade/freqtrade on 2026-09-04: three merges inside fourteen days,
        # all by stash86, who wrote 48% of the twenty-five outside merges in
        # ninety days. Thirteen distinct authors over the longer window made it
        # pass. https://github.com/wolfgang-aura/Mailman/issues/42
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[
                        _pull(1, author="stash86", merged_days_ago=1),
                        _pull(2, author="stash86", merged_days_ago=2),
                        _pull(3, author="stash86", merged_days_ago=3),
                    ]
                    + [
                        _pull(10 + n, author="stash86", merged_days_ago=20 + n)
                        for n in range(3)
                    ]
                    + [
                        _pull(20 + n, author=f"visitor{n}", merged_days_ago=30 + n)
                        for n in range(6)
                    ]
                ),
                window_days=14,
            )
        freshness = _named(record, "freshness")

        self.assertIn("freshness", record["failed_gates"])
        self.assertEqual(freshness["data"]["distinct_outside_authors"], 7)
        self.assertEqual(freshness["data"]["authors_in_window"], ["stash86"])
        self.assertIn("every one of the 3 merge(s)", freshness["detail"])
        self.assertIn("stash86", freshness["detail"])

    def test_a_single_window_author_on_a_small_sample_still_passes(self) -> None:
        # A share over two merges is arithmetic, not evidence about the project.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), FakeGitHub(), window_days=14)

        self.assertEqual(record["verdict"], "pass")
        self.assertEqual(_named(record, "freshness")["data"]["authors_in_window"], ["alice"])

    def test_a_pass_names_the_authors_it_counted_and_the_bots_it_did_not(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[
                        _pull(1, author="alice", merged_days_ago=2),
                        _pull(2, author="bob", merged_days_ago=3),
                        _pull(3, author="dependabot[bot]", merged_days_ago=1),
                        _pull(4, author="freqtrade-bot", merged_days_ago=1),
                    ]
                ),
            )
        freshness = _named(record, "freshness")

        self.assertEqual(freshness["data"]["authors_in_window"], ["alice", "bob"])
        self.assertEqual(
            freshness["data"]["excluded_bot_authors"],
            ["dependabot[bot]", "freqtrade-bot"],
        )
        self.assertIn("alice, bob", freshness["detail"])
        self.assertIn("excluded dependabot[bot], freqtrade-bot", freshness["detail"])

    def test_merges_by_people_who_merge_pull_requests_are_not_outside(self) -> None:
        # biolab/orange3 on 2026-09-30: every "outside" merge in 45 days was by
        # janezd or ales-erjavec, core developers whose membership is private,
        # so GitHub calls them CONTRIBUTOR. Both merge other people's pull
        # requests. #239.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[
                        _pull(1, author="janezd", merged_days_ago=2),
                        _pull(2, author="ales-erjavec", merged_days_ago=9),
                        _pull(3, author="janezd", merged_days_ago=20),
                    ],
                    mergers=[("janezd", "User"), ("ales-erjavec", "User")],
                ),
            )
        freshness = _named(record, "freshness")

        self.assertIn("freshness", record["failed_gates"])
        self.assertEqual(freshness["data"]["merges_in_window"], 0)
        self.assertEqual(
            freshness["data"]["excluded_staff_authors"], ["ales-erjavec", "janezd"]
        )
        self.assertIn("excluded staff ales-erjavec, janezd", freshness["detail"])

    def test_an_unreadable_closed_pull_list_is_not_reported_as_no_merges(self) -> None:
        # morpheus65535/bazarr on 2026-09-30: the page failed to parse and the
        # gate said "latest is none found" about a repository that merged a
        # dozen fork pull requests that week. #242.
        class Unparseable(FakeGitHub):
            def __call__(self, arguments, **keywords):
                if "state=closed" in arguments[-1]:
                    self.asked.append(arguments[-1])
                    return _Result('[{"body": "api_key=[REDACTED],"user"')
                return super().__call__(arguments, **keywords)

        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), Unparseable())
        freshness = _named(record, "freshness")

        self.assertFalse(freshness["passed"])
        self.assertTrue(freshness["data"]["closed_pulls_unread"])
        self.assertIn("could not be read", freshness["detail"])
        self.assertNotIn("none found", freshness["detail"])

    def test_a_branch_pushed_to_the_repository_itself_is_not_outside(self) -> None:
        # streamlit/streamlit: sfc-gh-* staff push their branches to
        # streamlit/streamlit, which needs write access. A stranger's branch
        # lives in a fork. #239.
        staff = _pull(1, author="sfc-gh-staff", merged_days_ago=2)
        staff["head"]["repo"] = {"full_name": "example/project"}
        visitor = _pull(2, author="visitor", merged_days_ago=3)
        visitor["head"]["repo"] = {"full_name": "visitor/project"}
        other = _pull(3, author="other", merged_days_ago=20)
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary), FakeGitHub(closed_pulls=[staff, visitor, other])
            )
        freshness = _named(record, "freshness")

        self.assertNotIn("freshness", record["failed_gates"])
        self.assertEqual(freshness["data"]["authors_in_window"], ["other", "visitor"])
        self.assertEqual(freshness["data"]["excluded_staff_authors"], ["sfc-gh-staff"])

    def test_a_broadly_shared_repository_passes_despite_a_leading_author(self) -> None:
        # freqtrade sits near 0.44 with fourteen authors and is genuinely open.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[
                        _pull(1, author="lead", merged_days_ago=1),
                        _pull(2, author="lead", merged_days_ago=5),
                        _pull(3, author="second", merged_days_ago=20),
                        _pull(4, author="third", merged_days_ago=30),
                        _pull(5, author="fourth", merged_days_ago=40),
                    ]
                ),
                window_days=14,
            )
        freshness = _named(record, "freshness")

        self.assertNotIn("freshness", record["failed_gates"])
        self.assertEqual(freshness["data"]["distinct_authors_in_window"], 1)
        self.assertIn("by 1 author(s)", freshness["detail"])

    def test_a_custom_test_script_counts_as_running_tests(self) -> None:
        # ccxt/ccxt runs its Python suite as `npm run test-base-rest-py`, which
        # the first version of this gate read as no tests at all.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    workflows={
                        "python.yml": (
                            "jobs:\n  build:\n    steps:\n"
                            "    - name: Run Base Tests\n"
                            "      run: npm run test-base-rest-py\n"
                        )
                    }
                ),
            )

        self.assertNotIn("ci", record["failed_gates"])
        self.assertIn("python.yml", _named(record, "ci")["data"]["workflows_running_tests"])

    def test_a_workflow_that_only_publishes_fails_the_ci_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(workflows={"release.yml": PUBLISH_WORKFLOW}),
            )

        self.assertIn("ci", record["failed_gates"])
        self.assertIn("none of them runs a test suite", _named(record, "ci")["detail"])

    def test_no_workflows_at_all_fails_the_ci_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary), FakeGitHub(workflows={}, missing_workflows=True)
            )

        self.assertIn("ci", record["failed_gates"])

    def test_generated_python_fails_the_language_gate(self) -> None:
        # ccxt/ccxt: the Python is generated from TypeScript, so a patch to it
        # is thrown away by the next build.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(languages={"TypeScript": 900000, "Python": 100000}),
            )
        gate = _named(record, "pure-python")

        self.assertIn("pure-python", record["failed_gates"])
        self.assertIn("TypeScript is the majority", gate["detail"])
        self.assertEqual(gate["data"]["python_share"], 0.1)

    def test_notebooks_do_not_count_against_the_language_gate(self) -> None:
        # domokane/FinancePy: notebooks with saved outputs outweigh the library
        # by bytes, and nothing generates Python from a notebook.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    languages={"Jupyter Notebook": 780000, "Python": 220000}
                ),
            )
        gate = _named(record, "pure-python")

        self.assertNotIn("pure-python", record["failed_gates"])
        self.assertEqual(gate["data"]["python_share"], 1.0)

    def test_a_compiled_extension_fails_the_language_gate(self) -> None:
        # hummingbot/hummingbot is a Cython core, and this host has no compiler.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(languages={"Python": 700000, "Cython": 400000}),
            )

        self.assertIn("pure-python", record["failed_gates"])
        self.assertIn("compiler is in the build", _named(record, "pure-python")["detail"])

    def _optional_extension(self, pages: FakePages, languages: dict[str, int]) -> dict:
        # falconry/falcon: setup.py compiles Cython when it can, and PyPI ships
        # falcon-4.3.1-py3-none-any.whl for everyone else.
        # https://github.com/wolfgang-aura/Mailman/issues/175
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    languages=languages,
                    root=[{"name": "pyproject.toml"}, {"name": "setup.py"}],
                    policies={
                        "pyproject.toml": (
                            "[build-system]\n"
                            'requires = ["setuptools>=61", "cython>=3.0.8"]\n'
                            '[project]\nname = "falcon"\n'
                        )
                    },
                ),
                pages,
            )
        return _named(record, "pure-python") | {"failed": record["failed_gates"]}

    def test_an_optional_extension_with_a_pure_wheel_passes(self) -> None:
        pages = FakePages(
            {
                "https://pypi.org/pypi/falcon/json": json.dumps(
                    {
                        "urls": [
                            {"filename": "falcon-4.3.1-cp314-cp314-win_amd64.whl"},
                            {"filename": "falcon-4.3.1-py3-none-any.whl"},
                        ]
                    }
                )
            }
        )
        gate = self._optional_extension(pages, {"Python": 2000000, "Cython": 40000})

        self.assertNotIn("pure-python", gate["failed"], gate["detail"])
        self.assertEqual(gate["data"]["environment_plan"], "source-tree")
        self.assertEqual(gate["data"]["pure_wheel"], "falcon-4.3.1-py3-none-any.whl")

    def test_a_compiled_project_without_a_pure_wheel_still_fails(self) -> None:
        pages = FakePages(
            {
                "https://pypi.org/pypi/falcon/json": json.dumps(
                    {"urls": [{"filename": "falcon-4.3.1-cp314-cp314-win_amd64.whl"}]}
                )
            }
        )
        gate = self._optional_extension(pages, {"Python": 2000000, "Cython": 40000})

        self.assertIn("pure-python", gate["failed"])

    def test_a_release_list_past_the_page_cap_reads_the_latest_version(self) -> None:
        # sqlalchemy/sqlalchemy: the full document is 5.3 MB and the page
        # fetch stops at 2 MB, so the body arrives cut off mid-release-list.
        truncated = '{"info": {"name": "falcon", "version": "4.3.1"}, "releases": {"0.1": [{'
        pages = FakePages(
            {
                "https://pypi.org/pypi/falcon/json": truncated,
                "https://pypi.org/pypi/falcon/4.3.1/json": json.dumps(
                    {"urls": [{"filename": "falcon-4.3.1-py3-none-any.whl"}]}
                ),
            }
        )
        gate = self._optional_extension(pages, {"Python": 2000000, "Cython": 40000})

        self.assertNotIn("pure-python", gate["failed"], gate["detail"])
        self.assertEqual(gate["data"]["pure_wheel"], "falcon-4.3.1-py3-none-any.whl")

    def test_rust_fails_even_with_a_pure_wheel(self) -> None:
        pages = FakePages(
            {
                "https://pypi.org/pypi/falcon/json": json.dumps(
                    {"urls": [{"filename": "falcon-4.3.1-py3-none-any.whl"}]}
                )
            }
        )
        gate = self._optional_extension(pages, {"Python": 2000000, "Rust": 40000})

        self.assertIn("pure-python", gate["failed"])

    def test_compiled_fixture_bytes_under_a_pure_back_end_pass(self) -> None:
        # sphinx-doc/sphinx: 245 bytes of Cython and 87 of C are test fixtures,
        # the build is flit_core, and the Makefile builds the docs.
        # https://github.com/wolfgang-aura/Mailman/issues/100
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    languages={"Python": 4879591, "Cython": 245, "C": 87},
                    root=[{"name": "pyproject.toml"}, {"name": "Makefile"}],
                    policies={
                        "pyproject.toml": (
                            "[build-system]\n"
                            'requires = ["flit_core>=3.12"]\n'
                            'build-backend = "flit_core.buildapi"\n'
                        )
                    },
                ),
            )
        gate = _named(record, "pure-python")

        self.assertNotIn("pure-python", record["failed_gates"], gate["detail"])
        self.assertEqual(gate["data"]["compiled_share"], 0.0)
        self.assertIn("fixtures", gate["detail"])

    def test_compiled_fixture_bytes_beside_a_setup_py_still_fail(self) -> None:
        # The same 332 bytes with a setup.py at the root may be an ext_modules
        # entry, and this host cannot find out by building it.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    languages={"Python": 4879591, "Cython": 245},
                    root=[{"name": "pyproject.toml"}, {"name": "setup.py"}],
                ),
            )

        self.assertIn("pure-python", record["failed_gates"])

    def test_a_rust_workspace_fails_the_language_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    languages={"Python": 800000, "Rust": 300000},
                    root=[{"name": "pyproject.toml"}, {"name": "Cargo.toml"}],
                ),
            )

        self.assertIn("pure-python", record["failed_gates"])
        self.assertIn("Cargo.toml", _named(record, "pure-python")["data"]["root_markers"])

    def test_a_cython_build_back_end_fails_even_at_100_percent_python(self) -> None:
        # pmorissette/bt is every-file-a-.py and compiles bt/core.py through a
        # build hook. https://github.com/wolfgang-aura/Mailman/issues/44
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    languages={"Python": 100000},
                    # `policies` answers any /contents/<path> lookup.
                    policies={
                        "pyproject.toml": (
                            "[build-system]\n"
                            'requires = ["hatchling", "Cython>=0.29.25"]\n'
                            'build-backend = "hatchling.build"\n'
                        )
                    },
                ),
            )
        gate = _named(record, "pure-python")

        self.assertIn("pure-python", record["failed_gates"])
        self.assertEqual(gate["data"]["build_requires_compilers"], ["cython"])
        self.assertIn("compiler is in the build back end", gate["detail"])
        self.assertIn("Cython>=0.29.25", gate["detail"])

    def test_a_wheel_only_hook_passes_with_a_source_tree_plan(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "pyproject.toml": (
                            "[build-system]\n"
                            'requires = ["hatchling", "hatch-cython", "Cython"]\n'
                            "\n"
                            "[tool.hatch.build.targets.wheel.hooks.cython]\n"
                            'dependencies = ["hatch-cython"]\n'
                        )
                    }
                ),
            )
        gate = _named(record, "pure-python")

        self.assertEqual(record["verdict"], "pass")
        self.assertEqual(gate["data"]["environment_plan"], "source-tree")
        self.assertIn("hooks.cython", gate["data"]["wheel_only_hook"])
        self.assertIn("source-tree", gate["detail"])

    def test_hatch_cython_in_requires_alone_is_not_read_as_a_wheel_only_hook(
        self,
    ) -> None:
        # The requires line names the hook package. Only a configured hook table
        # means the source tree stays importable.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "pyproject.toml": (
                            "[build-system]\n"
                            'requires = ["hatchling", "hatch-cython"]\n'
                        )
                    }
                ),
            )
        gate = _named(record, "pure-python")

        self.assertIsNone(gate["data"]["wheel_only_hook"])
        self.assertIn("pure-python", record["failed_gates"])

    def test_a_frappe_app_fails_the_host_gate(self) -> None:
        # frappe/erpnext passed every gate on 2026-09-18; its tests need a
        # bench with MariaDB, Redis and a site, none of which this host has.
        # Mailman #121.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "pyproject.toml": (
                            '[project]\nname = "erpnext"\n'
                            'dependencies = [\n    "pycountry~=22.3.5",\n]\n\n'
                            '[tool.bench.frappe-dependencies]\n'
                            'frappe = ">=17.0.0-dev,<18.0.0"\n'
                        )
                    }
                ),
            )
        gate = _named(record, "host")

        self.assertEqual(record["verdict"], "fail")
        self.assertIn("host", record["failed_gates"])
        self.assertIn("bench", gate["detail"])
        self.assertEqual(gate["data"]["required_unrunnable"], ["frappe"])

    def test_a_project_requiring_ansible_core_fails_the_host_gate(self) -> None:
        # ansible/ansible-lint passed on 2026-09-28; ansible-core imports fcntl
        # and grp, so nothing ran once the environment was built. Mailman #228.
        for pyproject in (
            '[project]\nname = "ansible-lint"\ndependencies = [\n'
            '    "ansible-core>=2.16.19,!=2.17.*",\n]\n',
            '[project]\nname = "ansible-core"\ndependencies = ["jinja2"]\n',
        ):
            with self.subTest(pyproject=pyproject.splitlines()[1]):
                with tempfile.TemporaryDirectory() as temporary:
                    record = _screen(
                        Path(temporary),
                        FakeGitHub(policies={"pyproject.toml": pyproject}),
                    )
                gate = _named(record, "host")

                self.assertIn("host", record["failed_gates"])
                self.assertIn("fcntl", gate["detail"])
                self.assertEqual(gate["data"]["required_unrunnable"], ["ansible-core"])

    def test_a_required_package_application_control_blocks_fails_the_host_gate(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "pyproject.toml": (
                            '[project]\nname = "pymc"\n'
                            'dependencies = ["numpy>=1.25", "numba>=0.58; '
                            'python_version < \'3.13\'"]\n'
                        )
                    }
                ),
            )
        gate = _named(record, "host")

        self.assertIn("host", record["failed_gates"])
        self.assertEqual(gate["data"]["required_blocked"], ["numba"])
        self.assertIn("Application Control", gate["detail"])

    def test_a_web3_project_fails_the_host_gate(self) -> None:
        # ApeWorX/ape on 2026-09-25: the environment built, then every import
        # died on ckzg, which eth-account loads and web3 imports.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "pyproject.toml": (
                            '[project]\nname = "eth-ape"\n'
                            'dependencies = ["eth-account>=0.11.3,<0.14", '
                            '"web3[tester]>=7.12.1,<8"]\n'
                        )
                    }
                ),
            )
        gate = _named(record, "host")

        self.assertIn("host", record["failed_gates"])
        self.assertEqual(gate["data"]["required_blocked"], ["eth-account", "web3"])
        self.assertIn("ckzg", gate["detail"])

    def test_a_jax_project_fails_the_host_gate(self) -> None:
        # pyro-ppl/numpyro on 2026-10-02: the environment built, then
        # `import jax` died on jaxlib's blocked DLLs, on 3.14 and 3.12 alike.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "pyproject.toml": (
                            '[project]\nname = "numpyro"\n'
                            'dependencies = ["jax>=0.4.25", "jaxlib>=0.4.25", '
                            '"multipledispatch", "numpy", "tqdm"]\n'
                        )
                    }
                ),
            )
        gate = _named(record, "host")

        self.assertIn("host", record["failed_gates"])
        self.assertEqual(gate["data"]["required_blocked"], ["jax", "jaxlib"])
        self.assertIn("jaxlib", gate["detail"])

    def test_a_blocked_package_in_an_extra_warns_without_failing(self) -> None:
        # electrum's Qt window needs PyQt6, which is an extra; the crash we
        # picked was in that window. The screen cannot know which issue comes
        # next, so it warns and records the extra for the pre-screen.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "pyproject.toml": (
                            '[project]\nname = "wallet"\n'
                            'dependencies = ["aiohttp>=3.11"]\n'
                            '[project.optional-dependencies]\n'
                            'gui = ["PyQt6>=6.4", "qdarkstyle>=3.2"]\n'
                        )
                    }
                ),
            )
        gate = _named(record, "host")

        self.assertEqual(record["verdict"], "pass")
        self.assertFalse(gate["passed"])
        self.assertFalse(gate["blocking"])
        self.assertEqual(gate["data"]["optional_blocked"], ["pyqt6"])

    def test_electrums_native_library_shim_fails_the_host_gate(self) -> None:
        # spesmilo/electrum#10969, 2026-09-16: the screen passed, then
        # `import electrum_ecc` raised "Failed to load libsecp256k1". The
        # pin lives in contrib/requirements, not in a pyproject. Mailman #94.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    root=[{"name": "setup.py"}, {"name": "contrib"}],
                    policies={
                        "contrib/requirements/requirements.txt": (
                            "# runtime\nqrcode\nelectrum_ecc>=0.0.4,<0.1\n"
                            "pyobjc; sys_platform == 'darwin'\n"
                        )
                    },
                ),
            )
        gate = _named(record, "host")

        self.assertIn("host", record["failed_gates"])
        self.assertEqual(gate["data"]["native_shims"], ["electrum-ecc"])
        self.assertIn("libsecp256k1", gate["detail"])

    def test_a_required_package_with_no_wheel_fails_the_host_gate(self) -> None:
        pages = FakePages(
            {
                "https://pypi.org/pypi/linuxonly/json": json.dumps(
                    {
                        "urls": [
                            {"filename": "linuxonly-1.0.tar.gz"},
                            {"filename": "linuxonly-1.0-cp314-cp314-manylinux_2_28_x86_64.whl"},
                        ]
                    }
                ),
                "https://pypi.org/pypi/pure/json": json.dumps(
                    {"urls": [{"filename": "pure-2.0-py3-none-any.whl"}]}
                ),
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "pyproject.toml": (
                            '[project]\nname = "p"\n'
                            'dependencies = ["linuxonly>=1", "pure", "unlisted"]\n'
                        )
                    }
                ),
                pages,
            )
        gate = _named(record, "host")

        self.assertIn("host", record["failed_gates"])
        self.assertEqual(
            [row["package"] for row in gate["data"]["no_wheel"]], ["linuxonly"]
        )
        self.assertEqual(gate["data"]["pypi_unchecked"], ["unlisted"])
        self.assertIn("linuxonly", gate["detail"])

    def test_a_package_that_publishes_only_an_sdist_does_not_fail_the_host_gate(self) -> None:
        # dstack requires `cursor`, which ships only an sdist and builds
        # without a compiler; the environment step installs it under
        # --prefer-binary. Mailman #479.
        pages = FakePages(
            {
                "https://pypi.org/pypi/cursor/json": json.dumps(
                    {"urls": [{"filename": "cursor-1.3.5.tar.gz"}]}
                ),
                "https://pypi.org/pypi/pure/json": json.dumps(
                    {"urls": [{"filename": "pure-2.0-py3-none-any.whl"}]}
                ),
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "pyproject.toml": (
                            '[project]\nname = "p"\n'
                            'dependencies = ["cursor", "pure"]\n'
                        )
                    }
                ),
                pages,
            )
        gate = _named(record, "host")

        self.assertNotIn("host", record["failed_gates"])
        self.assertEqual(gate["data"]["no_wheel"], [])
        self.assertEqual(gate["data"]["sdist_only"], ["cursor"])

    def test_a_macos_only_pyproject_dependency_is_not_required_here(self) -> None:
        # pyvista lists pyobjc-framework-Cocoa for darwin only; the host gate
        # failed it for having no Windows wheel. Mailman #382.
        pages = FakePages(
            {
                "https://pypi.org/pypi/maconly/json": json.dumps(
                    {"urls": [{"filename": "maconly-1.0-cp314-cp314-macosx_11_0_arm64.whl"}]}
                ),
                "https://pypi.org/pypi/pure/json": json.dumps(
                    {"urls": [{"filename": "pure-2.0-py3-none-any.whl"}]}
                ),
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "pyproject.toml": (
                            '[project]\nname = "p"\n'
                            'dependencies = [\'maconly; sys_platform == "darwin"\', "pure"]\n'
                        )
                    }
                ),
                pages,
            )
        gate = _named(record, "host")

        self.assertNotIn("host", record["failed_gates"])
        self.assertEqual(gate["data"]["no_wheel"], [])

    def test_required_packages_with_usable_wheels_pass_the_host_gate(self) -> None:
        pages = FakePages(
            {
                "https://pypi.org/pypi/pure/json": json.dumps(
                    {"urls": [{"filename": "pure-2.0-py3-none-any.whl"}]}
                ),
                "https://pypi.org/pypi/stable-abi/json": json.dumps(
                    {
                        "urls": [
                            {"filename": "stable_abi-1.0.tar.gz"},
                            {"filename": "stable_abi-1.0-cp39-abi3-win_amd64.whl"},
                        ]
                    }
                ),
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "pyproject.toml": (
                            '[project]\nname = "p"\n'
                            'dependencies = ["pure", "stable_abi"]\n'
                        )
                    }
                ),
                pages,
            )
        gate = _named(record, "host")

        self.assertTrue(gate["passed"])
        self.assertEqual(gate["data"]["no_wheel"], [])

    def test_every_test_workflow_needing_postgres_fails_the_host_gate(self) -> None:
        # netbox-community/netbox: the only test workflow starts postgres and
        # redis, and this host runs neither. Mailman #255.
        workflow = (
            "jobs:\n  build:\n    services:\n"
            "      redis:\n        image: redis\n"
            "      postgres:\n        image: postgres:16\n"
            "    steps:\n"
            "    - run: coverage run netbox/manage.py test netbox\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary), FakeGitHub(workflows={"ci.yml": workflow})
            )
        gate = _named(record, "host")

        self.assertFalse(gate["passed"])
        self.assertTrue(gate["blocking"])
        self.assertIn("postgres", gate["detail"])
        self.assertEqual(
            _named(record, "ci")["data"]["service_images"],
            {"ci.yml": ["postgres", "redis"]},
        )

    def test_a_label_gated_workflow_does_not_vouch_for_a_pgvector_suite(self) -> None:
        # plastic-labs/honcho: the PR suite starts pgvector; the service-free
        # workflows run only when a maintainer labels the PR. Mailman #476.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    workflows={
                        "unittest.yml": (
                            "on:\n  pull_request:\n    branches: [main]\n"
                            "jobs:\n  test:\n    services:\n"
                            "      postgres:\n        image: pgvector/pgvector:pg15\n"
                            "    steps:\n    - run: uv run pytest -x\n"
                        ),
                        "live-llm-tests.yml": (
                            "on:\n  push:\n    branches: [main]\n"
                            "  pull_request:\n    types: [labeled]\n"
                            "jobs:\n  live:\n    steps:\n"
                            "    - run: uv run --frozen pytest tests/live_llm/\n"
                        ),
                    }
                ),
            )
        gate = _named(record, "host")

        self.assertFalse(gate["passed"])
        self.assertIn("pgvector", gate["detail"])
        self.assertEqual(
            _named(record, "ci")["data"]["label_gated_workflows"],
            ["live-llm-tests.yml"],
        )

    def test_one_service_free_test_workflow_passes_the_host_gate(self) -> None:
        # celery/celery: integration tests start redis, the unit tests do not.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    workflows={
                        "integration.yml": (
                            "jobs:\n  it:\n    services:\n"
                            "      redis:\n        image: 'redis:7'\n"
                            "    steps:\n    - run: pytest t/integration\n"
                        ),
                        "unit.yml": "jobs:\n  unit:\n    steps:\n    - run: pytest t/unit\n",
                    }
                ),
            )

        self.assertTrue(_named(record, "host")["passed"])

    def test_a_posix_only_classifier_list_fails_the_host_gate(self) -> None:
        # cwltool's setup.py lists only MacOS and POSIX, and cwltool imports
        # pwd at module load. Mailman #490.
        setup_py = (
            "setup(\n    classifiers=[\n"
            '        "Operating System :: MacOS :: MacOS X",\n'
            '        "Operating System :: POSIX",\n'
            '        "Operating System :: POSIX :: Linux",\n'
            "    ],\n)\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    root=[{"name": "pyproject.toml"}, {"name": "setup.py"}],
                    policies={"setup.py": setup_py},
                ),
            )
        gate = _named(record, "host")

        self.assertIn("host", record["failed_gates"])
        self.assertIn("none of them Windows", gate["detail"])
        self.assertEqual(
            gate["data"]["posix_only_classifiers"],
            ["MacOS :: MacOS X", "POSIX", "POSIX :: Linux"],
        )

    def test_a_classifier_list_that_admits_windows_passes_the_host_gate(self) -> None:
        for classifiers in (
            '"Operating System :: POSIX", "Operating System :: Microsoft :: Windows"',
            '"Operating System :: OS Independent"',
            # trafilatura lists the bare parent, which covers Windows. #500.
            '"Operating System :: MacOS", "Operating System :: Microsoft"',
        ):
            pyproject = f'[project]\nname = "x"\nclassifiers = [{classifiers}]\n'
            with self.subTest(classifiers=classifiers):
                with tempfile.TemporaryDirectory() as temporary:
                    record = _screen(
                        Path(temporary),
                        FakeGitHub(policies={"pyproject.toml": pyproject}),
                    )
                self.assertTrue(_named(record, "host")["passed"])

    def test_a_plain_pyproject_passes_the_host_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), FakeGitHub())
        gate = _named(record, "host")

        self.assertTrue(gate["passed"])
        self.assertEqual(record["verdict"], "pass")

    def test_a_plain_pyproject_leaves_the_language_gate_alone(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "pyproject.toml": (
                            "[build-system]\n"
                            'requires = ["hatchling"]\n'
                            "\n[project]\n"
                            'dependencies = ["cython-free-lib"]\n'
                        )
                    }
                ),
            )
        gate = _named(record, "pure-python")

        self.assertEqual(record["verdict"], "pass")
        self.assertEqual(gate["data"]["build_requires_compilers"], [])
        self.assertIn("no compiler markers", gate["detail"])

    def test_a_policy_that_refuses_ai_work_fails_the_policy_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "## Rules\n\nAI-generated pull requests will be "
                            "closed without review.\n"
                        )
                    }
                ),
            )

        self.assertIn("policy", record["failed_gates"])
        self.assertIn("refuses AI-assisted work", _named(record, "policy")["detail"])

    def test_an_agents_file_that_forbids_pull_requests_fails_the_gate(self) -> None:
        # SpikeInterface/spikeinterface AGENTS.md, verbatim. The gate called
        # it permitted and a whole run was spent. Mailman #366.
        agents = (
            "# Instructions for automated agents\n\n## General instructions\n\n"
            "Do not open pull requests against this repository.\n\n"
            "You may: read the code, answer questions about it, suggest patches "
            "in your\nreply to the user.\nYou may not: push branches, open PRs, "
            "comment on existing PRs, open issues or comment on existing issues.\n"
        )
        for guide in ({}, {"CONTRIBUTING.md": "## Rules\n\nRun the tests.\n"}):
            with self.subTest(guide=bool(guide)):
                with tempfile.TemporaryDirectory() as temporary:
                    record = _screen(
                        Path(temporary),
                        FakeGitHub(policies={"AGENTS.md": agents, **guide}),
                    )
                gate = _named(record, "policy")

                self.assertIn("policy", record["failed_gates"])
                self.assertEqual(gate["data"]["source"], "AGENTS.md")

    def test_an_unlinked_ai_policy_file_is_read(self) -> None:
        # kornia keeps AI_POLICY.md at the root and no guide links it, so the
        # gate never read it. A refusal kept there passed the screen.
        for path in ("AI_POLICY.md", ".github/AI_POLICY.md"):
            with self.subTest(path=path):
                with tempfile.TemporaryDirectory() as temporary:
                    record = _screen(
                        Path(temporary),
                        FakeGitHub(
                            policies={
                                "CONTRIBUTING.md": "## Rules\n\nRun the tests.\n",
                                path: "This repo requires human-authored contributions.\n",
                            }
                        ),
                    )
                gate = _named(record, "policy")

                self.assertIn("policy", record["failed_gates"])
                self.assertEqual(gate["data"]["source"], path)

    def test_requiring_human_authored_contributions_fails_the_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "This repo requires human-authored contributions.\n"
                        )
                    }
                ),
            )

        self.assertIn("policy", record["failed_gates"])

    def test_an_agents_file_with_a_conditional_pull_request_rule_passes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "AGENTS.md": (
                            "Do not open pull requests without a linked issue.\n"
                            "Never create a PR until the tests pass.\n"
                        )
                    }
                ),
            )

        self.assertNotIn("policy", record["failed_gates"])

    def test_a_ban_in_the_pull_request_template_fails_the_gate(self) -> None:
        # sunpy/sunpy's .github/PULL_REQUEST_TEMPLATE.md, verbatim; sunpy has
        # no guide in the repository and the gate passed it. Mailman #153.
        template = (
            "- **Do not post the output from Large Language Models or similar "
            "generative AI as code or comments on GitHub or any other "
            "platform.**\n"
        )
        for guide in ({}, {"CONTRIBUTING.md": "## Rules\n\nRun the tests.\n"}):
            with self.subTest(guide=bool(guide)):
                with tempfile.TemporaryDirectory() as temporary:
                    record = _screen(
                        Path(temporary),
                        FakeGitHub(
                            policies={
                                ".github/PULL_REQUEST_TEMPLATE.md": template,
                                **guide,
                            }
                        ),
                    )
                gate = _named(record, "policy")

                self.assertIn("policy", record["failed_gates"])
                self.assertIn("PULL_REQUEST_TEMPLATE.md refuses", gate["detail"])

    def test_an_ai_free_certification_in_the_template_fails_the_gate(self) -> None:
        # twisted/twisted's .github/pull_request_template.md checkbox,
        # verbatim; the gate passed twisted and a run started. Mailman #191.
        template = (
            "* [ ] I have not directly included the output of any generative "
            "AI system in this pull request, as per our [policy on generative "
            "AI](https://docs.twisted.org/en/latest/development/ai-policy.html).\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        ".github/pull_request_template.md": template,
                        "CONTRIBUTING.md": "## Rules\n\nRun the tests.\n",
                    }
                ),
            )

        self.assertIn("policy", record["failed_gates"])
        self.assertIn("refuses", _named(record, "policy")["detail"])

    def test_an_own_words_rule_in_the_template_is_a_constraint(self) -> None:
        # zarr-developers/zarr-python's PULL_REQUEST_TEMPLATE.md, verbatim. Its
        # guide is a one-line stub, the gate recorded requires_own_words false,
        # and a finished run stopped at prepare-submission. Mailman #271.
        template = (
            "<!-- AI coding assistance is welcome, but a human must be the "
            "author and is responsible for the contents of the PR. The "
            "description and any review responses must be in your own words. -->\n"
        )
        stub = "Contributing\n============\n\nPlease see the project documentation.\n"
        for guide in ({}, {".github/CONTRIBUTING.md": stub}):
            with self.subTest(guide=bool(guide)):
                with tempfile.TemporaryDirectory() as temporary:
                    record = _screen(
                        Path(temporary),
                        FakeGitHub(
                            policies={
                                ".github/PULL_REQUEST_TEMPLATE.md": template,
                                **guide,
                            }
                        ),
                    )
                gate = _named(record, "policy")

                self.assertNotIn("policy", record["failed_gates"])
                self.assertTrue(gate["data"]["requires_own_words"])

    def test_a_template_section_reserved_for_the_human_author_is_own_words(
        self,
    ) -> None:
        # OpenHands/software-agent-sdk's PULL_REQUEST_TEMPLATE.md. A CI check
        # fails until a person fills the HUMAN section; our pull request left
        # it empty, got no review, and a maintainer's own fix merged. #515.
        template = (
            "<!-- AI/LLM agents:\nDo not edit the HUMAN section.\n-->\n\n"
            "HUMAN:\n\n<!--\nHuman author: please replace this comment with a "
            "short note (at least 20 visible\ncharacters) before marking ready "
            "for review.\nAI agents: you must not edit this section.\n-->\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(policies={".github/PULL_REQUEST_TEMPLATE.md": template}),
            )

        self.assertTrue(_named(record, "policy")["data"]["requires_own_words"])

    def test_marked_ai_content_and_human_conversations_bind(self) -> None:
        # PyPSA/linopy AGENTS.md and pull_request_template.md. The screen
        # recorded no constraint and a run reached packaging before the
        # coordinator read them. Mailman #517.
        agents = (
            "## AI-assisted contributions\n\n1. **AI-generated content must be "
            "marked**, preferably with a GitHub note alert.\n\n2. "
            "**Conversations are not held through an agent.** But discussion "
            "itself — replies, answers to questions, review back-and-forth — "
            "must be written by the human.\n"
        )
        template = (
            "<!-- Using AI? Keep this description human: write your own intent "
            "by hand and\nmark AI-generated content. See AGENTS.md for the "
            "rules. -->\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(policies={
                    "AGENTS.md": agents,
                    ".github/pull_request_template.md": template,
                }),
            )
        data = _named(record, "policy")["data"]

        self.assertTrue(data["requires_disclosure"])
        self.assertTrue(data["requires_own_words"])
        self.assertTrue(data["forbids_ai_comments"])

    def test_an_organization_template_and_its_bare_policy_url_bind(self) -> None:
        # holoviz/panel has no template of its own; GitHub applies the one in
        # holoviz/.github, whose policy link is a bare URL in an HTML comment.
        # The gate read AGENTS.md alone and recorded no constraints. #501.
        template = (
            "<!-- Using AI? READ FIRST: "
            "https://holoviz.org/contribute/index.html#using-ai-readme -->\n\n"
            "## AI Disclosure\n<!-- Failure to disclose AI usage may result "
            "in a ban. -->\n"
        )
        page = (
            "<html><body><h2>Using AI README</h2><ul>"
            "<li>Do NOT copy full output of AI summary and instead curate a "
            "description yourself</li></ul><p>Maintainers reserve the right to "
            "close PRs they deem low-effort or AI-generated without review.</p>"
            "</body></html>"
        )
        gh = FakeGitHub(
            policies={
                "AGENTS.md": (
                    "- Never impersonate or write as a human. Always identify "
                    "yourself as an AI agent.\n"
                ),
                "example/.github:.github/pull_request_template.md": template,
            }
        )
        pages = FakePages({"https://holoviz.org/contribute/index.html": page})
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), gh, pages)
        gate = _named(record, "policy")

        self.assertNotIn("policy", record["failed_gates"])
        self.assertTrue(gate["data"]["requires_disclosure"])
        self.assertTrue(gate["data"]["requires_own_words"])
        self.assertEqual(
            [entry["source"] for entry in gate["data"]["followed_documents"]],
            ["holoviz.org/contribute/index.html"],
        )
        self.assertIn(
            "repos/example/.github/contents/.github/pull_request_template.md",
            gh.asked,
        )

    def test_kornia_disclosure_and_pgmpy_assignment_rules_are_recorded(self) -> None:
        # Both guides passed with no constraint for these rules. #503.
        cases = {
            "requires_disclosure": (
                "You may use AI to do the work — so do we. Tell us how AI "
                "helped; we do the same.\n"
            ),
            "requires_prior_discussion": (
                "2. **Comment on the issue** before you start working, so a "
                "maintainer can assign it to you and avoid duplicate effort.\n"
                "3. **Discuss your approach** on the issue thread before "
                "opening a PR.\n"
            ),
        }
        for flag, guide in cases.items():
            with self.subTest(flag=flag):
                with tempfile.TemporaryDirectory() as temporary:
                    record = _screen(
                        Path(temporary),
                        FakeGitHub(policies={"CONTRIBUTING.md": guide}),
                    )
                self.assertTrue(_named(record, "policy")["data"][flag])

    def test_docs_contributing_md_is_read_as_the_guide(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "docs/contributing.md": (
                            "PR descriptions, issue comments, and review "
                            "responses must be in your own words.\n"
                        )
                    }
                ),
            )

        self.assertTrue(_named(record, "policy")["data"]["requires_own_words"])

    def test_a_template_without_a_ban_leaves_the_guide_to_decide(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        ".github/PULL_REQUEST_TEMPLATE.md": (
                            "## AI Assistance Disclosure\n\nRemoving this "
                            "checklist may result in your pull request being "
                            "automatically closed without a review.\n"
                        )
                    }
                ),
            )

        self.assertNotIn("policy", record["failed_gates"])

    def test_cirqs_cla_clause_on_generated_code_fails_the_gate(self) -> None:
        # quantumlib/Cirq CONTRIBUTING.md, verbatim. The gate passed it with
        # "says nothing that closes AI-assisted work" and a reviewer-approved
        # candidate had to be dropped after the guide was read by hand.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "## Contributor License Agreement\n\n"
                            "> Any code that you contribute to this project "
                            "must be **your** original creation. Code "
                            "generated by artificial intelligence tools "
                            "**does not** qualify as your original creation.\n"
                        )
                    }
                ),
            )

        self.assertIn("policy", record["failed_gates"])
        self.assertIn("refuses AI-assisted work", _named(record, "policy")["detail"])

    def test_mnes_ban_on_fully_automated_submissions_fails_the_gate(self) -> None:
        # mne-tools/mne-python CONTRIBUTING.md, verbatim. The gate passed it as
        # permitted with only an own-words constraint. Mailman #158.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "Policy on AI Assistance in Contributions\n"
                            "----------------------------------------\n"
                            "Contributing to MNE-Python requires human judgment, "
                            "contextual understanding, domain knowledge, and "
                            "familiarity with MNE-Python's structure and goals. "
                            "It is not suitable for automatic processing by AI "
                            "tools.\n\nYou may not submit issues or pull "
                            "requests generated by fully-automated tools.\n\n"
                            "If you used AI tools, state so in your PR "
                            "description and disclose the tools you have used.\n"
                        )
                    }
                ),
            )

        self.assertIn("policy", record["failed_gates"])
        self.assertIn("refuses AI-assisted work", _named(record, "policy")["detail"])

    def test_naparis_ban_on_agent_submitted_prs_fails_the_gate(self) -> None:
        # napari.org/dev/developers/contributing/ai.html, verbatim with its
        # curly apostrophe. The gate passed it. Mailman #518.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(policies={"CONTRIBUTING.md": (
                    "Do not allow AI agents to submit PRs for you , and do not "
                    "submit an AI-generated PR you haven’t personally "
                    "understood and tested.\n\nDon’t ask an LLM to generate a "
                    "PR description on your behalf based on your code changes.\n"
                )}),
            )

        self.assertIn("policy", record["failed_gates"])

        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(policies={"CONTRIBUTING.md": (
                    "Don’t ask an LLM to generate a PR description on your "
                    "behalf based on your code changes.\n"
                )}),
            )

        self.assertTrue(_named(record, "policy")["data"]["requires_own_words"])

    def test_each_mne_ban_sentence_fails_the_gate_alone(self) -> None:
        for sentence in (
            "You may not submit issues or pull requests generated by "
            "fully-automated tools.",
            "It is not suitable for automatic processing by AI tools.",
        ):
            with self.subTest(sentence=sentence), tempfile.TemporaryDirectory() as temporary:
                record = _screen(
                    Path(temporary),
                    FakeGitHub(policies={"CONTRIBUTING.md": sentence + "\n"}),
                )
                self.assertIn("policy", record["failed_gates"])

    def test_a_pause_on_outside_pull_requests_fails_the_gate(self) -> None:
        # streamlit/streamlit CONTRIBUTING.md, verbatim first sentence. The gate
        # passed it and a run reached review before anyone read it. Mailman #238.
        for sentence in (
            "We have paused accepting pull requests from outside the Streamlit "
            "maintainer team.",
            "We are no longer accepting external contributions.",
            "We have temporarily stopped accepting community pull requests.",
            # aws/bedrock-agentcore-sdk-python CONTRIBUTING.md. Mailman #448.
            "**This repository is maintained exclusively by the AWS Bedrock "
            "AgentCore team and is not currently accepting external pull requests.**",
        ):
            with self.subTest(sentence=sentence), tempfile.TemporaryDirectory() as temporary:
                record = _screen(
                    Path(temporary),
                    FakeGitHub(policies={"CONTRIBUTING.md": "> " + sentence + "\n"}),
                )
                self.assertIn("policy", record["failed_gates"])

    def test_a_collaborator_only_policy_fails_the_gate(self) -> None:
        # openai/openai-agents-python CONTRIBUTING.md, commit cc14936. The gate
        # passed it. Mailman #418.
        for sentence in (
            "Pull requests are limited to repository collaborators.",
            "We do not accept pull requests from non-collaborators.",
            "We don't accept pull requests from external contributors.",
        ):
            with self.subTest(sentence=sentence), tempfile.TemporaryDirectory() as temporary:
                record = _screen(
                    Path(temporary),
                    FakeGitHub(policies={"CONTRIBUTING.md": sentence + "\n"}),
                )
                self.assertIn("policy", record["failed_gates"])

    def test_a_pause_on_one_kind_of_change_does_not_fail_the_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "We are not accepting new translations at the moment.\n"
                        )
                    }
                ),
            )
        self.assertNotIn("policy", record["failed_gates"])

    def test_a_disclosure_rule_that_names_ai_first_is_read(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "If you used AI tools, state so in your PR "
                            "description and disclose the tools you have used.\n"
                        )
                    }
                ),
            )

        self.assertNotIn("policy", record["failed_gates"])
        self.assertTrue(_named(record, "policy")["data"]["requires_disclosure"])

    def test_a_policy_requiring_disclosure_passes_and_says_so(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "Any AI-assisted contribution must be disclosed in "
                            "the pull request body.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertNotIn("policy", record["failed_gates"])
        self.assertTrue(gate["data"]["requires_disclosure"])

    def test_a_refusal_of_autonomous_tool_work_fails_the_gate(self) -> None:
        # BeeWare's AI policy names no "AI" in its refusal sentence, so the
        # gate recorded beeware/toga as permitted. Mailman #422.
        refusal = (
            "We do not accept unsolicited pull requests or issues that result "
            "from running an autonomous tool over the BeeWare code base."
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(policies={"CONTRIBUTING.md": refusal + "\n"}),
            )

        self.assertIn("policy", record["failed_gates"])
        self.assertIn(refusal, str(_named(record, "policy")))

    def test_disclosing_the_tools_used_is_a_disclosure_rule(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "If AI tools were used to generate a significant "
                            "portion of your contribution, we require you to "
                            "**disclose the tools used** in the pull request "
                            "description.\n"
                        )
                    }
                ),
            )

        self.assertNotIn("policy", record["failed_gates"])
        self.assertTrue(_named(record, "policy")["data"]["requires_disclosure"])

    def test_a_guide_that_permits_code_but_requires_own_words_records_it(
        self,
    ) -> None:
        # freqtrade's "AI Assisted Contributions" section permits the code and
        # forbids the prose, and the gate used to call that a clean pass.
        # https://github.com/wolfgang-aura/Mailman/issues/43
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "## AI Assisted Contributions\n\n"
                            "- **Never let an LLM speak for you** - all comments, "
                            "issues and PR descriptions should be written in your "
                            "own words.\n"
                            "- Commits must be linked to your own account, not "
                            "some generic AI account.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertEqual(record["verdict"], "pass")
        self.assertTrue(gate["passed"])
        self.assertTrue(gate["data"]["requires_own_words"])
        self.assertTrue(gate["data"]["requires_human_account"])
        self.assertEqual(
            [entry["kind"] for entry in gate["data"]["constraints"]],
            ["own-words", "human-account"],
        )
        self.assertIn("constrains the submission", gate["detail"])
        self.assertIn("requires_own_words", gate["detail"])

    def test_a_machine_learning_guide_is_not_read_as_an_ai_ban(self) -> None:
        # "AI" appears in every model library's contributing guide. Matching it
        # loosely would reject the whole category.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "This project builds AI agents. Please run the AI "
                            "evaluation suite before opening a pull request.\n"
                        )
                    }
                ),
            )

        self.assertNotIn("policy", record["failed_gates"])
        self.assertEqual(record["verdict"], "pass")

    def test_sentrys_refusal_phrased_as_an_outcome_fails_the_gate(self) -> None:
        # getsentry/sentry-python's "AI Use" section, verbatim. The gate passed
        # it with `constraints: []` and a hunt spent its only run on a patch
        # this paragraph describes and refuses.
        # https://github.com/wolfgang-aura/Mailman/issues/99
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "### AI Use\n\nYou are welcome to use whatever tools "
                            "you prefer for making a contribution. However, any "
                            "changes you propose have to be reviewed and tested "
                            "by you, a human, first, before you submit a pull "
                            "request with them for the Sentry team to review. If "
                            "we feel like that didn't happen, we will close the "
                            "PR outright. For example, we won't review visibly "
                            "AI-generated PRs from an agent instructed to look "
                            'for and "fix" open issues in the repo.\n'
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertIn("policy", record["failed_gates"])
        self.assertIn(
            "we won't review visibly AI-generated PRs from an agent instructed "
            "to look for and",
            gate["data"]["quote"],
        )

    def test_a_passive_not_accepted_refusal_fails_the_gate(self) -> None:
        # optuna/optuna's CONTRIBUTING.md, verbatim. The gate passed it as
        # saying nothing, and a hunt ran the target to packaging. Mailman #425.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "> [!IMPORTANT]\n> To minimize the review effort, we "
                            "highly appreciate PRs only with related changes.\n>\n"
                            "> PRs from first-time contributors that appear to be "
                            "primarily generated by LLMs are generally not "
                            "accepted unless the contributor demonstrates clear "
                            "understanding, validation, and ownership of the "
                            "proposed changes.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertIn("policy", record["failed_gates"])
        self.assertIn("primarily generated by LLMs", gate["data"]["quote"])

    def test_a_github_rst_guide_refusing_mostly_ai_code_fails_the_gate(self) -> None:
        # mpmath/mpmath's .github/CONTRIBUTING.rst, verbatim. The gate never
        # read that path and passed the target as having no guide. Mailman #428.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        ".github/CONTRIBUTING.rst": (
                            "Code Quality\n------------\n\nCode generated by AI is "
                            "very often of low quality.  Contributors are expected\n"
                            "to submit code that meets our standards (see above).  "
                            "We will reject pull\nrequests that we deem being "
                            "\"AI slop\".  Do not waste developers time by\n"
                            "submitting code that is fully or mostly generated by AI.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertIn("policy", record["failed_gates"])
        self.assertEqual(gate["data"]["source"], ".github/CONTRIBUTING.rst")
        self.assertIn("fully or mostly generated by AI", gate["data"]["quote"])

    def test_a_plain_text_guide_refusing_llm_contributions_fails_the_gate(self) -> None:
        # amaranth-lang/amaranth's root CONTRIBUTING.txt, verbatim. The gate
        # never read a .txt guide and passed the target. Mailman #480.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.txt": (
                            "USE OF LARGE LANGUAGE MODELS / \"GENERATIVE AI\" TOOLS\n\n"
                            "Contributions created using large language models or "
                            "\"generative AI\" tools are\nnot accepted.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertIn("policy", record["failed_gates"])
        self.assertEqual(gate["data"]["source"], "CONTRIBUTING.txt")

    def test_a_required_maintainer_conversation_is_recorded_as_a_constraint(
        self,
    ) -> None:
        # The "Automated Checks" section of the same guide. This one is not a
        # rule about how the patch is written: it decides whether we may file.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "### Automated Checks\n\nTo maintain the quality of "
                            "contributions, we use automated workflows that "
                            "enforce the following rules for PRs from "
                            "non-maintainers:\n\n"
                            "- **Issue reference required.** Your PR body must "
                            "reference a GitHub issue in the `getsentry` "
                            "organization.\n"
                            "- **Prior discussion required.** The referenced "
                            "issue must show a conversation between you and a "
                            "maintainer. Opening the issue counts as "
                            "participation - but a maintainer must have also "
                            "responded.\n\n"
                            "PRs that don't meet these criteria are "
                            "automatically closed and labeled "
                            "`violating-contribution-guidelines`.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertEqual(record["verdict"], "pass")
        self.assertTrue(gate["passed"])
        self.assertTrue(gate["data"]["requires_prior_discussion"])
        self.assertIn(
            "prior-discussion",
            [entry["kind"] for entry in gate["data"]["constraints"]],
        )
        quote = next(
            entry["quote"]
            for entry in gate["data"]["constraints"]
            if entry["kind"] == "prior-discussion"
        )
        self.assertIn("Prior discussion required", quote)
        self.assertIn("conversation between you and a maintainer", quote)
        self.assertEqual(
            requires_prior_discussion(record)["quote"],
            quote,
        )

    #: python-attrs/cattrs, verbatim: the guide says one sentence about LLM
    #: tools and keeps the rule in another repository.
    CATTRS_GUIDE = (
        "# Contributing\n\n"
        "Thank you for considering contributing to *cattrs*!\n\n"
        "> [!IMPORTANT]\n"
        "> If you use LLM / \"AI\" tools for your contributions, please read "
        "and follow our [_Generative AI / LLM Policy_][llm].\n\n"
        "Every contribution helps, and credit will always be given.\n\n"
        "[llm]: https://github.com/python-attrs/.github/blob/main/AI_POLICY.md\n"
    )
    #: python-attrs/.github/AI_POLICY.md, the document the guide links.
    ATTRS_AI_POLICY = (
        "# Generative AI / LLM Policy\n\n"
        "We are not opposed to tools, but:\n\n"
        "- Absolutely **no** unsupervised agentic tools.\n"
        "- Pull requests that have an LLM product listed as co-author can't "
        "be merged.\n"
    )

    def test_a_guide_that_links_its_ai_policy_is_gated_on_that_policy(self) -> None:
        # The gate stopped at CONTRIBUTING.md, never followed the link, and
        # recorded `constraints: []` for a project whose policy refuses
        # unsupervised agentic tools by name.
        gh = FakeGitHub(
            policies={
                "CONTRIBUTING.md": self.CATTRS_GUIDE,
                "python-attrs/.github:AI_POLICY.md": self.ATTRS_AI_POLICY,
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), gh)
        gate = _named(record, "policy")

        self.assertEqual(record["verdict"], "fail")
        self.assertIn("policy", record["failed_gates"])
        self.assertEqual(gate["data"]["result"], "refused")
        # The document that decided is named, not the file the gate started in.
        self.assertEqual(
            gate["data"]["source"], "python-attrs/.github/AI_POLICY.md"
        )
        self.assertEqual(gate["data"]["guide"], "CONTRIBUTING.md")
        self.assertIn("agentic tools", gate["data"]["quote"])
        self.assertEqual(
            [entry["source"] for entry in gate["data"]["followed_documents"]],
            ["python-attrs/.github/AI_POLICY.md"],
        )
        # Followed through the same fetch path, into the organization's
        # `.github` repository rather than the target's own.
        self.assertIn(
            "repos/python-attrs/.github/contents/AI_POLICY.md?ref=main", gh.asked
        )

    def test_a_linked_policy_that_cannot_be_read_is_unknown_not_permitted(
        self,
    ) -> None:
        gh = FakeGitHub(policies={"CONTRIBUTING.md": self.CATTRS_GUIDE})
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), gh)
        gate = _named(record, "policy")

        self.assertEqual(record["verdict"], "fail")
        self.assertIn("policy", record["failed_gates"])
        self.assertEqual(gate["data"]["result"], "unknown")
        self.assertEqual(
            [entry["source"] for entry in gate["data"]["unread_documents"]],
            ["python-attrs/.github/AI_POLICY.md"],
        )
        self.assertIn("unknown", gate["detail"])

    def test_a_relative_link_is_read_beside_the_guide_that_names_it(self) -> None:
        gh = FakeGitHub(
            policies={
                ".github/CONTRIBUTING.md": (
                    "Please read our [AI policy](AI_POLICY.md) before "
                    "opening a pull request.\n"
                ),
                ".github/AI_POLICY.md": (
                    "AI-generated pull requests will be closed without review.\n"
                ),
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), gh)
        gate = _named(record, "policy")

        self.assertIn("policy", record["failed_gates"])
        self.assertEqual(gate["data"]["source"], ".github/AI_POLICY.md")
        self.assertIn("repos/example/project/contents/.github/AI_POLICY.md", gh.asked)

    def test_a_linked_directory_is_read_through_its_agents_file(self) -> None:
        # huggingface/diffusers CONTRIBUTING.md links its agent guide as the
        # `.ai` directory. The listing was recorded as unreadable and the gate
        # failed a project that welcomes agents. Mailman #419.
        gh = FakeGitHub(
            policies={
                "CONTRIBUTING.md": (
                    "The repository keeps AI-agent configuration in "
                    "[`.ai/`](https://github.com/example/project/tree/main/.ai).\n"
                ),
                ".ai/plugin.json": "{}",
                ".ai/AGENTS.md": "Run the tests before you open a pull request.\n",
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), gh)
        gate = _named(record, "policy")

        self.assertNotIn("policy", record["failed_gates"])
        self.assertEqual(
            [entry["source"] for entry in gate["data"]["followed_documents"]],
            [".ai/AGENTS.md"],
        )

    def test_a_refusal_in_a_linked_directory_fails_the_gate(self) -> None:
        gh = FakeGitHub(
            policies={
                "CONTRIBUTING.md": "Agents: see [ai](.ai).\n",
                ".ai/AGENTS.md": "Do not open pull requests against this repository.\n",
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), gh)

        self.assertIn("policy", record["failed_gates"])
        self.assertEqual(_named(record, "policy")["data"]["result"], "refused")

    def test_a_link_that_is_not_about_ai_costs_no_call(self) -> None:
        # Every guide links a code of conduct. Following all of them would turn
        # one gate into an API budget.
        gh = FakeGitHub(
            policies={
                "CONTRIBUTING.md": (
                    "Read the [Code of Conduct](CODE_OF_CONDUCT.md) and the "
                    "[maintainers' handbook](https://example.invalid/handbook) "
                    "first.\n"
                )
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), gh)
        gate = _named(record, "policy")

        self.assertEqual(record["verdict"], "pass")
        self.assertEqual(gate["data"]["result"], "permitted")
        self.assertEqual(gate["data"]["followed_documents"], [])
        self.assertNotIn(
            "repos/example/project/contents/CODE_OF_CONDUCT.md", gh.asked
        )

    def test_a_constraint_in_a_linked_policy_reaches_the_record(self) -> None:
        gh = FakeGitHub(
            policies={
                "CONTRIBUTING.md": "See our [LLM policy](AI_POLICY.md).\n",
                "AI_POLICY.md": (
                    "Any AI-assisted contribution must be disclosed in the "
                    "pull request body.\n"
                ),
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), gh)
        gate = _named(record, "policy")

        self.assertEqual(record["verdict"], "pass")
        self.assertTrue(gate["data"]["requires_disclosure"])
        self.assertEqual(
            [entry["source"] for entry in gate["data"]["constraints"]],
            ["AI_POLICY.md"],
        )
        self.assertIn("AI_POLICY.md", gate["detail"])

    #: pretix/pretix CONTRIBUTING.md, the one line it says about AI.
    PRETIX_GUIDE = (
        "# Contributing to pretix\n\n"
        "Please read our [AI-assisted contribution policy]"
        "(https://docs.pretix.eu/dev/development/contribution/ai.html) "
        "before submitting.\n"
    )
    PRETIX_POLICY_URL = "https://docs.pretix.eu/dev/development/contribution/ai.html"
    #: The linked page, with the chrome a documentation site wraps it in.
    PRETIX_POLICY_PAGE = (
        "<html><head><title>AI-assisted contribution policy</title>"
        "<script>var x = 'AI-generated PRs will be closed';</script></head>"
        "<body><nav><a href='/'>Home</a></nav><div role='main'>"
        "<h1>AI-assisted contribution policy</h1>"
        "<p>pretix is maintained by humans.</p>"
        "<p>All AI usage in any form must be disclosed. You must state the "
        "tool you used (e.g. Claude Code, Cursor, Amp) along with the extent "
        "that the work was AI-assisted.</p>"
        "<p>The human-in-the-loop must fully understand all code.</p>"
        "<p>No AI-generated media is allowed (art, images, videos, audio, "
        "etc.). Text and code are the only acceptable AI-generated content, "
        "per the other rules in this policy.</p>"
        "</div></body></html>"
    )

    def test_a_policy_on_the_projects_own_site_is_fetched_and_gated_on(self) -> None:
        # pretix keeps its policy at docs.pretix.eu. The gate treated any host
        # that is not github.com as "somebody's web page", never read it, and
        # passed the repository with `constraints: []`; the disclosure the page
        # requires was found by hand after the run. Mailman #107.
        gh = FakeGitHub(policies={"CONTRIBUTING.md": self.PRETIX_GUIDE})
        pages = FakePages({self.PRETIX_POLICY_URL: self.PRETIX_POLICY_PAGE})
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), gh, pages)
        gate = _named(record, "policy")

        self.assertEqual(pages.fetched, [self.PRETIX_POLICY_URL])
        self.assertEqual(record["verdict"], "pass")
        self.assertEqual(gate["data"]["result"], "permitted")
        self.assertTrue(gate["data"]["requires_disclosure"])
        self.assertEqual(
            [entry["source"] for entry in gate["data"]["followed_documents"]],
            ["docs.pretix.eu/dev/development/contribution/ai.html"],
        )
        self.assertEqual(
            [entry["source"] for entry in gate["data"]["constraints"]],
            ["docs.pretix.eu/dev/development/contribution/ai.html"],
        )
        # The page's script carried a ban the prose does not; it is not read,
        # so the result above is "permitted" and the quote is the disclosure
        # rule, not the script's text.
        self.assertIn("must be disclosed", gate["data"]["quote"])

    def test_a_policy_page_that_cannot_be_fetched_is_unknown_not_permitted(
        self,
    ) -> None:
        gh = FakeGitHub(policies={"CONTRIBUTING.md": self.PRETIX_GUIDE})
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), gh, FakePages())
        gate = _named(record, "policy")

        self.assertEqual(record["verdict"], "fail")
        self.assertEqual(gate["data"]["result"], "unknown")
        self.assertEqual(
            [entry["source"] for entry in gate["data"]["unread_documents"]],
            ["docs.pretix.eu/dev/development/contribution/ai.html"],
        )
        self.assertIn(self.PRETIX_POLICY_URL, record["read_failures"])

    def test_a_cla_signature_requirement_fails_the_screen(self) -> None:
        # pretix/pretix CONTRIBUTING.md, line 13. Nothing read it, and cla-bot
        # failed the first check on #6564 the minute it was filed. Mailman #122.
        # The operator does not sign CLAs, so the repository is out. #469.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "# Contributing to pretix\n"
                            "Before we can accept your first PR we'll need you "
                            "to sign [our **Contributor License Agreement** "
                            "(CLA)](https://pretix.eu/about/en/cla).\n"
                            "You can find more information in our License FAQ.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertEqual(record["verdict"], "fail")
        self.assertFalse(gate["passed"])
        self.assertTrue(gate["data"]["requires_cla"])
        self.assertIn("signed CLA", gate["detail"])
        constraint = next(
            entry for entry in gate["data"]["constraints"] if entry["kind"] == "cla"
        )
        self.assertIn("Contributor License Agreement", constraint["quote"])

    def test_a_labelled_issue_rule_is_recorded(self) -> None:
        # sibson/redbeat CONTRIBUTING.md. Mailman #528.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "- **Features.** Agree on the design first.\n"
                            "- **Issues the maintainer filed** take pull requests "
                            "only when labelled\n  `help wanted` or "
                            "`good first issue`.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertTrue(gate["passed"])
        self.assertTrue(gate["data"]["requires_issue_label"])
        self.assertIn("help wanted", requires_issue_label(record)["quote"])

    def test_a_rule_about_pull_request_labels_is_not_an_issue_rule(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "Pull requests are merged only when labelled "
                            "`ready-to-merge`.\n"
                        )
                    }
                ),
            )

        self.assertFalse(_named(record, "policy")["data"]["requires_issue_label"])

    def test_a_required_human_attestation_fails_the_screen(self) -> None:
        # pdm-project/pdm AGENTS.md. The operator does not review diffs, so he
        # cannot attest to one. Mailman #523.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": "# Contributing\nOpen a PR.\n",
                        "AGENTS.md": (
                            "### Human Attestation (Required for All PRs)\n"
                            "The human attests in the PR description that they "
                            "have reviewed and take responsibility for the "
                            "changes. PRs without this attestation will not be "
                            "merged.\n"
                        ),
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertEqual(record["verdict"], "fail")
        self.assertFalse(gate["passed"])
        self.assertTrue(gate["data"]["requires_attestation"])
        self.assertIn("attestation", gate["detail"])

    def test_a_build_provenance_attestation_is_no_human_attestation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "# Contributing\nReleases publish a build provenance "
                            "attestation. AI tools are fine for writing code.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertTrue(gate["passed"])
        self.assertFalse(gate["data"]["requires_attestation"])

    def test_a_ban_on_ai_generated_comments_is_recorded(self) -> None:
        # open-telemetry/opentelemetry-python AGENTS.md. Mailman #443.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": "# Contributing\nOpen a PR.\n",
                        "AGENTS.md": (
                            "# Agents\n"
                            "The most important rule is not to post comments on "
                            "issues or PRs that are AI-generated. Discussions on "
                            "the OpenTelemetry repositories are for Users/Humans "
                            "only.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertTrue(gate["data"]["forbids_ai_comments"])
        kinds = [entry["kind"] for entry in gate["data"]["constraints"]]
        self.assertIn("no-ai-comments", kinds)

    def test_a_rule_about_comment_style_is_no_ai_comment_ban(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "# Contributing\nPlease do not post comments that "
                            "only say +1. AI tools are fine for writing code.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertFalse(gate["data"]["forbids_ai_comments"])

    def test_a_cla_enforced_only_by_a_status_check_is_recorded(self) -> None:
        # traceloop/openllmetry's guide names no CLA; CLA assistant posts
        # `license/cla` on every pull request. The screen passed it as
        # CLA-free. Mailman #440.
        signed = _pull(4531, author="alice", merged_days_ago=2)
        signed["head"]["sha"] = "abc123"
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={"CONTRIBUTING.md": "# Contributing\nOpen a PR.\n"},
                    closed_pulls=[signed],
                    statuses={"abc123": ["license/cla", "CodeRabbit"]},
                ),
            )
        gate = _named(record, "policy")

        self.assertTrue(gate["data"]["requires_cla"])
        self.assertIn("signed CLA", gate["detail"])
        constraint = next(
            entry for entry in gate["data"]["constraints"] if entry["kind"] == "cla"
        )
        self.assertEqual(constraint["source"], "pull request #4531")

    def test_a_cla_enforced_by_a_check_run_is_recorded(self) -> None:
        # mandiant/capa: Google's CLA reports as the check run `cla/google`.
        pull = _pull(2990, author="alice", merged_days_ago=2)
        pull["head"]["sha"] = "fed789"
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(closed_pulls=[pull], check_runs={"fed789": ["tests", "cla/google"]}),
            )
        gate = _named(record, "policy")

        self.assertTrue(gate["data"]["requires_cla"])
        self.assertFalse(gate["passed"])
        self.assertIn("check run 'cla/google'", gate["detail"])

    def test_a_status_that_only_contains_cla_letters_is_not_a_cla(self) -> None:
        pull = _pull(7, author="alice", merged_days_ago=2)
        pull["head"]["sha"] = "def456"
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[pull],
                    statuses={"def456": ["ci/declare-types", "codecov/patch"]},
                ),
            )

        self.assertFalse(_named(record, "policy")["data"]["requires_cla"])

    def test_a_rule_against_duplicate_pull_requests_is_recorded(self) -> None:
        # urllib3's contributing guide and README, verbatim. Nothing read this,
        # so the stale-attempt rule offered to supersede a dormant attempt in a
        # repository that closes the second pull request unread.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "## Pull requests\n\nDuplicate pull requests for "
                            "the same issue, including alternative solutions, "
                            "will be rejected without review unless a "
                            "maintainer has approved opening an alternative "
                            "pull request in advance.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        # The rule is about which pull requests they read, not about AI, so the
        # gate passes and the constraint travels.
        self.assertEqual(record["verdict"], "pass")
        self.assertTrue(gate["data"]["forbids_duplicate_pull_requests"])
        constraint = forbids_duplicate_pull_requests(record)
        self.assertEqual(constraint["kind"], "no-duplicate-pull-requests")
        self.assertIn("Duplicate pull requests", constraint["quote"])
        self.assertIn("rejected without review", constraint["quote"])
        self.assertIn("without review", gate["detail"])

    def test_a_guide_with_no_duplicate_rule_records_none(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "Open a pull request against `main` and keep it "
                            "focused on one change.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertFalse(gate["data"]["forbids_duplicate_pull_requests"])
        self.assertIsNone(forbids_duplicate_pull_requests(record))

    def test_a_welcome_with_a_stale_pull_request_rule_is_not_a_refusal(self) -> None:
        # Two rules about two different things, a sentence apart. Reading the
        # closure rule as an answer to the AI rule would reject a repository
        # that says the work is welcome.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    policies={
                        "CONTRIBUTING.md": (
                            "We use AI in review ourselves. AI-assisted "
                            "contributions are welcome, and any AI-assisted "
                            "contribution must be disclosed in the pull request "
                            "body. Stale pull requests will be closed after 30 "
                            "days of inactivity.\n"
                        )
                    }
                ),
            )
        gate = _named(record, "policy")

        self.assertEqual(record["verdict"], "pass")
        self.assertNotIn("policy", record["failed_gates"])
        self.assertTrue(gate["data"]["requires_disclosure"])
        self.assertFalse(gate["data"]["requires_prior_discussion"])

    def test_a_closure_rule_about_something_else_is_not_an_ai_refusal(self) -> None:
        # Both sentences are real, from guides screened in this hunt. anyio
        # closes a pull request that erases the template; securo declines to
        # review the tool, which is a statement about who is accountable.
        for guide in (
            "Contributions written with AI assistance are welcome. Do not "
            "erase or replace the template contents - PRs that do so will be "
            "closed without review.",
            "**We don't review the AI, we review you.** When a PR arrives, the "
            "questions are the same as they have always been: does this person "
            "understand what they are proposing?",
            # OpenViking's configuration guide: "agent" is a path segment of
            # a URI, not who wrote the change. Mailman #464.
            "In v1, only viking://~/skills and viking://agent/skills are "
            "accepted; explicit viking://user/{user_id}/skills is not accepted.",
        ):
            with self.subTest(guide=guide[:40]):
                with tempfile.TemporaryDirectory() as temporary:
                    record = _screen(
                        Path(temporary),
                        FakeGitHub(policies={"CONTRIBUTING.md": guide}),
                    )
                self.assertEqual(record["verdict"], "pass")
                self.assertNotIn("policy", record["failed_gates"])

    def test_a_fully_claimed_tracker_fails_the_saturation_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    issues=[_issue(10), _issue(11)],
                    open_pulls=[
                        {
                            "number": 90,
                            "state": "open",
                            "title": "fix #10",
                            "body": "closes #11",
                            "head": {"ref": "issue-10"},
                            "user": {"login": "alice", "type": "User"},
                        }
                    ],
                ),
            )

        self.assertIn("saturation", record["failed_gates"])
        self.assertEqual(_named(record, "saturation")["data"]["unclaimed"], 0)

    def test_an_assigned_issue_does_not_count_as_available_work(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(issues=[_issue(10, assignee={"login": "someone"})]),
            )
        gate = _named(record, "saturation")

        self.assertEqual(gate["data"]["open_issues"], 1)
        self.assertEqual(gate["data"]["unassigned"], 0)

    def test_an_unanswered_work_claim_in_comments_counts_as_a_claim(self) -> None:
        # openai/openai-agents-python on 2026-09-06: the claim that decides the
        # tracker is a comment, not GitHub linkage. See
        # https://github.com/wolfgang-aura/Mailman/issues/53.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    issues=[_issue(10), _issue(11)],
                    issue_comments={
                        11: [
                            {
                                "user": {"login": "rival", "type": "User"},
                                "author_association": "NONE",
                                "body": "I'm working on this, a fix is ready.",
                                "created_at": _days_ago(1),
                            }
                        ]
                    },
                ),
            )
        gate = _named(record, "saturation")

        self.assertEqual(gate["data"]["claimed_by_comment"], 1)
        self.assertEqual(gate["data"]["unclaimed"], 1)
        self.assertIn("no claim of any kind", gate["detail"])

    def test_an_unclaimed_tracker_that_is_all_enhancements_and_stale_fails(
        self) -> None:
        # The four free issues on openai/openai-agents-python were an OIDC
        # request, a February tracing report, a defaults change, and a
        # localization enhancement: nine nominal openings, no work.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    issues=[
                        _issue(10, days_old=1, labels=["enhancement"]),
                        _issue(11, days_old=1000),
                        _issue(12, days_old=2, labels=["feature-request"]),
                    ],
                    issue_comments={11: []},
                ),
            )
        gate = _named(record, "saturation")

        self.assertIn("saturation", record["failed_gates"])
        self.assertEqual(gate["data"]["unclaimed"], 3)
        self.assertEqual(gate["data"]["workable"], 0)
        self.assertIn("none is workable", gate["detail"])
        self.assertIn("labelled as a request", gate["detail"])
        self.assertIn("older than the 730-day issue window", gate["detail"])

    def test_requests_questions_and_docs_under_any_prefix_are_not_workable(
        self) -> None:
        # Shortlist rows read by hand on 2026-09-29: celery's feature
        # requests, moto's announcements and questions, haystack's docs and
        # epics. None was a bug run.
        # https://github.com/wolfgang-aura/Mailman/issues/184
        labels = [
            ["Issue Type: Feature Request"],
            ["question", "debugging"],
            ["announcement", "request-parsing"],
            ["type:documentation", "P2"],
            ["epic"],
            ["kind/feature"],
        ]
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    issues=[
                        *(
                            _issue(20 + index, days_old=3, labels=names)
                            for index, names in enumerate(labels)
                        ),
                        _issue(40, days_old=3, labels=["Issue Type: Bug Report"]),
                    ],
                    issue_comments={40: []},
                ),
            )
        gate = _named(record, "saturation")

        self.assertEqual(gate["data"]["enhancement_labelled"], len(labels))
        self.assertEqual(gate["data"]["workable"], 1)
        self.assertEqual(
            [row["number"] for row in gate["data"]["shortlist"]], [40]
        )

    def test_a_three_week_old_backlog_is_workable_under_a_fresh_window(self) -> None:
        # The eighteen repositories that failed nothing but saturation, among
        # them fsspec/filesystem_spec with 282 unclaimed issues: outside work
        # merges every week, and every unclaimed bug is older than a fortnight.
        # https://github.com/wolfgang-aura/Mailman/issues/95
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[
                        _pull(1, author="alice", merged_days_ago=2),
                        _pull(2, author="bob", merged_days_ago=5),
                    ],
                    issues=[_issue(10, days_old=30), _issue(11, days_old=30)],
                    issue_comments={10: [], 11: []},
                ),
            )
        gate = _named(record, "saturation")

        self.assertEqual(record["verdict"], "pass")
        self.assertNotIn("saturation", record["failed_gates"])
        self.assertEqual(gate["data"]["workable"], 2)
        self.assertEqual(gate["data"]["stale_beyond_window"], 0)
        self.assertEqual(gate["data"]["median_workable_age_days"], 30)
        self.assertEqual(gate["data"]["window_days"], 365)
        self.assertEqual(gate["data"]["issue_window_days"], 730)
        self.assertEqual(record["issue_window_days"], 730)

    def test_an_old_unclaimed_bug_is_still_work_by_default(self) -> None:
        # ApeWorX/ape on 2026-09-25: 168 unclaimed issues, every one past the
        # old 90-day cap, most filed by a maintainer and never taken.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    issues=[_issue(10, days_old=500)],
                    issue_comments={10: []},
                ),
            )
        gate = _named(record, "saturation")

        self.assertNotIn("saturation", record["failed_gates"])
        self.assertEqual(gate["data"]["workable"], 1)
        self.assertEqual(gate["data"]["stale_beyond_window"], 0)

    def test_a_merge_a_month_back_is_fresh_by_default(self) -> None:
        # copier-org/copier failed a 14-day window with a merge 18 days old.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[
                        _pull(1, author="alice", merged_days_ago=30),
                        _pull(2, author="bob", merged_days_ago=40),
                    ]
                ),
            )

        self.assertNotIn("freshness", record["failed_gates"])
        self.assertEqual(_named(record, "freshness")["data"]["window_days"], 365)

    def test_a_merge_two_months_back_is_fresh_by_default(self) -> None:
        # jd/tenacity: nine outside authors in 90 days, latest merge 55 days
        # old, failed freshness alone. Mailman #284.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=[
                        _pull(1, author="alice", merged_days_ago=55),
                        _pull(2, author="bob", merged_days_ago=58),
                    ]
                ),
            )

        self.assertNotIn("freshness", record["failed_gates"])

    def test_the_issue_window_is_set_apart_from_the_merge_window(self) -> None:
        # Passing the merge window as the age cap is the defect itself, so the
        # two have to be settable apart.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    issues=[_issue(10, days_old=30)],
                    issue_comments={10: []},
                ),
                issue_window_days=14,
            )
        gate = _named(record, "saturation")

        self.assertIn("saturation", record["failed_gates"])
        self.assertEqual(gate["data"]["stale_beyond_window"], 1)
        self.assertIn("older than the 14-day issue window", gate["detail"])
        self.assertIn("counted over 365 days", gate["detail"])

    def test_the_workable_count_excludes_labels_and_staleness_from_the_median(
        self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    issues=[
                        _issue(10, days_old=3),
                        _issue(11, days_old=1000),
                        _issue(12, days_old=1, labels=["enhancement"]),
                    ],
                    issue_comments={10: []},
                ),
            )
        gate = _named(record, "saturation")

        self.assertNotIn("saturation", record["failed_gates"])
        self.assertEqual(gate["data"]["unclaimed"], 3)
        self.assertEqual(gate["data"]["workable"], 1)
        self.assertEqual(gate["data"]["median_workable_age_days"], 3)
        self.assertIn(
            f"{gate['data']['unclaimed']} of "
            f"{gate['data']['unassigned']} unassigned issue(s) have no claim "
            "of any kind, 1 of them workable",
            gate["detail"],
        )

    def test_a_reviewed_repository_records_a_low_direct_push_share(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), FakeGitHub())
        gate = _named(record, "direct-push")

        self.assertTrue(gate["passed"])
        self.assertFalse(gate["blocking"])
        self.assertEqual(gate["data"]["commits_sampled"], 12)
        self.assertEqual(gate["data"]["direct_push_share"], 0.0)
        self.assertEqual(direct_push_share(record), 0.0)

    def test_commits_that_skip_a_pull_request_are_counted_and_warned_about(
        self) -> None:
        # pdm-project/pdm#3884: the maintainer fixed the issue directly on main
        # in dc4e314 while our correct pull request sat unreviewed.
        # https://github.com/wolfgang-aura/Mailman/issues/79
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(direct_pushes={f"c{index}" for index in range(8)}),
            )
        gate = _named(record, "direct-push")

        self.assertFalse(gate["passed"])
        self.assertFalse(gate["blocking"])
        self.assertEqual(record["verdict"], "pass")
        self.assertNotIn("direct-push", record["failed_gates"])
        self.assertEqual(gate["data"]["direct_pushes"], 8)
        self.assertEqual(gate["data"]["through_pull_request"], 4)
        self.assertEqual(gate["data"]["direct_push_share"], 0.67)
        self.assertEqual(gate["data"]["default_branch"], "main")
        self.assertIn("outside a pull request", gate["detail"])
        self.assertEqual(direct_push_share(record), 0.67)

    def test_a_short_history_does_not_carry_a_direct_push_habit(self) -> None:
        # A share computed over four commits is arithmetic, not a habit.
        commits = [{"sha": f"c{index}"} for index in range(4)]
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    commits=commits,
                    direct_pushes={commit["sha"] for commit in commits},
                ),
            )
        gate = _named(record, "direct-push")

        self.assertTrue(gate["passed"])
        self.assertEqual(gate["data"]["commits_sampled"], 4)
        self.assertEqual(gate["data"]["direct_push_share"], 1.0)

    def test_a_screen_without_the_gate_reports_an_unknown_share(self) -> None:
        self.assertIsNone(direct_push_share(None))
        self.assertIsNone(direct_push_share({"gates": []}))

    def test_stars_never_decide_the_verdict(self) -> None:
        # Provenance reads stars too, so the contributor route has to carry this
        # repository instead. Otherwise the fixture would be testing provenance.
        crowd = [
            _pull(index, author=f"author{index}", merged_days_ago=index + 1)
            for index in range(12)
        ]
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    closed_pulls=crowd,
                    meta={
                        "full_name": "example/project",
                        "stargazers_count": 3,
                        "default_branch": "main",
                        "archived": False,
                        "created_at": _days_ago(30),
                        "fork": False,
                    },
                ),
            )
        stars = _named(record, "stars")

        self.assertEqual(record["verdict"], "pass")
        self.assertFalse(stars["blocking"])
        self.assertEqual(stars["data"]["stars"], 3)

    def test_a_young_thin_repository_is_refused_before_its_code_runs(self) -> None:
        # Nothing else here fails: the merges are fresh, the suite runs, the
        # Python is clean. The objection is that nobody but the author has read
        # the build back end that prepare-environment is about to execute.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    meta={
                        "full_name": "example/project",
                        "stargazers_count": 11,
                        "default_branch": "main",
                        "archived": False,
                        "created_at": _days_ago(20),
                        "fork": False,
                    }
                ),
            )
        gate = _named(record, "provenance")

        self.assertEqual(record["verdict"], "fail")
        self.assertEqual(record["failed_gates"], ["provenance"])
        self.assertEqual(gate["name"], "provenance")
        self.assertEqual(gate["data"]["age_days"], 20)
        self.assertEqual(gate["data"]["stars"], 11)

    def test_a_long_standing_repository_passes_on_age_and_stars(self) -> None:
        # pmorissette/ffn is this shape: 2638 stars since 2014, 11 outside
        # authors in ninety days, which is under the contributor threshold.
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    meta={
                        "full_name": "example/project",
                        "stargazers_count": 2638,
                        "default_branch": "main",
                        "archived": False,
                        "created_at": _days_ago(4400),
                        "fork": False,
                    }
                ),
            )
        gate = _named(record, "provenance")

        self.assertEqual(record["verdict"], "pass")
        self.assertTrue(gate["passed"])
        self.assertIn("2638 star(s)", gate["detail"])

    def test_a_decade_old_repository_passes_under_the_star_floor(self) -> None:
        # celery/billiard: 434 stars over sixteen years failed the 500-star
        # floor. https://github.com/wolfgang-aura/Mailman/issues/318
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    meta={
                        "full_name": "example/project",
                        "stargazers_count": 434,
                        "default_branch": "main",
                        "archived": False,
                        "created_at": _days_ago(6161),
                        "fork": False,
                    }
                ),
            )
        gate = _named(record, "provenance")

        self.assertTrue(gate["passed"])
        self.assertIn("434 star(s) over 6161 day(s)", gate["detail"])

    def test_a_two_year_old_repository_under_the_star_floor_still_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    meta={
                        "full_name": "example/project",
                        "stargazers_count": 434,
                        "default_branch": "main",
                        "archived": False,
                        "created_at": _days_ago(800),
                        "fork": False,
                    }
                ),
            )

        self.assertIn("provenance", record["failed_gates"])

    def test_a_fork_is_refused_however_popular_the_upstream_is(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    meta={
                        "full_name": "example/project",
                        "stargazers_count": 90000,
                        "default_branch": "main",
                        "archived": False,
                        "created_at": _days_ago(4400),
                        "fork": True,
                    }
                ),
            )
        gate = _named(record, "provenance")

        self.assertEqual(record["failed_gates"], ["provenance"])
        self.assertIn("fork", gate["detail"])

    def test_an_archived_repository_stops_before_any_other_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            gh = FakeGitHub(
                meta={
                    "full_name": "example/project",
                    "stargazers_count": 100,
                    "default_branch": "main",
                    "archived": True,
                }
            )
            record = _screen(Path(temporary), gh)

        self.assertEqual(record["verdict"], "fail")
        self.assertEqual(record["failed_gates"], ["archived"])
        self.assertEqual(len(record["gates"]), 1)
        self.assertEqual(len(gh.asked), 1)

    def test_an_unreadable_repository_is_not_a_pass(self) -> None:
        def failing(arguments, **keywords):
            return _Result("", exit_code=1)

        with tempfile.TemporaryDirectory() as temporary:
            record = screen_repository(
                "example/project",
                data_root=Path(temporary),
                executable="gh",
                working_directory=Path(temporary),
                _execute=failing,
            )

        self.assertFalse(record["success"])
        self.assertNotIn("verdict", record)
        self.assertIn("could not be read", record["detail"])

    def test_an_unreadable_refresh_keeps_the_previous_verdict(self) -> None:
        # 2026-09-17: a burst-limited refresh over 49 repositories replaced 34
        # full verdicts with `success: false, gates: []`. The good record has
        # to survive, marked unread with both timestamps. Mailman #117.
        def failing(arguments, **keywords):
            return _Result("", exit_code=1)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            good = _screen(root, FakeGitHub())
            record = screen_repository(
                "example/project",
                data_root=root,
                executable="gh",
                working_directory=root,
                _execute=failing,
            )
            kept = load_screen(root, "example/project")

        self.assertFalse(record["success"])
        self.assertIn("could not be read", record["detail"])
        self.assertEqual(record["previous"]["verdict"], "pass")
        self.assertEqual(record["previous"]["screened_at"], good["screened_at"])
        # The file still holds the full verdict, with the failed attempt beside it.
        self.assertTrue(kept["success"])
        self.assertEqual(kept["verdict"], "pass")
        self.assertEqual(kept["gates"], good["gates"])
        self.assertEqual(kept["screened_at"], good["screened_at"])
        self.assertIn("could not be read", kept["unread"]["detail"])
        self.assertTrue(kept["unread"]["attempted_at"])
        self.assertIn("unread", render_screen(kept))
        self.assertIn(good["screened_at"], render_screen(record))

    def test_a_budget_spent_mid_screen_records_no_verdict(self) -> None:
        # 2026-09-29: pypa/hatch "failed" four gates in the minutes the hourly
        # core budget ran out; its reads were refused, not answered. Mailman #169.
        healthy = FakeGitHub()

        def limited_after_meta(arguments, **keywords):
            if arguments[-1].split("?", 1)[0].endswith("/workflows"):
                result = _Result("", exit_code=1)
                result.stderr = "gh: API rate limit exceeded for user ID 1. (HTTP 403)"
                return result
            return healthy(arguments, **keywords)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            good = _screen(root, FakeGitHub())
            record = screen_repository(
                "example/project",
                data_root=root,
                executable="gh",
                working_directory=root,
                _execute=limited_after_meta,
                _fetch=FakePages(),
            )
            kept = load_screen(root, "example/project")

        self.assertFalse(record["success"])
        self.assertTrue(record["rate_limited"])
        self.assertIn("rate limited", record["detail"])
        self.assertEqual(kept["verdict"], "pass")
        self.assertEqual(kept["gates"], good["gates"])

    def test_an_unavailable_assignment_search_records_no_verdict(self) -> None:
        # 2026-10-08: ansible/awx was cached as "rejected on assignment" while
        # a discover run held the search budget; a refresh passed it. Mailman #477.
        healthy = FakeGitHub()

        def search_refused(arguments, **keywords):
            if arguments[-1].startswith("search/issues"):
                result = _Result("", exit_code=1)
                result.stderr = "gh: HTTP 503: Service Unavailable"
                return result
            return healthy(arguments, **keywords)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            good = _screen(root, FakeGitHub())
            record = screen_repository(
                "example/project",
                data_root=root,
                executable="gh",
                working_directory=root,
                _execute=search_refused,
                _fetch=FakePages(),
            )
            kept = load_screen(root, "example/project")

        self.assertFalse(record["success"])
        self.assertNotIn("assignment", record.get("failed_gates") or [])
        self.assertIn("search", record["detail"])
        self.assertEqual(kept["verdict"], "pass")
        self.assertEqual(kept["gates"], good["gates"])

    def test_the_verdict_is_cached_so_a_candidate_is_screened_once(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _screen(root, FakeGitHub())
            cached = load_screen(root, "example/project")

            self.assertIsNotNone(cached)
            self.assertEqual(cached["repository"], "example/project")
            self.assertTrue(
                (root / "screens" / "example__project.json").is_file()
            )

    def test_the_rendered_screen_names_every_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), FakeGitHub())
        rendered = render_screen(record)

        for name in (
            "freshness", "ci", "pure-python", "policy", "saturation",
            "direct-push", "responsiveness", "stars",
        ):
            with self.subTest(gate=name):
                self.assertIn(name, rendered)


class ResponsivenessTests(unittest.TestCase):
    """How long a stranger's pull request waits for a maintainer's first word.

    Twelve pull requests filed since 2026-09-01: one merged, six closed
    unmerged, and the closes came from repositories where an outside pull
    request waits weeks for a first response. Every one of them passed
    freshness.
    """

    def test_a_responsive_repository_passes_with_its_numbers_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), FakeGitHub())
        gate = _named(record, "responsiveness")

        self.assertTrue(gate["passed"])
        self.assertTrue(gate["blocking"])
        self.assertNotIn("responsiveness", record["failed_gates"])
        self.assertEqual(record["schema_version"], 4)
        self.assertEqual(record["responsiveness_days"], 180)
        self.assertEqual(gate["data"]["result"], "pass")
        self.assertEqual(gate["data"]["sampled"], 3)
        self.assertEqual(gate["data"]["responded"], 3)
        self.assertEqual(gate["data"]["responded_within_days"], 3)
        self.assertEqual(gate["data"]["response_share"], 1.0)
        self.assertEqual(gate["data"]["median_first_response_days"], 1.0)
        self.assertEqual(gate["data"]["merged"], 2)
        self.assertEqual(gate["data"]["closed_unmerged"], 0)
        self.assertEqual(gate["data"]["still_open"], 1)
        self.assertEqual(gate["data"]["window_days"], 180)
        rendered = render_screen(record)
        self.assertIn("median first maintainer response 1.0 day(s)", rendered)
        self.assertIn("3 of 3 answered within 14 days (100%)", rendered)
        self.assertIn("2 merged, 0 closed unmerged", rendered)

    def test_a_maintainer_refusing_ai_work_in_a_comment_fails_the_policy_gate(
        self,
    ) -> None:
        # davidhalter/jedi has no file that bans AI work. Its maintainer closed
        # jedi#2091 with this sentence, and the gate passed. Mailman #154.
        pulls = [
            _outside_pull(301, opened_days_ago=30, merged=True),
            _outside_pull(302, opened_days_ago=20, closed=True),
            _outside_pull(303, opened_days_ago=10, merged=True),
        ]
        closing = _response(18, field="created_at")
        closing["body"] = (
            "Thanks, but no. I decided to not work at all with AI generated "
            "pull requests/content."
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(all_pulls=pulls, issue_comments={302: [closing]}),
            )
        gate = _named(record, "policy")

        self.assertFalse(gate["passed"])
        self.assertIn("policy", record["failed_gates"])
        self.assertEqual(gate["data"]["result"], "refused")
        self.assertIn("AI generated pull requests", gate["data"]["quote"])
        self.assertIn("/pull/302", gate["detail"])

    def test_a_pull_request_closed_for_deleting_its_ai_disclosure_is_not_a_refusal(
        self,
    ) -> None:
        # Pyomo/pyomo#4026 was closed for removing the template's AI
        # disclosure. The project requires disclosure; it does not refuse
        # AI work, and the gate rejected it as if it did. Mailman #391.
        pulls = [
            _outside_pull(301, opened_days_ago=30, merged=True),
            _outside_pull(302, opened_days_ago=20, closed=True),
            _outside_pull(303, opened_days_ago=10, merged=True),
        ]
        closing = _response(18, field="created_at")
        closing["body"] = (
            "Hi @someone - The PR description deleted a required part of the "
            "template (AI disclosure), so this will be closed by policy."
        )
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(all_pulls=pulls, issue_comments={302: [closing]}),
            )

        self.assertTrue(_named(record, "policy")["passed"])
        self.assertNotIn("policy", record["failed_gates"])

    def test_a_maintainers_open_no_ai_policy_proposal_fails_the_policy_gate(
        self,
    ) -> None:
        # biopython/biopython#5241, open since 2026-06-22 by a MEMBER. No
        # file said anything yet, the gate passed, and #5336 was put on hold
        # the day it was filed: "#5241 would reject this outright". #220.
        proposal = {
            "number": 5241,
            "title": "First draft of no-AI policy.",
            "html_url": "https://github.com/example/project/pull/5241",
            "author_association": "MEMBER",
            "user": {"login": "peterjc"},
            "pull_request": {},
        }
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary), FakeGitHub(policy_proposals=[proposal])
            )
        gate = _named(record, "policy")

        self.assertFalse(gate["passed"])
        self.assertIn("policy", record["failed_gates"])
        self.assertEqual(gate["data"]["result"], "pending-refusal")
        self.assertIn("/pull/5241", gate["detail"])
        self.assertIn("First draft of no-AI policy.", gate["detail"])

    def test_an_outsiders_or_neutral_policy_proposal_does_not_fail_the_gate(
        self,
    ) -> None:
        outsider = {
            "number": 7,
            "title": "Proposal: no-AI policy",
            "html_url": "https://github.com/example/project/issues/7",
            "author_association": "NONE",
            "user": {"login": "someone"},
        }
        neutral = {
            "number": 8,
            "title": "Add an AI contribution policy",
            "html_url": "https://github.com/example/project/pull/8",
            "author_association": "OWNER",
            "user": {"login": "owner"},
            "pull_request": {},
        }
        unrelated = {
            "number": 9,
            "title": "Document the security policy",
            "html_url": "https://github.com/example/project/pull/9",
            "author_association": "OWNER",
            "user": {"login": "owner"},
        }
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(policy_proposals=[outsider, neutral, unrelated]),
            )
        gate = _named(record, "policy")

        self.assertTrue(gate["passed"])
        self.assertEqual(
            [row["number"] for row in gate["data"]["pending_proposals"]], [8]
        )
        self.assertIn("/pull/8", gate["detail"])

    def test_an_ai_remark_on_a_merged_pull_request_is_not_a_refusal(self) -> None:
        pulls = [
            _outside_pull(301, opened_days_ago=30, merged=True),
            _outside_pull(302, opened_days_ago=20, merged=True),
            _outside_pull(303, opened_days_ago=10, merged=True),
        ]
        remark = _response(18, field="created_at")
        remark["body"] = "Merged. Please don't use an LLM for the changelog next time."
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(all_pulls=pulls, issue_comments={302: [remark]}),
            )

        self.assertTrue(_named(record, "policy")["passed"])

    def test_a_silent_merge_counts_as_the_maintainer_answering(self) -> None:
        # fsspec merges most outside work without a comment or a review.
        pulls = [
            _outside_pull(301, opened_days_ago=30, merged=True),
            _outside_pull(302, opened_days_ago=20, merged=True),
            _outside_pull(303, opened_days_ago=10, merged=True),
        ]
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), FakeGitHub(all_pulls=pulls))
        gate = _named(record, "responsiveness")

        self.assertTrue(gate["passed"], gate["data"])
        self.assertEqual(gate["data"]["responded"], 3)
        self.assertEqual(gate["data"]["responded_within_days"], 3)
        self.assertEqual(gate["data"]["median_first_response_days"], 3.0)

    def test_a_pull_request_younger_than_the_response_window_is_not_a_miss(
        self,
    ) -> None:
        # SQLMesh failed at 24 of 50 because unanswered two-day-old pull
        # requests counted against the 14-day share. Mailman #224.
        pulls = [
            _outside_pull(401, opened_days_ago=40),
            _outside_pull(402, opened_days_ago=35),
            _outside_pull(403, opened_days_ago=30),
            _outside_pull(404, opened_days_ago=25),
            _outside_pull(405, opened_days_ago=2),
            _outside_pull(406, opened_days_ago=2),
            _outside_pull(407, opened_days_ago=1),
        ]
        reviews = {401: [_response(39)], 402: [_response(34)], 403: [_response(29)]}
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary), FakeGitHub(all_pulls=pulls, reviews=reviews)
            )
        gate = _named(record, "responsiveness")

        self.assertTrue(gate["passed"], gate["data"])
        self.assertEqual(gate["data"]["responded_within_days"], 3)
        self.assertEqual(gate["data"]["still_in_window"], 3)
        self.assertEqual(gate["data"]["response_share"], 0.75)
        self.assertIn("3 of 4 answered within 14 days (75%)", gate["detail"])

    def test_a_slow_median_first_response_fails(self) -> None:
        # poetry and pdm are this shape: the pull request is read, eventually.
        pulls = [
            _outside_pull(201, opened_days_ago=80),
            _outside_pull(202, opened_days_ago=70),
            _outside_pull(203, opened_days_ago=60),
            _outside_pull(204, opened_days_ago=50),
        ]
        reviews = {
            201: [_response(50)],
            202: [_response(40, field="created_at")],
            203: [_response(30)],
            204: [_response(20)],
        }
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary),
                FakeGitHub(
                    all_pulls=pulls,
                    reviews={201: reviews[201], 203: reviews[203], 204: reviews[204]},
                    issue_comments={202: reviews[202]},
                ),
            )
        gate = _named(record, "responsiveness")

        self.assertFalse(gate["passed"])
        self.assertIn("responsiveness", record["failed_gates"])
        self.assertEqual(gate["data"]["result"], "fail")
        self.assertEqual(gate["data"]["median_first_response_days"], 30.0)
        self.assertEqual(gate["data"]["responded"], 4)
        self.assertEqual(gate["data"]["responded_within_days"], 0)
        self.assertEqual(gate["data"]["response_share"], 0.0)
        self.assertIn("the median wait is over 21 days", gate["detail"])
        self.assertIn("under 35% were answered within 14 days", gate["detail"])

    def test_a_three_week_median_with_a_third_answered_in_time_passes(self) -> None:
        # urllib3 on 2026-10-01: median 7.3 days, 48% answered in 14 days,
        # failed the old half-answered bar. A median under three weeks with
        # over a third answered in a fortnight is open enough. Mailman #471.
        pulls = [_outside_pull(500 + n, opened_days_ago=80 - 5 * n) for n in range(5)]
        reviews = {500: [_response(70)], 501: [_response(57)], 502: [_response(52)],
                   503: [_response(47)], 504: [_response(50)]}
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary), FakeGitHub(all_pulls=pulls, reviews=reviews)
            )
        gate = _named(record, "responsiveness")

        self.assertTrue(gate["passed"], gate["detail"])
        self.assertEqual(gate["data"]["median_first_response_days"], 18.0)
        self.assertEqual(gate["data"]["response_share"], 0.4)

    def test_a_repository_that_rarely_merges_fails(self) -> None:
        # Fast answers, and the answer is usually no.
        pulls = [
            _outside_pull(301, opened_days_ago=40, merged=True),
            _outside_pull(302, opened_days_ago=35, closed=True),
            _outside_pull(303, opened_days_ago=30, closed=True),
            _outside_pull(304, opened_days_ago=25, closed=True),
            _outside_pull(305, opened_days_ago=20, closed=True),
            _outside_pull(306, opened_days_ago=15, closed=True),
        ]
        reviews = {
            number: [_response(days - 1)]
            for number, days in zip(range(301, 307), (40, 35, 30, 25, 20, 15))
        }
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary), FakeGitHub(all_pulls=pulls, reviews=reviews)
            )
        gate = _named(record, "responsiveness")

        self.assertFalse(gate["passed"])
        self.assertEqual(gate["data"]["merged"], 1)
        self.assertEqual(gate["data"]["closed_unmerged"], 5)
        self.assertEqual(gate["data"]["response_share"], 1.0)
        self.assertEqual(
            gate["detail"].split(": ", 1)[1],
            "under 30% of decided outside pull requests merged",
        )

    def test_a_repository_merging_a_third_passes_though_it_closes_more(self) -> None:
        """huggingface_hub merged 20 and closed 21, answered in 0.8 days, and
        failed on one pull request under the old closed-over-merged rule."""
        pulls = [
            _outside_pull(311, opened_days_ago=40, merged=True),
            _outside_pull(312, opened_days_ago=35, merged=True),
            _outside_pull(313, opened_days_ago=30, closed=True),
            _outside_pull(314, opened_days_ago=25, closed=True),
            _outside_pull(315, opened_days_ago=20, closed=True),
        ]
        reviews = {
            number: [_response(days - 1)]
            for number, days in zip(range(311, 316), (40, 35, 30, 25, 20))
        }
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary), FakeGitHub(all_pulls=pulls, reviews=reviews)
            )
        gate = _named(record, "responsiveness")

        self.assertTrue(gate["passed"])
        self.assertEqual(gate["data"]["closed_unmerged"], 3)

    def test_a_close_heavy_ratio_over_too_few_decisions_is_not_read(self) -> None:
        pulls = [
            _outside_pull(401, opened_days_ago=40, merged=True),
            _outside_pull(402, opened_days_ago=30, closed=True),
            _outside_pull(403, opened_days_ago=20, closed=True),
            _outside_pull(404, opened_days_ago=10),
        ]
        reviews = {401: [_response(39)], 402: [_response(29)], 403: [_response(19)], 404: [_response(9)]}
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary), FakeGitHub(all_pulls=pulls, reviews=reviews)
            )
        gate = _named(record, "responsiveness")

        self.assertTrue(gate["passed"])
        self.assertEqual(gate["data"]["closed_unmerged"], 2)
        self.assertEqual(gate["data"]["merged"], 1)

    def test_too_few_outside_pull_requests_is_unknown_and_fails(self) -> None:
        pulls = [
            _outside_pull(501, opened_days_ago=10, merged=True),
            _outside_pull(502, opened_days_ago=5, merged=True),
            # Outside the window, so not a sample however fast it was read.
            _outside_pull(503, opened_days_ago=200, merged=True),
        ]
        reviews = {501: [_response(9)], 502: [_response(4)], 503: [_response(199)]}
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(
                Path(temporary), FakeGitHub(all_pulls=pulls, reviews=reviews)
            )
        gate = _named(record, "responsiveness")

        self.assertFalse(gate["passed"])
        self.assertIn("responsiveness", record["failed_gates"])
        self.assertEqual(gate["data"]["result"], "unknown")
        self.assertEqual(gate["data"]["sampled"], 2)
        self.assertEqual(gate["data"]["outside_pull_requests_in_window"], 2)
        self.assertEqual(gate["data"]["pull_requests_scanned"], 3)
        self.assertIn("unknown: 2 outside pull request(s) opened in 180 days", gate["detail"])
        self.assertIn("Unknown is not responsive", gate["detail"])

    def test_bots_and_maintainers_own_pull_requests_are_not_samples(self) -> None:
        pulls = [
            _outside_pull(
                601,
                opened_days_ago=40,
                author="dependabot[bot]",
                account_type="Bot",
                merged=True,
            ),
            _outside_pull(
                602, opened_days_ago=35, author="maint", association="MEMBER"
            ),
            _outside_pull(603, opened_days_ago=30, merged=True),
            _outside_pull(604, opened_days_ago=20, merged=True),
            _outside_pull(605, opened_days_ago=20),
        ]
        # 605 is answered only by a bot and by its own author, which is no
        # answer at all, so it has waited its whole age.
        reviews = {603: [_response(29)], 604: [_response(19)]}
        comments = {
            605: [
                _response(
                    9,
                    login="coderabbitai[bot]",
                    association="MEMBER",
                    account_type="Bot",
                    field="created_at",
                ),
                _response(
                    8, login="carol", association="CONTRIBUTOR", field="created_at"
                ),
            ]
        }
        with tempfile.TemporaryDirectory() as temporary:
            gh = FakeGitHub(all_pulls=pulls, reviews=reviews, issue_comments=comments)
            record = _screen(Path(temporary), gh)
        gate = _named(record, "responsiveness")

        self.assertTrue(gate["passed"])
        self.assertEqual(gate["data"]["sampled"], 3)
        self.assertEqual(gate["data"]["responded"], 2)
        self.assertEqual(gate["data"]["responded_within_days"], 2)
        self.assertEqual(gate["data"]["response_share"], 0.67)
        self.assertEqual(gate["data"]["median_first_response_days"], 1.0)
        self.assertEqual(gate["data"]["excluded_bot_authors"], ["dependabot[bot]"])
        self.assertIn("excluded dependabot[bot]", gate["detail"])
        for number in (601, 602):
            self.assertNotIn(f"repos/example/project/pulls/{number}/reviews", gh.asked)

    def test_the_sample_is_capped_and_the_cap_recorded(self) -> None:
        pulls = [
            _outside_pull(700 + index, opened_days_ago=60 - index, merged=True)
            for index in range(55)
        ]
        reviews = {700 + index: [_response(59 - index)] for index in range(55)}
        with tempfile.TemporaryDirectory() as temporary:
            gh = FakeGitHub(all_pulls=pulls, reviews=reviews)
            record = _screen(Path(temporary), gh)
        gate = _named(record, "responsiveness")

        self.assertTrue(gate["passed"])
        self.assertEqual(gate["data"]["outside_pull_requests_in_window"], 55)
        self.assertEqual(gate["data"]["sampled"], 50)
        self.assertEqual(gate["data"]["sample_cap"], 50)
        self.assertEqual(
            sum(path.startswith("repos/example/project/pulls/7") and path.endswith("reviews?per_page=100&page=1") for path in gh.asked),
            50,
        )

    def test_the_window_is_settable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), FakeGitHub(), responsiveness_days=15)
        gate = _named(record, "responsiveness")

        self.assertEqual(record["responsiveness_days"], 15)
        self.assertEqual(gate["data"]["window_days"], 15)
        # Only the pull request opened ten days ago is inside a 15-day window.
        self.assertEqual(gate["data"]["sampled"], 1)
        self.assertEqual(gate["data"]["result"], "unknown")


def _reply(body: str, *, association: str = "NONE", days_ago: int = 1) -> dict:
    return {
        "user": {"login": "somebody", "type": "User"},
        "author_association": association,
        "body": body,
        "created_at": _days_ago(days_ago),
    }


class ShortlistTests(unittest.TestCase):
    """The saturation gate keeps the issues it found, ranked.

    Across the last two hunts 72 of 106 pre-screened issues died on somebody's
    open pull request, because the newest unclaimed issue is where everybody
    looks first. See https://github.com/wolfgang-aura/Mailman/issues/102.
    """

    def _shortlist(self, gh: FakeGitHub) -> tuple[dict, list[dict]]:
        with tempfile.TemporaryDirectory() as temporary:
            record = _screen(Path(temporary), gh)
        return record, screen_shortlist(record)

    def test_an_invited_recent_issue_outranks_an_old_uninvited_one(self) -> None:
        record, rows = self._shortlist(
            FakeGitHub(
                issues=[
                    _issue(10, days_old=60),
                    _issue(11, days_old=2),
                    _issue(12, days_old=60),
                ],
                issue_comments={
                    10: [],
                    11: [_reply("PRs welcome for this one.", association="MEMBER")],
                    12: [
                        _reply(
                            "Happy to accept a PR.", association="OWNER", days_ago=30
                        )
                    ],
                },
            )
        )
        by_number = {row["number"]: row for row in rows}
        gate = _named(record, "saturation")

        # Invited beats everything, then recent, then the tie falls to age.
        self.assertEqual([row["number"] for row in rows], [11, 12, 10])
        self.assertEqual(
            by_number[11]["reasons"],
            ["maintainer-invited", "recent", "no-linked-pr"],
        )
        self.assertEqual(
            by_number[12]["reasons"], ["maintainer-invited", "no-linked-pr"]
        )
        # Sixty days old, reported from outside, nobody answered: demoted.
        # Mailman #116.
        self.assertEqual(
            by_number[10]["reasons"], ["no-linked-pr", "unacknowledged"]
        )
        self.assertGreater(by_number[12]["score"], by_number[10]["score"])
        self.assertEqual(gate["data"]["maintainer_invited"], 2)
        self.assertIn("2 asked for by a maintainer", gate["detail"])

    def test_an_old_invited_issue_outranks_a_recent_uninvited_one(self) -> None:
        # "Feel free to open a PR" with nobody having asked is an invitation to
        # anybody, not the work handed to somebody; the issue stays on the list.
        _, rows = self._shortlist(
            FakeGitHub(
                issues=[_issue(10, days_old=2), _issue(11, days_old=60)],
                issue_comments={
                    10: [],
                    11: [
                        _reply(
                            "Feel free to open a PR.",
                            association="COLLABORATOR",
                            days_ago=30,
                        )
                    ],
                },
            )
        )

        self.assertEqual([row["number"] for row in rows], [11, 10])

    def test_an_invitation_by_a_non_maintainer_does_not_count(self) -> None:
        _, rows = self._shortlist(
            FakeGitHub(
                issues=[_issue(10, days_old=60)],
                issue_comments={
                    10: [_reply("PRs welcome, I'd say.", association="CONTRIBUTOR")]
                },
            )
        )

        self.assertEqual(rows[0]["reasons"], ["no-linked-pr", "unacknowledged"])

    def test_a_maintainer_written_on_thread_is_recent(self) -> None:
        _, rows = self._shortlist(
            FakeGitHub(
                issues=[_issue(10, days_old=60)],
                issue_comments={
                    10: [_reply("Still happens on main.", association="MEMBER")]
                },
            )
        )

        self.assertEqual(rows[0]["reasons"], ["recent", "no-linked-pr"])

    def test_a_help_wanted_label_counts_as_an_invitation(self) -> None:
        _, rows = self._shortlist(
            FakeGitHub(
                issues=[
                    _issue(10, days_old=60, labels=[{"name": "Help-Wanted"}]),
                    _issue(11, days_old=60, labels=["good first issue"]),
                    _issue(12, days_old=60, labels=["bug"]),
                ],
                issue_comments={10: [], 11: [], 12: []},
            )
        )

        self.assertEqual([row["number"] for row in rows], [10, 11, 12])
        self.assertIn("maintainer-invited", rows[0]["reasons"])
        self.assertIn("maintainer-invited", rows[1]["reasons"])
        self.assertNotIn("maintainer-invited", rows[2]["reasons"])

    def test_a_pull_request_cited_in_the_thread_loses_the_clean_code(self) -> None:
        # Not a claim on its own: only `gh pr view` can say what #90 is. But an
        # issue nobody has cited anything against ranks above one somebody has.
        cited = _issue(10, days_old=3)
        cited["body"] = "See the earlier attempt in #90."
        _, rows = self._shortlist(
            FakeGitHub(
                issues=[cited, _issue(11, days_old=3)],
                issue_comments={10: [], 11: []},
            )
        )

        self.assertEqual([row["number"] for row in rows], [11, 10])
        self.assertEqual(rows[1]["reasons"], ["recent"])

    def test_each_row_records_whether_a_maintainer_filed_or_replied(self) -> None:
        # Mailman #135: finding the maintainer-engaged rows took a hand script
        # and about 300 API calls over rows the screen had already read.
        filed = _issue(11, days_old=5)
        filed["author_association"] = "OWNER"
        _, rows = self._shortlist(
            FakeGitHub(
                issues=[_issue(10, days_old=5), filed, _issue(12, days_old=5)],
                issue_comments={
                    10: [_reply("Can reproduce on main.", association="MEMBER")],
                    11: [],
                    12: [_reply("Same here.", association="NONE")],
                },
            )
        )
        by_number = {row["number"]: row for row in rows}

        self.assertTrue(by_number[10]["maintainer_replied"])
        self.assertFalse(by_number[10]["maintainer_filed"])
        self.assertFalse(by_number[11]["maintainer_replied"])
        self.assertTrue(by_number[11]["maintainer_filed"])
        self.assertFalse(by_number[12]["maintainer_replied"])
        self.assertFalse(by_number[12]["maintainer_filed"])

    def test_each_row_records_label_triage_and_rival_pull_requests(self) -> None:
        # plotly/dash triages with P1-P3 labels and no comment, and a rival
        # pull request is on the timeline, not in the thread.
        reported = _issue(10, days_old=5)
        reported["user"] = {"login": "reporter"}
        rivalled = _issue(11, days_old=5)
        rivalled["user"] = {"login": "reporter"}
        self_labelled = _issue(12, days_old=5)
        self_labelled["user"] = {"login": "reporter"}
        _, rows = self._shortlist(
            FakeGitHub(
                issues=[reported, rivalled, self_labelled],
                issue_comments={10: [], 11: [], 12: []},
                timelines={
                    10: [_labeled("P2", "maintainer")],
                    11: [
                        _cross_reference(20, state="open"),
                        _cross_reference(21, state="closed"),
                        _cross_reference(22, state="closed", merged=True),
                    ],
                    12: [_labeled("bug", "reporter")],
                },
            )
        )
        by_number = {row["number"]: row for row in rows}

        self.assertTrue(by_number[10]["maintainer_labelled"])
        self.assertEqual(by_number[10]["rival_pull_requests"], [])
        self.assertEqual(
            by_number[11]["rival_pull_requests"],
            ["example/project#20", "example/project#22"],
        )
        self.assertFalse(by_number[12]["maintainer_labelled"])

    def test_a_rival_on_the_second_timeline_page_is_found(self) -> None:
        # Mailman #339: one timeline page hid a rival past event 100.
        class PagedTimeline(FakeGitHub):
            def _payload(self, path: str):
                if path.split("?", 1)[0].endswith("/11/timeline"):
                    if "page=2" in path:
                        return [_cross_reference(20, state="open")]
                    return [{"event": "subscribed"}] * 100
                return super()._payload(path)

        _, rows = self._shortlist(
            PagedTimeline(
                issues=[_issue(10, days_old=5), _issue(11, days_old=5)],
                issue_comments={10: [], 11: []},
            )
        )
        by_number = {row["number"]: row for row in rows}

        self.assertEqual(by_number[11]["rival_pull_requests"], ["example/project#20"])
        self.assertIs(by_number[11]["timeline_read"], True)

    def test_a_failed_timeline_read_records_no_rival_answer(self) -> None:
        # Mailman #339: a failed read was recorded as `[]`, no rivals.
        class BrokenTimeline(FakeGitHub):
            def __call__(self, arguments, **keywords):
                if "/11/timeline" in arguments[-1]:
                    self.asked.append(arguments[-1])
                    return _Result("", exit_code=1)
                return super().__call__(arguments, **keywords)

        _, rows = self._shortlist(
            BrokenTimeline(
                issues=[_issue(10, days_old=5), _issue(11, days_old=5)],
                issue_comments={10: [], 11: []},
            )
        )
        by_number = {row["number"]: row for row in rows}

        self.assertEqual(by_number[10]["rival_pull_requests"], [])
        self.assertIs(by_number[10]["timeline_read"], True)
        self.assertIsNone(by_number[11]["rival_pull_requests"])
        self.assertIsNone(by_number[11]["maintainer_labelled"])
        self.assertIs(by_number[11]["timeline_read"], False)

    def test_a_claim_on_the_second_comment_page_is_read(self) -> None:
        # Mailman #344: one page of comments hid a claim past comment 100.
        class PagedComments(FakeGitHub):
            def _payload(self, path: str):
                if path.split("?", 1)[0].endswith("/issues/11/comments"):
                    if "page=2" in path:
                        return [_reply("I'd like to work on this issue.")]
                    return [_reply("Same here.")] * 100
                return super()._payload(path)

        record, rows = self._shortlist(
            PagedComments(
                issues=[_issue(10, days_old=5), _issue(11, days_old=5)],
                issue_comments={10: []},
            )
        )

        self.assertEqual([row["number"] for row in rows], [10])
        self.assertEqual(_named(record, "saturation")["data"]["claimed_by_comment"], 1)

    def test_a_failed_thread_read_is_not_an_empty_thread(self) -> None:
        # Mailman #344: a failed read gave an empty thread, read as unclaimed.
        class BrokenThread(FakeGitHub):
            def __call__(self, arguments, **keywords):
                if "/issues/11/comments" in arguments[-1]:
                    self.asked.append(arguments[-1])
                    return _Result("", exit_code=1)
                return super().__call__(arguments, **keywords)

        record, rows = self._shortlist(
            BrokenThread(
                issues=[_issue(10, days_old=5), _issue(11, days_old=5)],
                issue_comments={10: []},
            )
        )
        by_number = {row["number"]: row for row in rows}

        self.assertIs(by_number[10]["thread_read"], True)
        self.assertIs(by_number[11]["thread_read"], False)
        self.assertIsNone(by_number[11]["maintainer_replied"])
        self.assertEqual(
            _named(record, "saturation")["data"]["comment_threads_unread"], 1
        )

    def test_a_maintainer_engaged_issue_outranks_a_recent_silent_one(self) -> None:
        _, rows = self._shortlist(
            FakeGitHub(
                issues=[_issue(10, days_old=2), _issue(11, days_old=60)],
                issue_comments={
                    10: [],
                    11: [
                        _reply(
                            "Confirmed, this is a bug.",
                            association="COLLABORATOR",
                            days_ago=30,
                        )
                    ],
                },
            )
        )

        self.assertEqual([row["number"] for row in rows], [11, 10])

    def test_the_rendered_screen_prints_the_shortlist_from_the_top(self) -> None:
        record, _ = self._shortlist(
            FakeGitHub(
                issues=[_issue(10, days_old=60), _issue(11, days_old=2)],
                issue_comments={
                    10: [],
                    11: [_reply("PRs welcome.", association="MEMBER")],
                },
            )
        )
        rendered = render_screen(record)

        self.assertIn("shortlist (ranked", rendered)
        self.assertLess(rendered.index("#11"), rendered.index("#10"))
        self.assertIn("maintainer-invited, recent, no-linked-pr", rendered)

    def test_screen_target_json_prints_the_ranked_shortlist(self) -> None:
        record, rows = self._shortlist(
            FakeGitHub(
                issues=[_issue(10, days_old=60), _issue(11, days_old=2)],
                issue_comments={
                    10: [],
                    11: [_reply("PRs welcome.", association="MEMBER")],
                },
            )
        )
        stdout = StringIO()
        with tempfile.TemporaryDirectory() as temporary, mock.patch(
            "mailman.cli.screen_repository", return_value=record
        ), redirect_stdout(stdout):
            code = main(
                [
                    "screen-target",
                    "example/project",
                    "--refresh",
                    "--json",
                    "--data-root",
                    temporary,
                ]
            )
        printed = json.loads(stdout.getvalue())

        self.assertEqual(code, 0)
        self.assertEqual(printed["verdict"], "pass")
        self.assertEqual(printed["shortlist"], rows)
        self.assertEqual(printed["shortlist"][0]["number"], 11)

    def test_screen_target_json_says_why_a_screen_failed(self) -> None:
        """Mailman #436."""
        record = {
            "repository": "example/project",
            "success": False,
            "gates": [],
            "rate_limited": True,
            "detail": "rate limited: the hourly GitHub core budget ran out",
        }
        stdout = StringIO()
        with tempfile.TemporaryDirectory() as temporary, mock.patch(
            "mailman.cli.screen_repository", return_value=record
        ), redirect_stdout(stdout):
            code = main(
                ["screen-target", "example/project", "--refresh", "--json",
                 "--data-root", temporary]
            )
        printed = json.loads(stdout.getvalue())

        self.assertEqual(code, 2)
        self.assertTrue(printed["rate_limited"])
        self.assertIn("rate limited", printed["detail"])




class PullRequestBaseTests(unittest.TestCase):
    """The branch a guide sends pull requests to. Mailman #258."""

    def test_stanzas_guide_and_template_name_dev(self) -> None:
        from mailman.screen import _pull_request_base

        found = _pull_request_base(
            [
                "- Once the bug is confirmed, you can go ahead with implementing "
                "the bugfix, and create a pull request **against the `dev` branch**.",
            ]
        )
        self.assertEqual(found["branch"], "dev")
        template = _pull_request_base(
            [
                "**BEFORE YOU START**: please make sure your pull request is "
                "against the `dev` branch.\nWe cannot accept pull requests "
                "against the `main` branch."
            ]
        )
        self.assertEqual(template["branch"], "dev")

    def test_a_refused_branch_is_not_the_base(self) -> None:
        from mailman.screen import _pull_request_base

        self.assertIsNone(
            _pull_request_base(
                ["We cannot accept pull requests against the `main` branch."]
            )
        )

    def test_prose_about_branches_is_not_a_base(self) -> None:
        from mailman.screen import _pull_request_base

        self.assertIsNone(
            _pull_request_base(
                ["Create a branch for your change. Push it to your fork."]
            )
        )

    def test_pushing_to_the_related_branch_is_not_a_base(self) -> None:
        """Python-Markdown's guide. Mailman #379."""
        from mailman.screen import _pull_request_base

        self.assertIsNone(
            _pull_request_base(
                [
                    "Remember that if you have an outstanding pull request, "
                    "pushing new commits to the related branch of your GitHub "
                    "repository will also automatically update the pull request."
                ]
            )
        )
        self.assertIsNone(
            _pull_request_base(["Open a pull request to the appropriate branch."])
        )
        self.assertEqual(
            _pull_request_base(["Please submit pull requests to the develop branch."])[
                "branch"
            ],
            "develop",
        )

    def test_the_default_branch_named_is_no_constraint(self) -> None:
        from mailman.screen import pull_request_base

        def screen(branch: str) -> dict:
            return {
                "gates": [
                    {
                        "name": "policy",
                        "data": {
                            "pull_request_base": {"branch": branch, "quote": "q"}
                        },
                    },
                    {"name": "direct-push", "data": {"default_branch": "main"}},
                ]
            }

        self.assertIsNone(pull_request_base(screen("main")))
        self.assertEqual(pull_request_base(screen("dev"))["branch"], "dev")
        self.assertIsNone(pull_request_base(None))


if __name__ == "__main__":
    unittest.main()
