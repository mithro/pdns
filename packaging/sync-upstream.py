#!/usr/bin/env python3
"""Bring a new upstream release to this repository, and say so when that fails.

Run by .github/workflows/sync-upstream.yml, with the workflow's own token.

``sync`` (Set A sync, mithro/apt-repo-action docs/packaging.md, "Workflows"):
fast-forward our copy of upstream's release branch, copy that series' release
tags (the package's version is made from them), and unless the packaging
branch already contains it, open or update the pull request that merges it.
It only ever fetches from upstream; everything it pushes or opens is here.

``report``: a failed run opens (or comments on) a draft pull request, "Sync
upstream is failing", and the next good run closes it. This repository has
issues disabled, and the red crosses in the Actions tab went unnoticed for
eight weeks. If even that pull request can't be opened, the failure becomes a
comment on the packaging branch's newest commit.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

REPO = os.environ.get("GITHUB_REPOSITORY", "")
OWNER = REPO.split("/")[0]
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def run(*cmd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a command, showing it. stderr goes to the log, stdout is returned."""
    print("+", " ".join(cmd), flush=True)
    result = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, check=False)
    if result.stdout:
        print(result.stdout, end="", flush=True)
    if check and result.returncode:
        sys.exit(f"::error::{cmd[0]} {cmd[1]} failed (exit {result.returncode}); see the log above")
    return result


def out(*cmd: str) -> str:
    return run(*cmd).stdout.strip()


def ok(*cmd: str) -> bool:
    return run(*cmd, check=False).returncode == 0


def contains(branch: str, commit: str) -> bool:
    return ok("git", "merge-base", "--is-ancestor", commit, branch)


def conflicts(base: str, commit: str) -> bool:
    """Whether merging commit into base needs a person."""
    result = run("git", "merge-tree", "--write-tree", "--name-only", base, commit, check=False)
    if result.returncode > 1:
        sys.exit(f"::error::git merge-tree failed (exit {result.returncode}); see the log above")
    return result.returncode == 1


def open_pr(branch: str) -> int | None:
    """The number of the open pull request from this branch, if there is one."""
    # --head matches the name only, so also a stranger's fork that uses it.
    found = json.loads(out("gh", "pr", "list", "--repo", REPO, "--head", branch, "--state", "open",
                           "--limit", "1000", "--json", "number,isCrossRepository"))
    return next((pr["number"] for pr in found if not pr["isCrossRepository"]), None)


def persons_commits(branch: str, *known: str) -> bool:
    """Whether the branch holds commits, not in known, that the sync didn't make."""
    if not ok("git", "rev-parse", "--verify", "--quiet", branch):
        return False
    committers = out("git", "log", "--format=%ce", branch, "--not", *known).splitlines()
    return any(c != BOT_EMAIL for c in committers)


def built(workflow: str, commit: str) -> bool:
    """Whether a build of this commit has started here. One that was cancelled,
    that a fork's pull request started, or that GitHub holds until a person
    approves it doesn't count. A held one ends as a failure without any jobs
    when its pull request is closed."""
    runs = json.loads(out("gh", "api", f"repos/{REPO}/actions/workflows/{workflow}/runs"
                                       f"?head_sha={commit}&per_page=100"))["workflow_runs"]
    for r in runs:
        if ((r["head_repository"] or {}).get("full_name") != REPO
                or r["conclusion"] in ("action_required", "cancelled")):
            continue
        if not r["conclusion"] or json.loads(
                out("gh", "api", f"repos/{REPO}/actions/runs/{r['id']}/jobs"))["total_count"]:
            return True
    return False


def fast_forward(a: argparse.Namespace) -> str:
    """Fast-forward our copy of upstream and copy the series' tags."""
    # Only this series' tags. Another series' change workflow files that are
    # not in this repository yet, and the workflow token may not push those.
    tags = f"refs/tags/{a.tags}:refs/tags/{a.tags}"
    # Not forced: a release tag that upstream moved fails here, for a person.
    run("git", "fetch", "--no-tags", a.upstream_url, f"refs/heads/{a.upstream_branch}", tags)
    new = out("git", "rev-parse", "FETCH_HEAD")
    old = out("git", "rev-parse", f"origin/{a.copy}")
    if not contains(new, old):
        sys.exit(f"::error::upstream's {a.upstream_branch} ({new}) doesn't contain our "
                 f"{a.copy} ({old}): it was rewritten. Not forcing it; this needs a person.")
    push = run("git", "push", "--atomic", "origin", f"{new}:refs/heads/{a.copy}", tags, check=False)
    if push.returncode:
        sys.exit("::error::the push of upstream's commits failed. If it was refused for "
                 "want of the workflows permission, this release changes .github/workflows/: "
                 "push it by hand once (packaging/README.md, \"Updating to a new upstream\") "
                 "and run this again.")
    return new


