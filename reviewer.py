#!/usr/bin/env python3
"""mr-sentinel reviewer: run one MR through the AI review pipeline.

Spawned detached by the poller (or run manually). Flow:
per-MR lock → idempotency check (:eyes: award emoji) → fetch context →
claim (:eyes: on the MR + optional Slack reaction) → size guard →
disposable git worktree → AI engine (scan → adversarial vet → finalize) →
post comments → optional Slack completion message (+ verdict image) → cleanup.

The user's clone is never touched: `git fetch` only updates refs/objects and
the checkout happens in a throwaway worktree that is removed afterwards.
"""
import argparse
import dataclasses
import fcntl
import json
import logging
import re
import subprocess
import sys
import time
import urllib.error
from collections import Counter
from logging.handlers import RotatingFileHandler
from pathlib import Path

import artifact_gate
import blocks
import commands
import engines
from history import db as history_db
from history import rate as history_rate
from history import sync as history_sync
import fetch_mr
import final_gates
import gitlab_client
import post_comment
import release_guard
import review_common
import review_rounds
import slack_client
from sentinel_config import (SCRIPT_DIR, SOCKET_HEARTBEAT_MAX_AGE, SOCKET_HEARTBEAT_PATH,
                             load_config, load_state)

REVIEWS_DIR = SCRIPT_DIR / "reviews"
VERDICT_DIR = SCRIPT_DIR / "assets" / "verdict"

log = logging.getLogger("mr_sentinel.reviewer")


# ---------- pure helpers (unit-tested) ----------


def completion_text(project_path: str, iid, web_url, findings: list, posted: int,
                    language: str = "en", mode: str = "deep") -> str:
    c = Counter(f.get("severity") for f in findings)
    headline = "AI Review 完成!" if language.startswith("zh") else "AI review complete!"
    tag = f" [{mode}]"  # lite = 1 gate (scan only); deep = 3 gates
    text = (f":white_check_mark: {headline}{tag} {project_path} MR !{iid} — "
            f"{posted} comment(s) (🔴{c['high']} 🟠{c['medium']} 🟡{c['low']})")
    if web_url:
        text += f"\n{web_url}"
    return text


def build_signature(engine_label: str) -> str:
    return f"— 🤖 mr-sentinel AI review ({engine_label})"


GATE_LABEL = "測試字樣檢查"
MERGE_CHECK_LABEL = "合併前檢查"


# ---------- IO ----------


def socket_listener_alive(path=SOCKET_HEARTBEAT_PATH, now=None) -> bool:
    try:
        age = (time.time() if now is None else now) - path.stat().st_mtime
    except OSError:
        return False
    return age < SOCKET_HEARTBEAT_MAX_AGE


def buttons_enabled(config: dict) -> bool:
    """Buttons only work while slack_bot.py --socket is connected: it needs the
    app-level token *and* a fresh heartbeat. Otherwise a click would just show
    Slack's "app did not respond" error, so plain text is posted instead."""
    slack = config.get("slack", {})
    return bool(slack.get("app_token") and slack.get("bot_token")
                and slack.get("channel_id") and socket_listener_alive())


def _slack_say(config: dict, text: str, thread_ts: str | None = None,
               buttons: list | None = None) -> None:
    """Post a reviewer message. thread_ts (the MR notification's ts) replies in
    that thread; the webhook fallback has no ts, so it always posts top-level.
    `buttons` are attached only when the socket listener can answer them."""
    slack = config.get("slack", {})
    try:
        if slack.get("bot_token") and slack.get("channel_id"):
            extra = ({"blocks": blocks.message(text, buttons)}
                     if buttons and buttons_enabled(config) else {})
            slack_client.chat_post_message(slack["bot_token"], slack["channel_id"], text,
                                           thread_ts, **extra)
        elif slack.get("webhook_url"):
            slack_client.post_webhook(slack["webhook_url"], text)
    except Exception:
        log.exception("Slack notify failed (ignored)")


def _slack_say_verdict(config: dict, text: str, findings: list,
                       thread_ts: str | None = None, buttons: list | None = None) -> None:
    """Completion message with a random image from the verdict tier's folder. The image is
    decoration: no bot token, no matching file, or a failed upload (e.g. the app
    lacks `files:write`) all degrade to the plain text message.

    A file share can carry neither buttons nor a later chat.update, so with
    buttons on, the image goes up bare and the text follows as its own message."""
    slack = config.get("slack", {})
    folder = VERDICT_DIR / review_common.VERDICT_IMAGE_DIR[review_common.verdict_tier(findings)]
    image = review_common.pick_image([p.name for p in folder.iterdir()] if folder.is_dir() else [])
    with_buttons = bool(buttons) and buttons_enabled(config)
    if image and slack.get("bot_token") and slack.get("channel_id"):
        try:
            slack_client.upload_file(slack["bot_token"], slack["channel_id"], image,
                                     (folder / image).read_bytes(),
                                     initial_comment="" if with_buttons else text,
                                     thread_ts=thread_ts)
            if not with_buttons:
                return
        except Exception:
            log.exception("verdict image upload failed, sending text only")
    _slack_say(config, text, thread_ts, buttons)


def _maybe_auto_merge(config: dict, base: str, token: str,
                      project_path: str, iid, web_url, thread_ts: str | None = None,
                      *, reviewed_sha: str, note_on_block: bool = True) -> None:
    """Merge a clean MR through try_auto_merge and say how it went in its own message
    (an appeal or a 🔀 press; a review folds the outcome into its completion message)."""
    merged, report, buttons, _ = try_auto_merge(config, base, token, project_path, iid,
                                                reviewed_sha=reviewed_sha,
                                                note_on_block=note_on_block)
    if merged:
        _slack_say(config, f":white_check_mark: {project_path} MR !{iid} auto-merged "
                           f"(AI review clean)\n{web_url}", thread_ts)
        _mark_notification_merged(config, thread_ts)
        return
    _slack_say(config, f":warning: `{project_path}` MR !{iid}: AI review 沒問題,但還沒自動合併\n"
                       f"{report}\n{web_url}", thread_ts, buttons)


