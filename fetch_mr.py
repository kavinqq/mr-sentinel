"""Fetch MR diff + metadata, drop noise files, and produce the context the AI engine reads."""
import argparse
import json
import os
import subprocess
import time
from pathlib import Path

import gitlab_client
import review_common


DESCRIPTION_MAX = 8000


# GitLab computes a new MR's diff asynchronously: seconds after creation the API
# still answers with diff_refs null (pocketms-backend !347, reviewed 8 s in)
DIFF_READY_TRIES = 6
DIFF_READY_SECONDS = 5


class DiffNotReady(RuntimeError):
    """GitLab never produced the MR's diff_refs within the wait."""


def _changes_when_ready(base: str, token: str, project, iid) -> dict:
    for attempt in range(DIFF_READY_TRIES):
        raw = gitlab_client.get_mr_changes(base, token, project, iid)
        if (raw.get("diff_refs") or {}).get("head_sha"):
            return raw
        if attempt < DIFF_READY_TRIES - 1:
            time.sleep(DIFF_READY_SECONDS)
    raise DiffNotReady(f"GitLab has no diff for {project}!{iid} after "
                       f"{DIFF_READY_TRIES * DIFF_READY_SECONDS}s")


def build_context(base: str, token: str, project, iid) -> dict:
    raw = _changes_when_ready(base, token, project, iid)
    changes = review_common.filter_noise_changes(raw.get("changes", []))
    files, lines = review_common.diff_stats(changes)
    return {
        "project": project,
        "iid": iid,
        "title": raw.get("title"),
        # the author's description is the spec a review checks "requirements" against
        "description": (raw.get("description") or "")[:DESCRIPTION_MAX],
        "web_url": raw.get("web_url"),
        # who/where, so a review can be described later without re-querying GitLab
        # (this file outlives state.json's 7-day identity map)
        "author": (raw.get("author") or {}).get("name"),
        "source_branch": raw.get("source_branch"),
        "target_branch": raw.get("target_branch"),
        "diff_refs": raw["diff_refs"],
        # GitLab left files out of `changes` entirely: fill_missing_diffs adds them
        "overflow": bool(raw.get("overflow")),
        "changes": [
            {"new_path": c.get("new_path"), "old_path": c.get("old_path"), "diff": c.get("diff")}
            for c in changes
        ],
        "stats": {"files": files, "lines": lines},
    }


GIT_TIMEOUT = 120


def _git(local: str, *args: str) -> subprocess.CompletedProcess:
    """Bytes, not text: a Big5 or Latin-1 file must not crash the fill."""
    return subprocess.run(["git", "-C", local, *args], capture_output=True,
                          timeout=GIT_TIMEOUT)


