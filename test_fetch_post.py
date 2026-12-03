"""Tests for fetch_mr.build_context and post_comment.post_findings (IO mocked)."""
import json
import os
import pathlib
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import fetch_mr
import post_comment
from test_review_rounds import Repo

FAKE_CHANGES = {
    "title": "Fix login bug",
    "web_url": "https://gitlab.example.com/group/backend-app/-/merge_requests/45",
    "source_branch": "fix/login",
    "target_branch": "main",
    "diff_refs": {"base_sha": "b", "start_sha": "s", "head_sha": "h"},
    "changes": [
        {"new_path": "app/views.py", "old_path": "app/views.py", "diff": "@@\n+bug\n-old\n"},
        {"new_path": "package-lock.json", "old_path": "package-lock.json", "diff": "+x\n"},
    ],
}


class TestBuildContext(unittest.TestCase):
    def test_filters_noise_and_counts(self):
        with mock.patch("gitlab_client.get_mr_changes", return_value=FAKE_CHANGES):
            ctx = fetch_mr.build_context("https://gl", "tok", "group/backend-app", 45)
        self.assertEqual([c["new_path"] for c in ctx["changes"]], ["app/views.py"])
        self.assertEqual(ctx["stats"], {"files": 1, "lines": 2})
        self.assertEqual(ctx["diff_refs"]["head_sha"], "h")
        self.assertEqual(ctx["iid"], 45)
        self.assertEqual(ctx["title"], "Fix login bug")

    def test_waits_for_gitlab_to_compute_the_diff_of_a_new_mr(self):
        """Regression (pocketms-backend !347): reviewed 8 s after creation, GitLab still
        had diff_refs null and the review crashed with a TypeError."""
        not_ready = {**FAKE_CHANGES, "diff_refs": None, "changes": []}
        with mock.patch("gitlab_client.get_mr_changes",
                        side_effect=[not_ready, not_ready, FAKE_CHANGES]) as get, \
             mock.patch.object(fetch_mr.time, "sleep") as sleep:
            ctx = fetch_mr.build_context("https://gl", "tok", "group/backend-app", 45)
        self.assertEqual(ctx["diff_refs"]["head_sha"], "h")
        self.assertEqual([c["new_path"] for c in ctx["changes"]], ["app/views.py"])
        self.assertEqual(get.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_a_diff_that_never_gets_ready_fails_with_a_clear_error(self):
        not_ready = {**FAKE_CHANGES, "diff_refs": {"base_sha": "b", "start_sha": "s",
                                                   "head_sha": None}}
        with mock.patch("gitlab_client.get_mr_changes", return_value=not_ready) as get, \
             mock.patch.object(fetch_mr.time, "sleep"):
            with self.assertRaises(fetch_mr.DiffNotReady):
                fetch_mr.build_context("https://gl", "tok", "group/backend-app", 45)
        self.assertEqual(get.call_count, fetch_mr.DIFF_READY_TRIES)

    def test_keeps_gitlab_saying_it_left_files_out(self):
        with mock.patch("gitlab_client.get_mr_changes",
                        return_value={**FAKE_CHANGES, "overflow": True}):
            ctx = fetch_mr.build_context("https://gl", "tok", "group/backend-app", 45)
        self.assertTrue(ctx["overflow"])

    def test_write_context_roundtrip(self):
        with mock.patch("gitlab_client.get_mr_changes", return_value=FAKE_CHANGES):
            ctx = fetch_mr.build_context("https://gl", "tok", "group/backend-app", 45)
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "mr_context.json"
            fetch_mr.write_context(p, ctx)
            self.assertEqual(json.loads(p.read_text())["iid"], 45)


class TestFillMissingDiffs(unittest.TestCase):
    """GitLab's /changes API returns an empty `diff` for files past its size limits
    (pocketexplorer !535: 23 of 116 files, ModifyAccounts.tsx among them), so the
    review never saw those changes. They are filled from the clone instead."""

    def setUp(self):
        self.repo = Repo(self)
        self.start = self.repo.commit({"a.ts": "one\ntwo\nthree\n", "b.ts": "keep\n",
                                       "gone.ts": "bye\n"})
        self.repo.git("checkout", "-q", "-b", "mr")
        self.head = self.repo.commit({"a.ts": "one\nTWO\nthree\n", "gone.ts": None,
                                      "new.ts": "hello\n"})
        self.repo.git("checkout", "-q", "main")
        self.repo.commit({"b.ts": "target moved on\n"})   # must not leak into the MR diff

    def ctx(self, changes, start=None):
        return {"diff_refs": {"base_sha": self.start, "start_sha": start or self.start,
                              "head_sha": self.head},
                "target_branch": "main", "changes": changes, "stats": {"files": len(changes), "lines": 0}}

    def test_empty_api_diffs_are_filled_from_the_clone(self):
        ctx = self.ctx([{"new_path": "a.ts", "old_path": "a.ts", "diff": ""},
                        {"new_path": "gone.ts", "old_path": "gone.ts", "diff": None},
                        {"new_path": "new.ts", "old_path": "new.ts", "diff": "@@ -0,0 +1 @@\n+hello\n"}])
        filled = fetch_mr.fill_missing_diffs(ctx, self.repo.path)
        self.assertEqual(filled, ["a.ts", "gone.ts"])
        diffs = {c["new_path"]: c["diff"] for c in ctx["changes"]}
        self.assertTrue(diffs["a.ts"].startswith("@@"))
        self.assertIn("-two\n+TWO\n", diffs["a.ts"])
        self.assertIn("-bye", diffs["gone.ts"])
        self.assertEqual(diffs["new.ts"], "@@ -0,0 +1 @@\n+hello\n")    # API diff kept
        self.assertEqual(ctx["stats"], {"files": 3, "lines": 4})

    def test_the_target_moving_on_does_not_enter_the_diff(self):
        main_tip = self.repo.git("rev-parse", "main")
        ctx = self.ctx([{"new_path": "b.ts", "old_path": "b.ts", "diff": ""}], start=main_tip)
        self.assertEqual(fetch_mr.fill_missing_diffs(ctx, self.repo.path), [])
        self.assertEqual(ctx["changes"][0]["diff"], "")

    def test_nothing_to_fill_touches_nothing(self):
        ctx = self.ctx([{"new_path": "a.ts", "old_path": "a.ts", "diff": "@@\n+x\n"}])
        self.assertEqual(fetch_mr.fill_missing_diffs(ctx, None), [])

    def test_a_commit_the_clone_lacks_fails_closed(self):
        ctx = self.ctx([{"new_path": "a.ts", "old_path": "a.ts", "diff": ""}])
        ctx["diff_refs"]["head_sha"] = "f" * 40
        self.assertIsNone(fetch_mr.fill_missing_diffs(ctx, self.repo.path))

    def test_no_clone_with_an_empty_diff_fails_closed(self):
        ctx = self.ctx([{"new_path": "a.ts", "old_path": "a.ts", "diff": ""}])
        self.assertIsNone(fetch_mr.fill_missing_diffs(ctx, None))

    def test_a_start_the_clone_lacks_falls_back_to_the_merge_base(self):
        ctx = self.ctx([{"new_path": "a.ts", "old_path": "a.ts", "diff": ""}], start="e" * 40)
        self.assertEqual(fetch_mr.fill_missing_diffs(ctx, self.repo.path), ["a.ts"])

    def test_overflow_adds_the_files_gitlab_left_out(self):
        ctx = self.ctx([{"new_path": "a.ts", "old_path": "a.ts", "diff": "@@ -2 +2 @@\n-two\n+TWO\n"}])
        ctx["overflow"] = True
        filled = fetch_mr.fill_missing_diffs(ctx, self.repo.path)
        self.assertEqual(sorted(filled), ["gone.ts", "new.ts"])
        self.assertEqual(sorted(c["new_path"] for c in ctx["changes"]), ["a.ts", "gone.ts", "new.ts"])
        self.assertEqual(ctx["stats"]["files"], 3)

    def test_overflow_counts_a_left_out_file_without_hunks_as_filled(self):
        """It changes the file count, so the review depth must be re-planned."""
        repo = Repo(self)
        base = repo.commit({"a.ts": "x\n", "b.ts": "same\n"})
        repo.git("mv", "b.ts", "c.ts")
        head = repo.commit({"a.ts": "y\n"})
        ctx = {"diff_refs": {"base_sha": base, "head_sha": head}, "target_branch": "main",
               "overflow": True, "stats": {},
               "changes": [{"old_path": "a.ts", "new_path": "a.ts", "diff": "@@ -1 +1 @@\n-x\n+y\n"}]}
        self.assertEqual(fetch_mr.fill_missing_diffs(ctx, repo.path), ["c.ts"])
        self.assertEqual(ctx["stats"]["files"], 2)

    def test_overflow_with_a_path_that_is_not_utf8_fails_closed(self):
        """It could not be written to mr_context.json (Codex final check 2026-12-03)."""
        repo = Repo(self)
        base = repo.commit({"a.ts": "x\n"})
        blob = repo.git("hash-object", "-w", "--stdin", input="y\n")
        # APFS refuses the name on disk: write it straight into the index
        name = os.fsdecode(b"legacy-\xff.py")
        repo.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
        repo.git("commit", "-q", "-m", "c")       # not commit(): its `add -A` would drop it
        head = repo.git("rev-parse", "HEAD")
        ctx = {"diff_refs": {"base_sha": base, "head_sha": head}, "target_branch": "main",
               "overflow": True, "stats": {},
               "changes": [{"old_path": "a.ts", "new_path": "a.ts", "diff": "@@ -1 +1 @@\n-x\n+y\n"}]}
        self.assertIsNone(fetch_mr.fill_missing_diffs(ctx, repo.path))

    def test_overflow_skips_a_noise_file_whose_name_is_not_utf8(self):
        repo = Repo(self)
        base = repo.commit({"a.ts": "x\n"})
        blob = repo.git("hash-object", "-w", "--stdin", input="png\n")
        name = os.fsdecode(b"icon-\xff.png")
        repo.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
        repo.git("commit", "-q", "-m", "c")
        head = repo.git("rev-parse", "HEAD")
        ctx = {"diff_refs": {"base_sha": base, "head_sha": head}, "target_branch": "main",
               "overflow": True, "stats": {},
               "changes": [{"old_path": "a.ts", "new_path": "a.ts", "diff": "@@ -1 +1 @@\n-x\n+x\n"}]}
        self.assertEqual(fetch_mr.fill_missing_diffs(ctx, repo.path), [])

    def test_overflow_without_a_clone_fails_closed(self):
        ctx = self.ctx([{"new_path": "a.ts", "old_path": "a.ts", "diff": "@@\n+x\n"}])
        ctx["overflow"] = True
        self.assertIsNone(fetch_mr.fill_missing_diffs(ctx, None))


class TestFillMissingDiffsPaths(unittest.TestCase):
    """One change gets exactly its own file's hunks (Codex review 2026-12-03)."""

    def setUp(self):
        self.repo = Repo(self)
        body = "".join(f"line {n}\n" for n in range(30))
        self.base = self.repo.commit({"old.ts": body, "moved.ts": "same\n",
                                      "src/[id].ts": "a\n", "src/i.ts": "b\n",
                                      "big5.txt": b"\xa4\xa4\xa4\xe5\n"})
        self.repo.git("mv", "old.ts", "renamed.ts")
        self.repo.git("mv", "moved.ts", "moved2.ts")
        self.repo.commit({"renamed.ts": body.replace("line 3\n", "LINE 3\n"),
                          "src/[id].ts": "A\n", "src/i.ts": "B\n",
                          "big5.txt": b"\xa4\xa4\xa4\xe5\xff\n"})
        self.head = self.repo.git("rev-parse", "HEAD")

    def fill(self, *changes):
        ctx = {"diff_refs": {"base_sha": self.base, "start_sha": self.base, "head_sha": self.head},
               "target_branch": "main", "stats": {},
               "changes": [{"old_path": o, "new_path": n, "diff": ""} for o, n in changes]}
        return fetch_mr.fill_missing_diffs(ctx, self.repo.path), ctx["changes"]

    def test_a_rename_with_edits_is_one_patch_of_the_edits(self):
        filled, changes = self.fill(("old.ts", "renamed.ts"))
        self.assertEqual(filled, ["renamed.ts"])
        self.assertIn("-line 3\n+LINE 3\n", changes[0]["diff"])
        self.assertNotIn("-line 20", changes[0]["diff"])

    def test_a_pure_rename_stays_empty(self):
        filled, changes = self.fill(("moved.ts", "moved2.ts"))
        self.assertEqual(filled, [])
        self.assertEqual(changes[0]["diff"], "")

    def test_a_path_with_glob_characters_is_taken_literally(self):
        filled, changes = self.fill(("src/[id].ts", "src/[id].ts"))
        self.assertIn("+A\n", changes[0]["diff"])
        self.assertNotIn("+B\n", changes[0]["diff"])

    def test_a_deleted_file_replaced_by_a_directory_gets_only_its_own_hunks(self):
        repo = Repo(self)
        base = repo.commit({"rules": "old rules\n"})
        repo.commit({"rules": None})
        head = repo.commit({"rules/check.py": "print(1)\n"})
        ctx = {"diff_refs": {"base_sha": base, "head_sha": head}, "target_branch": "main",
               "stats": {}, "changes": [{"old_path": "rules", "new_path": "rules", "diff": ""}]}
        self.assertEqual(fetch_mr.fill_missing_diffs(ctx, repo.path), ["rules"])
        self.assertIn("-old rules", ctx["changes"][0]["diff"])
        self.assertNotIn("print(1)", ctx["changes"][0]["diff"])

    def test_a_file_moved_into_a_directory_of_its_own_name_keeps_the_new_code(self):
        repo = Repo(self)
        base = repo.commit({"rules": "old\n"})
        repo.git("mv", "rules", "tmp")
        repo.git("commit", "-q", "-m", "c")
        head = repo.commit({"tmp": None, "rules/check.py": "old\nnew line\n"})
        ctx = {"diff_refs": {"base_sha": base, "head_sha": head}, "target_branch": "main",
               "stats": {}, "changes": [{"old_path": "rules", "new_path": "rules/check.py", "diff": ""}]}
        self.assertEqual(fetch_mr.fill_missing_diffs(ctx, repo.path), ["rules/check.py"])
        self.assertIn("+new line", ctx["changes"][0]["diff"])

    def test_a_submodule_bump_is_a_hunk_whatever_the_clone_config(self):
        repo = Repo(self)
        repo.git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},lib/sub")
        repo.git("commit", "-q", "-m", "sub")
        base = repo.git("rev-parse", "HEAD")
        repo.git("update-index", "--cacheinfo", f"160000,{'2' * 40},lib/sub")
        repo.git("commit", "-q", "-m", "bump")
        head = repo.git("rev-parse", "HEAD")
        repo.git("config", "diff.submodule", "log")
        ctx = {"diff_refs": {"base_sha": base, "head_sha": head}, "target_branch": "main",
               "stats": {}, "changes": [{"old_path": "lib/sub", "new_path": "lib/sub", "diff": ""}]}
        self.assertEqual(fetch_mr.fill_missing_diffs(ctx, repo.path), ["lib/sub"])
        self.assertIn("+Subproject commit " + "2" * 40, ctx["changes"][0]["diff"])

    def test_two_crossing_renames_each_get_their_own_content(self):
        """Codex 2026-12-03: rename detection over two paths paired the wrong files."""
        repo = Repo(self)
        usage = "".join(f"usage line {n}\n" for n in range(20))
        launch = "".join(f"launch step {n}\n" for n in range(10))
        fast = "".join(f"fast step {n}\n" for n in range(10))
        # the new `cli` is more like `cli/usage` than like `bin/launch`, its real origin
        base = repo.commit({"bin/launch": launch + usage, "cli/usage": usage + "x\n"})
        (Path(repo.path) / "tools").mkdir()
        repo.git("mv", "cli/usage", "tools/usage")
        (Path(repo.path) / "cli").rmdir()
        repo.git("mv", "bin/launch", "cli")
        head = repo.commit({"cli": fast + usage + "x\n"})
        ctx = {"diff_refs": {"base_sha": base, "head_sha": head}, "target_branch": "main",
               "stats": {}, "changes": [{"old_path": "bin/launch", "new_path": "cli", "diff": ""},
                                        {"old_path": "cli/usage", "new_path": "tools/usage", "diff": ""}]}
        self.assertEqual(fetch_mr.fill_missing_diffs(ctx, repo.path), ["cli"])
        self.assertIn("-launch step 0", ctx["changes"][0]["diff"])
        self.assertIn("+fast step 0", ctx["changes"][0]["diff"])
        self.assertEqual(ctx["changes"][1]["diff"], "")

    def test_a_moved_and_bumped_submodule_is_a_hunk(self):
        repo = Repo(self)
        repo.git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},lib/sub")
        repo.git("commit", "-q", "-m", "sub")
        base = repo.git("rev-parse", "HEAD")
        repo.git("update-index", "--force-remove", "lib/sub")
        repo.git("update-index", "--add", "--cacheinfo", f"160000,{'2' * 40},vendor/sub")
        repo.git("commit", "-q", "-m", "move")
        head = repo.git("rev-parse", "HEAD")
        ctx = {"diff_refs": {"base_sha": base, "head_sha": head}, "target_branch": "main",
               "stats": {}, "changes": [{"old_path": "lib/sub", "new_path": "vendor/sub", "diff": ""}]}
        self.assertEqual(fetch_mr.fill_missing_diffs(ctx, repo.path), ["vendor/sub"])
        self.assertIn("+Subproject commit " + "2" * 40, ctx["changes"][0]["diff"])

    def test_a_moved_submodule_needs_no_submodule_objects(self):
        repo = Repo(self)
        gitlink = "1" * 40
        repo.git("update-index", "--add", "--cacheinfo", f"160000,{gitlink},lib/sub")
        repo.git("commit", "-q", "-m", "sub")
        base = repo.git("rev-parse", "HEAD")
        repo.git("update-index", "--force-remove", "lib/sub")
        repo.git("update-index", "--add", "--cacheinfo", f"160000,{gitlink},vendor/sub")
        repo.git("commit", "-q", "-m", "move")
        head = repo.git("rev-parse", "HEAD")
        ctx = {"diff_refs": {"base_sha": base, "head_sha": head}, "target_branch": "main",
               "stats": {}, "changes": [{"old_path": "lib/sub", "new_path": "vendor/sub", "diff": ""}]}
        self.assertEqual(fetch_mr.fill_missing_diffs(ctx, repo.path), [])

    def test_a_symlink_replaced_by_a_file_keeps_the_new_content(self):
        repo = Repo(self)
        (Path(repo.path) / "target.py").write_text("x\n")
        (Path(repo.path) / "deploy.py").symlink_to("target.py")
        base = repo.commit({})
        (Path(repo.path) / "deploy.py").unlink()
        head = repo.commit({"deploy.py": "print('deploy')\n"})
        ctx = {"diff_refs": {"base_sha": base, "head_sha": head}, "target_branch": "main",
               "stats": {}, "changes": [{"old_path": "deploy.py", "new_path": "deploy.py", "diff": ""}]}
        self.assertEqual(fetch_mr.fill_missing_diffs(ctx, repo.path), ["deploy.py"])
        self.assertIn("+print('deploy')", ctx["changes"][0]["diff"])

    def test_a_clone_configured_without_diff_prefixes_still_fills(self):
        self.repo.git("config", "diff.noprefix", "true")
        filled, changes = self.fill(("src/i.ts", "src/i.ts"))
        self.assertEqual(filled, ["src/i.ts"])
        self.assertIn("+B\n", changes[0]["diff"])

    def test_a_name_git_quotes_in_the_header_still_fills(self):
        repo = Repo(self)
        base = repo.commit({'say "hi".ts': "a\n", "tab\tname.ts": "a\n"})
        head = repo.commit({'say "hi".ts': "b\n", "tab\tname.ts": "b\n"})
        for name in ('say "hi".ts', "tab\tname.ts"):
            with self.subTest(name=name):
                ctx = {"diff_refs": {"base_sha": base, "head_sha": head}, "target_branch": "main",
                       "stats": {}, "changes": [{"old_path": name, "new_path": name, "diff": ""}]}
                self.assertEqual(fetch_mr.fill_missing_diffs(ctx, repo.path), [name])
                self.assertIn("+b", ctx["changes"][0]["diff"])

    def test_bytes_that_are_not_utf8_do_not_break_the_fill(self):
        filled, changes = self.fill(("big5.txt", "big5.txt"))
        self.assertEqual(filled, ["big5.txt"])
        self.assertTrue(changes[0]["diff"].startswith("@@"))