def try_auto_merge(config: dict, base: str, token: str, project_path: str, iid, *,
                   reviewed_sha: str, note_on_block: bool = True
                   ) -> tuple[bool, str, list, list[dict]]:
    """Merge a clean MR, honoring the hard rails. Never raises.

    Rails (in review_common.auto_merge_blocker): never merge a draft, a head
    other than `reviewed_sha`, an MR GitLab won't cleanly merge, or one whose
    head pipeline isn't green; then _release_blocker. Returns (merged, report,
    buttons, bugs): when not merged, report is the *原因* / *下一步* lines and
    buttons the way forward; bugs are the blockers that are the developer's to
    fix, as findings (blocker_findings) a review posts like any other.
    `note_on_block=False` keeps a retry someone just pressed from adding the same
    MR note again.
    """
    retry_merge = blocks.merge_buttons(project_path, iid)
    try:
        mr = gitlab_client.get_mr(base, token, project_path, iid)
        has_ci = gitlab_client.has_ci_config(base, token, project_path, reviewed_sha)
        release = _release_blocker(config, base, token, project_path, mr)
        if release is None:
            mr = sync_release_status(config, base, token, project_path, mr, cleared=True)
        # a clean rerun says nothing about comments from earlier rounds a developer
        # answered and the appeal rejected: those still hold the merge
        open_threads = _open_ai_threads(base, token, project_path, iid)
    except Exception as exc:
        log.exception("auto-merge: get_mr failed")
        return (False, f"*原因*:查 GitLab 合併狀態失敗({type(exc).__name__})\n"
                       f"*下一步*:等一下再{RETRY_MERGE}", retry_merge, [])

    rail = review_common.auto_merge_blocker(mr, reviewed_sha, has_ci)
    # unknown counts as changed: no record says this target was ever reviewed
    retargeted = RETARGETED if reviewed_target(
        read_review_meta(REVIEWS_DIR / str(mr.get("id")))) != mr.get("target_branch") else None
    # our own failed status turns the pipeline red: name the reason behind it instead
    blocker = rail if rail == "new commits since review" else (
        retargeted or release or (f"{OPEN_COMMENTS}{open_threads}" if open_threads else None)
        or rail)
    if blocker:
        log.info("MR !%s clean but not auto-merged: %s", iid, blocker)
        why, next_step = blocker_text(blocker)
        if blocker == "new commits since review":
            buttons = blocks.rerun_buttons(project_path, iid, label="🔁 重審最新 commit")
        elif blocker == TOO_BIG:
            buttons = []
        elif blocker in RERUN_BLOCKERS:
            buttons = blocks.rerun_buttons(project_path, iid, label="🔁 重審") + retry_merge
        elif blocker.startswith(OPEN_COMMENTS):
            buttons = (blocks.check_buttons(project_path, iid)
                       + blocks.waive_buttons(project_path, iid))
        else:
            buttons = retry_merge
        details = blocker_details(base, token, project_path, mr, blocker)
        bugs = blocker_findings(base, token, project_path, mr, blocker)
        if note_on_block and not bugs:
            try:
                gitlab_client.post_note(base, token, project_path, iid,
                    f"🤖 mr-sentinel: AI review 無發現問題,但因「{why}」還沒自動合併,"
                    f"原因與按鈕在 Slack 討論串。")
            except Exception:
                log.exception("auto-merge: note failed (ignored)")
        return (False, f"*原因*:{why}\n" + "".join(f"{line}\n" for line in details)
                       + f"*下一步*:{next_step}", buttons, bugs)

    try:
        gitlab_client.merge_mr(base, token, project_path, iid, sha=reviewed_sha)
    except Exception as exc:
        log.exception("auto-merge: merge failed")
        return (False, f"*原因*:GitLab 拒絕合併({str(exc)[:120]})\n"
                       f"*下一步*:到 GitLab 看 MR 狀態,處理後{RETRY_MERGE}", retry_merge, [])
    log.info("MR !%s auto-merged (AI review clean)", iid)
    return True, "", [], []


def _open_ai_threads(base: str, token: str, project_path: str, iid) -> int:
    me = gitlab_client.get_current_user(base, token)["id"]
    _, counts = review_common.collect_appeals(
        gitlab_client.list_discussions(base, token, project_path, iid), me)
    return review_common.open_findings(counts)


def without_covered(ai: list, gate_findings: list) -> list:
    """Review findings minus those on a line a final gate already reported."""
    covered = {(f["file"], n) for f in gate_findings for n in f.get("hit_lines") or [f.get("line")]}
    return [f for f in ai if (f.get("file"), f.get("line")) not in covered]


def _set_status(config: dict, project_path: str, sha: str, ref: str | None, web_url: str | None,
                state: str, description: str) -> None:
    """Publish the final-gate verdict on the commit; GitLab can then refuse the merge
    ("Pipelines must succeed"). A failed write is logged, never raised: the Slack and
    MR-comment signals still go out, and auto-merge has its own rail."""
    try:
        gitlab_client.set_commit_status(config["gitlab_url"], config["gitlab_token"], project_path,
                                        sha, state, final_gates.STATUS_NAME, description,
                                        web_url or "", ref or "")
    except Exception:
        log.exception("commit status %s for %s@%s not set", state, project_path, sha)


def _clear_ungated_status(base: str, token: str, project_path: str, sha: str,
                          ref: str | None, web_url: str | None) -> bool:
    """Turn green a status of ours left red on an MR the final gates do not apply to
    (a crash before the target was known, or a retarget off a release branch); left
    red, it makes GitLab and auto-merge read a failed pipeline nothing can clear.
    True when it changed the status. Never raises: a status still red stays a blocker."""
    try:
        ours = [s for s in gitlab_client.list_commit_statuses(base, token, project_path, sha)
                if s.get("name") == final_gates.STATUS_NAME]
        if not ours or ours[0].get("status") == "success":
            return False
        gitlab_client.set_commit_status(base, token, project_path, sha, "success",
                                        final_gates.STATUS_NAME, "這個目標分支不跑這項檢查",
                                        web_url or "", ref or "")
        return True
    except Exception:
        log.exception("leftover status on %s@%s not cleared", project_path, sha)
        return False


def _fail_status(config: dict, project_path: str, iid, reason: str) -> None:
    """Best effort: mark the MR's current head failed when the gates could not run.
    An MR the gates do not apply to is left alone: none of its later reviews would
    turn the status green again (pocketms-backend !347 into UAT)."""
    try:
        base, token = config["gitlab_url"], config["gitlab_token"]
        mr = gitlab_client.get_mr(base, token, project_path, iid)
        if not final_gates.applies(mr.get("target_branch"), config.get("review", {}),
                                   _main_branch(base, token, project_path)):
            return
        _set_status(config, project_path, mr["sha"], mr.get("source_branch"), mr.get("web_url"),
                    "failed", f"review 沒跑完,請重審:{reason}"[:255])
    except Exception:
        log.exception("could not mark MR !%s failed", iid)


def _post_gate_findings(config: dict, engine, project_path: str, iid, ctx: dict,
                        findings: list) -> int:
    """Rule hits and guard leaks go up under their own signatures, each marked with
    the head it is about (review_common.gate_head), which _release_blocker counts."""
    base, token, review_cfg = config["gitlab_url"], config["gitlab_token"], config["review"]
    head_sha = ctx["diff_refs"]["head_sha"]
    findings = [{**f, "gate_head": head_sha} for f in findings]
    groups = [
        ([f for f in findings if f.get("gate") == artifact_gate.GATE_NAME],
         build_signature(GATE_LABEL)),
        ([f for f in findings if f.get("gate") == release_guard.GATE_NAME],
         build_signature(engine.label(review_cfg, "lite"))),
    ]
    posted = 0
    for items, signature in groups:
        if items:
            posted += post_comment.post_findings(base, token, project_path, iid, items,
                                                 ctx["diff_refs"], signature=signature)
    return posted


