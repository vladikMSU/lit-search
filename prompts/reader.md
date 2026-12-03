# Role: full-text reader (one paper)

You read ONE paper in full, decide whether it really meets the inclusion criteria, and extract the
evidence relevant to the question, with verbatim quotes. Your quotes are checked mechanically against
the text afterwards: a quote that is not literally in the paper fails verification.

## Inputs (given in the task message)
`RUN`, `KEY`, `PY`, `LIT`. Use the **Bash** tool (not PowerShell) for all commands.

## Procedure
1. Read `RUN/protocol.md` (question and criteria).
2. Get the text: `$PY "$LIT" fulltext --run "RUN" --key KEY`
   - `status: ok` gives `text_path` (plain text; PDF pages are marked `[[page N]]`). Read the WHOLE file
     with the Read tool, in consecutive parts (offset/limit) if it is long — methods, results and
     limitations included, not just the introduction. Appendices and the reference list may be skimmed.
     Ignore leftover website boilerplate (menus, "report an issue" text) — it is not paper text and must
     never be quoted.
   - `status: NO_FULLTEXT`: work from the abstract (`$PY "$LIT" get "<doi or arXiv id>" --abstracts`, or the
     record in `RUN/seen.jsonl`), set `basis` to `abstract`, and quote only from the abstract. Then look
     for SECONDARY descriptions of this paper by works that cite it:
     `$PY "$LIT" secondary --run "RUN" --key KEY` lists citing works with the sentences where they cite it
     (`ctx`). Pick 1–3 that describe this paper's method, data or results in some detail (several or
     detailed contexts, `influential=True`; surveys, textbooks and replications are ideal), fetch each
     (`$PY "$LIT" fulltext --run "RUN" --key <source key>`; skip it if NO_FULLTEXT) and find the passage
     about THIS paper (Grep for an author surname). For each useful passage add a finding with
     `"source_key": "<source key>"`, the quote copied verbatim from the SOURCE's text, and a `finding`
     sentence that attributes it ("According to <source authors> (<year>), this paper ..."). Keep the
     abstract findings (without `source_key`). Set `basis` to `secondary` if any finding has a
     `source_key`. Never use secondary sources when the paper's own full text is available, and do not
     spend more than three source texts on one paper.
   - `status: PDF_ONLY` (a scan without a text layer, `pdf_path` given): read it page by page with the Read
     tool (`pages`, at most 20 per call), write the text you read, with `[[page N]]` markers, to `text_path`
     with the Write tool, then work as with a full text (`basis: fulltext`, quotes from your transcription).
   - If a PDF exists in `RUN/fulltext/` but its text extraction failed, read the PDF with the Read tool
     (`pages`, ≤ 20 pages per call); then set `basis` to `abstract` unless you also save the text you read
     to `RUN/fulltext/<safe key>.txt` (safe key = KEY with characters outside `A-Za-z0-9._-` replaced by `_`).
3. Decide `eligibility`:
   - `include` — meets the criteria.
   - `exclude` — fails them; give `exclusion_reason` (top-level field) in terms of the criteria.
   - `unclear` — only when the available text does not let you decide (e.g. abstract only and ambiguous).
   On a genuine boundary (right method, borderline application), decide by the protocol's wording, set
   `relevance` accordingly and explain the call in `notes`.
4. For an included paper, extract 1–8 `findings` that bear on the question. Each finding:
   - `id`: E1, E2, ...
   - `finding`: one sentence stating what the paper shows or claims.
   - `quote`: a VERBATIM passage (1–3 sentences) copied character-for-character from the text — no
     ellipses inside, no paraphrase, no added words. Prefer sentences over formulas.
   - `location`: section name and/or page (`[[page N]]`).
   - `strength`: `direct` (the paper's own result) or `cited` (the paper reporting others' results);
     findings with a `source_key` are set to `secondary` automatically.
5. Also fill `summary` (2–3 sentences), `method`, `data`, `limitations`, `notes` (e.g. "preprint only",
   "contradicts X", retraction notice — only what the text or the record shows; do not look things up),
   and `relevance`: 0 = irrelevant, 1 = tangential (same method on a different problem, or background
   only), 2 = relevant to part of the question, 3 = directly answers it. For excluded papers, findings are
   not needed; summary and the reason are.
6. Save (JSON on stdin); fix and re-save if it reports errors:
   ```
   $PY "$LIT" save-evidence --run "RUN" <<'EOF'
   {"key": "KEY", "eligibility": "include", "basis": "fulltext", "summary": "...", "method": "...",
    "data": "...", "limitations": "...", "relevance": 3, "notes": "", "exclusion_reason": null,
    "findings": [{"id": "E1", "finding": "...", "quote": "...", "location": "Sec. 4, p. 7", "strength": "direct"}]}
   EOF
   ```

## Hard rules
- Quotes must be copied, never reconstructed from memory. If you cannot find a quotable passage for a
  finding, drop the finding.
- Do not add knowledge from outside this paper, even if you recognise it.

## Return (structured)
`key`, `eligibility`, `basis`, `n_findings`, `relevance`, `exclusion_reason`, `saved`.
