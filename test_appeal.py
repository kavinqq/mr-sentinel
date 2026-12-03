"""Tests for appeal.py: verdicts go back to GitLab threads, merge keeps its rails.

GitLab, Slack, git and the engine are all mocked; runs offline.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import appeal
import review_common as rc

ME, DEV = 42, 7
AI = "🟠 [Medium] x\n\n— 🤖 mr-sentinel AI review (m)"


def note(author, body, **extra):
    return {"author": {"id": author, "name": f"u{author}"}, "body": body, **extra}


def config(**review):
    return {"gitlab_url": "https://gl", "gitlab_token": "t",
            "slack": {"bot_token": "xoxb", "channel_id": "C1"},
            "review": {"engine": "claude", "language": "zh-TW",
                       "review_timeout_seconds": 900, "project_map": {"g/app": "/local"},
                       "claude": {"model": "opus"}, **review}}


CLEAN = {"findings": []}


class Harness:
    """Runs appeal.run_appeal with a scripted engine verdict and a GitLab whose
    discussions reflect the replies posted during the run."""

    def __init__(self, discussions, verdicts, engine_rc=0, meta=None, during_run=None,
                 resolve_error=None, deep=CLEAN, deep_rc=0, ctx_head="head2", review_after=False,
                 fill=(), **review):
        self.review_after = review_after
        self.discussions = discussions
        self.during_run = during_run          # mutate GitLab while the "model" runs
        self.resolve_error = resolve_error
        self.verdicts = verdicts
        self.engine_rc = engine_rc
        self.meta = meta
        self.deep = deep
        self.deep_rc = deep_rc
        self.ctx_head = ctx_head
        self.fill = fill              # fill_missing_diffs' answer; None = cannot fill
        self.fill_calls = []
        self.deep_modes = []
        self.cfg = config(**review)
        self.replies, self.resolved, self.said = [], [], []

    def reply(self, base, token, project, iid, did, body):
        self.replies.append((did, body))
        for d in self.discussions:
            if d["id"] == did:
                d["notes"].append(note(ME, body))

    def resolve(self, base, token, project, iid, did):
        if self.resolve_error:
            raise self.resolve_error
        self.resolved.append(did)
        for d in self.discussions:
            if d["id"] == did:
                for n in d["notes"]:
                    if n.get("resolvable"):
                        n.update(resolved=True, resolved_by={"id": ME})

    def run_engine(self, work, ctx_path, out_path, wt, cfg):
        self.ctx = json.loads(ctx_path.read_text())
        if self.during_run:
            self.during_run(self.discussions)
        if self.engine_rc == 0:
            out_path.write_text(json.dumps({"verdicts": self.verdicts}))
        return self.engine_rc

    def run_deep(self, work, ctx_path, out_path, wt, cfg, mode):
        self.deep_modes.append(mode)
        if self.deep_rc == 0:
            out_path.write_text(json.dumps(self.deep))
        return self.deep_rc

    def run(self):
        with tempfile.TemporaryDirectory() as d:
            reviews = Path(d)
            if self.meta:
                (reviews / "100").mkdir()
                (reviews / "100" / "review_meta.json").write_text(json.dumps(self.meta))
            gl = appeal.gitlab_client
            engine = mock.Mock(run_appeal=self.run_engine, run_review=self.run_deep)
            with mock.patch.object(appeal, "REVIEWS_DIR", reviews), \
                 mock.patch.object(gl, "get_current_user", return_value={"id": ME}), \
                 mock.patch.object(gl, "list_discussions",
                                   side_effect=lambda *a: json.loads(json.dumps(self.discussions))), \
                 mock.patch.object(gl, "get_mr", return_value={"sha": "head2", "web_url": "u"}), \
                 mock.patch.object(gl, "reply_discussion", side_effect=self.reply), \
                 mock.patch.object(gl, "resolve_discussion", side_effect=self.resolve), \
                 mock.patch.object(appeal.reviewer, "prepare_worktree", return_value=("/local", None)), \
                 mock.patch.object(appeal.reviewer, "_run_git"), \
                 mock.patch.object(appeal.reviewer, "_slack_say",
                                   side_effect=lambda cfg, text, ts, b=None: self.said.append((text, b))), \
                 mock.patch.object(appeal.reviewer, "try_auto_merge",
                                   return_value=getattr(self, "merge_result",
                                                        (True, "", [], []))) as self.merge, \
                 mock.patch.object(appeal.reviewer, "_mark_notification_merged"), \
                 mock.patch.object(appeal.reviewer, "sync_release_status") as self.sync, \
                 mock.patch.object(appeal.history_sync, "sync_mr") as self.history, \
                 mock.patch.object(appeal.fetch_mr, "build_context", return_value={
                     "diff_refs": {"head_sha": self.ctx_head}}), \
                 mock.patch.object(appeal.fetch_mr, "fill_missing_diffs",
                                   side_effect=lambda ctx, local: self.fill_calls.append(local)
                                   or (None if self.fill is None else list(self.fill))), \
                 mock.patch.object(appeal.fetch_mr, "write_context",
                                   side_effect=lambda path, ctx: setattr(self, "written_ctx", ctx)), \
                 mock.patch.object(appeal.engines, "get_engine", return_value=engine):
                self.rc = appeal.run_appeal("g/app", "5", "100", self.cfg, {},
                                            review_after=self.review_after)
                meta_path = reviews / "100" / "review_meta.json"
                self.meta_after = json.loads(meta_path.read_text()) if meta_path.exists() else None
        return self


def disputed(did, *extra):
    return {"id": did, "notes": [note(ME, AI, position={"new_path": "a.py", "new_line": 3}),
                                 note(DEV, "這是刻意的"), *extra]}


class TestRunAppeal(unittest.TestCase):
    def test_accept_replies_resolves_and_reports(self):
        h = Harness([disputed("d1"), disputed("d2")],
                    [{"id": "d1", "verdict": "accept", "reason": "上游已驗證"},
                     {"id": "d2", "verdict": "reject", "reason": "a.py:3 仍會 None"}]).run()
        self.assertEqual(h.rc, 0)
        self.assertEqual([d for d, _ in h.replies], ["d1", "d2"])
        self.assertIn(rc.APPEAL_ACCEPT, h.replies[0][1])
        self.assertIn(rc.APPEAL_REJECT, h.replies[1][1])
        self.assertEqual(h.resolved, ["d1"])                  # rejected thread stays open
        summary, buttons = h.said[-1]
        self.assertIn("理由成立 1", summary)
        self.assertTrue(buttons)                              # still open -> can press again
        h.merge.assert_not_called()
        self.assertEqual([a["id"] for a in h.ctx["appeals"]], ["d1", "d2"])
        self.assertIn("申訴", h.history.call_args.kwargs["trigger"])   # re-scored after verdicts

    def test_before_a_rerun_it_only_judges_and_leaves_reporting_and_merging_to_the_review(self):
        h = Harness([disputed("d1"), disputed("d2")],
                    [{"id": "d1", "verdict": "accept", "reason": "ok"},
                     {"id": "d2", "verdict": "reject", "reason": "no"}],
                    auto_merge_on_clean=True, meta={"mode": "deep", "head_sha": "h1"},
                    review_after=True).run()
        self.assertEqual((h.rc, h.resolved), (0, ["d1"]))
        h.merge.assert_not_called()
        h.sync.assert_not_called()
        (text, buttons), = h.said
        self.assertIn("成立 1、不成立 1", text)
        self.assertIn("接著重審", text)
        self.assertIsNone(buttons)                    # the review that follows brings its own

    def test_before_a_rerun_with_nothing_to_judge_it_stays_quiet(self):
        h = Harness([{"id": "d1", "notes": [note(ME, AI)]}], [], review_after=True).run()
        self.assertEqual(h.said, [])

    def test_nothing_to_judge_skips_the_engine(self):
        h = Harness([{"id": "d1", "notes": [note(ME, AI)]}], []).run()
        self.assertEqual(h.replies, [])
        self.assertIn("沒有新的開發者回覆", h.said[-1][0])

    def test_engine_failure_posts_nothing_on_gitlab(self):
        h = Harness([disputed("d1")], [], engine_rc=1).run()
        self.assertEqual(h.rc, 1)
        self.assertEqual(h.replies, [])
        self.assertIn("沒跑完", h.said[-1][0])

    def test_unjudged_thread_stays_open(self):
        """A model that skips an id must not silently close that thread."""
        h = Harness([disputed("d1"), disputed("d2")],
                    [{"id": "d1", "verdict": "accept", "reason": "ok"}],
                    auto_merge_on_clean=True, meta={"mode": "deep", "head_sha": "h1"}).run()
        self.assertEqual([d for d, _ in h.replies], ["d1"])
        h.merge.assert_not_called()

    def test_all_accepted_after_deep_review_merges_at_the_reviewed_sha(self):
        h = Harness([disputed("d1")], [{"id": "d1", "verdict": "accept", "reason": "ok"}],
                    auto_merge_on_clean=True, meta={"mode": "deep", "head_sha": "h1"}).run()
        h.merge.assert_called_once()
        # the sha the review covered — not the current head (head2), which may be unreviewed
        self.assertEqual(h.merge.call_args.kwargs["reviewed_sha"], "h1")
        self.assertIsNone(h.said[-1][1])                      # nothing open -> no buttons

    ACCEPT = [{"id": "d1", "verdict": "accept", "fixed": False, "reason": "ok"}]
    LITE = {"mode": "lite", "head_sha": "h1"}

    def test_all_accepted_after_lite_review_merges_only_once_a_deep_pass_is_clean(self):
        h = Harness([disputed("d1")], self.ACCEPT, auto_merge_on_clean=True, meta=self.LITE).run()
        self.assertEqual(h.deep_modes, ["deep"])
        h.merge.assert_called_once()
        # the deep pass covered the head it was run on, and that is what may merge
        self.assertEqual(h.merge.call_args.kwargs["reviewed_sha"], "head2")
        # so a later 🔀 retry knows this head passed a deep review; the guard is kept
        self.assertEqual((h.meta_after["mode"], h.meta_after["head_sha"]), ("deep", "head2"))

    def test_deep_pass_keeps_the_guard_record(self):
        guard = {"head_sha": "head2", "target_branch": "dev", "ok": True, "leaks": 1, "sure": 0}
        h = Harness([disputed("d1")], self.ACCEPT, auto_merge_on_clean=True,
                    meta={**self.LITE, "guard": guard}).run()
        self.assertEqual(h.meta_after["guard"], guard)

    def test_a_reject_on_an_older_head_is_judged_again_on_this_one(self):
        """Fixed as asked, no reply: the judge checks the reject against the new code
        (the MR is at head2 in this harness)."""
        old = note(ME, rc.appeal_reply_body("reject", "還是會 None", "m", judged_on="head1:None"))
        h = Harness([disputed("d1", old)], self.ACCEPT, review_after=True).run()
        self.assertEqual([a["id"] for a in h.ctx["appeals"]], ["d1"])
        self.assertEqual(h.resolved, ["d1"])
        same = note(ME, rc.appeal_reply_body("reject", "還是會 None", "m", judged_on="head2:None"))
        self.assertEqual(Harness([disputed("d1", same)], self.ACCEPT,
                                 review_after=True).run().resolved, [])

    def test_verdicts_record_the_version_they_were_given_on(self):
        h = Harness([disputed("d1")], self.ACCEPT).run()
        self.assertEqual(rc.judged_on(h.replies[0][1]), "head2:None")

    def test_deep_pass_is_told_what_was_already_answered(self):
        """Codex P5 (!60 class): the deep pass re-raising a just-accepted finding
        blocked the merge with nothing left to appeal."""
        again = {"findings": [{"severity": "medium", "title": "x", "file": "a.py", "line": 3}]}
        h = Harness([disputed("d1")], self.ACCEPT, deep=again,
                    auto_merge_on_clean=True, meta=self.LITE).run()
        written = h.written_ctx["already_raised"]
        self.assertEqual([(r["file"], r["status"]) for r in written], [("a.py", "closed")])
        h.merge.assert_called_once()

    def test_deep_pass_with_findings_records_nothing(self):
        found = {"findings": [{"severity": "medium", "title": "仍會 None", "file": "a.py",
                               "line": 3}]}
        h = Harness([disputed("d1")], self.ACCEPT, deep=found,
                    auto_merge_on_clean=True, meta=self.LITE).run()
        self.assertEqual(h.meta_after["mode"], "lite")

    def test_deep_pass_with_findings_blocks_the_merge_and_posts_nothing(self):
        """The model never saw the appeals: whatever it finds is reported, not commented
        on the MR (that would stack a second round on threads the developer settled)."""
        found = {"findings": [{"severity": "medium", "title": "仍會 None", "file": "a.py", "line": 3}]}
        h = Harness([disputed("d1")], self.ACCEPT, deep=found,
                    auto_merge_on_clean=True, meta=self.LITE).run()
        h.merge.assert_not_called()
        self.assertEqual([d for d, _ in h.replies], ["d1"])   # only the appeal verdict
        text, buttons = h.said[-1]
        self.assertIn("確認又發現 1 個問題", text)
        self.assertIn("仍會 None", text)
        self.assertEqual([json.loads(b["value"])["verb"] for b in buttons], ["rerun"])

    def test_failed_deep_pass_never_merges(self):
        h = Harness([disputed("d1")], self.ACCEPT, deep_rc=1,
                    auto_merge_on_clean=True, meta=self.LITE).run()
        h.merge.assert_not_called()
        self.assertIn("確認沒跑完", h.said[-1][0])

    def test_malformed_deep_output_is_not_clean(self):
        for bad in ({"oops": 1}, {"findings": "none"}, [], None, "clean"):
            with self.subTest(bad=bad):
                h = Harness([disputed("d1")], self.ACCEPT, deep=bad,
                            auto_merge_on_clean=True, meta=self.LITE).run()
                self.assertEqual(h.rc, 0)                       # a warning, not a crash
                h.merge.assert_not_called()
                self.assertIn("確認沒跑完", h.said[-1][0])   # not "found 0 problems"

    def test_deep_pass_sees_the_diffs_gitlab_collapsed(self):
        """Codex review 2026-12-03: the confirmation rebuilt the context from the API
        and reviewed empty diffs, then merged on a clean result."""
        h = Harness([disputed("d1")], self.ACCEPT, fill=["big.tsx"],
                    auto_merge_on_clean=True, meta=self.LITE).run()
        self.assertEqual(len(h.fill_calls), 1)
        h.merge.assert_called_once()

    def test_deep_pass_that_cannot_see_the_whole_diff_never_merges(self):
        h = Harness([disputed("d1")], self.ACCEPT, fill=None,
                    auto_merge_on_clean=True, meta=self.LITE).run()
        self.assertEqual(h.deep_modes, [])
        h.merge.assert_not_called()

    def test_head_moved_since_the_appeal_was_judged_skips_the_deep_pass(self):
        h = Harness([disputed("d1")], self.ACCEPT, ctx_head="head3",
                    auto_merge_on_clean=True, meta=self.LITE).run()
        self.assertEqual(h.deep_modes, [])
        h.merge.assert_not_called()
        self.assertIn("手動合併", h.said[-1][0])

    def test_unknown_mode_still_asks_for_a_manual_merge(self):
        h = Harness([disputed("d1")], self.ACCEPT, auto_merge_on_clean=True).run()
        self.assertEqual(h.deep_modes, [])
        h.merge.assert_not_called()
        self.assertIn("手動合併", h.said[-1][0])

    def test_blocked_merge_says_why_in_the_same_message(self):
        h = Harness([disputed("d1")], self.ACCEPT, auto_merge_on_clean=True,
                    meta={"mode": "deep", "head_sha": "h1"})
        h.merge_result = (False, "*原因*:CI 沒過(failed)\n*下一步*:找 admin", [], [])
        h.run()
        self.assertEqual(len(h.said), 1)                       # one message, not two
        self.assertIn("全部 AI 留言都處理完了,但 *還沒合併*", h.said[0][0])
        self.assertIn("CI 沒過", h.said[0][0])
        self.assertNotIn(":tada:", h.said[0][0])

    def test_merge_is_announced_in_the_same_message(self):
        h = Harness([disputed("d1")], self.ACCEPT, auto_merge_on_clean=True,
                    meta={"mode": "deep", "head_sha": "h1"}).run()
        self.assertEqual(len(h.said), 1)
        self.assertIn("已自動合併", h.said[0][0])

    def test_auto_merge_off_says_merge_by_hand(self):
        h = Harness([disputed("d1")], self.ACCEPT, meta={"mode": "deep", "head_sha": "h1"}).run()
        self.assertIn("自動合併功能沒開", h.said[-1][0])

    def test_a_reject_reopens_a_thread_the_developer_resolved_and_links_it(self):
        """!60: a rejected comment the developer had resolved hid among the closed ones."""
        r = {"resolvable": True, "resolved": True, "resolved_by": {"id": DEV}}
        resolved = {"id": "d1", "notes": [note(ME, AI, id=11, **r), note(DEV, "貼錯串", **r)]}
        h = Harness([resolved], [{"id": "d1", "verdict": "reject", "reason": "沒回應本則"}])
        with mock.patch.object(appeal.gitlab_client, "unresolve_discussion") as reopen:
            h.run()
        self.assertIn("d1", [c.args[4] for c in reopen.call_args_list])
        self.assertIn("<u#note_11|", h.said[-1][0])

    def test_a_failed_reopen_neither_breaks_the_summary_nor_claims_success(self):
        r = {"resolvable": True, "resolved": True, "resolved_by": {"id": DEV}}
        resolved = {"id": "d1", "notes": [note(ME, AI, id=11, **r), note(DEV, "貼錯串", **r)]}
        h = Harness([resolved], [{"id": "d1", "verdict": "reject", "reason": "沒回應本則"}])
        with mock.patch.object(appeal.gitlab_client, "unresolve_discussion",
                               side_effect=RuntimeError("IncompleteRead")):
            h.run()
        self.assertIn("#note_11|", h.said[-1][0])
        self.assertNotIn("已標成未解決", h.said[-1][0])

    def test_an_accept_on_a_fix_is_recorded_as_a_fix(self):
        """A fix can be undone later; an accepted reason cannot — later reviews differ."""
        h = Harness([disputed("d1")], [{"id": "d1", "verdict": "accept", "fixed": True,
                                        "reason": "a.py:3 已改"}]).run()
        self.assertIn("已確認修正", h.replies[0][1])
        self.assertIn(rc.APPEAL_FIXED, h.replies[0][1])

    def test_stalemate_offers_the_admin_override(self):
        h = Harness([disputed("d1")], [{"id": "d1", "verdict": "reject", "reason": "仍會 None"}]).run()
        self.assertIn("waive", [json.loads(b["value"])["verb"] for b in h.said[-1][1]])
        h.sync.assert_called_once()           # the release status follows only its own comments

    def test_all_accepted_without_auto_merge_still_turns_the_release_status_green(self):
        h = Harness([disputed("d1")], self.ACCEPT).run()
        h.merge.assert_not_called()
        h.sync.assert_called_once()

    def test_auto_merge_off_never_merges(self):
        h = Harness([disputed("d1")], [{"id": "d1", "verdict": "accept", "reason": "ok"}],
                    meta={"mode": "deep", "head_sha": "h1"}).run()
        h.merge.assert_not_called()

    def test_reply_added_while_the_model_ran_is_not_answered(self):
        def dev_adds_counter_evidence(discussions):
            discussions[0]["notes"].append(note(DEV, "補充:其實還有一個情境"))
        h = Harness([disputed("d1")], [{"id": "d1", "verdict": "accept", "reason": "ok"}],
                    during_run=dev_adds_counter_evidence,
                    auto_merge_on_clean=True, meta={"mode": "deep", "head_sha": "h1"}).run()
        self.assertEqual(h.replies, [])
        self.assertEqual(h.resolved, [])
        h.merge.assert_not_called()

    def test_refused_resolve_is_reported_and_retried_next_press(self):
        """The Taiga-class bug: allowed to reply, refused to change state. It must
        be visible, block merging, and recover on the next press."""
        import urllib.error
        d = disputed("d1")
        for n in d["notes"]:
            n["resolvable"] = True
        err = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
        first = Harness([d], [{"id": "d1", "verdict": "accept", "reason": "ok"}],
                        resolve_error=err, auto_merge_on_clean=True,
                        meta={"mode": "deep", "head_sha": "h1"}).run()
        self.assertIn("GitLab 拒絕 resolve", first.said[-1][0])
        first.merge.assert_not_called()
        # permission fixed; press again: no new reply, so no model call — just the resolve
        second = Harness(first.discussions, [], auto_merge_on_clean=True,
                         meta={"mode": "deep", "head_sha": "h1"})
        second.run_engine = mock.Mock(side_effect=AssertionError("engine must not run"))
        second.run()
        self.assertEqual(second.resolved, ["d1"])
        second.merge.assert_called_once()

    def test_failed_resolve_keeps_the_thread_open(self):
        import urllib.error
        d = disputed("d1")
        d["notes"][0]["resolvable"] = True
        err = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
        h = Harness([d], [{"id": "d1", "verdict": "accept", "reason": "ok"}], resolve_error=err,
                    auto_merge_on_clean=True, meta={"mode": "deep", "head_sha": "h1"}).run()
        self.assertEqual(len(h.replies), 1)
        h.merge.assert_not_called()
        self.assertTrue(h.said[-1][1])                        # still open -> buttons stay


class TestMain(unittest.TestCase):
    def test_crash_mid_run_is_reported_with_retry_buttons(self):
        """The click already retired its button; a silent failure would strand the user."""
        said = []
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(appeal, "REVIEWS_DIR", Path(d)), \
             mock.patch.object(appeal, "SCRIPT_DIR", Path(d)), \
             mock.patch.object(appeal, "load_config", return_value=config()), \
             mock.patch.object(appeal, "load_state", return_value={}), \
             mock.patch.object(appeal, "run_appeal", side_effect=RuntimeError("boom")), \
             mock.patch.object(appeal.reviewer, "_slack_say",
                               side_effect=lambda cfg, text, ts, b=None: said.append((text, b))), \
             mock.patch("sys.argv", ["appeal.py", "--project", "g/app", "--iid", "5",
                                     "--mr-id", "100"]), \
             self.assertLogs("mr_sentinel.appeal", "ERROR"):
            self.assertEqual(appeal.main(), 1)
        text, buttons = said[-1]
        self.assertIn("申訴中途失敗", text)
        self.assertTrue(buttons)

    def test_review_after_runs_in_the_same_process_even_when_the_judging_crashed(self):
        """No spawn between the two steps: nothing can take the lock in between."""
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(appeal, "REVIEWS_DIR", Path(d)), \
             mock.patch.object(appeal, "load_config", return_value=config()), \
             mock.patch.object(appeal, "load_state", return_value={}), \
             mock.patch.object(appeal, "run_appeal", side_effect=RuntimeError("boom")), \
             mock.patch.object(appeal.reviewer, "_slack_say"), \
             mock.patch.object(appeal.reviewer, "spawn_detached") as spawn, \
             mock.patch.object(appeal.reviewer, "run_locked", return_value=0) as review, \
             mock.patch("sys.argv", ["appeal.py", "--project", "g/app", "--iid", "5",
                                     "--mr-id", "100", "--review-after", "deep"]), \
             self.assertLogs("mr_sentinel.appeal", "ERROR"):
            self.assertEqual(appeal.main(), 0)
        review.assert_called_once_with("g/app", "5", "100", config(), {}, "deep")
        spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