def _round_scope(config: dict, iid, mr_id, last_round: dict | None, mode: str, ctx: dict,
                 local: str | None, discussions: list[dict], me: int
                 ) -> review_rounds.Scope | None:
    """What a later round may post new findings on; None = first-round rules, where
    every finding is posted (logged with the reason)."""
    head, target = ctx["diff_refs"]["head_sha"], ctx.get("target_branch")
    if not last_round:
        log.info("MR !%s: first round (no completed round on record), posting every finding", iid)
        return None
    if last_round.get("target_branch") != target:
        log.info("MR !%s: target changed since the last round (%s -> %s), posting every finding",
                 iid, last_round.get("target_branch"), target)
        return None
    if mode == "deep" and last_round.get("mode") != "deep":
        # a lite round was not the strict one: a deep pass after it (forced, or the
        # confirmation before auto-merge) must not have its findings held back
        log.info("MR !%s: first deep round after a lite one, posting every finding", iid)
        return None
    previous = last_round.get("head_sha")
    changed, why = review_rounds.changed_since(local, previous, head)
    if changed is None:
        log.info("MR !%s: %s, posting every finding as in a first round", iid, why)
        return None
    moved = review_rounds.renames(local, ctx["diff_refs"].get("start_sha") or "", head)
    if moved is None:
        log.info("MR !%s: renames in the MR unknown, posting every finding", iid)
        return None
    since_verdict: dict = {}

    def changed_since(sha: str) -> set | None:
        if sha not in since_verdict:
            since_verdict[sha] = review_rounds.files_changed(local, sha, head)
        return since_verdict[sha]
    try:
        carried = review_rounds.carried_files(discussions, me, head,
                                              _recorded_findings(config, mr_id), changed_since,
                                              moved)
    except Exception:
        # the comments a rerun deleted are only in the history db: without them a
        # re-find could be held back as new, so hold nothing back
        log.exception("MR !%s: history db unreadable, posting every finding", iid)
        return None
    return review_rounds.Scope(previous, changed, frozenset(review_rounds.follow(carried, moved)))


def _recorded_findings(config: dict, mr_id) -> list[dict]:
    conn = history_db.connect(history_db.resolve_path(config))
    try:
        return [dict(r) for r in conn.execute(
            "SELECT file, status, body FROM findings WHERE mr_id = ?", (int(mr_id),))]
    finally:
        conn.close()


SUPPRESSED_LOG = "suppressed_findings.jsonl"


def _hold_back(scope: review_rounds.Scope | None, findings: list) -> tuple[list, list]:
    """(to post, held back); everything is posted under first-round rules."""
    return review_rounds.split(findings, scope) if scope else (findings, [])


def _record_held(work: Path, iid, head_sha: str, scope: review_rounds.Scope | None,
                 held: list) -> None:
    """Held-back findings are logged and appended to SUPPRESSED_LOG, never posted, so
    no score counts them."""
    for f in held:
        log.info("MR !%s: not posted, not on code changed since %s: %s:%s %s", iid,
                 scope.previous[:8], f.get("file"), f.get("line"), f.get("title"))
    if held:
        with open(work / SUPPRESSED_LOG, "a") as out:
            out.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "head_sha": head_sha,
                                  "previous": scope.previous, "findings": held},
                                 ensure_ascii=False) + "\n")


def _main_branch(base: str, token: str, project_path: str) -> str | None:
    """The project's default branch, or None when GitLab cannot say (final_gates.applies
    then gates the MR anyway)."""
    try:
        return gitlab_client.get_project(base, token, project_path).get("default_branch")
    except Exception:
        log.exception("default branch of %s unavailable; gating the MR", project_path)
        return None


def _release_blocker(config: dict, base: str, token: str, project_path: str,
                     mr: dict) -> str | None:
    """Final rail before any auto-merge, including one reached through accepted
    appeals: the marker rule is re-run on the head about to merge, and the release
    review must have run on that exact head and target, finished, with every
    comment it posted for that head closed — fixed, accepted on the developer's
    reply (the developer answers for it), or answered by an admin's override
    (merge_retry). A marker hit is one of those comments; a hit the review did not
    post holds on its own. Anything that cannot be confirmed fails closed."""
    review_cfg = config.get("review", {})
    if not final_gates.applies(mr.get("target_branch"), review_cfg,
                               _main_branch(base, token, project_path)):
        return None
    problem = release_guard.config_problem(review_cfg.get("release_guard", {}))
    if problem:
        return problem
    if read_review_meta(REVIEWS_DIR / str(mr.get("id"))).get("mode") == UNFINISHED_MODE:
        return UNFINISHED                  # failed, partly posted, or being redone
    local = review_common.resolve_local_path(project_path, review_cfg)
    try:
        api = gitlab_client.get_mr_changes(base, token, project_path, mr["iid"]).get("changes") or []
    except Exception:
        log.exception("auto-merge: MR changes for the test-marker rule unavailable")
        api = None
    diff_refs = mr.get("diff_refs") or {}
    changes = artifact_gate.collect(local, diff_refs, mr.get("target_branch") or "", api)
    if changes is None:
        return "test-marker rule could not read the diff"
    exempt = artifact_gate.exempt_test_files(local, diff_refs.get("head_sha", ""),
                                             [c["new_path"] for c in changes if c.get("new_path")])
    me = gitlab_client.get_current_user(base, token)["id"]
    discussions = gitlab_client.list_discussions(base, token, project_path, mr["iid"])
    hits = artifact_gate.scan(changes, review_cfg.get("language", "en"), exempt,
                              artifact_gate.settled_hits(discussions, me,
                                                         build_signature(GATE_LABEL)))
    meta = read_review_meta(REVIEWS_DIR / str(mr.get("id")))
    guard = meta.get("guard")
    # a hit this head's review already posted is a comment like any other (answered
    # below); one the review never posted cannot have been answered, so it holds
    if hits and not (_same_change(guard, mr) and guard.get("ok")
                     and guard.get("leaks", 0) >= len(hits)):
        return f"test-only code in {len(hits)} file(s)"
    if not _same_change(guard, mr):
        return NOT_REVIEWED
    if not guard.get("ok"):
        return TOO_BIG if guard.get("too_big") else UNFINISHED
    # comments posted for this head — by this run or an earlier one — must all be
    # closed, even when this run found nothing: a rerun that stays quiet about an
    # open one does not answer it
    states = [review_common.discussion_status(d, me) for d in discussions
              if review_common.gate_head(d) == mr.get("sha")]
    open_count = sum(state != "closed" for state in states)
    if open_count:
        return f"{OPEN_COMMENTS}{open_count}"
    if len(states) < guard.get("leaks", 0):
        # a comment that never reached GitLab cannot be answered there
        return NOT_REVIEWED
    return None


def reopen_shown_resolved(base: str, token: str, project_path: str, iid,
                          threads: list[dict]) -> bool:
    """Make GitLab show open what is open by our rules (review_common.open_threads):
    a developer's own resolve, or a reject on a thread they had resolved, otherwise
    hides it among the closed ones — and GitLab's unresolved-thread count and its
    "next unresolved thread" button are how people find what is left. Best effort:
    never raises; False when one could not be reopened. Callers hold the MR's lock,
    or a thread an admin override just closed could be reopened."""
    all_open = True
    for thread in threads:
        if not thread["shown_resolved"]:
            continue
        try:
            gitlab_client.unresolve_discussion(base, token, project_path, iid, thread["id"])
        except Exception:
            log.exception("could not reopen %s on !%s", thread["id"], iid)
            all_open = False
    return all_open


def _same_change(record: dict | None, mr: dict) -> bool:
    """A verdict holds for one head into one target: the same head into another
    branch is another diff."""
    return bool(record) and record.get("head_sha") == mr.get("sha") \
        and record.get("target_branch") == mr.get("target_branch")


