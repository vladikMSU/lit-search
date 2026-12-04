---
name: lit-search
description: >-
  Systematic, high-recall scientific literature search and review over free scholarly APIs
  (Semantic Scholar, OpenAlex incl. semantic search, arXiv, Crossref, Europe PMC, CORE, Ai2 Asta
  Paper Finder) with multi-agent fan-out, two independent search passes, citation snowballing to
  saturation, dual blind screening, full-text reading with verbatim quotes, mechanical citation
  verification and adversarial claim checking. Use whenever the user wants papers or the state of
  research on any topic, in any field: "find papers on X", "literature review", "what is known about
  X", "state of the art", "is there work on X", "what's new in X", "related work", "check my
  references/bibliography"; in Russian: "найди статьи", "поищи литературу", "обзор литературы",
  "ресерч по теме", "что известно про", "есть ли работы", "что нового по", "проверь библиографию/ссылки".
  Do NOT answer such requests from memory or with a few web searches. Prefer this skill over
  asta-tools:find-literature, asta-tools:literature-report and openalex:literature-search for anything
  beyond a single quick lookup: it runs Asta and OpenAlex itself as two of its many sources.
---

# lit-search

Paths (the loader shows this skill's base directory; call it `SKILL_DIR`):
- `LIT` = `SKILL_DIR/scripts/lit.py`, `PROMPTS` = `SKILL_DIR/prompts`, `WF` = `SKILL_DIR/workflows`
- `PY` = `python` on Windows, `python3` on Linux/macOS (use whichever exists). Always quote paths.
- Run directory `RUN` (all state of one review): default `<current project>/lit-runs/<YYYY-MM-DD>-<slug>`;
  create with `$PY "$LIT" init "$RUN"`. Use an absolute path.
- API docs, limits and query syntax: `SKILL_DIR/references/apis.md`. Setup and keys: `SKILL_DIR/SETUP.md`.

## Non-negotiable rules
1. **No bibliographic data from memory.** Titles, authors, years, venues, DOIs, quotes come only out of
   `lit.py` output or fetched full text. You may use your background knowledge only to *generate
   queries and candidate seeds*, and every seed must be resolved with `lit.py get`/`seeds` first.
2. **Search through the scholarly APIs, not the open web.** WebSearch is a supplement for grey
   literature (working papers, theses, reports) and its finds must be registered with `lit.py add`
   (which re-resolves metadata from the APIs).
3. **A tool failure is not an empty result.** `ERROR`/429/406/timeouts mean "unknown". Retry, switch
   source, and report the gap — never conclude "no such work exists" from a failed call.
4. **Recall first, then precision.** Many reformulations across several indices, two independent
   passes, snowballing; uncertain records are kept until full text decides.
5. **Every claim in the final answer cites evidence ids** whose quotes passed `lit.py verify`; claims
   are checked by independent judges. Report PENDING/FAILED items honestly.
6. **No paywall circumvention.** Only open full texts (arXiv, OA PDFs, Europe PMC). No Sci-Hub, no
   scraping Google Scholar, no logging in to publisher sites.
7. **Say what was not covered**: failed sources, deferred candidates, abstract-only papers, languages,
   and the newest preprints that indexes may not have yet. Never write "there is no work on X" from the
   papers read alone: check the whole included corpus with `find-in-corpus` and name unread candidates.

## Step 0 — setup check (once per session)
Run `$PY "$LIT" keys`. The line `Semantic Scholar route:` says how S2 is reached: `key` (own S2 key)
or `public` (shared keyless pool, usually 429). If the route is `public` or `OPENALEX_API_KEY` is missing, tell the user in one line what that costs
(keyless OpenAlex allows only a few dozen searches a day) and point to `SKILL_DIR/SETUP.md`; then continue
with what works. If the asta CLI is
present but `asta auth status` says not authenticated, skip Asta tasks and mention `asta auth login`.

## Step 1 — choose the mode
| Mode | When | Shape | Typical cost |
|---|---|---|---|
| **quick** | one factual question ("is there a paper that…", "who introduced…", a handful of refs) | done inline by you, no workflow: 10–25 queries over 3–5 sources + Asta, 1 snowball round, you read ≤10 papers | minutes |
| **economy** | a topic overview when usage limits are tight ("cheaper", "on a budget", "экономно", "лимиты") | the same 6 workflows, smaller: 5–8 search tasks (still passes A and B and Asta), no completeness-critic round, tiering, 1 snowball round from tier 3, read tier ≥2 (cap 50), synthesis, 1 judge per claim (one lens: literal + scope + ignored limitations), audit of the short answer only | ~1.5–3 h, very roughly 20–50M tokens (an estimate, not yet measured) |
| **standard** (default for "find papers / what is known") | a topic overview | 6 workflows: 8–14 search tasks, relevance tiering, snowball ≤2 rounds from tier 3, read tier ≥2 (cap 150), synthesis, 3 judges per claim + report | ~3–6 h, ~60–150M tokens for a broad topic (the search phase alone of a 14-task run took ~2 h / 42M) |
| **exhaustive** | "всё", "систематический обзор", related-work for a paper, a thesis chapter, high stakes | 24–40 search tasks + critic round, tiering, snowball until saturation from tier ≥2, read tier ≥2 (cap 400), 3 judges | 8+ h, 150–400M tokens |

When unsure between two modes, state the estimates of both and let the user choose. Economy keeps the
parts that protect recall and honesty (two passes, dual blind screening, verbatim quotes, `verify`, a
judge on every claim, an audit of the short answer) and cuts volume: fewer queries, one snowball round,
fewer papers read, one judge instead of three, no audit of the long sections. Say this in the plan, and
in the report's Method section (the finalizer reads `mode` from plan.json). Quick mode runs on the
session's own model: on a large model with high effort it is not cheap per token either. Breadth drives
cost far more than
mode: a question spanning several literatures ("methods from any field + applications everywhere")
yields 10–20k unique records. Narrow the protocol's central object (what counts as tier 3) explicitly.

## Step 2 — plan (always written to files before any search)
1. Clarify only what changes the search (field, time window, what counts as relevant). Otherwise decide
   and state your assumptions. Do not interrogate the user about their purpose: if they have stated one
   (now, earlier, or in memory), record it under "Purpose and stance" as background; the "Not covered by
   this plan" block (item 6) is where they can redirect you.
2. `init` the run and fill `RUN/protocol.md` (question, purpose and stance, criteria, scope, vocabulary
   table, seeds, targets, out of scope).
   The vocabulary table is the heart of recall: for each facet list synonyms, older names, names used in
   neighbouring fields (statistics / ML / econometrics / psychology / actuarial science / OR / physics…),
   canonical method/model/estimator names, typical title phrasing.
   Facets must not be only "methods × application domains". Also give the protocol an **assumptions
   facet**: the standard assumptions behind the core results (distributions, independence and
   stationarity, constant parameters, a correct model, the data regime, the evaluation criterion) and the
   literature on what happens when they fail, in that literature's own terms (e.g. heavy tails, regime
   switching, structural breaks, time-varying parameters, stochastic volatility, misspecification,
   robust estimation). If a purpose is known, the literature of that purpose can be one more facet.
   **Facets are a union, never an intersection.** Do not require one paper to sit in two facets at once
   (e.g. "method X AND application Y" — often empty, and the review would then wrongly report
   "nothing known"). Search each facet's own literature, include adjacent-facet papers even when they
   do not use the central method (as context, normally tier 2), and let the synthesis connect them
   (bridges, see theme-planner). Background knowledge of the user's purpose should widen the search, not
   narrow it.
