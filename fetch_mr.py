"""Fetch MR diff + metadata, drop noise files, and produce the context the AI engine reads."""
import argparse
import json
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


_C_ESCAPES = {7: b"\\a", 8: b"\\b", 9: b"\\t", 10: b"\\n", 11: b"\\v", 12: b"\\f",
              13: b"\\r", 34: b'\\"', 92: b"\\\\"}


def _git_quoted(path: bytes) -> bytes:
    """How git writes a path in a patch header with core.quotePath=false."""
    if not any(b < 32 or b in (34, 92, 127) for b in path):
        return path
    return b'"' + b"".join(_C_ESCAPES.get(b) or (b"\\%03o" % b if b < 32 or b == 127 else bytes([b]))
                          for b in path) + b'"'


def _sections(patch: bytes) -> list[bytes]:
    return [b"diff --git " + s for s in (b"\n" + patch).split(b"\ndiff --git ")[1:]]


def _hunks(sections: list[bytes]) -> str:
    """Every hunk, headers dropped (GitLab's `diff` starts at the first hunk); "" when
    git shows no hunk (binary, pure rename or mode only)."""
    hunks = []
    for section in sections:
        text = section.decode("utf-8", "replace")
        at = text.find("\n@@")
        if at >= 0:
            hunks.append(text[at + 1:])
    return "".join(hunks)


def _tree_entry(local: str, rev: str, path: str) -> tuple[str, str] | None:
    """(mode, object id) of `path` at `rev`, None when it is not there."""
    out = _git(local, "ls-tree", "-z", rev, "--", path)
    for entry in out.stdout.split(b"\0") if out.returncode == 0 else []:
        meta, _, name = entry.partition(b"\t")
        if name.decode("utf-8", "surrogateescape") == path:
            mode, _, sha = meta.decode().split(" ")
            return mode, sha
    return None


GITLINK = "160000"


def _rename_patch(local: str, base: str, head: str, old: str, new: str) -> list[bytes] | None:
    """Old blob against new blob, as GitLab pairs them: no rename detection that could
    pair either file with a third one. A submodule compares the commits it points at
    (its objects need not be in the clone)."""
    before, after = _tree_entry(local, base, old), _tree_entry(local, head, new)
    if before is None or after is None:
        return None
    if GITLINK in (before[0], after[0]):
        if before == after:
            return []
        return [b"diff --git a/%s b/%s\n@@ -1 +1 @@\n-Subproject commit %s\n+Subproject commit %s\n"
                % (old.encode("utf-8", "surrogateescape"), new.encode("utf-8", "surrogateescape"),
                   before[1].encode(), after[1].encode())]
    out = _git(local, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative",
               f"{base}:{old}", f"{head}:{new}")
    return _sections(out.stdout) if out.returncode == 0 else None


def _file_patch(local: str, base: str, head: str, change: dict) -> list[bytes] | None:
    """The patch sections of this change's own paths (one path can have two: a
    symlink replaced by a file). A pathspec also matches everything under a
    directory of that name (file `rules` deleted, `rules/check.py` added), so the
    sections are picked by header. Output options and quoting are pinned, so no
    clone config (noprefix, diff.submodule=log, textconv, relative, quotePath)
    changes them: the text is GitLab's raw text, what the review would have got.
    (2026-12-03: none of the review clones configures a textconv.)"""
    old = change.get("old_path") or change.get("new_path")
    new = change.get("new_path") or change.get("old_path")
    if old != new:
        return _rename_patch(local, base, head, old, new)
    paths = [old]
    out = _git(local, "-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff",
               "--no-textconv", "--no-relative", "--submodule=short", "--src-prefix=a/", "--dst-prefix=b/",
               "--no-renames", base, head, "--", f":(literal){old}")
    if out.returncode != 0:
        return None

    def header(a: str, b: str) -> bytes:
        return (b"diff --git " + _git_quoted(b"a/" + a.encode("utf-8", "surrogateescape"))
                + b" " + _git_quoted(b"b/" + b.encode("utf-8", "surrogateescape")))
    wanted = {header(old, old)}

    def under_a_directory_of_ours(first_line: bytes) -> bool:
        for p in paths:
            inner = _git_quoted(b"a/" + p.encode("utf-8", "surrogateescape") + b"/").strip(b'"')
            if first_line.startswith((b"diff --git " + inner, b'diff --git "' + inner)):
                return True
        return False

    mine, unexplained = [], False
    for section in _sections(out.stdout):
        first = section.split(b"\n", 1)[0]
        if first in wanted:
            mine.append(section)
        elif not under_a_directory_of_ours(first):
            unexplained = True
    # git showed a change under these paths that reads as no file we know: fail closed
    # rather than report the file as having nothing to review
    return None if unexplained else mine


def _left_out(local: str, base: str, head: str, listed: list[dict]) -> list[dict] | None:
    """The files GitLab's `overflow` dropped from /changes, noise excluded."""
    out = _git(local, "diff", "--name-status", "-z", "-M", base, head)
    if out.returncode != 0:
        return None
    seen = {c.get("new_path") or c.get("old_path") for c in listed}
    # surrogateescape keeps a non-UTF-8 name intact until the noise filter has had
    # its say: a skipped .png must not fail the MR
    fields = [f.decode("utf-8", "surrogateescape") for f in out.stdout.split(b"\0")]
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
    kept = review_common.filter_noise_changes(extra)
    try:
        for c in kept:
            (c["new_path"] + c["old_path"]).encode("utf-8")
    except UnicodeEncodeError:
        return None           # mr_context.json cannot hold the path: fail closed
    return kept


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
            sections = _file_patch(local, base, head, change)
            if sections is None:
                return None
            diff = _hunks(sections)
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
