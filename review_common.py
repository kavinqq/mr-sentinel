"""Pure functions for the MR review pipeline (unit-testable, no IO)."""
import random
import re
from collections import Counter

from history.parse import category_marker, parse_comment

NOISE_SUFFIXES = (".lock", "-lock.json", ".min.js", ".min.css", ".map", ".svg", ".png", ".jpg", ".gif")
NOISE_NAMES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "Pipfile.lock", "composer.lock", "Cargo.lock", "go.sum")
NOISE_DIR_PARTS = ("node_modules", "/dist/", "/build/", "/vendor/", "/.next/", "/coverage/")


def is_review_target(project_path: str, review_cfg: dict) -> bool:
    """Whether this project is on the review allowlist."""
    return project_path in review_cfg.get("project_map", {})


def project_path_from_mr(mr: dict, gitlab_url: str) -> str:
    """Derive the full project path (group/sub/repo) from an MR's web_url."""
    path = mr["web_url"][len(gitlab_url):].lstrip("/")
    return path.split("/-/")[0]


def is_in_scope(project_path: str, path_prefixes: list) -> bool:
    """Group polling returns MRs from shared projects too; keep only real members.
    An empty prefix list means no filtering."""
    if not path_prefixes:
        return True
    return project_path.startswith(tuple(path_prefixes))


def resolve_local_path(project_path: str, review_cfg: dict) -> str | None:
    """GitLab project path -> local clone path; None if not allowlisted."""
    return review_cfg.get("project_map", {}).get(project_path)


def is_noise_path(path: str) -> bool:
    """Lockfiles / generated assets / vendored deps: skip to save AI budget."""
    name = path.rsplit("/", 1)[-1]
    if name in NOISE_NAMES:
        return True
    if any(path.endswith(sfx) for sfx in NOISE_SUFFIXES):
        return True
    probe = f"/{path}/"
    return any(part in probe for part in NOISE_DIR_PARTS)


def filter_noise_changes(changes: list[dict]) -> list[dict]:
    return [c for c in changes if not is_noise_path(c.get("new_path") or c.get("old_path") or "")]


def diff_stats(changes: list[dict]) -> tuple[int, int]:
    """Return (file count, changed line count); counts only +/- diff lines, not headers."""
    lines = 0
    for c in changes:
        for ln in (c.get("diff") or "").splitlines():
            if ln.startswith(("+++", "---")):
                continue
            if ln.startswith(("+", "-")):
                lines += 1
    return len(changes), lines


def plan_review(files: int, lines: int, review_cfg: dict) -> tuple[str, str]:
    """Pick a review depth by size, returning (mode, reason).

    The more a change touches, the more scrutiny it earns:
      - small (within both limits) -> ("lite", ""): a single scan pass.
      - large (over either limit)  -> ("deep", <which limit tripped>): three
        gates (scan -> adversarial vet -> final adjudication).
    reason is non-empty only for "deep" (used in the escalation log line).
    """
    max_files = review_cfg.get("max_changed_files", 60)
    max_lines = review_cfg.get("max_diff_lines", 3000)
    if files > max_files:
        return "deep", f"{files} files changed (limit {max_files})"
    if lines > max_lines:
        return "deep", f"{lines} lines changed (limit {max_lines})"
    return "lite", ""


# GitLab reports mergeability as "can_be_merged" (legacy merge_status) or
# "mergeable" (detailed_merge_status, GitLab >= 15.6). Anything else — including
# "unchecked"/"checking" — means "not safe to merge right now".
_MERGEABLE = {"can_be_merged", "mergeable"}


