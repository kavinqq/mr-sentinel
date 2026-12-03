Earlier reviews of these repos saw the diff and still missed these. Check each one
that applies to the change; the bar does not move — a finding still needs a
concrete scenario verified in the checkout.

1. Changed failure path. When the change swaps how a value is read, parsed or
   fetched, or changes an `except` / error branch, run the None / missing /
   non-JSON / error input through BOTH the old and the new code: what used to
   raise or skip may now fall silently into a default or `else` branch, and a
   swallowed or newly surfaced error changes what the user sees.
2. Shared things changed. When the diff removes, renames or restyles something
   shared — DOM id, CSS class or z-index, global handler, shared component or
   hook, exported function, a status a caller checks — Grep the checkout for its
   users outside the diff. A caller this change breaks is this change's defect.
3. Second-time paths. Walk edit, not only create: update with only some fields,
   cancel, replace an image, delete the last row of the last page, return to a
   page after another tab changed the state. Look for stale state, cleared or
   overwritten data, and a screen that no longer matches what is saved.
4. One value, every reader. When a code, format, unit or enum changes (a bank
   code 700 → 7 digits, a new notification type), find every other place that
   writes, queries, validates or renders the same value and check they agree —
   including readers that will crash on a value they do not know.
5. Framework semantics, not intent. Apply the documented behaviour of what the
   diff configures: argparse `%`-formats help text; whether Django wraps a
   `RunPython` in a transaction depends on the operation's `atomic`, the
   migration's `atomic` and the backend — work it out before claiming MySQL DDL
   inside it fails; DRF content negotiation can answer 406; React hook dependency
   arrays; Python regex `$` matches before a trailing newline.
6. Edge inputs on every new validation or parser: empty, whitespace-only, None,
   trailing newline, duplicates, maximum length.
