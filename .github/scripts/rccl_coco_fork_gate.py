#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

"""Steps of the fork gate: authorize a label, post a check, read it back.

That workflow runs on ``pull_request_target``, so it runs from the base branch
with a write token. It never checks out fork code. The only fork data it uses
are the PR number and the head sha. Both come in through the environment, and
both are checked here before anything uses them.

Subcommands, each reading its inputs from the environment:

* ``authorize``: the label was added by someone with write access or above, and
  the repository is not frozen. Else the label is removed and the step fails.
* ``unlabel``: remove the label after a push, so an old label never approves a
  new commit.
* ``report``: post the check "RCCL coco (label-approved)" on the sha that was
  authorized.
* ``rerun``: re-run the failed jobs of the fork's own rccl-coco-pr.yml run for
  that sha, so its "RCCL PR gate" job reads the new check.
* ``approved``: run by that gate job, with its read-only token. It passes only
  when the sha has a successful "RCCL coco (label-approved)" check that the
  GitHub Actions app created.

Only one "RCCL PR gate" exists per run attempt, so the label workflow's check
has a different name. A fork can edit its own pull_request workflow files, so
the gate job of a fork is only as safe as GitHub's setting for approving fork
workflow runs.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Mapping

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from ci_utils import set_github_output

APPROVAL_LABEL = "rccl:approved-for-ci"

# The check that the label workflow posts. The pr-gate job of rccl-coco-pr.yml
# reads it back for a fork pull request.
APPROVED_CHECK_NAME = "RCCL coco (label-approved)"
APPROVED_CHECK_APP = "github-actions"
GATE_WORKFLOW = "rccl-coco-pr.yml"

GUIDE = "projects/rccl/docs/dev/coco-fork-pr-approval.md"

# GitHub reports the maintain role as write.
WRITE_PERMISSIONS = frozenset({"write", "maintain", "admin"})

PR_NUMBER = re.compile(r"^[1-9][0-9]{0,9}$")
HEAD_SHA = re.compile(r"^[0-9a-f]{40}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
LOGIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,38}(\[bot\])?$")
RUN_ID = re.compile(r"^[0-9]{1,20}$")

Request = Callable[[str, str, "Mapping[str, object] | None"], "dict | None"]


def parse_pr_number(text: str) -> str:
    if not PR_NUMBER.fullmatch(text):
        raise ValueError("The pull request number is not a number.")
    return text


def parse_head_sha(text: str) -> str:
    if not HEAD_SHA.fullmatch(text.lower()):
        raise ValueError("The head commit is not a 40-hex sha.")
    return text.lower()


def parse_repo(text: str) -> str:
    if not REPO.fullmatch(text):
        raise ValueError("The repository is not owner/name.")
    return text


def parse_login(text: str) -> str:
    if not LOGIN.fullmatch(text):
        raise ValueError("The sender is not a GitHub login.")
    return text


def permission_allows(permission: str) -> bool:
    """True when a repository permission may approve a fork run."""
    return permission in WRITE_PERMISSIONS


def check_conclusion(*results: str) -> str:
    """The check conclusion for the job results: cancelled, success or failure."""
    if "cancelled" in results:
        return "cancelled"
    if results and all(result == "success" for result in results):
        return "success"
    return "failure"


def find_approval(check_runs: object, sha: str) -> bool:
    """True when *check_runs* holds the approval check, done and green, for *sha*.

    The input is the "check_runs" list of the REST answer. Anything that is not
    exactly the label workflow's check on this sha does not count: another
    name, another sha, a run that has not finished, another app.
    """
    if not isinstance(check_runs, list):
        return False
    for run in check_runs:
        if not isinstance(run, dict):
            continue
        app = run.get("app")
        slug = app.get("slug") if isinstance(app, dict) else None
        if (
            run.get("name") == APPROVED_CHECK_NAME
            and run.get("head_sha") == sha
            and run.get("status") == "completed"
            and run.get("conclusion") == "success"
            and slug == APPROVED_CHECK_APP
        ):
            return True
    return False


def newest_run(runs: object, sha: str) -> "dict | None":
    """The newest pull_request run for *sha*, or None."""
    if not isinstance(runs, list):
        return None
    mine = [
        run
        for run in runs
        if isinstance(run, dict)
        and run.get("head_sha") == sha
        and run.get("event") == "pull_request"
        and isinstance(run.get("id"), int)
    ]
    return max(mine, key=lambda run: (run.get("run_number") or 0, run["id"]), default=None)


def check_run_payload(
    *, sha: str, conclusion: str, details_url: str, run_summary: str
) -> dict:
    return {
        "name": APPROVED_CHECK_NAME,
        "head_sha": sha,
        "status": "completed",
        "conclusion": conclusion,
        "details_url": details_url,
        "output": {
            "title": f"coco {conclusion} on the clusters",
            "summary": run_summary,
        },
    }


def api_request(method: str, url: str, body: Mapping[str, object] | None = None):
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        raise RuntimeError("GH_TOKEN is not set.")
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        text = response.read()
    return json.loads(text) if text else None


def label_url(repo: str, number: str) -> str:
    name = urllib.parse.quote(APPROVAL_LABEL, safe="")
    return f"https://api.github.com/repos/{repo}/issues/{number}/labels/{name}"


def remove_label(repo: str, number: str, request: Request = api_request) -> None:
    """Remove the approval label; a label that is already gone is not an error."""
    try:
        request("DELETE", label_url(repo, number), None)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise


def authorize(
    *, repo: str, number: str, sha: str, sender: str, frozen: str,
    request: Request = api_request,
) -> str:
    """Return the sha to run, or raise ``PermissionError`` with the reason."""
    repo, number = parse_repo(repo), parse_pr_number(number)
    sha, sender = parse_head_sha(sha), parse_login(sender)
    if frozen:
        raise PermissionError(
            f"RCCL pull requests are frozen: {frozen} coco does not run from a fork now."
        )
    url = (
        f"https://api.github.com/repos/{repo}/collaborators/"
        f"{urllib.parse.quote(sender, safe='')}/permission"
    )
    try:
        permission = (request("GET", url, None) or {}).get("permission", "none")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        permission = "none"
    if not permission_allows(str(permission)):
        remove_label(repo, number, request)
        raise PermissionError(
            f"{sender} has no write access to {repo}, so the label "
            f"{APPROVAL_LABEL} is removed. A maintainer with write access adds "
            f"it after reviewing the changes. Guide: {GUIDE}"
        )
    return sha


def rerun_gate(repo: str, sha: str, request: Request = api_request) -> str:
    """Re-run the failed jobs of the fork's gate run; return what happened.

    A missing run, a run that is still going and a refusal from GitHub are
    reported, not raised: the check is already posted and the maintainer can
    re-run the failed jobs by hand.
    """
    url = (
        f"https://api.github.com/repos/{repo}/actions/workflows/{GATE_WORKFLOW}"
        f"/runs?head_sha={sha}&event=pull_request&per_page=30"
    )
    runs = (request("GET", url, None) or {}).get("workflow_runs")
    run = newest_run(runs, sha)
    if run is None:
        return "No rccl-coco-pr.yml run exists for this commit yet. It reads the check when it starts."
    if run.get("status") != "completed":
        return f"Run {run['id']} is still going. Re-run its failed jobs when it ends."
    if run.get("conclusion") != "failure":
        return (
            f"Run {run['id']} ended as {run.get('conclusion')!r}, not 'failure'. "
            "Not re-running it."
        )
    try:
        request("POST", f"https://api.github.com/repos/{repo}/actions/runs/{run['id']}/rerun-failed-jobs", None)
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 409, 422):
            return f"GitHub did not re-run run {run['id']} (HTTP {exc.code}). Re-run its failed jobs by hand."
        raise
    return f"Re-ran the failed jobs of run {run['id']}."


def write_summary(sha: str) -> None:
    """Show the commit that will run, so a maintainer can compare it with the PR."""
    path = os.environ.get("GITHUB_STEP_SUMMARY", "")
    text = (
        f"### Commit to run\n\n`{sha}`\n\n"
        "If this is not the commit you reviewed, cancel this run.\n"
    )
    if path:
        with open(path, "a", encoding="utf-8") as summary:
            summary.write(text)
    print(f"::notice::coco will run commit {sha}. Cancel this run if it is not the commit you reviewed.")


def run_authorize() -> None:
    env = os.environ
    try:
        sha = authorize(
            repo=env.get("REPO", ""),
            number=env.get("PR_NUMBER", ""),
            sha=env.get("HEAD_SHA", ""),
            sender=env.get("SENDER", ""),
            frozen=env.get("FREEZE", ""),
        )
    except (ValueError, PermissionError) as exc:
        print(f"::error::{exc}")
        raise SystemExit(1) from exc
    set_github_output({"sha": sha, "number": env["PR_NUMBER"]})
    write_summary(sha)


def run_unlabel() -> None:
    env = os.environ
    try:
        remove_label(parse_repo(env.get("REPO", "")), parse_pr_number(env.get("PR_NUMBER", "")))
    except ValueError as exc:
        print(f"::error::{exc}")
        raise SystemExit(1) from exc
    print(f"Removed {APPROVAL_LABEL}: a new commit needs a new approval.")


def run_report() -> None:
    env = os.environ
    try:
        repo = parse_repo(env.get("REPO", ""))
        sha = parse_head_sha(env.get("HEAD_SHA", ""))
        run_id = env.get("RUN_ID", "")
        if not RUN_ID.fullmatch(run_id):
            raise ValueError("The run id is not a number.")
    except ValueError as exc:
        print(f"::error::{exc}")
        raise SystemExit(1) from exc
    conclusion = check_conclusion(env.get("SETUP_RESULT", ""), env.get("RUN_RESULT", ""))
    payload = check_run_payload(
        sha=sha,
        conclusion=conclusion,
        details_url=f"https://github.com/{repo}/actions/runs/{run_id}",
        run_summary=(
            f"Commit: {sha}\n\n"
            f"coco ran from the label {APPROVAL_LABEL}. The cluster jobs are in "
            "the linked run. If this is not the commit you reviewed, cancel the run."
        ),
    )
    api_request("POST", f"https://api.github.com/repos/{repo}/check-runs", payload)
    print(f"Posted the check {APPROVED_CHECK_NAME!r}: {conclusion}.")


def run_rerun() -> None:
    env = os.environ
    try:
        repo = parse_repo(env.get("REPO", ""))
        sha = parse_head_sha(env.get("HEAD_SHA", ""))
    except ValueError as exc:
        print(f"::error::{exc}")
        raise SystemExit(1) from exc
    print(f"::notice::{rerun_gate(repo, sha)}")


def run_approved() -> None:
    env = os.environ
    try:
        repo = parse_repo(env.get("REPO", ""))
        sha = parse_head_sha(env.get("HEAD_SHA", ""))
    except ValueError as exc:
        print(f"::error::{exc}")
        raise SystemExit(1) from exc
    name = urllib.parse.quote(APPROVED_CHECK_NAME, safe="")
    url = f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs?check_name={name}&per_page=100"
    try:
        runs = (api_request("GET", url) or {}).get("check_runs")
    except urllib.error.HTTPError as exc:
        print(f"::error::Could not read the check runs: HTTP {exc.code}; re-run this job.")
        raise SystemExit(1) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(
            f"::error::Could not read the check runs: {type(exc).__name__}; "
            "re-run this job."
        )
        raise SystemExit(1) from exc
    if find_approval(runs, sha):
        print(f"{APPROVED_CHECK_NAME} passed on {sha}.")
        return
    print(
        "::error::coco does not run from a fork pull request. A maintainer with "
        f"write access adds the label {APPROVAL_LABEL} after reviewing the "
        f"changes. Guide: {GUIDE}"
    )
    raise SystemExit(1)


COMMANDS = {
    "rerun": run_rerun,
    "approved": run_approved,
    "authorize": run_authorize,
    "unlabel": run_unlabel,
    "report": run_report,
}


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0] not in COMMANDS:
        raise SystemExit(f"usage: rccl_coco_fork_gate.py {{{'|'.join(COMMANDS)}}}")
    COMMANDS[argv[0]]()


if __name__ == "__main__":
    main()