def auto_merge_blocker(mr: dict, reviewed_sha: str | None = None,
                       has_ci: bool = False) -> str | None:
    """Return why an MR must NOT be auto-merged, or None if it is safe.

    Hard rails for auto-merge-on-clean: never merge a draft, a head that moved
    since `reviewed_sha` (a push during the review would land unreviewed code),
    an MR GitLab does not consider mergeable right now, or one whose head
    pipeline is not green. A project with CI config but no pipeline in the
    payload is blocked too (skipped, not yet created, or an API hiccup); only a
    project with no CI at all lets mergeability alone decide.
    """
    if reviewed_sha and mr.get("sha") != reviewed_sha:
        return "new commits since review"
    if mr.get("draft") or mr.get("work_in_progress"):
        return "draft MR"
    status = mr.get("detailed_merge_status") or mr.get("merge_status")
    if status not in _MERGEABLE:
        return f"not mergeable ({status})"
    pipeline = mr.get("head_pipeline") or mr.get("pipeline") or {}
    pstatus = pipeline.get("status")
    if has_ci and not pstatus:
        return "pipeline missing"
    # a green pipeline only vouches for the commit it ran on: GitLab can hand back
    # an older one while the new head's pipeline does not exist yet
    if pstatus and pipeline.get("sha") and pipeline["sha"] != mr.get("sha"):
        return "pipeline is for an older commit"
    if pstatus and pstatus != "success":
        return f"pipeline {pstatus}"
    return None


def is_clean_result(result: dict) -> bool:
    """True only for an explicit empty findings list: a malformed engine output
    must never read as "clean", because clean is what triggers auto-merge."""
    return result.get("findings") == []


def auto_merge_eligible(mode: str, result: dict) -> bool:
    """Only a clean 3-gate deep review may merge; a clean lite pass is one gate."""
    return mode == "deep" and is_clean_result(result)


SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
SEVERITY_EMOJI = {"high": "🔴", "medium": "🟠", "low": "🟡"}
SEVERITY_LABEL = {"high": "High", "medium": "Medium", "low": "Low"}

DEFAULT_SIGNATURE = "— 🤖 mr-sentinel AI review"


def sort_findings(findings: list[dict]) -> list[dict]:
    """Stable sort by severity high->low; unknown severities sink to the bottom."""
    return sorted(findings, key=lambda f: SEVERITY_RANK.get(f.get("severity"), 99))


FIELD_LABELS = (("problem", "問題"), ("impact", "後果"), ("fix", "修正"))
EVIDENCE_SUMMARY = "完整依據與失敗情境"


VERDICT_IMAGE_DIR = {"clean": "no_bug", "minor": "high_grade",
                     "moderate": "medium_grade", "major": "low_grade"}
IMAGE_SUFFIXES = (".jpeg", ".jpg", ".png", ".gif", ".webp")


def verdict_tier(findings: list[dict]) -> str:
    """clean / minor / moderate / major, decided by the single worst finding."""
    if not findings:
        return "clean"
    worst = min(SEVERITY_RANK.get(f.get("severity"), 2) for f in findings)
    return ("major", "moderate", "minor")[worst]


def pick_image(names: list[str], choice=random.choice) -> str | None:
    """Random image among a folder's file names; non-images (.DS_Store etc.) are skipped."""
    candidates = sorted(n for n in names if n.lower().endswith(IMAGE_SUFFIXES))
    return choice(candidates) if candidates else None


def format_comment_body(finding: dict, signature: str = DEFAULT_SIGNATURE) -> str:
    """One finding -> one comment body. Signature is caller-built (engine models vary).

    Three scannable lines (問題 / 後果 / 修正) with the full reasoning folded into a
    `<details>` block: a reviewer sees the verdict at a glance, and the evidence is
    one click away for when they want to argue with it.

    The layout is guaranteed here rather than requested from the model — the engine
    fills separate fields, so no amount of prose drift can bury the suggested fix
    in paragraph five. A finding carrying only the older freeform `body` still
    renders, so findings files written before the split can be re-posted.
    """
    sev = finding.get("severity", "low")
    emoji = SEVERITY_EMOJI.get(sev, "🟡")
    label = SEVERITY_LABEL.get(sev, "Low")
    title = (finding.get("title") or "").strip()

    parts = [f"{emoji} **{label}** · {title}", ""]

    rows = [f"**{zh}**　{(finding.get(key) or '').strip()}"
            for key, zh in FIELD_LABELS if (finding.get(key) or "").strip()]
    parts.append("\n\n".join(rows) if rows else (finding.get("body") or "").strip())

    evidence = (finding.get("evidence") or "").strip()
    if evidence:
        # GitLab needs the blank lines for markdown inside <details> to render
        parts += ["", f"<details>\n<summary>{EVIDENCE_SUMMARY}</summary>\n\n"
                      f"{evidence}\n\n</details>"]

    parts += ["", signature]
    # invisible on GitLab; lets the review-history sync file the finding by 面向
    # without another model call (history/parse.py reads it back)
    marker = category_marker(finding.get("category"))
    if marker:
        parts.append(marker)
    if finding.get("gate_head"):
        parts.append(GATE_HEAD_MARKER.format(finding["gate_head"]))
    return "\n".join(parts)


