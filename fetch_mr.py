"""Fetch MR diff + metadata, drop noise files, and produce the context the AI engine reads."""
import argparse
import json
import subprocess
import time
from pathlib import Path

import artifact_gate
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
        "changes": [
            {"new_path": c.get("new_path"), "old_path": c.get("old_path"), "diff": c.get("diff")}
            for c in changes
        ],
        "stats": {"files": files, "lines": lines},
    }


def fill_missing_diffs(ctx: dict, local: str | None) -> list[str] | None:
    """Fill in place every change whose API `diff` came back empty, from the clone.

    GitLab's /changes API returns an empty diff for every file it marks `collapsed`,
    not only huge ones (pocketexplorer !535: 23 of 116 files, so the review never
    saw ModifyAccounts.tsx change). The
    diff is `start...head` (from the merge base, like GitLab's), with git's default
    context. Returns the paths filled; a file git shows no hunk for (binary, rename
    or mode only) stays empty. None when the clone cannot produce it — the caller
    fails closed rather than review an MR it cannot see whole.
    """
    missing = [c for c in ctx["changes"] if not c.get("diff")]
    if not missing:
        return []
    refs = ctx.get("diff_refs") or {}
    start, head = refs.get("start_sha") or refs.get("base_sha"), refs.get("head_sha")
    if not (local and start and head):
        return None
    filled = []
    try:
        if not artifact_gate._has_commit(local, start) and ctx.get("target_branch"):
            artifact_gate._git(local, "fetch", "-q", "origin", ctx["target_branch"])
        if not (artifact_gate._has_commit(local, start) and artifact_gate._has_commit(local, head)):
            return None
        for change in missing:
            paths = sorted({p for p in (change.get("old_path"), change.get("new_path")) if p})
            out = artifact_gate._git(local, "diff", "--no-color", "--no-ext-diff", "--no-renames",
                                     f"{start}...{head}", "--", *paths)
            if out.returncode != 0:
                return None
            text = out.stdout
            body = 0 if text.startswith("@@") else text.find("\n@@") + 1
            if body == 0 and not text.startswith("@@"):
                continue                            # no hunk: binary, rename or mode only
            change["diff"] = text[body:]                # GitLab's diff starts at the first hunk
            filled.append(change.get("new_path") or change.get("old_path"))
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