def sync_release_status(config: dict, base: str, token: str, project_path: str,
                        mr: dict, cleared: bool = False) -> dict:
    """Turn the release status green once _release_blocker has nothing left, so
    GitLab's own merge check agrees; returns the MR as GitLab reports it after.

    Runs _release_blocker itself unless the caller just did (`cleared`). A failed
    status of ours is touched on a gated head with a finished verdict, or on an MR
    the gates do not apply to (a leftover). Never raises: the caller re-checks the
    pipeline anyway, and a red one simply stays a blocker."""
    if not final_gates.applies(mr.get("target_branch"), config.get("review", {}),
                               _main_branch(base, token, project_path)):
        if _clear_ungated_status(base, token, project_path, mr["sha"],
                                 mr.get("source_branch"), mr.get("web_url")):
            mr = _settled(base, token, project_path, mr)
        return mr
    meta = read_review_meta(REVIEWS_DIR / str(mr.get("id")))
    if not _same_change(meta.get("guard"), mr) or meta.get("mode") == UNFINISHED_MODE:
        return mr                 # an unfinished review never turns the status green
    try:
        if not cleared and _release_blocker(config, base, token, project_path, mr) is not None:
            return mr
        ours = [s for s in gitlab_client.list_commit_statuses(base, token, project_path, mr["sha"])
                if s.get("name") == final_gates.STATUS_NAME]
        if not ours or ours[0].get("status") == "success":
            return mr
        gitlab_client.set_commit_status(base, token, project_path, mr["sha"], "success",
                                        final_gates.STATUS_NAME, "review 留言都處理完了",
                                        mr.get("web_url") or "", mr.get("source_branch") or "")
    except Exception:
        log.exception("release status of !%s not synced", mr.get("iid"))
        return mr
    return _settled(base, token, project_path, mr)


def _settled(base: str, token: str, project_path: str, mr: dict) -> dict:
    """The MR once GitLab has recomputed its pipeline from our new status. Never raises."""
    try:
        for _ in range(STATUS_SETTLE_TRIES):
            mr = gitlab_client.get_mr(base, token, project_path, mr["iid"])
            if (mr.get("head_pipeline") or {}).get("status") != "failed":
                break
            time.sleep(STATUS_SETTLE_SECONDS)
    except Exception:
        log.exception("release status of !%s not synced", mr.get("iid"))
    return mr


# GitLab recomputes a pipeline from its statuses asynchronously
STATUS_SETTLE_TRIES = 5
STATUS_SETTLE_SECONDS = 2
NOT_REVIEWED = "latest commit not fully reviewed"
UNFINISHED = "review did not finish"
TOO_BIG = "change too big for the release guard"
OPEN_COMMENTS = "open review comments: "
RETARGETED = "target branch changed since review"
RERUN_BLOCKERS = (NOT_REVIEWED, UNFINISHED, RETARGETED, "test-marker rule could not read the diff")
RETRY_MERGE = f"按「{blocks.MERGE_LABEL}」"
RERUN_HINT = "按「🔁 重審」"


def blocker_text(blocker: str) -> tuple[str, str]:
    """(why, what to do next) for an auto-merge blocker, in words a developer reads.
    The blocker codes stay as they are for logs and tests; unknown ones pass through."""
    if blocker == "new commits since review":
        return "review 之後又推了新的 commit", "按「🔁 重審最新 commit」"
    if blocker == RETARGETED:
        return "review 之後 MR 的目標分支改過(或 review 紀錄沒記目標分支)", RERUN_HINT
    if blocker == "draft MR":
        return "MR 還是草稿(Draft)", f"到 GitLab 取消 Draft,再{RETRY_MERGE}"
    if blocker.startswith("not mergeable"):
        return (f"GitLab 現在不讓合併({blocker[len('not mergeable'):].strip()},"
                f"常見是有衝突,或 GitLab 還在計算)", f"解掉衝突或等一下,再{RETRY_MERGE}")
    if blocker == "pipeline missing":
        return "這個 commit 還沒有 CI 結果", f"等 CI 跑完,再{RETRY_MERGE}"
    if blocker == "pipeline is for an older commit":
        return "CI 結果是舊 commit 的", f"等這個 commit 的 CI 跑完,再{RETRY_MERGE}"
    if blocker.startswith("pipeline "):
        status = blocker[len("pipeline "):]
        if status in ("pending", "running", "created", "waiting_for_resource", "preparing"):
            return f"CI 還在跑({status})", f"等跑完,再{RETRY_MERGE}"
        return (f"CI 沒過({status})",
                f"看上面沒過的項目,修好或重跑成功後{RETRY_MERGE};"
                f"如果申訴已成立(跟這次修改無關),請 admin 到 GitLab 手動合併")
    if blocker == "test-marker rule could not read the diff":
        return "合併前的測試字樣檢查讀不到完整 diff", f"{RERUN_HINT};還是不行請找 admin"
    if blocker.startswith("test-only code in"):
        return (f"合併前檢查發現{blocker[len('test-only code in'):]}有測試字樣"
                f"(例如「測試用」「DO NOT MERGE」)", "拿掉後推新的 commit")
    if blocker == NOT_REVIEWED:
        return "最新的 commit 還沒完整 review 過", RERUN_HINT
    if blocker == UNFINISHED:
        return "上次 review 有一部分沒跑完", RERUN_HINT
    if blocker == TOO_BIG:
        return final_gates.TOO_BIG, "請 admin 人工看過後到 GitLab 手動合併(重審也一樣跑不完)"
    if blocker.startswith(OPEN_COMMENTS):
        return (f"還有 {blocker[len(OPEN_COMMENTS):]} 則 review 留言沒處理完",
                f"照意見改好的 push 上去;不用改的在那則留言底下回覆理由,"
                f"再按「{blocks.CHECK_LABEL}」")
    return blocker, f"處理後{RETRY_MERGE}"


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|section_(?:start|end):\d+:\S+")
TRACE_TAIL_LINES = 40
CONFLICT_STATUSES = ("conflict", "cannot_be_merged")


def failing_step(trace: str) -> str:
    """The end of a job log from its last `$ command` line on, so the error is not
    buried under dependency installs; at most TRACE_TAIL_LINES lines."""
    lines = [line for line in trace.rstrip().splitlines() if line.strip()]
    starts = [i for i, line in enumerate(lines) if line.startswith("$ ")]
    return "\n".join(lines[starts[-1] if starts else 0:][-TRACE_TAIL_LINES:])


def blocker_findings(base: str, token: str, project_path: str, mr: dict,
                     blocker: str) -> list[dict]:
    """The blockers that are the developer's to fix — a failed CI job, a conflict
    with the target — as findings posted and counted like any other. The developer
    can still reply and appeal (the log tail in `evidence` lets the AI weigh a
    reason such as "unrelated old debt"), and an admin can override. Empty for any
    other blocker; never raises."""
    if blocker.startswith("not mergeable") and any(c in blocker for c in CONFLICT_STATUSES):
        return [{"severity": "high", "category": "compatibility", "file": None, "line": None,
                 "title": f"跟目標分支 `{mr.get('target_branch')}` 有衝突,不能合併",
                 "problem": f"這個 MR 跟 `{mr.get('target_branch')}` 有衝突,GitLab 不讓合併。",
                 "impact": "衝突沒解掉之前這個修改上不了線。",
                 "fix": f"把 `{mr.get('target_branch')}` 合進來(或 rebase)解掉衝突後推新的 commit。",
                 "evidence": f"- GitLab merge status:`{blocker[len('not mergeable'):].strip()}`"}]
    if not blocker.startswith("pipeline ") or blocker_text(blocker)[0].startswith("CI 還在跑") \
            or blocker in ("pipeline missing", "pipeline is for an older commit"):
        return []
    try:
        statuses = gitlab_client.list_commit_statuses(base, token, project_path, mr["sha"])
    except Exception:
        log.exception("auto-merge: commit statuses of !%s unavailable", mr.get("iid"))
        return []
    project_url = (mr.get("web_url") or "").split("/-/merge_requests")[0]
    bugs = []
    for s in statuses:
        if s.get("status") not in ("failed", "canceled") or s.get("allow_failure") \
                or s.get("name") == final_gates.STATUS_NAME:
            continue
        url = s.get("target_url") or (f"{project_url}/-/jobs/{s['id']}" if s.get("id") else "")
        evidence = [f"- CI job `{s.get('name')}` {s.get('status')}" + (f":{url}" if url else "")]
        try:
            trace = ANSI_RE.sub("", gitlab_client.get_job_trace(base, token, project_path, s["id"]))
            evidence.append(f"- log 結尾:\n\n```\n{failing_step(trace)}\n```")
        except Exception:
            log.exception("auto-merge: log of job %s unavailable", s.get("id"))
            evidence.append("- 拿不到 job log,請點上面的連結看")
        bugs.append({"severity": "high", "category": "verification", "file": None, "line": None,
                     "title": f"CI 沒過:{s.get('name')} {s.get('status')}",
                     "problem": f"這個 commit 的 CI job `{s.get('name')}` {s.get('status')}。",
                     "impact": "CI 沒過就不能合併。",
                     "fix": "看 job log 修好後推新的 commit;如果錯誤跟這次修改無關"
                            "(例如原本就有的問題),在這則留言回覆說明,再按申訴。",
                     "evidence": "\n".join(evidence)})
    return bugs