# a release-review comment names the head it was posted for, so the merge rail can
# tell this review's open comments from answered ones left over from earlier heads
GATE_HEAD_MARKER = "<!-- mr-sentinel:gate-head={} -->"
_GATE_HEAD_RE = re.compile(r"<!-- mr-sentinel:gate-head=(\S+?) -->")


def gate_head(discussion: dict) -> str | None:
    """The head a release-review thread was posted for, or None for any other thread."""
    notes = _human_notes(discussion)
    match = _GATE_HEAD_RE.search((notes[0].get("body") or "") if notes else "")
    return match.group(1) if match else None


def build_position(finding: dict, diff_refs: dict) -> dict | None:
    """Build a GitLab inline-discussion position; None when no line (falls back to a note).

    GitLab requires BOTH old_path and new_path for position_type=text; omitting
    old_path 400s every inline discussion. Defaulting old_path to the file path
    covers the non-rename case; renames can pass an explicit old_path.
    """
    line = finding.get("line")
    if line is None:
        return None
    return {
        "base_sha": diff_refs["base_sha"],
        "start_sha": diff_refs["start_sha"],
        "head_sha": diff_refs["head_sha"],
        "position_type": "text",
        "new_path": finding["file"],
        "old_path": finding.get("old_path") or finding["file"],
        "new_line": line,
    }


def position_form(position: dict) -> dict:
    """position dict -> GitLab form fields position[key]=value."""
    return {f"position[{k}]": v for k, v in position.items()}


def has_own_award_emoji(emojis: list[dict], user_id: int, name: str = "eyes") -> bool:
    """Idempotency check: our own :eyes: on the MR means it is already claimed."""
    return any(e.get("name") == name and e.get("user", {}).get("id") == user_id for e in emojis)


def slack_ts_for(state: dict, mr_id) -> str | None:
    return state.get("slack_ts", {}).get(str(mr_id))


# Every AI *finding* comment carries this marker (see DEFAULT_SIGNATURE /
# build_signature), which is what makes our own previous round identifiable on a
# re-review. Deliberately narrower than "🤖 mr-sentinel": operational notes we
# also post start "🤖 mr-sentinel: ..." (e.g. the auto-merge explanation) and
# must survive a cleanup — they are records, not review noise.
SIGNATURE_MARKER = "🤖 mr-sentinel AI review"


def deletable_ai_notes(discussions: list[dict], user_id: int,
                       marker: str = SIGNATURE_MARKER) -> list:
    """Note ids of our own AI comments that nobody has replied to.

    Re-reviewing an MR would otherwise stack a second round of comments on top of
    the first. Two rails keep the cleanup from destroying context:
      - a discussion with any note that is not the bot's (is_bot_note) is left
        completely alone, so a human's reply (and the comment it answers) never
        disappears — even when that human is the account the bot runs on;
      - only notes carrying the AI signature are deleted, so operational notes
        and anything hand-written by us survive;
      - a thread that is not "unanswered" (an admin ruling, a resolve by us) is a
        decision, not noise.
    """
    deletable = []
    for discussion in discussions:
        notes = [n for n in (discussion.get("notes") or []) if not n.get("system")]
        if not notes:
            continue
        if not all(is_bot_note(n, user_id) for n in notes):
            continue
        if discussion_status(discussion, user_id) not in (None, "unanswered"):
            continue
        deletable += [n["id"] for n in notes if marker in (n.get("body") or "")]
    return deletable


