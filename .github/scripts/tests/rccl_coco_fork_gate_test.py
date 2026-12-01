# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

"""Tests for rccl_coco_fork_gate.py and the workflow that uses it."""

import contextlib
import io
import os
import re
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.fspath(Path(__file__).parent.parent))
import rccl_coco_fork_gate as gate

WORKFLOWS = Path(__file__).resolve().parents[2] / "workflows"
FORK_WORKFLOW = (WORKFLOWS / "rccl-coco-pr-fork.yml").read_text(encoding="utf-8")
# Comments may name any of these words.
FORK_CODE = "\n".join(
    line for line in FORK_WORKFLOW.splitlines() if not line.lstrip().startswith("#")
)
SHA = "a" * 40
HOSTILE = [
    "",
    "1; rm -rf /",
    "$(id)",
    "`id`",
    "12\n13",
    "-1",
    "0",
    "1" * 11,
    "abc'; curl evil #",
    " 12",
]


def http_error(code):
    return urllib.error.HTTPError("https://x", code, "err", {}, None)


class ParseTest(unittest.TestCase):
    def test_a_number_and_a_sha_pass(self):
        self.assertEqual(gate.parse_pr_number("17224"), "17224")
        self.assertEqual(gate.parse_head_sha(SHA.upper()), SHA)

    def test_hostile_strings_are_refused(self):
        for text in HOSTILE:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    gate.parse_pr_number(text)
        for text in HOSTILE + ["a" * 39, "g" * 40, SHA + "\n", SHA + " x"]:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    gate.parse_head_sha(text)
        for text in ["", "a b", "a/b/c", "a/b;id", "$(id)/x", "a/b\n"]:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    gate.parse_repo(text)
        for text in ["", "a b", "-a", "a;id", "$(id)", "a\nb", "a" * 40]:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    gate.parse_login(text)

    def test_real_logins_pass(self):
        for text in ["alex-mckinley", "a", "dependabot[bot]", "A1-b2", "jane_acme"]:
            self.assertEqual(gate.parse_login(text), text)


class DecisionTest(unittest.TestCase):
    def test_who_may_approve(self):
        self.assertTrue(gate.permission_allows("write"))
        self.assertTrue(gate.permission_allows("maintain"))
        self.assertTrue(gate.permission_allows("admin"))
        for permission in ["read", "triage", "none", "", "WRITE"]:
            self.assertFalse(gate.permission_allows(permission))

    def test_conclusion(self):
        self.assertEqual(gate.check_conclusion("success", "success"), "success")
        self.assertEqual(gate.check_conclusion("success", "failure"), "failure")
        self.assertEqual(gate.check_conclusion("success", "skipped"), "failure")
        self.assertEqual(gate.check_conclusion("success", "cancelled"), "cancelled")
        self.assertEqual(gate.check_conclusion("failure", "cancelled"), "cancelled")
        self.assertEqual(gate.check_conclusion(), "failure")

    def test_the_payload_names_the_required_check_on_the_sha(self):
        payload = gate.check_run_payload(
            sha=SHA, conclusion="success", details_url="https://u", run_summary="s"
        )
        self.assertEqual(payload["name"], "RCCL coco (label-approved)")
        self.assertNotEqual(payload["name"], "RCCL PR gate")
        self.assertEqual(payload["head_sha"], SHA)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["details_url"], "https://u")


def good_check(**changes):
    check = {
        "name": "RCCL coco (label-approved)",
        "head_sha": SHA,
        "status": "completed",
        "conclusion": "success",
        "app": {"slug": "github-actions"},
    }
    check.update(changes)
    return check