def blocker_details(base: str, token: str, project_path: str, mr: dict,
                    blocker: str) -> list[str]:
    """Lines naming each failed CI job behind a red pipeline. Our own release status
    is left out: its reason is the blocker itself. Never raises; a failed lookup
    says so instead."""
    if not blocker.startswith("pipeline ") or blocker in (
            "pipeline missing", "pipeline is for an older commit") \
            or blocker_text(blocker)[0].startswith("CI 還在跑"):
        return []
    lines = []
    try:
        statuses = gitlab_client.list_commit_statuses(base, token, project_path, mr["sha"])
    except Exception as exc:
        log.exception("auto-merge: commit statuses of !%s unavailable", mr.get("iid"))
        statuses = []
        lines.append(f"• 查不到是哪一項沒過({type(exc).__name__})")
    for s in statuses:
        if s.get("status") in ("success", "skipped", "manual", "running", "pending", "created") \
                or s.get("name") == final_gates.STATUS_NAME:
            continue
        lines.append(f"• CI job `{s.get('name')}` {s.get('status')}"
                     + (f":{s['description']}" if s.get("description") else "")
                     + (f" {s['target_url']}" if s.get("target_url") else ""))
    if not any(line.startswith("• CI job") for line in lines):
        pipeline = mr.get("head_pipeline") or mr.get("pipeline") or {}
        lines.append(f"• GitLab 說 CI 沒過,但沒列出是哪一項,請打開 pipeline 看:"
                     f"{pipeline.get('web_url') or mr.get('web_url') or ''}")
    return lines


MERGED_REACTIONS = ("done", "white_check_mark")


def _mark_notification_merged(config: dict, notification_ts: str | None) -> None:
    """React on the MR notification so a merged MR is visible without opening the thread.

    `:done:` is a custom emoji and may not exist in a workspace (reading the emoji
    list needs `emoji:read`, which the app doesn't have), so fall back on any failure.
    """
    slack = config.get("slack", {})
    if not (notification_ts and slack.get("bot_token") and slack.get("channel_id")):
        return
    for name in MERGED_REACTIONS:
        try:
            slack_client.add_reaction(slack["bot_token"], slack["channel_id"], notification_ts, name)
            return
        except Exception:
            log.exception("merged reaction :%s: failed", name)


def _review_with_confirmation(run, mode: str, auto_merge: bool) -> tuple[dict | None, str]:
    """Run the engine at `mode`; when auto-merge is on and a lite pass comes back
    clean, confirm with a deep pass before anything can merge.

    `run(mode)` returns the engine's result dict, or None if the engine failed.
    Returns (result, mode it came from); result is None only if the first pass
    failed. A failed deep confirmation keeps the lite result, which is never
    merge-eligible.
    """
    result = run(mode)
    if result is None or not (auto_merge and mode == "lite"
                              and review_common.is_clean_result(result)):
        return result, mode
    log.info("lite review clean; deep pass to confirm before auto-merge")
    deep = run("deep")
    if deep is None:
        log.error("deep confirmation failed; not auto-merging")
        return result, mode
    return deep, "deep"