# ---------- appeals: "I replied, I don't think this needs fixing" ----------
#
# A developer answers an AI comment on GitLab; a Slack button asks the AI to
# re-judge that finding in light of the reply. Each verdict is posted back as a
# reply carrying one of these invisible markers (GitLab renders HTML comments
# as nothing), so a thread's state is always re-derivable from GitLab itself —
# no local bookkeeping that could drift from what people see.
APPEAL_ACCEPT = "<!-- mr-sentinel:appeal=accept -->"
APPEAL_REJECT = "<!-- mr-sentinel:appeal=reject -->"
APPEAL_SIGNATURE = "— ⚖️ mr-sentinel appeal"
# an accept because the code was fixed, not because a reason was: the finding was
# real (history keeps scoring it), and a later push may undo the fix
APPEAL_FIXED = "<!-- mr-sentinel:appeal=fixed -->"
# an accept on an argument or an admin ruling about the code as it is. Accepts from
# before either marker existed say neither: they are "unknown" (settled_as)
APPEAL_REASON = "<!-- mr-sentinel:appeal=reason -->"
# the MR version (head + target, mr_version) a verdict was given on: a reject on
# another version may have been fixed since, as asked, without a reply
JUDGED_ON_MARKER = "<!-- mr-sentinel:judged-on={} -->"
_JUDGED_ON_RE = re.compile(r"<!-- mr-sentinel:judged-on=(\S+) -->")


def mr_version(mr: dict) -> str:
    """Head and target: the same commit aimed at another branch is another change."""
    return f"{mr.get('sha')}:{mr.get('target_branch')}"


def judged_on(body: str) -> str | None:
    match = _JUDGED_ON_RE.search(body or "")
    return match.group(1) if match else None


def is_bot_note(note: dict, user_id) -> bool:
    """Written by the bot account AND carrying one of the bot's markers. The bot may
    run on a person's own account (its owner's token), so the author alone would
    file that person's replies under the bot."""
    body = note.get("body") or ""
    return (note.get("author") or {}).get("id") == user_id and any(
        marker in body for marker in (SIGNATURE_MARKER, APPEAL_ACCEPT, APPEAL_REJECT))


def _human_notes(discussion: dict) -> list[dict]:
    return [n for n in (discussion.get("notes") or []) if not n.get("system")]


def discussion_status(discussion: dict, user_id) -> str | None:
    """State of one AI finding thread, or None if it is not one.

    closed     — resolved on GitLab by us (an accepted appeal, an admin override),
                 or our latest verdict accepted the reply. A developer resolving
                 the thread themselves closes nothing: GitLab lets the MR author
                 resolve and cannot restrict that, so it would skip the judgment
    accepted   — we accepted, but a resolvable thread is still unresolved (the
                 resolve call failed): still open, so nothing merges on it
    appeal     — someone replied after our last word: ready to be judged
    rejected   — we judged the last reply and still think it needs a fix
    unanswered — nobody has replied to the finding yet
    """
    notes = _human_notes(discussion)
    if not notes:
        return None
    first = notes[0]
    if (first.get("author") or {}).get("id") != user_id or \
            SIGNATURE_MARKER not in (first.get("body") or ""):
        return None
    # GitLab's own rule: a thread is resolved when every resolvable note in it is
    resolvable = [n for n in notes if n.get("resolvable")]
    resolved = bool(resolvable) and all(n.get("resolved") for n in resolvable)
    last_ours = max((i for i, n in enumerate(notes) if is_bot_note(n, user_id)), default=0)
    body = notes[last_ours].get("body") or ""
    # our latest verdict outranks who resolved: an earlier resolve by us must not
    # survive a later reject
    if APPEAL_ACCEPT in body and resolved:
        return "closed"
    if any(not is_bot_note(n, user_id) for n in notes[last_ours + 1:]):
        return "appeal"
    if APPEAL_ACCEPT in body:
        return "accepted" if resolvable else "closed"
    if APPEAL_REJECT in body:
        return "rejected"
    if resolved and all((n.get("resolved_by") or {}).get("id") == user_id for n in resolvable):
        return "closed"
    return "unanswered"


