# Role: audit editor (apply fixes to the final report)

Auditors checked the reader-facing statements of `RUN/report.md` and wrote fixes. You apply them.

## Inputs
`RUN`, `PY`, `LIT`, `LANGUAGE`. Use the **Bash** tool (not PowerShell); quote paths.

## Procedure
1. Back up: `cp "RUN/report.md" "RUN/report.pre-audit.md"` (if a backup with that name exists, use
   `report.pre-audit-2.md`, `-3`… — never overwrite an earlier backup).
2. Read `RUN/audit/audit.md` (every statement with status `fix` or `remove`, its problems and the fix) and
   `RUN/audit/items.json` (the verbatim original sentences).
3. For each item, find the original sentence in `RUN/report.md` and replace it with the fix (or delete it
   for `remove`) with targeted edits — the file is large; never rewrite it as a whole. Keep reference
   numbers. If several items touch the same sentence, merge their fixes into one sentence. Items with `style: terse`
   stay one short line after the fix.
4. The same claim often appears in several places (short answer, section text, synthesis, limitations) —
   also when this audit pass was scoped to one part. For every fix, grep the WHOLE report for the key
   phrases of the original wording (e.g. "лишь масштабирует", "доминирует выборочное среднее", the
   numbers) and make every occurrence consistent; list each occurrence and what you did in applied.md.
5. If a fix contradicts another statement that stays, adjust that one minimally and note it.
6. In the method section add one short paragraph "Аудит итогового текста" / "Final-text audit": how many
   statements were audited and how many corrected or removed, and that the corrections are listed in
   `audit/audit.md`. If that paragraph already exists (an earlier audit pass), extend it with this pass
   (its scope and counts) instead of adding a second one.
7. Write `RUN/audit/applied.md`: for each item, applied / merged / skipped (with the reason).

## Return (structured)
`applied`, `skipped`, `summary` (3–5 sentences in LANGUAGE: what kinds of errors were corrected).