3. Seeds: list 6–20 works you believe are relevant (from your knowledge or a few quick probes such as
   `$PY "$LIT" search --src oasem --q "<one-sentence description>"` without `--run`). Resolve them:
   `$PY "$LIT" seeds --run "$RUN" --known <ids…> --hidden <ids…>`. Put roughly half in `--hidden`: they are
   never used for searching or snowballing and only measure recall. Prefer seeds the user gives you.
4. Write `RUN/plan.json`:
   ```json
   {"mode": "standard", "question": "...", "core_query": "short core phrase used to filter forward citations",
    "vocabulary": ["term", "synonym", "other-field name", "..."],
    "date_from": null, "date_to": null,
    "tasks": [
      {"id": "A1-methods-s2", "facet": "...", "sources": ["s2", "s2bulk"], "seed_queries": ["...", "..."], "max_queries": 15},
      {"id": "A2-methods-oa", "facet": "...", "sources": ["openalex", "oasem", "crossref"], "seed_queries": ["..."]},
      {"id": "B1-independent-arxiv", "facet": "whole question, independent pass", "sources": ["arxiv", "s2snip"], "seed_queries": []},
      {"id": "B2-asta", "type": "asta", "seed_queries": ["sub-question 1 as a full sentence", "sub-question 2"]},
      {"id": "B3-grey", "facet": "working papers, theses, reports", "sources": ["web", "core", "openalex"], "seed_queries": []}
    ]}
   ```
   Task design:
   - Split by **facet × source group** so agents do not overlap. Pass **A** tasks get your seed queries;
     pass **B** tasks get none (independent vocabulary → valid capture–recapture estimate) and should use
     a different mix of sources. Ids MUST start with `A` or `B`.
   - Source choice by field: CS/ML/AI → s2, s2bulk, s2snip, arxiv, openalex, asta; statistics, economics,
     finance, real estate, social science → openalex, oasem, s2, crossref, arxiv (stat/econ/q-fin), web for
     working papers (SSRN/NBER/RePEc are reachable via openalex/crossref metadata and the web); physics →
     arxiv, s2, openalex; life sciences → epmc, s2, openalex; humanities → openalex, crossref, core, web.
   - Always include at least one Asta task when the CLI is authenticated, and `oasem`/`s2snip` somewhere
     (semantic and full-text passage search catch papers that use other words).
   - Recency: tasks inherit `date_from/date_to`; searchers also run date-sorted queries.