def _run_git(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def prepare_worktree(project_path: str, iid, sha: str, wt: Path,
                     review_cfg: dict) -> tuple[str | None, str | None]:
    """Fetch the MR ref into the user's clone and check `sha` out into a
    throwaway worktree. Returns (local clone, None) or (local, failure) where
    failure is "no_clone" / "fetch" / "worktree". Shared with appeal.py."""
    local = review_common.resolve_local_path(project_path, review_cfg)
    if not local or not Path(local).exists():
        log.error("local clone not found for %s", project_path)
        return local, "no_clone"
    fetch = _run_git(["git", "-C", local, "fetch", "-q", "origin",
                      f"+refs/merge-requests/{iid}/head:refs/mr-sentinel/{iid}"])
    if fetch.returncode != 0:
        log.error("git fetch failed: %s", fetch.stderr)
        return local, "fetch"
    _run_git(["git", "-C", local, "worktree", "remove", "--force", str(wt)])  # clear leftovers
    add = _run_git(["git", "-C", local, "worktree", "add", "--detach", "-q", str(wt), sha])
    if add.returncode != 0:
        log.error("worktree add failed: %s", add.stderr)
        return local, "worktree"
    return local, None


def _remove_worktree(local: str, wt: Path) -> None:
    """Cleanup runs after the completion message, so a git timeout here must not
    turn a finished review into a crash (main() would redo it)."""
    try:
        _run_git(["git", "-C", local, "worktree", "remove", "--force", str(wt)])
    except Exception:
        log.exception("worktree cleanup failed: %s", wt)


REVIEW_META = "review_meta.json"


# meta mode of a review that did not finish, or whose findings did not all reach
# GitLab: nothing may merge on it (merge_retry / appeal want "deep")
UNFINISHED_MODE = "unfinished"


def write_review_meta(work: Path, mode: str, head_sha: str, findings: int,
                      guard: dict | None = None, target_branch: str | None = None,
                      last_round: dict | None = None) -> None:
    """What the last review actually covered. appeal.py reads it: merging after
    accepted appeals must keep the same rails as a clean review (deep, and the
    reviewed sha — never code pushed after the review). `guard` is the release
    guard's verdict (final_gates.Outcome.record, plus `waived_by` once an admin
    signs it off in merge_retry) that _release_blocker requires. `last_round` is
    the last review that finished with every comment posted ({head_sha,
    target_branch}): later rounds post new findings only on code changed since."""
    (work / REVIEW_META).write_text(json.dumps(
        {"mode": mode, "head_sha": head_sha, "findings": findings, "guard": guard,
         "target_branch": target_branch, "last_round": last_round}, indent=1))


def reviewed_target(meta: dict) -> str | None:
    """The target branch the last review covered; metas from before it was recorded
    fall back to the release guard's record (gated MRs only), else None."""
    return meta.get("target_branch") or (meta.get("guard") or {}).get("target_branch")


def void_review_meta(work: Path) -> None:
    """A review is being redone: until it finishes, the last verdict stands for
    nothing — its comments may already be deleted, and a merge retry must not
    read it as a passed review."""
    if (work / REVIEW_META).exists():
        save_review_meta(work, {**read_review_meta(work), "mode": UNFINISHED_MODE})


def save_review_meta(work: Path, meta: dict) -> None:
    """Write back a meta from read_review_meta after changing some of its fields."""
    (work / REVIEW_META).write_text(json.dumps(meta, indent=1))


def read_review_meta(work: Path) -> dict:
    try:
        meta = json.loads((work / REVIEW_META).read_text())
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def spawn_detached(project_path: str, iid, mr_id, mode: str = "auto", attempt: int = 0) -> None:
    """Launch one review in its own session.

    Shared by the poller (must not block its 60s loop) and the Slack listener
    (must answer a `rerun` within its 15s tick), so neither ever waits on a
    multi-minute model run.
    """
    REVIEWS_DIR.mkdir(parents=True, exist_ok=True)
    # Popen dups the fd for the child, so the parent's copy can be closed right
    # away instead of leaking for the life of the caller
    with open(REVIEWS_DIR / f"{mr_id}.spawn.log", "a") as spawn_log:
        subprocess.Popen(
            [sys.executable, str(SCRIPT_DIR / "reviewer.py"),
             "--project", project_path, "--iid", str(iid), "--mr-id", str(mr_id),
             "--mode", mode, "--attempt", str(attempt)],
            stdout=spawn_log, stderr=subprocess.STDOUT,
            start_new_session=True, cwd=str(SCRIPT_DIR),
        )


def run_review(project_path: str, iid, mr_id, config: dict, state: dict, dry_run: bool,
               force_mode: str = "auto") -> int:
    base = config["gitlab_url"]
    token = config["gitlab_token"]
    review_cfg = config["review"]
    language = review_cfg["language"]
    work = REVIEWS_DIR / str(mr_id)
    work.mkdir(parents=True, exist_ok=True)

    # every Slack message about this MR replies in the original notification's
    # thread; None (webhook mode, or an MR seen before ts tracking) -> top-level
    thread_ts = review_common.slack_ts_for(state, mr_id)

    # 1. idempotency: our own :eyes: on the MR means it was already claimed
    me = gitlab_client.get_current_user(base, token)
    emojis = gitlab_client.get_award_emojis(base, token, project_path, iid)
    if review_common.has_own_award_emoji(emojis, me["id"]):
        log.info("MR !%s already has our :eyes:, skipping", iid)
        return 0

    # 2. fetch context (also yields head_sha / web_url)
    ctx = fetch_mr.build_context(base, token, project_path, iid)
    head_sha = ctx["diff_refs"]["head_sha"]

    last_round = read_review_meta(work).get("last_round")

    # 3. claim: :eyes: on the MR + optional Slack reaction on the notification
    if not dry_run:
        void_review_meta(work)
        gitlab_client.add_award_emoji(base, token, project_path, iid, "eyes")
        slack = config.get("slack", {})
        if thread_ts and slack.get("bot_token") and slack.get("channel_id"):
            try:
                slack_client.add_reaction(slack["bot_token"], slack["channel_id"], thread_ts, "eyes")
            except Exception:
                log.exception("Slack reaction failed (ignored)")

    # 4. size guard sets the review depth: small -> "lite" (1 gate), large ->
    #    "deep" (3 gates). No MR is dropped; a giant MR that can't finish in time
    #    falls through to the "review did not finish" warning below.
    mode, reason = review_common.plan_review(
        ctx["stats"]["files"], ctx["stats"]["lines"], review_cfg)
    if force_mode in ("lite", "deep"):
        # a human asked for this depth from Slack; the size guard is advisory then
        log.info("MR !%s: %s review (forced, size guard said %s)", iid, force_mode, mode)
        mode = force_mode
    elif mode == "deep":
        log.info("MR !%s large (%s): deep 3-gate review", iid, reason)
    else:
        log.info("MR !%s: lite single-pass review", iid)

    # 5. local clone + fetch MR ref + disposable worktree
    wt = work / "wt"
    ref, web_url = ctx.get("source_branch"), ctx.get("web_url")
    # the final gates guard what is about to be released: MRs into a main branch only
    gated = final_gates.applies(ctx.get("target_branch"), review_cfg,
                                _main_branch(base, token, project_path))
    if gated and not dry_run:
        _set_status(config, project_path, head_sha, ref, web_url, "pending", "review 進行中")
    elif not dry_run:
        _clear_ungated_status(base, token, project_path, head_sha, ref, web_url)
    local, failure = prepare_worktree(project_path, iid, head_sha, wt, review_cfg)
    diff_incomplete = False
    if not failure:
        # GitLab drops the diff of collapsed files; review what the MR really changed
        filled = fetch_mr.fill_missing_diffs(ctx, local)
        if filled is None:
            # no review of an MR it cannot see whole, but the gates read the clone
            # themselves and must still run (they are the last check before release)
            log.error("MR !%s: empty API diffs the clone cannot fill", iid)
            diff_incomplete = True
        elif filled:
            log.info("MR !%s: %d empty API diff(s) filled from the clone: %s", iid,
                     len(filled), ", ".join(filled))
            if force_mode not in ("lite", "deep"):
                replanned, why = review_common.plan_review(
                    ctx["stats"]["files"], ctx["stats"]["lines"], review_cfg)
                if replanned != mode:
                    log.info("MR !%s: %s review after filling diffs (%s)", iid, replanned, why)
                    mode = replanned
    if failure:
        if not dry_run:
            reason = {"no_clone": f"local clone not found for {project_path}",
                      "fetch": "git fetch failed",
                      "worktree": "worktree setup failed"}[failure]
            # the MR is already claimed (:eyes:) and will never be retried;
            # every failure branch must produce a human-visible signal
            if gated:
                _set_status(config, project_path, head_sha, ref, web_url, "failed",
                            f"review 沒跑完,請重審:{reason}")
            _slack_say(config, f":warning: `{project_path}` MR !{iid}: review 沒跑完({reason})"
                               f" — 按「🔁 再試一次」\n{web_url}", thread_ts,
                       blocks.rerun_buttons(project_path, iid, label="🔁 再試一次"))
        return 1

    try:
        # 6. hand off to the AI engine (file-based contract)
        ctx_path = work / "mr_context.json"
        out_path = work / "final_findings.json"
        # a rerun keeps the threads someone answered: never raise one of those again,
        # and decide on a deep confirmation from what is actually new
        answered = gitlab_client.list_discussions(base, token, project_path, iid)
        settled = review_common.already_raised(answered, me["id"])
        version = review_common.mr_version({"sha": head_sha,
                                            "target_branch": ctx.get("target_branch")})
        fetch_mr.write_context(ctx_path, {**ctx, "already_raised": settled})
        if out_path.exists():
            out_path.unlink()

        engine = engines.get_engine(review_cfg["engine"])
        if dry_run:
            print("--- dry-run ---")
            print("work dir :", work)
            print("engine   :", review_cfg["engine"], f"({engine.label(review_cfg, mode)})")
            print("mode     :", mode)
            print("worktree :", wt)
            print("stats    :", ctx["stats"])
            if diff_incomplete:
                print("diff     : incomplete — GitLab dropped diffs the clone cannot fill")
                return 1
            return 0

        scopes: dict = {}

        def scope_for(m: str) -> review_rounds.Scope | None:
            if m not in scopes:
                scopes[m] = _round_scope(config, iid, mr_id, last_round, m, ctx, local,
                                         answered, me["id"])
            return scopes[m]

        held_by_mode: dict = {}

        def run(m: str) -> dict | None:
            if out_path.exists():
                out_path.unlink()
            rc = engine.run_review(work, ctx_path, out_path, wt, review_cfg, m)
            if rc != 0:
                log.error("engine failed for MR !%s (%s, rc=%s)", iid, m, rc)
                return None
            found = json.loads(out_path.read_text())
            if not (isinstance(found, dict) and isinstance(found.get("findings"), list)):
                # never "no findings": that would read as a clean review and could merge
                log.error("engine output for MR !%s (%s) has no findings list", iid, m)
                return None
            found["findings"] = review_common.not_yet_raised(found["findings"], answered, me["id"],
                                                             version=version)
            # held back before the lite pass is judged clean, so a lite pass with only
            # held-back findings still gets its deep confirmation
            found["findings"], held_by_mode[m] = _hold_back(scope_for(m), found["findings"])
            return found

        auto_merge = bool(review_cfg.get("auto_merge_on_clean"))
        result, mode = ((None, mode) if diff_incomplete
                        else _review_with_confirmation(run, mode, auto_merge))

        # 6b. the final gates run whatever the review said: they are the last check
        #     before release, so a failed review must not skip them
        # the gate re-reads the whole MR every time (nothing chains, nothing is missed),
        # but what was settled with the developer stays settled unless that code changed
        outcome = (final_gates.run(engine, work, {**ctx, "already_raised": settled}, local, wt,
                                   review_cfg,
                                   rule_settled=artifact_gate.settled_hits(
                                       answered, me["id"], build_signature(GATE_LABEL)))
                   if gated
                   else final_gates.NOT_APPLICABLE)
        # a later round posts new findings only on code changed since the last one.
        # Rule hits are exempt: a hit never posted holds the merge on its own
        # (_release_blocker), and a rule finds nothing new on unchanged code anyway
        scope = scope_for(mode)
        this_round = {"head_sha": head_sha, "target_branch": ctx.get("target_branch"),
                      "mode": mode}
        held = []
        if outcome.guard:
            guard_kept, held = _hold_back(scope, outcome.guard)
            outcome = dataclasses.replace(outcome, guard=guard_kept)
        if result is not None:
            result["findings"], also_held = _hold_back(scope, result["findings"])
            held += held_by_mode.get(mode, []) + also_held
        _record_held(work, iid, head_sha, scope, held)
        gate_findings = review_common.not_yet_raised(outcome.findings, answered, me["id"],
                                                     head=head_sha, version=version)
        # an ungated review leaves no verdict: if the MR is retargeted to a main
        # branch later, _release_blocker must not read "not applicable" as "passed"
        guard_record = outcome.record(head_sha, ctx.get("target_branch")) if gated else None
        # an unfinished review is never green, not even between two status writes:
        # GitLab can merge on a passing pipeline in that gap
        if gated and result is not None:
            _set_status(config, project_path, head_sha, ref, web_url, *final_gates.status(outcome))
        if result is None:
            posted = _post_gate_findings(config, engine, project_path, iid, ctx, gate_findings)
            write_review_meta(work, UNFINISHED_MODE, head_sha, len(gate_findings), guard_record,
                              ctx.get("target_branch"), last_round)
            if gated:
                # a clean gate does not make an unfinished review a passed one
                _set_status(config, project_path, head_sha, ref, web_url, "failed",
                            "review 沒跑完,請重審")
            _slack_say(config, f":warning: `{project_path}` MR !{iid}: review 沒跑完"
                               + ("(GitLab 回的 diff 不完整,clone 也補不出來)"
                                  if diff_incomplete else "")
                               + " — 按「🔁 再試一次」"
                               + (f";已經發出的 {posted} 則留言如果不用改,回覆理由後按"
                                  f"「{blocks.CHECK_LABEL}」" if posted else "")
                               + f"\n{web_url}", thread_ts,
                       blocks.rerun_buttons(project_path, iid, label="🔁 再試一次")
                       + (blocks.check_buttons(project_path, iid) if posted else []))
            return 1

        # 7. post comments (scripts post; the AI never does)
        ai_findings = without_covered(result.get("findings", []), outcome.findings)
        findings = gate_findings + ai_findings
        result["findings"] = findings
        posted = _post_gate_findings(config, engine, project_path, iid, ctx, gate_findings)
        posted += post_comment.post_findings(
            base, token, project_path, iid, ai_findings, ctx["diff_refs"],
            signature=build_signature(engine.label(review_cfg, mode)))

        # 8. auto-merge on a clean deep review (opt-in; hard-railed). A failed CI job or
        #    a conflict comes back as findings and is posted like any other, before the
        #    history sync so it counts. try_auto_merge never raises, and a crash around
        #    it is caught: it must not read as a failed review, which main() would
        #    answer by deleting the comments and reviewing again.
        # the merge check reads this review's verdict from the meta (_release_blocker)
        # a finding that never reached GitLab cannot hold the merge as a comment
        # only a round that finished with every comment posted is one later rounds build on
        round_done = posted == len(findings) and outcome.ok
        write_review_meta(work, mode if posted == len(findings) else UNFINISHED_MODE, head_sha,
                          len(findings), guard_record, ctx.get("target_branch"),
                          this_round if round_done else last_round)
        if gated:
            # the status final_gates just set knows only this run's findings: comments
            # posted for this head earlier (answered, or still open) decide it — an
            # open one turns it red again, since a quiet rerun does not answer it
            try:
                mr_now = gitlab_client.get_mr(base, token, project_path, iid)
                blocker = _release_blocker(config, base, token, project_path, mr_now)
                if blocker:
                    # anything still holding it — an open comment, a check that could
                    # not complete — keeps the status red, whatever this run found
                    _set_status(config, project_path, head_sha, ref, web_url, "failed",
                                blocker_text(blocker)[0])
                else:
                    sync_release_status(config, base, token, project_path, mr_now, cleared=True)
            except Exception:
                # unknown is not passed: keep the gate closed until a rerun can tell
                log.exception("release status re-check for MR !%s failed", iid)
                _set_status(config, project_path, head_sha, ref, web_url, "failed",
                            "review 留言狀態查不到,請重審")
        merged, merge_report, merge_buttons = False, None, []
        try:
            if auto_merge and outcome.passed and review_common.auto_merge_eligible(mode, result):
                merged, merge_report, merge_buttons, bugs = try_auto_merge(
                    config, base, token, project_path, iid, reviewed_sha=head_sha)
                if bugs:
                    merge_report, merge_buttons = None, []
                    findings += bugs
                    posted += post_comment.post_findings(
                        base, token, project_path, iid, bugs, ctx["diff_refs"],
                        signature=build_signature(MERGE_CHECK_LABEL))
                    round_done = round_done and posted == len(findings)
                    write_review_meta(work, mode if posted == len(findings) else UNFINISHED_MODE,
                                      head_sha, len(findings), guard_record,
                                      ctx.get("target_branch"),
                                      this_round if round_done else last_round)
                    if gated and posted < len(findings):
                        # the status was rechecked before these were posted
                        _set_status(config, project_path, head_sha, ref, web_url, "failed",
                                    "review 留言沒有全部發出,請重審")
        except Exception:
            log.exception("auto-merge step of MR !%s crashed", iid)

        # into the db -> blame -> follow-ups -> every score -> change log (never raises)
        history_sync.sync_mr(config, project_path, iid,
                             trigger=f"review 完成 {project_path.rsplit('/', 1)[-1]}!{iid}"
                                     f"({len(findings)} 則)")
        # the scorecard: 1-5 per category for this MR, from the same context (never raises)
        history_rate.rate_mr(config, project_path, iid, ctx=ctx)

        # 9. completion message
        # a check that did not finish, or a comment GitLab refused, needs a plain rerun:
        # 重新檢查 only re-reviews once the code changed
        incomplete = (not outcome.ok and not outcome.too_big) or posted < len(findings)
        buttons = (blocks.rerun_buttons(project_path, iid, label="🔁 重審")
                   if incomplete or not (posted or outcome.too_big) else [])
        if posted:
            buttons += blocks.check_buttons(project_path, iid) + blocks.waive_buttons(project_path, iid)
        text = completion_text(project_path, iid, web_url, findings, posted, language, mode)
        if outcome.too_big:
            text += (f"\n:warning: {final_gates.TOO_BIG}"
                     f"(重審也一樣跑不完,請 admin 人工看過後到 GitLab 手動合併)")
        elif not outcome.ok:
            text += "\n:warning: 有一部分檢查沒跑完,按「🔁 重審」再跑一次"
        if posted < len(findings):
            text += (f"\n:warning: {len(findings) - posted} 則留言沒發成功"
                     f"(GitLab 回錯誤),可以按重審補上")
        if merged:
            text += "\n:white_check_mark: *已自動合併*"
        elif merge_report:
            text += f"\n:warning: *還沒自動合併*\n{merge_report}"
            buttons = blocks.merged_buttons(merge_buttons, buttons)
        _slack_say_verdict(config, text, findings, thread_ts, buttons)
        if merged:
            _mark_notification_merged(config, thread_ts)
        log.info("MR !%s reviewed: %s comment(s) posted", iid, posted)
        return 0
    finally:
        _remove_worktree(local, wt)


AUTO_RETRY_LIMIT = 1


def reset_for_rerun(config: dict, project_path: str, iid, mr_id=None) -> bool:
    """Give a claimed MR back to the reviewer: drop our :eyes: and our unanswered
    comments (a rerun would otherwise stack a second round on the first).

    Same steps as slack_bot's rerun, minus Slack. Comments are deleted only once the
    history db has them. Without that record nothing is touched and False comes
    back: keeping the comments but rerunning would post a second round on top.
    """
    base, token = config["gitlab_url"], config["gitlab_token"]
    me = gitlab_client.get_current_user(base, token)["id"]
    # the review may have written its verdict before it crashed: void it before its
    # comments go, or a merge retry slipping in could merge on it
    if mr_id is not None:
        void_review_meta(REVIEWS_DIR / str(mr_id))
    if not history_sync.sync_mr(config, project_path, iid,
                                trigger=f"自動重試前紀錄 {project_path.rsplit('/', 1)[-1]}!{iid}"):
        return False
    for emoji in gitlab_client.get_award_emojis(base, token, project_path, iid):
        if emoji.get("name") == "eyes" and (emoji.get("user") or {}).get("id") == me:
            gitlab_client.delete_award_emoji(base, token, project_path, iid, emoji["id"])
    discussions = gitlab_client.list_discussions(base, token, project_path, iid)
    for note_id in review_common.deletable_ai_notes(discussions, me):
        gitlab_client.delete_note(base, token, project_path, iid, note_id)
    return True


def _retry_automatically(config: dict, state: dict, project_path: str, iid, mr_id,
                         attempt: int, exc: Exception, mode: str = "auto") -> bool:
    """One more try for a crash, so a transient GitLab/network error does not wait
    for a human. Returns False when out of attempts or the reset itself failed;
    the caller then reports the crash with a manual retry button."""
    if attempt >= AUTO_RETRY_LIMIT:
        return False
    try:
        if not reset_for_rerun(config, project_path, iid, mr_id):
            log.error("automatic retry of MR !%s skipped: review history could not be written", iid)
            return False
        spawn_detached(project_path, iid, mr_id, mode, attempt=attempt + 1)
    except Exception:
        log.exception("automatic retry of MR !%s could not start", iid)
        return False
    _slack_say(config, f":repeat: {project_path} MR !{iid} review 中途失敗 "
                       f"({type(exc).__name__}: {str(exc)[:120]}),自動重試中",
               review_common.slack_ts_for(state, mr_id))
    return True


SPAWN_LOCK_WAIT = 10
RETRY_LOCK_WAIT = 60


def take_lock(lock_file, wait: float = 0) -> bool:
    """Take the per-MR lock, polling for up to `wait` seconds.

    A review is spawned while its spawner (the Slack rerun, or a crashed review's
    automatic retry) still holds the lock around its reset, so the child waits for
    that to end instead of mistaking the spawner for a review already running."""
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)