def _has_commit(local: str, sha: str | None) -> bool:
    return bool(sha) and _git(local, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def _hunks(patch: bytes) -> str:
    """GitLab's `diff` starts at the first hunk header; "" when git shows no hunk
    (binary, pure rename or mode only)."""
    text = patch.decode("utf-8", "replace")
    if text.startswith("@@"):
        return text
    at = text.find("\n@@")
    return text[at + 1:] if at >= 0 else ""


def _file_patch(local: str, base: str, head: str, change: dict) -> bytes | None:
    """This change's own section of the patch, b"" when git shows it no change.

    A pathspec also matches everything under a directory of that name (a file
    `rules` deleted, `rules/check.py` added), so the section is picked by its
    header. A rename is paired with -M at 1% so git reports it as GitLab did; a
    moved submodule then needs no submodule objects. None when the output has
    sections but none is this file's (fail closed rather than guess)."""
    old, new = change.get("old_path") or change.get("new_path"), change.get("new_path") or change.get("old_path")
    renamed = old != new
    out = _git(local, "-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff",
               "--find-renames=1%" if renamed else "--no-renames", base, head, "--",
               *dict.fromkeys(f":(literal){p}" for p in (old, new)))
    if out.returncode != 0:
        return None
    if not out.stdout:
        return b""
    header = os.fsencode(f"diff --git a/{old} b/{new}")
    for section in (b"\n" + out.stdout).split(b"\ndiff --git ")[1:]:
        if b"diff --git " + section.split(b"\n", 1)[0] == header:
            return b"diff --git " + section
    return None


def _left_out(local: str, base: str, head: str, listed: list[dict]) -> list[dict] | None:
    """The files GitLab's `overflow` dropped from /changes, noise excluded."""
    out = _git(local, "diff", "--name-status", "-z", "-M", base, head)
    if out.returncode != 0:
        return None
    seen = {c.get("new_path") or c.get("old_path") for c in listed}
    # os.fsdecode keeps undecodable bytes, so the path round-trips into git unchanged
    fields = [os.fsdecode(f) for f in out.stdout.split(b"\0")]
    extra, k = [], 0
    while k < len(fields) and fields[k]:
        status = fields[k]
        if status[0] in "RC":
            old, new, k = fields[k + 1], fields[k + 2], k + 3
        else:
            old = new = fields[k + 1]
            k += 2
        if new not in seen:
            extra.append({"new_path": new, "old_path": old, "diff": ""})
    return review_common.filter_noise_changes(extra)


def fill_missing_diffs(ctx: dict, local: str | None) -> list[str] | None:
    """Fill in place every change whose API `diff` came back empty, from the clone.

    GitLab's /changes API returns an empty diff for every file it marks `collapsed`,
    not only huge ones (pocketexplorer !535: 23 of 116 files, so the review never
    saw ModifyAccounts.tsx change), and with `overflow` it leaves files out entirely;
    those are added. The diff is `base_sha..head_sha`, GitLab's own MR diff. Returns
    the paths filled; a file git shows no hunk for stays empty. None when the clone
    cannot produce it — the caller fails closed rather than review an MR it cannot
    see whole.
    """
    missing = [c for c in ctx["changes"] if not c.get("diff")]
    if not missing and not ctx.get("overflow"):
        return []
    refs = ctx.get("diff_refs") or {}
    base, head = refs.get("base_sha"), refs.get("head_sha")
    if not (local and base and head):
        return None
    filled = []
    try:
        if not _has_commit(local, base) and ctx.get("target_branch"):
            _git(local, "fetch", "-q", "origin", ctx["target_branch"])
        if not (_has_commit(local, base) and _has_commit(local, head)):
            return None
        if ctx.get("overflow"):
            extra = _left_out(local, base, head, ctx["changes"])
            if extra is None:
                return None
            ctx["changes"].extend(extra)
            missing += extra
            # each one changes the file count, so the caller re-plans the depth
            filled += [c["new_path"] for c in extra]
        for change in missing:
            patch = _file_patch(local, base, head, change)
            if patch is None:
                return None
            diff = _hunks(patch)
            path = change.get("new_path") or change.get("old_path")
            if diff:
                change["diff"] = diff
                if path not in filled:
                    filled.append(path)
    except (OSError, subprocess.SubprocessError):
        return None
    files, lines = review_common.diff_stats(ctx["changes"])
    ctx["stats"] = {"files": files, "lines": lines}
    return filled


def write_context(path, ctx: dict) -> None:
    Path(path).write_text(json.dumps(ctx, ensure_ascii=False, indent=1))


def main() -> int:
    import sentinel_config

    ap = argparse.ArgumentParser(description="Fetch MR context for the AI engine")
    ap.add_argument("--project", required=True, help="project id or full path (group/name)")
    ap.add_argument("--iid", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    cfg = sentinel_config.load_config()
    ctx = build_context(cfg["gitlab_url"], cfg["gitlab_token"], args.project, args.iid)
    write_context(args.out, ctx)
    print(f"context written to {args.out} (files={ctx['stats']['files']}, lines={ctx['stats']['lines']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
