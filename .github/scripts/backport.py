#!/usr/bin/env python3
"""Open the backport of a merged pull request on a release branch.

A merged pull request labelled `backport-<branch>` (for example `backport-5.2`)
gets its commits cherry-picked on top of `<branch>` and proposed as a new pull
request. When a commit does not apply, nothing is pushed and the original pull
request receives a comment with the commands to finish the backport by hand.

The script never runs code from the pull request: it only moves commits that
are already part of the default branch.
"""
import argparse
import json
import os
import re
import subprocess
import sys

LABEL_PATTERN = re.compile(r"^backport-([0-9]+\.[0-9]+)$")
COMMENT_MARK = "<!-- backport-bot:{branch} -->"


class BackportError(Exception):
    """The backport cannot be prepared; the message is safe to post as a comment."""


def run(args, cwd=None, check=True, env=None):
    result = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True)
    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, args, result.stdout, result.stderr)
    return result


def git(repo, *args, check=True):
    return run(["git", *args], cwd=repo, check=check)


def target_from_label(label):
    """Return the release branch a label asks for, or None when it is not a backport label."""
    match = LABEL_PATTERN.match(label or "")
    if match is None:
        return None
    return match.group(1)


def backport_branch(target, number):
    return f"backport/{target}/pr-{number}"


def backport_title(title, target):
    marker = f"[Backport to {target}]"
    if marker in title:
        return title
    return f"{title} {marker}"


def merged_commits(repo, merge_sha, subjects):
    """List, oldest first, the commits a merged pull request left on the default branch.

    A rebase merge leaves one commit per pull request commit, ending at
    `merge_sha`, with the same subjects. Anything else with a single parent is
    a squash merge, where `merge_sha` alone carries the whole change. A merge
    commit is refused with BackportError.
    """
    parents = git(repo, "rev-list", "--parents", "-n", "1", merge_sha).stdout.split()[1:]
    if len(parents) > 1:
        # A merge commit can carry its own changes (conflict resolutions), which
        # picking the branch commits one by one would silently leave out.
        raise BackportError(
            f"The pull request was merged with a merge commit ({merge_sha[:12]}). Its commits "
            "cannot be moved one by one without risking the loss of changes made in the merge "
            "itself, so this backport has to be prepared by hand.")

    count = len(subjects)
    if count > 1:
        log = git(repo, "log", "--reverse", f"-{count}", "--format=%H%x09%s", merge_sha)
        entries = [line.split("\t", 1) for line in log.stdout.splitlines()]
        if [entry[1] for entry in entries] == list(subjects):
            return [entry[0] for entry in entries]

    return [merge_sha]


def cherry_pick(repo, base, branch, commits):
    """Create `branch` from `base` with `commits` on top; return the commits that were applied.

    Commits whose change is already in `base` are skipped. A conflict aborts
    the cherry-pick and raises BackportError naming the commit.
    """
    applied = []

    git(repo, "checkout", "-q", "-B", branch, base)
    for commit in commits:
        result = git(repo, "cherry-pick", "-x", commit, check=False)
        if result.returncode == 0:
            applied.append(commit)
            continue

        unmerged = git(repo, "diff", "--name-only", "--diff-filter=U").stdout.split()
        staged = git(repo, "diff", "--cached", "--quiet", check=False).returncode
        if not unmerged and staged == 0:
            git(repo, "cherry-pick", "--skip")
            continue

        subject = git(repo, "log", "-1", "--format=%s", commit).stdout.strip()
        git(repo, "cherry-pick", "--abort", check=False)
        files = "\n".join(f"- `{path}`" for path in unmerged) or "- (no file list available)"
        raise BackportError(
            f"Commit {commit[:12]} (`{subject}`) does not apply to `{base.split('/')[-1]}`.\n\n"
            f"Conflicting files:\n{files}")

    return applied


def manual_steps(target, branch, commits):
    picks = " ".join(commit[:12] for commit in commits)
    return ("To finish it by hand:\n\n"
            "```shell\n"
            f"git fetch origin {target} master\n"
            f"git checkout -b {branch} origin/{target}\n"
            f"git cherry-pick -x {picks}\n"
            "# resolve the conflicts, then: git cherry-pick --continue\n"
            f"git push origin {branch}\n"
            "```\n")