class FindApprovalTest(unittest.TestCase):
    def test_the_label_workflow_check_counts(self):
        self.assertTrue(gate.find_approval([good_check()], SHA))

    def test_one_good_check_among_bad_ones_counts(self):
        bad = [good_check(conclusion="failure"), good_check(head_sha="b" * 40)]
        self.assertTrue(gate.find_approval(bad + [good_check()], SHA))

    def test_hostile_or_wrong_checks_do_not_count(self):
        cases = {
            "another app": good_check(app={"slug": "evil-app"}),
            "no app": good_check(app=None),
            "app is a string": good_check(app="github-actions"),
            "no app key": {k: v for k, v in good_check().items() if k != "app"},
            "wrong name": good_check(name="RCCL PR gate"),
            "name with a space": good_check(name="RCCL coco (label-approved) "),
            "name in other case": good_check(name="rccl coco (label-approved)"),
            "stale sha": good_check(head_sha="b" * 40),
            "in progress": good_check(status="in_progress", conclusion=None),
            "queued": good_check(status="queued", conclusion=None),
            "failure": good_check(conclusion="failure"),
            "cancelled": good_check(conclusion="cancelled"),
            "neutral": good_check(conclusion="neutral"),
            "skipped": good_check(conclusion="skipped"),
            "not a dict": "success",
        }
        for label, check in cases.items():
            with self.subTest(label):
                self.assertFalse(gate.find_approval([check], SHA))

    def test_a_malformed_answer_does_not_count(self):
        for answer in [None, {}, "x", 5, [None], [[]]]:
            with self.subTest(answer=answer):
                self.assertFalse(gate.find_approval(answer, SHA))

    def test_a_check_for_a_newer_sha_does_not_approve_this_one(self):
        self.assertFalse(gate.find_approval([good_check(head_sha="c" * 40)], SHA))


def run_entry(**changes):
    entry = {"id": 5, "run_number": 3, "head_sha": SHA, "event": "pull_request",
             "status": "completed", "conclusion": "failure"}
    entry.update(changes)
    return entry


class RerunTest(unittest.TestCase):
    def rerun(self, runs, post_error=None):
        calls = []

        def request(method, url, body):
            calls.append((method, url))
            if method == "POST" and post_error:
                raise post_error
            return {"workflow_runs": runs}

        return gate.rerun_gate("o/r", SHA, request), calls

    def test_the_newest_run_is_chosen(self):
        run = gate.newest_run([run_entry(id=1, run_number=1), run_entry(id=9, run_number=4)], SHA)
        self.assertEqual(run["id"], 9)

    def test_other_events_and_shas_are_ignored(self):
        runs = [run_entry(event="push"), run_entry(head_sha="b" * 40), run_entry(id="x")]
        self.assertIsNone(gate.newest_run(runs, SHA))
        self.assertIsNone(gate.newest_run("nope", SHA))

    def test_a_failed_run_is_re_run(self):
        message, calls = self.rerun([run_entry(id=77)])
        self.assertIn("Re-ran", message)
        self.assertEqual(calls[-1], ("POST", "https://api.github.com/repos/o/r/actions/runs/77/rerun-failed-jobs"))
        self.assertIn("head_sha=" + SHA, calls[0][1])

    def test_no_run_yet_is_not_an_error(self):
        message, calls = self.rerun([])
        self.assertIn("No rccl-coco-pr.yml run", message)
        self.assertEqual([m for m, _ in calls], ["GET"])

    def test_a_run_in_progress_is_left_alone(self):
        message, calls = self.rerun([run_entry(status="in_progress", conclusion=None)])
        self.assertIn("still going", message)
        self.assertEqual([m for m, _ in calls], ["GET"])

    def test_only_a_failed_run_is_re_run(self):
        for conclusion in ["success", "action_required", "cancelled", "skipped",
                           "timed_out", "neutral", None]:
            with self.subTest(conclusion=conclusion):
                message, calls = self.rerun([run_entry(conclusion=conclusion)])
                self.assertIn("Not re-running", message)
                self.assertEqual([m for m, _ in calls], ["GET"])

    def test_a_refusal_is_reported_not_raised(self):
        message, _ = self.rerun([run_entry()], post_error=http_error(403))
        self.assertIn("HTTP 403", message)

    def test_a_server_error_is_raised(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.rerun([run_entry()], post_error=http_error(500))


class ApprovedMainTest(unittest.TestCase):
    def run_main(self, answer):
        out = io.StringIO()
        env = {"REPO": "o/r", "HEAD_SHA": SHA, "GH_TOKEN": "t"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(gate, "api_request", return_value=answer) as get,
            contextlib.redirect_stdout(out),
        ):
            try:
                gate.main(["approved"])
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), get

    def test_a_green_check_passes_the_gate(self):
        code, _, get = self.run_main({"check_runs": [good_check()]})
        self.assertEqual(code, 0)
        self.assertIn("check_name=RCCL%20coco%20%28label-approved%29", get.call_args.args[1])

    def test_no_check_fails_with_the_label_message(self):
        code, out, _ = self.run_main({"check_runs": []})
        self.assertEqual(code, 1)
        self.assertEqual(out.count("::error::"), 1)
        self.assertIn("rccl:approved-for-ci", out)

    def test_a_foreign_app_check_fails_the_gate(self):
        code, _, _ = self.run_main({"check_runs": [good_check(app={"slug": "x"})]})
        self.assertEqual(code, 1)

    def test_an_api_error_fails_with_its_own_message_not_the_label_one(self):
        errors = [urllib.error.URLError("x"), http_error(502), TimeoutError(), ValueError("j")]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                out = io.StringIO()
                with mock.patch.object(gate, "api_request", side_effect=error):
                    with mock.patch.dict(os.environ, {"REPO": "o/r", "HEAD_SHA": SHA}, clear=True):
                        with contextlib.redirect_stdout(out):
                            with self.assertRaises(SystemExit) as ctx:
                                gate.main(["approved"])
                self.assertEqual(ctx.exception.code, 1)
                self.assertIn("Could not read the check runs", out.getvalue())
                self.assertNotIn("add", out.getvalue().lower().replace("re-run", ""))
                self.assertEqual(out.getvalue().count("::error::"), 1)