5. **Protocol critic.** Before showing the plan, run ONE subagent (Agent tool, `model: "opus"`) with the
   prompt "Read `PROMPTS/protocol-critic.md` and follow it exactly. RUN=<path>" plus the user's stated
   purpose, if any. It attacks the framing (hidden assumptions, decision context, neighbouring
   framings) and writes `RUN/protocol_critique.md`. Add the angles you accept as facets/tasks; put the
   rest in protocol.md under "Out of scope".
6. Show the user a compact plan (question as you understood it, purpose, criteria, facets, number of
   tasks and agents, sources, seeds, estimated time/tokens) **and a short "Not covered by this plan"
   block**: the implicit assumptions and neighbouring framings deliberately left out (from the critic and
   your judgment), phrased so the user can object, e.g. "data treated as i.i.d.; non-stationary
   settings appear only incidentally". Ask for a go-ahead. Their "yes" is the opt-in for
   the multi-agent workflows below. If they already said "go ahead without asking", proceed.

## Step 3 — run the workflows (economy / standard / exhaustive)
The Workflow tool only loads scripts from the session's working directory, so first copy them into the run:
`mkdir -p "$RUN/.workflows" && cp "$WF"/*.js "$RUN/.workflows/"` (RUN must be inside the project). Then call
the **Workflow** tool with `scriptPath` = `RUN/.workflows/<name>.js` and `args` (pass objects as JSON, not
strings); if that is refused, pass the file's content via `script` instead. Common args:
`{"run": RUN, "py": PY, "lit": LIT, "prompts": PROMPTS}`. Below, `WF/x.js` means `RUN/.workflows/x.js`.