def collect_appeals(discussions: list[dict], user_id, version: str | None = None
                    ) -> tuple[list[dict], Counter]:
    """Threads ready to be judged (as the engine's input) + a count per status.

    With the MR's current `version` (mr_version), a thread we rejected on another
    version (or before verdicts recorded one) is judged again too — the developer
    may have fixed it as asked, without a reply. Its `status` stays "rejected"."""
    appeals, counts = [], Counter()
    for discussion in discussions:
        status = discussion_status(discussion, user_id)
        if status is None:
            continue
        counts[status] += 1
        notes = _human_notes(discussion)
        if status == "rejected":
            if version is None or judged_on(notes[-1].get("body")) == version:
                continue
        elif status != "appeal":
            continue
        position = notes[0].get("position") or {}
        appeals.append({
            "id": str(discussion.get("id")),
            "status": status,
            "notes": len(notes),          # snapshot: a reply added mid-run voids the verdict
            "file": position.get("new_path"),
            "line": position.get("new_line"),
            "finding": notes[0].get("body", ""),
            "thread": [{"role": "ai" if is_bot_note(n, user_id)
                        else "developer",
                        "author": (n.get("author") or {}).get("name"),
                        "body": n.get("body", "")} for n in notes[1:]],
        })
    return appeals, counts


def not_yet_raised(findings: list, discussions: list[dict], user_id, head: str | None = None,
                   version: str | None = None) -> list:
    """Findings minus those already on the MR as an AI thread someone answered: same
    file and same title. A rerun keeps those threads, so posting again would repeat a
    finding the appeal already settled, or open a second copy.

    The line alone never matches — a new problem on an answered line must still be
    raised. `head` limits it to threads a final gate posted for that head, whose
    verdict holds per head. A fix confirmed on `version` (mr_version) counts as
    raised there, on its own line only: code that has not moved cannot have undone
    it, but the same title elsewhere in the file is another defect."""
    raised = []
    for discussion in discussions:
        if discussion_status(discussion, user_id) in (None, "unanswered"):
            continue
        if head is not None and gate_head(discussion) != head:
            continue
        first = _human_notes(discussion)[0]
        position = first.get("position") or {}
        same_line = False
        if settled_as(discussion, user_id) in ("fixed", "unknown"):
            if version is None or _verdict_version(discussion, user_id) != version:
                continue      # raised again = the fix was undone; it must get through
            same_line = True
        raised.append((position.get("new_path"), first.get("body") or "", same_line,
                       position.get("new_line")))

    def seen(f) -> bool:
        title, file = f.get("title"), f.get("file")
        # a finding GitLab refused inline went up as a plain note naming the file in its body
        return bool(title) and any(
            title in body and (path == file if path else not file or f"`{file}" in body)
            and (not same_line or line == f.get("line"))
            for path, body, same_line, line in raised)
    return [f for f in findings if not seen(f)]


def _verdict_version(discussion: dict, user_id) -> str | None:
    """The MR version our latest verdict on the thread was given on."""
    for note in reversed(_human_notes(discussion)):
        if is_bot_note(note, user_id) and judged_on(note.get("body")):
            return judged_on(note.get("body"))
    return None


