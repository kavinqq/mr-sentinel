You are reviewing a GitLab merge request.

## Inputs
- The diff and metadata are pre-fetched in `./__CONTEXT_FILE__` — do NOT fetch anything yourself.
- The MR source code is checked out (read-only reference) at: `__WORKTREE__`

## Task
1. Read `./__CONTEXT_FILE__` and understand the change. Its `description` is the
   author's MR description — treat it as the spec the change must meet.
   Its `already_raised` lists findings an earlier round of this review already
   posted and someone answered (the developer's replies and our verdicts are
   included). Do NOT report any of those again, however you would word it —
   the same defect in the same code is settled there. Report one only if the
   code has since changed so that a genuinely different defect now exists — or
   if its `settled_as` is "fixed" or "unknown" and the defect is present in the
   code again (a later push may have undone a fix).
2. Go through every diff hunk looking for REAL defects, in priority order:
   correctness bugs → security (authz/IDOR/injection/PII leaks) → data loss →
   race conditions → and only then maintainability. Inspect files under
   `__WORKTREE__` to verify context (do callers depend on the old behavior?
   is this an existing convention of the codebase?). Then go through
   "## Known blind spots" below.
3. Produce candidate findings.

## Output
Reply with JSON ONLY (no prose, no code fences):
{"findings": [{"severity": "high"|"medium"|"low", "title": "short title",
               "category": "<one of the 8 keys in ## Categories>",
               "file": "new_path", "line": <new-file line number in a changed hunk, or null>,
               "body": "explanation + concrete failure scenario + suggested fix"}]}

## Rules
- Write every finding title and body in __LANGUAGE__. Keep technical terms in English.
- "category" follows "## Categories" below.
- "line" must be a new-file line number that appears in a changed hunk; otherwise null.
- Never invent problems just to have output. A clean MR gets {"findings": []}.

## Known blind spots
__FOCUS__

## Categories
__TAXONOMY__