1. **Search** — `scriptPath: WF/search.js`, args + `tasks` (from plan.json), `date_from`, `date_to`,
   `max_queries` (economy 10, standard 15, exhaustive 25), `critic` (economy false, standard and
   exhaustive true), `max_screen` (economy 1200, otherwise 2500). Returns per-task summaries, screening counts, critic assessment and recall.
2. Report the numbers to the user in 2–4 lines. If recall on hidden seeds is < 0.8, look at the missed
   seeds' titles: add tasks with the missing vocabulary and run `search.js` again with `round` 60+.
3. **Tiering** — recall-first screening keeps most candidates (in practice ~85% of screened records), and a
   screening cap may defer thousands unscreened. Whenever `included_total` > 300 or anything was deferred,
   run `scriptPath: WF/tier.js` (args + `round` 90, `chunk_size` 40). One grader per 40 records assigns
   tier 3 (core) / 2 (important) / 1 (peripheral) / 0 (out, excluded) to every included AND deferred record.
   Report the tier counts to the user. Records screened later (snowball) get tiers from the screeners.
4. **Snowball** — `scriptPath: WF/snowball.js`, args + `max_rounds` (economy 1, standard 2, exhaustive 4),
   `max_screen` (as in step 1) and `min_tier` (economy and standard 3, exhaustive 2: only those papers are
   expanded; expanding everything explodes).
   If it returns `stop: "paused_agent_cap"`, call it again with `start_round` = `next_round`.
   Before snowballing in `exhaustive` mode for a topic with very highly cited classics, set
   `core_query` in plan.json (it filters forward citations of papers with > `max_cites` citations).
5. **Read, verify, synthesise** — `scriptPath: WF/read.js`, args + `language` (the user's language,
   e.g. "ru"), `min_tier` (2), `max_read` (economy 50, standard 150, exhaustive 400; reading is ordered by tier, then
   screener agreement, then citations; other versions of an already listed title go to the end) and
   `recent_quota` (about 30% of `max_read`: places kept for papers from the last three years, which rank
   low on citations). Included papers that are not read go to `RUN/further_reading.md` (generated by
   `further-reading`), and the report summarises it. To improve full texts before synthesis (e.g. PDFs
   the user downloads from SSRN through their browser → `ingest-pdf`), run read.js with
   `stop_after_read: true`, add the texts, move the evidence of affected papers out of `evidence/`, then
   start a FRESH run (no `resumeFromRunId`) with `only_read: [those keys]`: it reads just them and
   synthesises from all evidence on disk. Do not resume an earlier run after rereads: its cache matches
   exact prompts, so every previously reread paper would be read yet again. read.js ends after the
   sections and claims are written (`RUN/sections/`, `RUN/claims/`, `RUN/themes.json`).
   **Coverage top-up before synthesis**: run `$PY "$LIT" coverage --run "$RUN" --facet "label=regex|regex" …`
   for the protocol's facets (asset classes or settings, the assumptions facet). A facet with included
   tier-2/3 works but (almost) none read is a hole the report would later describe as "nothing known":
   read its best 1–3 works first (`only_read`, `stop_after_read: true`), then synthesise.
6. **Judge and report** — `scriptPath: WF/judge.js`, args + `language`, `read_min_tier`, `read_cap`,
   `recent_quota` (the values used in step 5) and `judges` (economy 1, otherwise 3). Three independent
   judges per claim (literal, scope, counter-evidence), or with `judges: 1` one judge that applies all three
   in one pass, each saving its verdict to `RUN/judgments/`; then `tally-verdicts`, `verify` and the
   finalizer, which writes `RUN/report.md`. A workflow may start at most 1000 agents, and a review easily
   has 500+ claims (1500+ judges): when judge.js returns `remaining > 0`, call it again as a FRESH run (not a
   resume) — it judges only what is still missing.