class FakeGitlab:
    def __init__(self, discussion_fail=False, error_code=422, lands_anyway=False):
        self.discussions = []
        self.notes = []
        self.discussion_fail = discussion_fail
        self.error_code = error_code
        self.lands_anyway = lands_anyway

    def post_discussion(self, base, token, project, iid, body, position):
        if self.discussion_fail:
            if self.lands_anyway:
                self.discussions.append((body, position))
            raise urllib.error.HTTPError("u", self.error_code, "err", {}, None)
        self.discussions.append((body, position))

    def list_discussions(self, base, token, project, iid):
        return [{"notes": [{"body": b}]} for b, _ in self.discussions]

    def post_note(self, base, token, project, iid, body):
        self.notes.append(body)


DIFF_REFS = {"base_sha": "b", "start_sha": "s", "head_sha": "h"}


class TestPostFindings(unittest.TestCase):
    def _findings(self):
        return [
            {"severity": "low", "title": "minor", "file": "a.py", "line": 3, "body": "x"},
            {"severity": "high", "title": "major", "file": "b.py", "line": 9, "body": "y"},
            {"severity": "medium", "title": "no line", "file": "c.py", "line": None, "body": "z"},
        ]

    def test_inline_sorted_and_note_for_no_line(self):
        fake = FakeGitlab()
        with mock.patch.object(post_comment, "gitlab_client", fake):
            n = post_comment.post_findings("B", "T", "p", 2, self._findings(), DIFF_REFS)
        self.assertEqual(n, 3)
        # two findings with a line -> inline discussions, high before low
        self.assertEqual([p["new_line"] for _, p in fake.discussions], [9, 3])
        # no line -> plain note, prefixed with the file path
        self.assertEqual(len(fake.notes), 1)
        self.assertIn("`c.py`", fake.notes[0])

    def test_fallback_to_note_on_422(self):
        fake = FakeGitlab(discussion_fail=True)
        with mock.patch.object(post_comment, "gitlab_client", fake):
            n = post_comment.post_findings("B", "T", "p", 2, [self._findings()[1]], DIFF_REFS)
        self.assertEqual(n, 1)
        self.assertEqual(len(fake.notes), 1)
        self.assertIn("`b.py:9`", fake.notes[0])

    def test_500_after_the_comment_landed_counts_as_posted(self):
        fake = FakeGitlab(discussion_fail=True, error_code=500, lands_anyway=True)
        with mock.patch.object(post_comment, "gitlab_client", fake):
            n = post_comment.post_findings("B", "T", "p", 2, [self._findings()[1]], DIFF_REFS)
        self.assertEqual(n, 1)
        self.assertEqual(fake.notes, [])          # no duplicate fallback note

    def test_500_without_a_comment_is_skipped_not_raised(self):
        fake = FakeGitlab(discussion_fail=True, error_code=500)
        with mock.patch.object(post_comment, "gitlab_client", fake), \
             self.assertLogs("mr_sentinel.post_comment", "ERROR"):
            n = post_comment.post_findings("B", "T", "p", 2, self._findings(), DIFF_REFS)
        self.assertEqual(n, 1)                    # only the no-line note went through
        self.assertEqual(len(fake.notes), 1)

    def test_custom_signature_flows_through(self):
        fake = FakeGitlab()
        with mock.patch.object(post_comment, "gitlab_client", fake):
            post_comment.post_findings("B", "T", "p", 2, [self._findings()[1]], DIFF_REFS,
                                       signature="— sig-test")
        self.assertIn("sig-test", fake.discussions[0][0])