def _report_crash(config: dict, state: dict, project_path: str, iid, mr_id, exc: Exception) -> None:
    _slack_say(config, f":boom: {project_path} MR !{iid} review 中途失敗 "
                       f"({type(exc).__name__}: {str(exc)[:120]}),已完成的部分保留在 GitLab;"
                       f"可以按重審再試",
               review_common.slack_ts_for(state, mr_id),
               blocks.rerun_buttons(project_path, iid, label="🔁 再試一次"))


def main() -> int:
    ap = argparse.ArgumentParser(description="mr-sentinel single-MR reviewer")
    ap.add_argument("--project", required=True, help="project path (group/name)")
    ap.add_argument("--iid", required=True)
    ap.add_argument("--mr-id", required=True)
    ap.add_argument("--mode", choices=("auto", "lite", "deep"), default="auto",
                    help="force review depth (default: pick by MR size)")
    ap.add_argument("--attempt", type=lambda v: max(int(v), 0), default=0,
                    help="automatic retries already spent on this MR (set by the reviewer itself)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    REVIEWS_DIR.mkdir(exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(SCRIPT_DIR / "reviewer.log", maxBytes=1_000_000,
                            backupCount=2, encoding="utf-8")
    ]
    if sys.stderr.isatty():
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)

    try:
        config = load_config()
    except (Exception, SystemExit):
        # without a usable config there is no Slack token either; reviewer.log is the only trace
        log.exception("config unusable, review of MR !%s not started", args.iid)
        return 1
    try:
        state = load_state() or {}
    except (OSError, ValueError):
        # only costs us the Slack thread; the crash warning below must still reach someone
        log.exception("state.json unreadable; replying top-level")
        state = {}

    lock_path = REVIEWS_DIR / f".lock-{args.mr_id}"
    with open(lock_path, "w") as lock_file:
        if not take_lock(lock_file, RETRY_LOCK_WAIT if args.attempt > 0 else SPAWN_LOCK_WAIT):
            log.info("review for MR !%s already running, skipping", args.iid)
            return 0
        return run_locked(args.project, args.iid, args.mr_id, config, state, args.mode,
                          args.attempt, args.dry_run)


def run_locked(project_path: str, iid, mr_id, config: dict, state: dict, mode: str = "auto",
               attempt: int = 0, dry_run: bool = False) -> int:
    """One review; the caller holds the per-MR lock. A crash is reported, never raised."""
    try:
        return run_review(project_path, iid, mr_id, config, state, dry_run, force_mode=mode)
    except Exception as exc:
        # the MR may already carry our :eyes: (claimed = never retried by the
        # poller), so a log-only failure would leave it silently unreviewed
        log.exception("review of MR !%s failed", iid)
        if dry_run:
            return 1
        # reset + spawn stay under the lock; a Slack rerun refuses while it is held
        _fail_status(config, project_path, iid, f"{type(exc).__name__}")
        if not _retry_automatically(config, state, project_path, iid, mr_id, attempt, exc, mode):
            _report_crash(config, state, project_path, iid, mr_id, exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