class AuthorizeTest(unittest.TestCase):
    def run_authorize(self, permission=None, error=None, frozen="", sender="alice"):
        calls = []

        def request(method, url, body):
            calls.append((method, url))
            if method == "GET":
                if error:
                    raise error
                return {"permission": permission}
            return None

        kwargs = dict(
            repo="ROCm/rocm-systems", number="7", sha=SHA, sender=sender, frozen=frozen
        )
        try:
            result = gate.authorize(request=request, **kwargs)
        except PermissionError as exc:
            result = exc
        return result, calls

    def test_a_writer_gets_the_event_sha_and_the_label_stays(self):
        result, calls = self.run_authorize("write")
        self.assertEqual(result, SHA)
        self.assertEqual([m for m, _ in calls], ["GET"])
        self.assertIn("/collaborators/alice/permission", calls[0][1])

    def test_a_reader_loses_the_label_and_fails(self):
        result, calls = self.run_authorize("read")
        self.assertIsInstance(result, PermissionError)
        self.assertIn("rccl:approved-for-ci", str(result))
        self.assertEqual(calls[-1][0], "DELETE")
        self.assertTrue(calls[-1][1].endswith("/issues/7/labels/rccl%3Aapproved-for-ci"))

    def test_a_stranger_is_none(self):
        result, calls = self.run_authorize(error=http_error(404))
        self.assertIsInstance(result, PermissionError)
        self.assertEqual(calls[-1][0], "DELETE")

    def test_another_api_error_stops_without_removing_the_label(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.run_authorize(error=http_error(403))

    def test_a_freeze_blocks_and_keeps_the_label(self):
        result, calls = self.run_authorize("write", frozen="Release freeze.")
        self.assertIsInstance(result, PermissionError)
        self.assertEqual(calls, [])

    def test_a_hostile_sender_never_reaches_the_api(self):
        with self.assertRaises(ValueError):
            self.run_authorize("write", sender="a/../../b")

    def test_removing_a_label_that_is_gone_is_fine(self):
        gate.remove_label("o/r", "1", lambda *a: (_ for _ in ()).throw(http_error(404)))


class MainTest(unittest.TestCase):
    def test_a_bad_number_prints_one_error_and_exits_one(self):
        out = io.StringIO()
        env = {"REPO": "o/r", "PR_NUMBER": "1; id", "HEAD_SHA": SHA, "SENDER": "a"}
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as ctx:
                gate.main(["authorize"])
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(out.getvalue().count("::error::"), 1)

    def test_report_posts_one_check_on_the_authorized_sha(self):
        env = {
            "REPO": "o/r", "HEAD_SHA": SHA, "RUN_ID": "99",
            "SETUP_RESULT": "success", "RUN_RESULT": "success",
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(gate, "api_request") as post,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            gate.main(["report"])
        method, url, payload = post.call_args.args
        self.assertEqual((method, url), ("POST", "https://api.github.com/repos/o/r/check-runs"))
        self.assertEqual(payload["conclusion"], "success")
        self.assertEqual(payload["head_sha"], SHA)
        self.assertEqual(payload["details_url"], "https://github.com/o/r/actions/runs/99")

    def test_authorize_shows_the_sha_in_the_job_summary(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            env = {"GITHUB_STEP_SUMMARY": os.fspath(summary)}
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as out:
                gate.write_summary(SHA)
            text = summary.read_text(encoding="utf-8")
        self.assertIn(SHA, text)
        self.assertIn("cancel", text)
        self.assertIn(SHA, out.getvalue())

    def test_the_check_summary_names_the_sha_and_says_to_cancel(self):
        env = {"REPO": "o/r", "HEAD_SHA": SHA, "RUN_ID": "9",
               "SETUP_RESULT": "success", "RUN_RESULT": "success"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(gate, "api_request") as post,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            gate.main(["report"])
        summary = post.call_args.args[2]["output"]["summary"]
        self.assertIn(SHA, summary)
        self.assertIn("cancel the run", summary)

    def test_an_unknown_command_exits(self):
        with self.assertRaises(SystemExit):
            gate.main(["bogus"])


class WorkflowSafetyTest(unittest.TestCase):
    """The fork workflow runs with a write token: keep fork data out of shells and code."""

    def test_it_runs_on_pull_request_target_for_labeled_and_synchronize(self):
        self.assertRegex(FORK_WORKFLOW, r"(?m)^  pull_request_target:$")
        self.assertRegex(FORK_WORKFLOW, r"types: \[labeled, synchronize\]")
        self.assertNotRegex(FORK_WORKFLOW, r"(?m)^  pull_request:$")

    def test_no_run_line_interpolates_an_expression(self):
        for line in FORK_WORKFLOW.splitlines():
            if re.match(r"\s*(- )?run:", line):
                self.assertNotIn("${{", line)
                self.assertNotRegex(line, r"run:\s*[|>]", "block run: add it to this test")

    def test_no_step_checks_out_the_pull_request_head(self):
        self.assertNotRegex(FORK_CODE, r"(?m)^\s+ref:")
        self.assertNotRegex(FORK_CODE, r"(?m)^\s+repository:")
        for text in ["head.ref", "head_ref", "head.repo.full_name"]:
            self.assertNotIn(text, FORK_CODE)

    def test_no_secret_goes_to_the_cluster_job(self):
        self.assertNotIn("secrets", FORK_CODE)
        self.assertNotIn("inherit", FORK_CODE)

    def test_the_label_and_check_names_match_the_other_files(self):
        self.assertIn(f"'{gate.APPROVAL_LABEL}'", FORK_WORKFLOW)
        pr = (WORKFLOWS / "rccl-coco-pr.yml").read_text(encoding="utf-8")
        self.assertIn("name: RCCL PR gate\n", pr)
        self.assertIn(gate.APPROVAL_LABEL, pr)
        self.assertEqual(gate.GATE_WORKFLOW, "rccl-coco-pr.yml")
        self.assertTrue((WORKFLOWS / gate.GATE_WORKFLOW).is_file())
        self.assertIn("checks: read", pr)
        self.assertIn("rccl_coco_fork_gate.py approved", pr)
        self.assertRegex(gate.GUIDE, r"^projects/rccl/docs/dev/[a-z0-9-]+\.md$")
        # The allowlist CI job checks out .github only, so the guide may be absent.
        repo = Path(__file__).resolve().parents[3]
        if (repo / "projects").is_dir():
            self.assertTrue((repo / gate.GUIDE).is_file())

    def test_the_legs_are_the_gate_legs(self):
        self.assertIn("rccl_coco_matrix.py pr-clusters", FORK_WORKFLOW)
        self.assertIn("-rccl-pr-smoke", FORK_WORKFLOW)

    def test_the_check_job_alone_holds_checks_write(self):
        self.assertEqual(FORK_WORKFLOW.count("checks: write"), 1)

    def test_the_rerun_job_alone_holds_actions_write(self):
        self.assertEqual(FORK_WORKFLOW.count("actions: write"), 1)

    def test_runs_queue_per_pr_and_sha_without_cancelling(self):
        self.assertRegex(
            FORK_WORKFLOW,
            r"(?m)^concurrency:\n  group: .*pull_request\.number.*pull_request\.head\.sha.*event\.label\.name.*\n  cancel-in-progress: false$",
        )

    def test_the_allowlist_names_the_workflow(self):
        allowlist = (
            Path(__file__).resolve().parents[1] / "allowlist" / "rccl-cluster-runners.allowlist"
        ).read_text(encoding="utf-8")
        self.assertIn(".github/workflows/rccl-coco-pr-fork.yml", allowlist)


if __name__ == "__main__":
    unittest.main()