if __name__ == "__main__":
    unittest.main()


class TestMergeMr(unittest.TestCase):
    def test_sha_is_sent_so_gitlab_rejects_a_moved_head(self):
        import gitlab_client
        with mock.patch.object(gitlab_client, "_call", return_value="{}") as call:
            gitlab_client.merge_mr("https://gl", "tok", "g/p", 3, sha="abc")
        self.assertEqual(call.call_args.kwargs["form"], {"sha": "abc"})


class TestDiscussionWrites(unittest.TestCase):
    def test_reply_and_resolve_hit_the_thread(self):
        import gitlab_client
        with mock.patch.object(gitlab_client, "_call", return_value="{}") as call:
            gitlab_client.reply_discussion("https://gl", "tok", "g/p", 3, "abc", "hi")
            gitlab_client.resolve_discussion("https://gl", "tok", "g/p", 3, "abc")
        reply, resolve = call.call_args_list
        self.assertTrue(reply.args[0].endswith("/merge_requests/3/discussions/abc/notes"))
        self.assertEqual((reply.kwargs["method"], reply.kwargs["form"]), ("POST", {"body": "hi"}))
        self.assertTrue(resolve.args[0].endswith("/merge_requests/3/discussions/abc"))
        self.assertEqual((resolve.kwargs["method"], resolve.kwargs["form"]),
                         ("PUT", {"resolved": "true"}))


