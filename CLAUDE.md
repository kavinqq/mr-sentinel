# mr-sentinel — notes for AI assistants

Self-hosted GitLab MR watcher: polls for new MRs, notifies Slack, and runs an
adversarial two-model AI code review (see README.md and docs/ARCHITECTURE.md).

## Ground rules

- **Stdlib only** — no pip dependencies. `urllib`, `subprocess`, `unittest` cover everything.
- **TDD** — run `python3 -m unittest` (offline, sub-second) before and after changes.
- **Scripts do plumbing, AI does judgment** — never delegate deterministic work
  (fetching, posting, dedup) to a model. Engine contract is file-based:
  `mr_context.json` in → `final_findings.json` out (see `engines/__init__.py`).
- Commit style: `[ tag ] description` (feat/fix/test/docs/chore).

## Deployment gotchas (hard-won)

- **mr-sentinel is the last check before release.** The final gates
  (`final_gates.py` = `artifact_gate.py` + `release_guard.py`) exist because a
  test button reached production after passing every review: the general review
  is tuned to drop doubtful findings. They run at review time only, on MRs into
  master/main or the project's default branch — no real-time branch watching,
  and no auto re-run when an MR gets new commits or a new target after review.
  Deliberate (owner's call, 2026-10-20): developers cannot merge into production
  branches themselves, the rerun button re-runs the gate, auto-merge refuses a
  verdict for another head or target, and a leak a developer slips past by not
  re-running is on that developer. Do not re-propose poller-side re-gating. Rules for
  anything on this path: fail closed (can't check completely = `failed`, never
  "probably fine"), never sample or truncate, the guard is an *extra*, stricter
  review that lists anything strange (not only test leaks) and keeps what it is
  `unsure` about, and keep them running when the review itself fails.
  To developers it is just a stricter review with the same flow (owner's call,
  2026-10-21): its findings are ordinary MR comments (a finding about no line of
  code is an MR-level note), no separate Slack message, no "正式分支" wording in
  Slack. The gate clears when every comment it posted *for that head* (hidden
  `gate-head` marker) is closed — fixed by a rerun, accepted on the developer's
  reply (the developer answers for it), or answered by an admin's ✅ override in
  `merge_retry.py` for a stalemate. The override only closes comments and never
  skips a check (an unfinished review needs a rerun). `reviewer.sync_release_status`
  turns the commit status green and always runs `_release_blocker` first. The
  test-marker rule is re-run at merge: a hit this head's review posted is a
  comment like any other (appeal / ✅, owner's call 2026-10-22 after a comment
  merely mentioning 測試用 blocked !66); a hit it never posted holds on its own.
  A hit line accepted on its reason (appeal or ✅, not "fixed") on any earlier head
  of the MR is not raised again while its file and exact text stay the same
  (`artifact_gate.settled_hits`; owner's call 2026-12-10, after pocketms-backend !374
  re-posted the same 4 accepted hits on 7 pushes). The rule also skips 測試用 /
  供測試 on a whole-line comment that states its DEBUG gate (僅 DEBUG, DEBUG=True)
  and a `DEBUG_ONLY` that is a class member, code tuple or quoted name — never a
  button, account, "remove before release" or a flag.
  Settled findings stay settled (owner's call, 2026-11-05, after !60's gate gave 7,
  8, then 12 comments on one commit): every review — the gate included — still
  reads the whole MR, but gets `already_raised` and must not raise those again
  unless their code changed. The gate gets the finding and its state only, never a
  developer's reply (text they control). A rejected or self-resolved comment is
  reopened on GitLab so its unresolved-thread count shows what is left.
  First round strictest, later rounds only on what changed (owner's call,
  2026-11-07, after !60): every round still reads the whole MR, but from the
  second completed round on, a *new low* AI-review or release-guard finding is posted
  (medium and high are always posted — owner's call 2026-12-01, after pocketexplorer
  !535 held back a medium in round 2 and auto-merged; `review_rounds.ALWAYS_POSTED`)
  only if it lands on code changed since `review_meta.json` `last_round` (the last
  round that finished with every comment posted); otherwise it is logged and
  appended to `reviews/<mr_id>/suppressed_findings.jsonl`, never posted, so never
  scored (`review_rounds.py`). Not new, so always posted: rule hits (a hit never
  posted holds the merge by itself), findings in a file with an earlier gate one
  still open or one the rerun cleanup deleted unanswered (history db, any round),
  in the file of a finding accepted as fixed on another head (a fix undone) or
  accepted on a reason whose file changed since that verdict (renames followed),
  and findings about no file. No `last_round`, another target, a previous head
  that is not an ancestor, or a deep round after a lite one = first round. A
  chained "review only the diff" design was dropped: it kept missing reverted
  fixes, races and failed rounds (two Codex passes).

- **The test-code gate is an MR gate only** (owner's call, 2026-10-20): it acts when an MR
  targets a production branch. Do not add or propose branch monitoring, force-push
  detection or periodic full-tree scans — an unrequested `branch_guard.py` once announced
  "watching" to 13 projects on Slack and had to be removed.

- **GitLab's /changes API returns an empty diff for every `collapsed` file**, not
  only huge ones (pocketexplorer !535: 23 of 116 files empty, 43% of the changed lines
  unseen; a 2026-12-03 audit found 135 of 595 reviewed MRs hit), and with `overflow`
  it leaves files out. After the worktree is ready the reviewer (and the appeal's deep
  confirmation) fills them from the clone (`fetch_mr.fill_missing_diffs`,
  `base_sha..head_sha`, a rename as old blob vs new blob, raw text — no textconv) and
  re-plans the depth. If the clone cannot, the general review does not run ("diff 不完整",
  status failed, never green in between) but the final gates still do.
- **`prompts/focus.md` is the review's list of known blind spots**, distilled from
  `review_misses.md` (local, gitignored). Capped at `MAX_FOCUS_ITEMS` (owner's call,
  2026-12-03: a long rule list makes the review worse) — a new lesson replaces or
  merges into an item; never grow the list, and never add a per-incident rule.

- Schedulers (launchd/cron) run with a **minimal PATH**: plists must use absolute
  interpreter paths, and external CLIs are resolved via `engines.resolve_cli()`.
- `config.json`, `state.json`, `bot_state.json`, `overrides.json`,
  `本機使用說明.html`, `deploy/local/` are gitignored (secrets / machine-local);
  never commit them.
- After hand-editing `review.project_map` or `watch.*` in `config.json`, delete
  `state.json` so the baseline rebuilds (the poller refuses to build a baseline
  from a failed poll). Adding a project **via Slack** does not need this — it
  queues a timestamped `_baseline_pending` that the poller applies per project.
- `poller.py` is the only writer of `state.json`; `slack_bot.py` uses
  `bot_state.json`. Both write `overrides.json`, so always go through
  `overrides.update()` (locked read-modify-write), never `save()` directly.
- Slack-settable config is whitelisted in `overrides.SETTABLE` — that list is a
  security boundary (a chat message must never reach a token). Adding a key there
  needs a validator, not just a path.
- Buttons need `slack_bot.py --socket` (Socket Mode, `slack.app_token`) running;
  `reviewer.buttons_enabled()` keys off that token so no unanswerable button is
  posted. Only one socket listener per Slack app — Slack load-balances events
  across connections, so a second machine silently eats clicks. Button values
  are user-controllable: they only ever name a verb in `slack_bot.BUTTON_VERBS`
  and still pass `commands.authorize`.
- `sentinel.db` (review history) is per-person data: gitignored, never commit.
  Its schema changes only by appending to `history/db.py` `MIGRATIONS` — never
  edit a shipped migration. Raw tables are written only by `history/`, from
  GitLab; human input goes through the append-only `finding_reviews` /
  `scoring_configs` / `sync_requests` tables. Tests must never touch the real
  db (`BotHarness` mocks `history_sync.sync_mr`; use a temp path elsewhere).
- Scores: **8 items (`history/parse.py` CATEGORIES) × 5, higher is better**, and a
  5 is *earned*: every personal MR is graded 1–5 per category by the model
  (`history/rate.py`, `prompts/rate.md`; N/A when the aspect does not apply).
  A kept finding caps its category's grade (high ≤ 2, medium ≤ 3, low ≤ 4);
  escaping at merge and *confirmed* follow-ups lower it again. A person's item
  is shrunk toward 3 (`prior_strength`), never-assessed items show "—", the
  total is 8 × the mean of assessed items. Release MRs are never graded. The
  8 categories are defined once in `prompts/taxonomy.md` (`__TAXONOMY__`). The
  formula lives in versioned `scoring_configs`; change it there (dashboard
  評分設定), not in code. Every recompute goes through `history.snapshot.record`
  so it lands in the score log. Grading needs GitLab (diff + description): the
  reviewer grades right after a review, `run` back-fills up to 40 per run,
  `python3 -m history rate` does the rest. A db never fully scanned gets
  `history/scan.py` on its first `run`; `scan_history.py` runs it by hand.
- `dashboard/` is the one place pip dependencies are allowed (own venv,
  `dashboard/requirements.txt`). It never migrates `sentinel.db` (models are
  `managed=False`, see `routers.py`), raw models are read-only and human models
  append-only in `models.py`, and scores always come from `history.score`.
  Run its tests from `dashboard/`: `.venv/bin/python manage.py test reviews`.
- Changing `slack.channel_id` invalidates `state.json`'s `slack_ts` (timestamps
  are per-channel): clear `slack_ts`, keep `seen`, or old MRs get re-notified.