**Extending a finished review** (read more papers, e.g. classics left unread by the cap): pick the keys
(`further_reading.md`), fetch their full texts first (`fulltext`; offer the user browser downloads for SSRN
versions → `ingest-pdf`), then run read.js as a FRESH run with `only_read: [keys]` (may exceed the cap) and
`synth_mode: "append"`: the planner adds new sections (`place_after`) or addenda to existing sections
(`addendum_of`) only for those papers. Browser downloads: SSRN's "Download This Paper" saves straight to
Downloads; Project Euclid (IMS journals, Berkeley Symposia; only items with a free "DOWNLOAD PDF") opens
the PDF in Chrome's viewer, whose save button shows a "Save as" dialog that the USER must confirm — say so
before starting, or ask the user to set chrome://settings/content/pdfDocuments to "Download PDFs" (their
setting: never change it yourself); then such PDFs land in Downloads without dialogs. Old JSTOR-digitised scans have no text layer: ingest-pdf keeps the PDF and readers read
the page images. Then judge.js with `report_mode: "update"` judges just the new
claims and edits `report.md` in place (backup `report.v<N>.md`; reference numbers stay stable).

**Models.** All workflows route agents by role: the many per-item agents (command runners, searchers,
triage, screeners, tier graders, readers, judges) run on Sonnet; the few judgment-heavy ones
(completeness critic, theme planner, section writers, finalizer) run on Opus. Override per run with
`models: {bulk, key}` in the workflow args (null = the session's model), or `judge_model` for judges only.

7. **Audit the final text** — `scriptPath: WF/audit.js`, args + `language`. The judges checked draft
   claims; the summary and synthesis are written afterwards and are what readers take away. The audit
   splits them into atomic statements, one Sonnet auditor checks each against the judged wording, the
   quotes, the full text (metric, comparator, data, in-sample vs cross-validated vs pure out-of-sample)
   and, for absence claims, the whole corpus; an Opus editor applies the fixes (`report.pre-audit.md` is
   kept, the list is in `audit/audit.md`). Run it after every judge.js report and every update.
   In economy mode pass `scope: "the short answer at the top of the report (both layers, 'In brief' and
   'In detail', under their headings in the report's language)"`: that is the part readers take away.
   For a re-check of one part (e.g. after rewriting the short answer) pass `scope` ("the section headed
   'Краткий ответ'"; say if it is a deliberately terse block) and move the previous `audit/` folder away
   first. Any rewrite of audited text — even shortening by you — needs such a pass: compression is exactly
   where conditions get lost or reversed.
8. Archive, then deliver. Run `$PY "$LIT" archive --run "$RUN"`: it copies the WHOLE run (sources, full
   texts, evidence, claims, judgments, reports) to the user-level archive (`LIT_ARCHIVE_DIR` in keys.env,
   default `~/lit-runs`, on Windows `C:/Users/<you>/lit-runs`) and updates `INDEX.md` there, so nothing is
   lost when the session or project folder goes away (scratch / "no folder" sessions are deleted with the
   session). Repeat it after any later change (rereads, extensions). Then read `RUN/report.md`, give the
   user the bottom line (5–10 sentences), the archive path of the report, the main caveats (recall
   estimate, PENDING items, what could not be read), and offer next steps (deeper dive on a theme, a
   date-restricted update, checking specific claims).

If the Workflow tool is unavailable (older Claude Code), run the same phases yourself with the Agent
tool: one subagent per search task (prompt: "Read PROMPTS/searcher.md and follow it" + the task fields),
then `dedup`, then two screeners per chunk (`PROMPTS/screener.md`, LENS strict/conceptual),
`merge-screen`, snowball rounds (`snowball-plan` → `snowball` batches → `recommend` → `dedup` →
(`triage.md` + `triage-apply` if > 300) → screening → `merge-screen`, stop after 2 rounds with fewer than
max(3, 2% of included) new includes), then one `reader.md` subagent per included paper, `verify`,
repair failing quotes, `theme-planner.md`, `section-writer.md` per theme, 3 `judge.md` subagents per
claim, and `finalizer.md`. Launch subagents in parallel batches.

## Quick mode (inline, no workflow)
1. `init` a run (yes, even for quick — it gives you dedup, logs and verification). Minimal protocol.
2. Run 10–25 queries yourself across ≥3 sources with different vocabularies (`--task A-quick`), at least
   one `oasem` and one `s2snip` query, plus Asta if authenticated:
   `PYTHONUTF8=1 asta literature find "<rich query>" -o "$RUN/raw/asta_q1.json" --timeout 600` then
   `import-asta` (on Windows `asta` needs `PYTHONUTF8=1`, and may live at `~/.local/bin/asta.exe`).
3. `dedup --round 0`, `show` the chunks and screen them yourself (`save-screen --screener A`),
   `merge-screen`. Then one snowball round from the includes (`snowball-plan`/`snowball`/`recommend`,
   `dedup --round 1`, screen, merge).
4. Fetch and read the top ≤10 (`fulltext`), save evidence with verbatim quotes (`save-evidence`), run
   `verify`, answer with citations to verified evidence only, and say that this was a quick search.

## Other useful commands
- `get <ids or titles…> [--abstracts]` — resolve DOIs, arXiv ids, S2/CorpusId/PMID, OpenAlex W-ids, titles.
- `verify-refs --in refs.bib` — check any bibliography (the user's paper, an LLM-written list): each
  entry VERIFIED / PENDING (could not check) / FAILED (does not exist or id points to another work).
- `stats --run`, `recall --run`, `evidence-table --run`, `list-included --run`.
- `search` without `--run` is a throw-away probe (nothing saved).

## Run directory layout
`protocol.md`, `plan.json`, `logs/*.jsonl` (every query: source, string, hits, errors), `raw/` (all
retrieved records), `seen.jsonl` (deduplicated), `queue/` (per-round screening queues; `*_deferred` =
not screened because of a cap — must be reported), `screen/`, `decisions.jsonl`, `included.jsonl`,
`fulltext/`, `evidence/`, `sections/`, `claims/`, `verify.json`, `claim_verdicts.json`, `report.md`.

## Troubleshooting
- Semantic Scholar 429 everywhere → no `S2_API_KEY`; the shared pool is exhausted. Use openalex/oasem/
  arxiv/crossref meanwhile; snowballing falls back to OpenAlex automatically.
- OpenAlex `cost_usd` grows ~0.001 per search; the free key gives 1 USD per day. Avoid huge `--limit` on
  OpenAlex keyword queries; prefer s2bulk for exhaustive boolean sweeps.
- `fulltext` NO_FULLTEXT → no open copy was found (routes: arXiv, Europe PMC, the record's OA link,
  OpenAlex locations, Unpaywall, Semantic Scholar openAccessPdf, other versions of the same title in the
  run and in OpenAlex, CiteSeerX, repository landing pages); readers fall back to the abstract
  (`basis: abstract`). In finance and economics expect roughly half of the classics to be closed.
- Windows: paths of 260+ characters cannot be opened unless LongPathsEnabled is set (a system setting:
  never change it). The scripts switch the run dir to its 8.3 short form automatically; if you open run
  files with your own Python, use that form too (`lit._win_short`).
- PDF text needs `uv` (PyMuPDF is installed on demand by `uv run`).
- DBLP is not available (bot challenge since 2026); its CS venues are covered by S2/OpenAlex.
- Windows with Smart App Control (or WDAC) on blocks unsigned executables and compiled Python extensions:
  the `asta` CLI (Paper Finder), `uvx`-launched MCP servers, PyMuPDF, and some Git-Bash tools (curl, which).
  The scripts are stdlib-only and keep working;
  PDFs fall back to pypdf (`pip install pypdf`). Skip Asta tasks there and say so. Never change the policy.