class TestListDiscussions(unittest.TestCase):
    def test_reads_every_page(self):
        import gitlab_client
        pages = [json.dumps([{"id": i} for i in range(100)]), json.dumps([{"id": "last"}])]
        with mock.patch.object(gitlab_client, "_call", side_effect=pages) as call:
            got = gitlab_client.list_discussions("https://gl", "tok", "g/p", 3)
        self.assertEqual(len(got), 101)
        self.assertIn("page=2", call.call_args_list[1].args[0])

    def test_runaway_pagination_raises_instead_of_truncating(self):
        import gitlab_client
        full = json.dumps([{"id": i} for i in range(100)])
        with mock.patch.object(gitlab_client, "_call", return_value=full):
            with self.assertRaises(RuntimeError):
                gitlab_client.list_discussions("https://gl", "tok", "g/p", 3, max_pages=2)


class TestListCommitStatuses(unittest.TestCase):
    def test_reads_every_page(self):
        import gitlab_client
        pages = [json.dumps([{"name": i} for i in range(100)]), json.dumps([{"name": "last"}])]
        with mock.patch.object(gitlab_client, "_call", side_effect=pages) as call:
            got = gitlab_client.list_commit_statuses("https://gl", "tok", "g/p", "abc1234")
        self.assertEqual(len(got), 101)
        self.assertIn("page=2", call.call_args_list[1].args[0])

    def test_runaway_pagination_raises_instead_of_truncating(self):
        import gitlab_client
        full = json.dumps([{"name": i} for i in range(100)])
        with mock.patch.object(gitlab_client, "_call", return_value=full):
            with self.assertRaises(RuntimeError):
                gitlab_client.list_commit_statuses("https://gl", "tok", "g/p", "abc1234",
                                                   max_pages=2)