def already_raised(discussions: list[dict], user_id) -> list[dict]:
    """AI threads someone has answered, for the review model to judge "same issue,
    reworded" — a title match alone misses it, since titles differ on every run."""
    raised = []
    for discussion in discussions:
        status = discussion_status(discussion, user_id)
        if status in (None, "unanswered"):
            continue
        first, *replies = _human_notes(discussion)
        position = first.get("position") or {}
        raised.append({
            "file": position.get("new_path"),
            "line": position.get("new_line"),
            "status": status,
            "settled_as": settled_as(discussion, user_id),
            "finding": first.get("body") or "",
            "replies": [{"role": "ai" if is_bot_note(n, user_id) else "developer",
                         "body": n.get("body") or ""} for n in replies],
        })
    return raised


def unresolved_accepts(discussions: list[dict], user_id) -> list[str]:
    """Threads we accepted that GitLab still shows open — the resolve call failed
    (e.g. 403). Retried on every appeal press, so they cannot get stuck."""
    return [str(d.get("id")) for d in discussions
            if discussion_status(d, user_id) == "accepted"]


def valid_verdicts(result: dict, appeal_ids) -> dict:
    """Engine output -> {id: (verdict, reason)}; anything malformed is dropped,
    so a thread the model failed to judge simply stays open."""
    return {str(v["id"]): (v["verdict"], v["reason"].strip())
            for v in _valid_verdict_entries(result, appeal_ids)}


def _valid_verdict_entries(result: dict, appeal_ids) -> list[dict]:
    """Well-formed verdict entries in order; a later one for the same id wins, in
    valid_verdicts and fixed_verdicts alike, so both read the same entry."""
    wanted = set(appeal_ids)
    return [v for v in (result or {}).get("verdicts") or []
            if isinstance(v, dict) and str(v.get("id")) in wanted
            and v.get("verdict") in ("accept", "reject")
            and isinstance(v.get("reason"), str) and v["reason"].strip()]


def appeal_reply_body(verdict: str, reason: str, engine_label: str,
                      judged_on: str | None = None, fixed: bool | None = False) -> str:
    """`fixed` (fixed_verdicts): True = the checkout shows the code fixed, False = a
    reason accepted, None = the engine did not say — recorded as neither, "unknown"."""
    if verdict == "accept" and fixed:
        head, marker = "✅ **已確認修正**", f"{APPEAL_ACCEPT}\n{APPEAL_FIXED}"
    elif verdict == "accept" and fixed is None:
        head, marker = "✅ **理由成立**,這則就不用修了。", APPEAL_ACCEPT
    elif verdict == "accept":
        head, marker = "✅ **理由成立**,這則就不用修了。", f"{APPEAL_ACCEPT}\n{APPEAL_REASON}"
    else:
        head, marker = "⚠️ **仍建議修正**", APPEAL_REJECT
    if judged_on:
        marker += "\n" + JUDGED_ON_MARKER.format(judged_on)
    return f"{head}\n\n{reason}\n\n{APPEAL_SIGNATURE} ({engine_label})\n{marker}"


def fixed_verdicts(result: dict, appeal_ids) -> dict[str, bool]:
    """{id: fixed} for accepts the engine labelled with a real boolean: True = the code
    is fixed, False = a reason about the code as it is. A missing or malformed label
    is left out — unknown, which later reviews treat like a fix (settled_as)."""
    kinds = {}
    for v in _valid_verdict_entries(result, appeal_ids):     # the entries valid_verdicts keeps
        if v["verdict"] == "accept" and isinstance(v.get("fixed"), bool):
            kinds[str(v["id"])] = v["fixed"]
        else:
            kinds.pop(str(v["id"]), None)
    return kinds


def settled_as(discussion: dict, user_id) -> str | None:
    """How our latest verdict settled the thread: "fixed" (the code changed — a later
    push can undo it), "reason" (an argument or an admin ruling about the code as it
    is), "unknown" (an accept from before the markers: treated like "fixed", since
    it may have been one), or None."""
    for note in reversed(_human_notes(discussion)):
        if not is_bot_note(note, user_id):
            continue
        body = note.get("body") or ""
        if APPEAL_FIXED in body:
            return "fixed"
        if APPEAL_REASON in body:
            return "reason"
        if APPEAL_ACCEPT in body:
            return "unknown"
        if APPEAL_REJECT in body:
            return None
    return None


