"""Thin GitLab REST v4 wrapper (urllib only). Write calls need an `api`-scope token."""
import json
import urllib.error
import urllib.parse
import urllib.request

import review_common

HTTP_TIMEOUT = 15


def _call(url: str, token: str, method: str = "GET", form: dict | None = None) -> str:
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"PRIVATE-TOKEN": token})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return resp.read().decode()


def _project(base: str, project) -> str:
    """Accept a numeric id or a 'group/name' path (URL-encoded per GitLab API)."""
    return f"{base}/api/v4/projects/{urllib.parse.quote(str(project), safe='')}"


def _mr(base: str, project, iid) -> str:
    return f"{_project(base, project)}/merge_requests/{iid}"


def get_current_user(base: str, token: str) -> dict:
    return json.loads(_call(f"{base}/api/v4/user", token))


def get_token_self(base: str, token: str) -> dict:
    return json.loads(_call(f"{base}/api/v4/personal_access_tokens/self", token))


def list_opened_mrs(base: str, token: str, project, per_page: int = 100) -> list:
    params = urllib.parse.urlencode(
        {"state": "opened", "per_page": str(per_page), "order_by": "created_at", "sort": "asc"}
    )
    return json.loads(_call(f"{_project(base, project)}/merge_requests?{params}", token))


def list_group_opened_mrs(base: str, token: str, group_id, per_page: int = 100) -> list:
    """All opened MRs across a group (subgroups included) — one call covers many projects."""
    params = urllib.parse.urlencode(
        {"state": "opened", "scope": "all", "per_page": str(per_page),
         "order_by": "created_at", "sort": "asc"}
    )
    return json.loads(_call(f"{base}/api/v4/groups/{group_id}/merge_requests?{params}", token))


def get_mr_changes(base: str, token: str, project, iid) -> dict:
    return json.loads(_call(f"{_mr(base, project, iid)}/changes", token))


def get_mr(base: str, token: str, project, iid) -> dict:
    """Single-MR read (draft flag, merge_status, head pipeline) for the merge rails."""
    return json.loads(_call(_mr(base, project, iid), token))


def merge_mr(base: str, token: str, project, iid, sha: str | None = None) -> dict:
    """Merge the MR with project defaults. Raises (HTTPError) if GitLab refuses.

    `sha` makes GitLab refuse (409) unless the head is still that commit, closing
    the race between our last check and the merge itself."""
    form = {"sha": sha} if sha else None
    return json.loads(_call(f"{_mr(base, project, iid)}/merge", token, method="PUT", form=form))


def has_ci_config(base: str, token: str, project, ref: str) -> bool:
    """Whether the project has a CI config at `ref`. Raises on anything but a 404,
    so a failed lookup can't be mistaken for "no CI"."""
    path = json.loads(_call(_project(base, project), token)).get("ci_config_path") or ".gitlab-ci.yml"
    if "@" in path or "://" in path:
        return True  # config lives in another project or a URL; we can't see it, so assume CI
    url = (f"{_project(base, project)}/repository/files/{urllib.parse.quote(path, safe='')}"
           f"?ref={urllib.parse.quote(ref, safe='')}")
    try:
        _call(url, token)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    return True


def get_award_emojis(base: str, token: str, project, iid) -> list:
    return json.loads(_call(f"{_mr(base, project, iid)}/award_emoji", token))


def add_award_emoji(base: str, token: str, project, iid, name: str = "eyes") -> None:
    _call(f"{_mr(base, project, iid)}/award_emoji", token, method="POST", form={"name": name})


def delete_award_emoji(base: str, token: str, project, iid, award_id) -> None:
    """Remove one of our own award emojis (ops helper: un-claim an MR to re-review it)."""
    _call(f"{_mr(base, project, iid)}/award_emoji/{award_id}", token, method="DELETE")


def get_project(base: str, token: str, project) -> dict:
    """Existence/visibility probe before adding a project to the watch list."""
    return json.loads(_call(_project(base, project), token))


def list_discussions(base: str, token: str, project, iid, per_page: int = 100,
                     max_pages: int = 50) -> list:
    """All discussions with their notes, every page (GitLab caps per_page at 100).

    Callers decide "nothing left open" from this list — a second page silently
    dropped would read as clean."""
    out: list = []
    for page in range(1, max_pages + 1):
        batch = json.loads(_call(f"{_mr(base, project, iid)}/discussions"
                                 f"?per_page={per_page}&page={page}", token))
        out += batch
        if len(batch) < per_page:
            return out
    raise RuntimeError(f"MR !{iid} has more than {per_page * max_pages} discussions")


def delete_note(base: str, token: str, project, iid, note_id) -> None:
    """Delete one of our own notes (re-review cleanup). Only note authors may."""
    _call(f"{_mr(base, project, iid)}/notes/{note_id}", token, method="DELETE")


def post_discussion(base: str, token: str, project, iid, body: str, position: dict) -> None:
    form = {"body": body, **review_common.position_form(position)}
    _call(f"{_mr(base, project, iid)}/discussions", token, method="POST", form=form)


def post_note(base: str, token: str, project, iid, body: str) -> None:
    _call(f"{_mr(base, project, iid)}/notes", token, method="POST", form={"body": body})