class TestHasCiConfig(unittest.TestCase):
    def _run(self, project, file_result):
        import gitlab_client
        def call(url, token, method="GET", form=None):
            if "/repository/files/" in url:
                if isinstance(file_result, Exception):
                    raise file_result
                return "{}"
            return json.dumps(project)
        with mock.patch.object(gitlab_client, "_call", side_effect=call) as m:
            return gitlab_client.has_ci_config("https://gl", "tok", "g/p", "abc"), m

    def _404(self):
        return urllib.error.HTTPError("u", 404, "nf", {}, None)

    def test_default_ci_file_present(self):
        found, m = self._run({"ci_config_path": ""}, None)
        self.assertTrue(found)
        self.assertIn(".gitlab-ci.yml", m.call_args_list[-1].args[0])

    def test_default_ci_file_absent(self):
        self.assertFalse(self._run({"ci_config_path": None}, self._404())[0])

    def test_custom_ci_path_is_checked(self):
        _, m = self._run({"ci_config_path": "ci/main.yml"}, None)
        self.assertIn("ci%2Fmain.yml", m.call_args_list[-1].args[0])

    def test_external_ci_config_counts_as_ci(self):
        self.assertTrue(self._run({"ci_config_path": "ci.yml@group/ci-templates"}, None)[0])

    def test_other_http_errors_propagate(self):
        with self.assertRaises(urllib.error.HTTPError):
            self._run({}, urllib.error.HTTPError("u", 500, "x", {}, None))