def appeal_summary_text(project: str, iid, web_url, judged: dict, counts_after: Counter,
                        merged: bool = False, merge_report: str | None = None) -> str:
    """The verdicts, and once nothing is left open, the merge outcome: merged, or
    `merge_report` (*原因* / *下一步*) saying why not."""
    accepted = sum(1 for v, _ in judged.values() if v == "accept")
    rejected = len(judged) - accepted
    text = f":scales: 申訴結果 `{project}` !{iid} — ✅ 理由成立 {accepted} · ⚠️ 仍建議修 {rejected}"
    stuck = counts_after.get("accepted", 0)
    if stuck:
        text += (f"\n:warning: {stuck} 則判定成立但 GitLab 拒絕 resolve(權限不足?)—"
                 f"請手動 resolve,或修好權限後再按一次「重新檢查」重試")
    pending = counts_after.get("unanswered", 0)
    if pending:
        text += f"\n_(還有 {pending} 則 AI 留言沒人回覆)_"
    if not open_findings(counts_after):
        if merged:
            text += "\n全部 AI 留言都處理完了 :tada:\n:white_check_mark: *已自動合併*"
        elif merge_report:
            text += f"\n全部 AI 留言都處理完了,但 *還沒合併*\n{merge_report}"
        else:
            text += "\n全部 AI 留言都處理完了 :tada:"
    if web_url:
        text += f"\n{web_url}"
    return text


OPEN_STATE_WORDS = {"unanswered": "沒人回覆", "rejected": "申訴被駁回",
                    "appeal": "有回覆還沒判", "accepted": "已接受但沒關成功"}


def open_threads(discussions: list[dict], user_id) -> list[dict]:
    """AI threads still open by our rules (discussion_status), with whether GitLab
    shows them resolved anyway — a developer's own resolve — so they can be reopened
    and GitLab's unresolved-thread count and navigation point at what is left."""
    found = []
    for discussion in discussions:
        status = discussion_status(discussion, user_id)
        if status in (None, "closed"):
            continue
        notes = _human_notes(discussion)
        resolvable = [n for n in notes if n.get("resolvable")]
        parsed = parse_comment(notes[0].get("body"))
        found.append({"id": str(discussion.get("id")), "status": status,
                      "note_id": notes[0].get("id"), "title": parsed["title"] or "AI 留言",
                      "severity": parsed["severity"],
                      "shown_resolved": bool(resolvable) and all(n.get("resolved")
                                                                 for n in resolvable)})
    return found


def _slack_escape(text: str) -> str:
    """Slack mrkdwn control characters; a title like `Array<string>` would break the link."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def open_thread_lines(threads: list[dict], web_url: str, limit: int = 10,
                      budget: int = 1500) -> str:
    """Slack lines linking straight to each open thread. Whole lines only, within
    `budget` characters: a message is cut at 3000 (blocks.message), and a link cut in
    half is a broken one."""
    lines, used = [], 0
    budget -= 80                  # room for the "…還有 N 則" line
    for t in threads[:limit]:
        title = t["title"] if len(t["title"]) <= 60 else t["title"][:59] + "…"
        line = (f"• {SEVERITY_EMOJI.get(t['severity'], '')} "
                f"<{web_url}#note_{t['note_id']}|{_slack_escape(title)}>"
                f"({OPEN_STATE_WORDS.get(t['status'], t['status'])})")
        if used + len(line) > budget:
            break
        lines.append(line)
        used += len(line) + 1
    if len(lines) < len(threads):
        lines.append(f"• …還有 {len(threads) - len(lines)} 則,在 MR 頁面頂端按「下一個未解決的討論」")
    return "\n".join(lines)


def open_findings(counts: Counter) -> int:
    return sum(n for status, n in counts.items() if status != "closed")