def reply_discussion(base: str, token: str, project, iid, discussion_id, body: str) -> None:
    """Add a note to an existing thread (appeal verdicts answer the developer in place)."""
    _call(f"{_mr(base, project, iid)}/discussions/{discussion_id}/notes", token,
          method="POST", form={"body": body})


def resolve_discussion(base: str, token: str, project, iid, discussion_id) -> None:
    """Raises (HTTPError) for a thread that is not resolvable, e.g. a plain note."""
    _call(f"{_mr(base, project, iid)}/discussions/{discussion_id}", token,
          method="PUT", form={"resolved": "true"})


def unresolve_discussion(base: str, token: str, project, iid, discussion_id) -> None:
    _call(f"{_mr(base, project, iid)}/discussions/{discussion_id}", token,
          method="PUT", form={"resolved": "false"})


def list_mrs(base: str, token: str, project, updated_after: str | None = None,
             created_after: str | None = None, per_page: int = 100, max_pages: int = 50) -> list:
    """Every MR in any state, oldest update first, all pages (review history sync)."""
    params = {"state": "all", "order_by": "updated_at", "sort": "asc", "per_page": str(per_page)}
    if updated_after:
        params["updated_after"] = updated_after
    if created_after:
        params["created_after"] = created_after
    out: list = []
    for page in range(1, max_pages + 1):
        query = urllib.parse.urlencode({**params, "page": str(page)})
        batch = json.loads(_call(f"{_project(base, project)}/merge_requests?{query}", token))
        out += batch
        if len(batch) < per_page:
            return out
    raise RuntimeError(f"{project} has more than {per_page * max_pages} MRs in range")


def get_mr_files(base: str, token: str, project, iid) -> list[str]:
    """Paths an MR touched (new and old path of renames), without keeping the diff."""
    changes = get_mr_changes(base, token, project, iid).get("changes") or []
    return sorted({p for c in changes for p in (c.get("new_path"), c.get("old_path")) if p})


def get_mr_commits(base: str, token: str, project, iid, per_page: int = 100,
                   max_pages: int = 20) -> tuple[list, bool]:
    """An MR's commits (sha, author_email, author_name …) and whether the list is
    complete — a truncated list must never be used as proof of anything."""
    out: list = []
    for page in range(1, max_pages + 1):
        batch = json.loads(_call(f"{_mr(base, project, iid)}/commits?per_page={per_page}&page={page}",
                                 token))
        out += batch
        if len(batch) < per_page:
            return out, True
    return out, False


def _sha(sha: str) -> str:
    sha = str(sha or "")
    if not (7 <= len(sha) <= 64 and all(ch in "0123456789abcdef" for ch in sha.lower())):
        raise ValueError(f"not a commit sha: {sha!r}")
    return sha


def get_commit(base: str, token: str, project, sha: str) -> dict:
    """One commit (title, message, parent_ids, author …)."""
    return json.loads(_call(f"{_project(base, project)}/repository/commits/{_sha(sha)}", token))


def get_commit_diff(base: str, token: str, project, sha: str, per_page: int = 100,
                    max_pages: int = 10) -> list:
    """A commit's file diffs ({old_path, new_path, diff}) against its first parent."""
    out: list = []
    for page in range(1, max_pages + 1):
        batch = json.loads(_call(f"{_project(base, project)}/repository/commits/{_sha(sha)}/diff"
                                 f"?per_page={per_page}&page={page}", token))
        out += batch
        if len(batch) < per_page:
            break
    return out


def find_user(base: str, token: str, username: str) -> dict | None:
    """Exact username lookup (works without admin rights)."""
    users = json.loads(_call(f"{base}/api/v4/users?username={urllib.parse.quote(username)}", token))
    return users[0] if users else None


def set_commit_status(base: str, token: str, project, sha: str, state: str, name: str,
                      description: str = "", target_url: str = "", ref: str = "") -> None:
    """state: pending | running | success | failed | canceled. With `ref` the status
    joins that branch's pipeline, which is what "Pipelines must succeed" checks."""
    form = {"state": state, "name": name, "description": description}
    if target_url:
        form["target_url"] = target_url
    if ref:
        form["ref"] = ref
    _call(f"{_project(base, project)}/statuses/{_sha(sha)}", token, method="POST", form=form)


def list_commit_statuses(base: str, token: str, project, sha: str, per_page: int = 100,
                         max_pages: int = 50) -> list[dict]:
    """The latest status per name on `sha`, every page: CI jobs and external ones
    (our release gate) alike, so this says why a head pipeline is red."""
    out: list = []
    for page in range(1, max_pages + 1):
        batch = json.loads(_call(f"{_project(base, project)}/repository/commits/{_sha(sha)}"
                                 f"/statuses?per_page={per_page}&page={page}", token))
        out += batch
        if len(batch) < per_page:
            return out
    raise RuntimeError(f"commit {sha[:8]} has more than {per_page * max_pages} statuses")


def get_job_trace(base: str, token: str, project, job_id) -> str:
    """A CI job's raw log (ANSI colour codes included)."""
    return _call(f"{_project(base, project)}/jobs/{int(job_id)}/trace", token)