def sync(a: argparse.Namespace) -> None:
    new = fast_forward(a)
    base = f"origin/{a.into}"
    if contains(base, new):
        print(f"{a.into} already contains upstream {new}")
        return

    run("git", "config", "user.name", "github-actions[bot]")
    run("git", "config", "user.email", BOT_EMAIL)
    version = out("git", "describe", "--tags", "--match", a.tags, new)
    pr = open_pr(a.branch)
    # The branch may hold a person's commits (the man pages, Debian's
    # packaging), even after its pull request was closed: add to it, never
    # rewrite it. With neither those nor a pull request it is a leftover, and
    # is made again.
    keep = bool(pr) or persons_commits(f"origin/{a.branch}", base, new)
    run("git", "checkout", "-B", a.branch, f"origin/{a.branch}" if keep else base)
    if not contains("HEAD", new):
        if not ok("git", "merge", "--no-ff", "--no-edit", "-m", f"Merge upstream {version}", new):
            run("git", "merge", "--abort")
            if keep:
                sys.exit(f"::error::upstream {version} conflicts with what is on {a.branch}: "
                         f"merge {new} into {a.branch} by hand")
            print(f"::warning::upstream {version} conflicts with {a.into}; opening the pull "
                  "request from upstream itself, for a person to resolve")
            run("git", "checkout", "-B", a.branch, new)
    before = run("git", "rev-parse", "--verify", "--quiet", f"origin/{a.branch}", check=False).stdout
    head = out("git", "rev-parse", "HEAD")
    if before.strip() != head:
        # The lease: not over a commit pushed since this run's checkout.
        lease = [] if keep else [f"--force-with-lease=refs/heads/{a.branch}:{before.strip()}"]
        run("git", "push", *lease, "origin", f"HEAD:refs/heads/{a.branch}")

    title = f"Merge upstream {version}"
    # Written once, then left alone for a person to edit: so nothing here may
    # depend on whether it conflicts today.
    body = (f"Fast-forwarded `{a.copy}` to PowerDNS/pdns@{new}.\n\n"
            "Before merging, replace the committed man pages with the new release tarball's, "
            "and take what Debian changed in its packaging (packaging/README.md, \"Updating to "
            "a new upstream\"). Commits pushed to this branch are kept by later syncs.\n\n"
            f"Whenever this conflicts with `{a.into}` (GitHub shows it below), Sync upstream "
            f"starts no build and fails: merge `{a.into}` into `{a.branch}` by hand and push "
            "it.\n\n"
            "Merge this with a merge commit (docs/packaging.md, \"Versions\").")
    if pr:
        run("gh", "pr", "edit", str(pr), "--repo", REPO, "--title", title)
    else:
        run("gh", "pr", "create", "--repo", REPO, "--base", a.into, "--head", a.branch,
            "--title", title, "--body", body, "--assignee", OWNER)
    # Fail for as long as it conflicts, so that the report stays open.
    if conflicts(base, head):
        sys.exit(f"::error::{a.branch} ({version}) conflicts with {a.into}: "
                 f"merge {a.into} into {a.branch} by hand and push it")
    # GitHub holds the build of what the workflow token opens until a person
    # approves it, and starts none for what it pushes. So start one here, also
    # when an earlier run couldn't. It publishes nothing: only the default
    # branch does.
    if not built(a.build, head):
        run("gh", "workflow", "run", a.build, "--repo", REPO, "--ref", a.branch)


TITLE = "Sync upstream is failing"


def report(a: argparse.Namespace) -> None:
    """Open, update or close the pull request that says the sync is failing."""
    pr = open_pr(a.branch)
    if a.result == "success":
        if pr:
            run("gh", "pr", "close", str(pr), "--repo", REPO, "--delete-branch",
                "--comment", f"The sync works again: {a.run_url}")
        return
    note = f"@{OWNER}: **Sync upstream** ended in `{a.result}`: {a.run_url}"
    if pr:
        run("gh", "pr", "comment", str(pr), "--repo", REPO, "--body", note)
        return
    body = (f"{note}\n\nUntil it is fixed, new PowerDNS releases, security fixes "
            "included, don't reach this repository. Each failed run adds a comment here, and "
            "the next good one closes this.\n\nNothing to merge: the one commit is empty, "
            "because issues are disabled here and a pull request needs a commit.")
    head = json.loads(out("gh", "api", f"repos/{REPO}/commits/{a.into}"))
    if failing_branch(a.branch, head) and ok(
            "gh", "pr", "create", "--repo", REPO, "--draft", "--base", a.into, "--head", a.branch,
            "--title", TITLE, "--body", body, "--assignee", OWNER):
        return
    print("::warning::couldn't open the pull request; commenting on the commit instead")
    run("gh", "api", "-X", "DELETE", f"repos/{REPO}/git/refs/heads/{a.branch}", check=False)
    run("gh", "api", f"repos/{REPO}/commits/{head['sha']}/comments", "-f", f"body={note}")


def failing_branch(branch: str, head: dict) -> bool:
    """Point the branch at an empty commit on top of head."""
    made = run("gh", "api", f"repos/{REPO}/git/commits", "-f", f"message={TITLE}",
               "-f", f"tree={head['commit']['tree']['sha']}", "-f", f"parents[]={head['sha']}",
               "--jq", ".sha", check=False)
    if made.returncode:
        return False
    sha = made.stdout.strip()
    return (ok("gh", "api", f"repos/{REPO}/git/refs", "-f", f"ref=refs/heads/{branch}",
               "-f", f"sha={sha}")
            or ok("gh", "api", "-X", "PATCH", f"repos/{REPO}/git/refs/heads/{branch}",
                  "-f", f"sha={sha}", "-F", "force=true"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True)

    s = commands.add_parser("sync", help="fast-forward our copy and open the pull request")
    s.add_argument("--upstream-url", required=True)
    s.add_argument("--upstream-branch", required=True, help="the release branch to follow")
    s.add_argument("--tags", required=True, help="glob of that series' release tags")
    s.add_argument("--copy", required=True, help="our branch holding the copy")
    s.add_argument("--into", required=True, help="our packaging branch")
    s.add_argument("--branch", required=True, help="the pull request's branch")
    s.add_argument("--build", default="deb.yml", help="the workflow that builds the packages")
    s.set_defaults(func=sync)

    r = commands.add_parser("report", help="make a failure visible, or clear it")
    r.add_argument("--result", required=True, help="the sync job's result")
    r.add_argument("--run-url", required=True)
    r.add_argument("--into", required=True, help="the branch the pull request is against")
    r.add_argument("--branch", default="sync/failing", help="the pull request's branch")
    r.set_defaults(func=report)

    a = parser.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