def gh(*args, check=True):
    return run(["gh", *args], check=check)


def comment(repository, number, target, text):
    body = COMMENT_MARK.format(branch=target) + "\n" + text
    gh("pr", "comment", str(number), "-R", repository, "--body", body)


def backport(repo, repository, number, target, remote, dry_run):
    info = json.loads(gh("pr", "view", str(number), "-R", repository, "--json",
                         "state,title,mergeCommit,commits,baseRefName,url").stdout)
    if info["state"] != "MERGED" or not info.get("mergeCommit"):
        print(f"#{number} is not merged, nothing to backport")
        return 0
    if info["baseRefName"] == target:
        print(f"#{number} was merged into {target} itself, nothing to backport")
        return 0

    branch = backport_branch(target, number)
    existing = json.loads(gh("pr", "list", "-R", repository, "--head", branch, "--state", "all",
                             "--json", "number,url").stdout)
    if existing:
        print(f"backport already proposed: {existing[0]['url']}")
        return 0

    if git(repo, "rev-parse", "--verify", "-q", f"{remote}/{target}", check=False).returncode != 0:
        raise BackportError(f"Branch `{target}` does not exist, so the label cannot be honoured.")

    merge_sha = info["mergeCommit"]["oid"]
    subjects = [commit["messageHeadline"] for commit in info["commits"]]
    commits = merged_commits(repo, merge_sha, subjects)
    print(f"#{number}: {len(commits)} commit(s) to move to {target}")

    try:
        applied = cherry_pick(repo, f"{remote}/{target}", branch, commits)
    except BackportError as error:
        raise BackportError(f"{error}\n\n{manual_steps(target, branch, commits)}") from error

    if not applied:
        text = f"Every commit of this pull request is already in `{target}`; no backport is needed."
        print(text)
        if not dry_run:
            comment(repository, number, target, text)
        return 0

    listing = "\n".join("- " + git(repo, "log", "-1", "--format=%h %s", commit).stdout.strip()
                        for commit in applied)
    body = (f"Backport of #{number} to `{target}`.\n\n"
            f"Commits cherry-picked from `{info['baseRefName']}`:\n\n{listing}\n")
    title = backport_title(info["title"], target)

    if dry_run:
        print(f"dry run: would push {branch} and open:\n  {title}\n{body}")
        return 0

    pushed = git(repo, "push", "--force", remote, f"{branch}:{branch}", check=False)
    if pushed.returncode != 0:
        raise BackportError(
            f"The commits apply to `{target}`, but pushing `{branch}` was refused. This happens "
            "when the change touches `.github/workflows/` and the workflow runs without a token "
            f"allowed to update workflows.\n\n{manual_steps(target, branch, commits)}")

    url = gh("pr", "create", "-R", repository, "--base", target, "--head", branch,
             "--title", title, "--body", body).stdout.strip()
    comment(repository, number, target, f"Backport to `{target}` opened: {url}")
    print(url)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pr", type=int, required=True, help="number of the merged pull request")
    parser.add_argument("--label", action="append", default=[],
                        help="label of the pull request; repeat for several, others are ignored")
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--repo-dir", default=".")
    parser.add_argument("--dry-run", action="store_true",
                        help="cherry-pick locally, do not push, open or comment")
    args = parser.parse_args(argv)

    if not args.repository:
        parser.error("--repository or GITHUB_REPOSITORY is required")

    targets = []
    for label in args.label:
        target = target_from_label(label)
        if target is not None and target not in targets:
            targets.append(target)
    if not targets:
        print("no backport label, nothing to do")
        return 0

    failed = False
    for target in targets:
        try:
            backport(args.repo_dir, args.repository, args.pr, target, args.remote, args.dry_run)
        except BackportError as error:
            failed = True
            text = f"The automatic backport to `{target}` could not be completed.\n\n{error}"
            print(f"::warning::backport of #{args.pr} to {target} needs manual work")
            print(text)
            if not args.dry_run:
                comment(args.repository, args.pr, target, text)

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
