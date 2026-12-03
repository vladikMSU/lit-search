# Sources available through `lit.py search --src ...`

| src | What it is | Query style | Notes and limits (free tier, Nov 2026) |
|---|---|---|---|
| `s2` | Semantic Scholar relevance search (214M papers) | plain keywords | ranked; offset+limit ≤ 1000; `--fos` filters fields of study. Free key → 1 request/s; keyless pool is shared worldwide and often returns 429. |
| `s2bulk` | Semantic Scholar bulk boolean search | `+` AND, `|` OR, `-` NOT, `"phrase"`, `prefix*`, `( )`, `~N` | **not ranked by relevance** — returns ALL matches (up to `--limit`, 1000 per page); use precise boolean queries; `--sort date` / `--sort citations` work. Best tool for exhaustive sweeps. |
| `s2snip` | Semantic Scholar snippet search over ~500-word passages of titles, abstracts **and bodies** (≈12M full texts) | a sentence describing the idea | finds papers that discuss the idea inside the text; records get a `snippet`. Needs the S2 key in practice. |
| `openalex` | OpenAlex keyword search (300M+ works, all fields, incl. books, theses, SSRN/RePEc metadata) | plain keywords | sortable (`--sort date|citations`), `--filter` accepts any OpenAlex filter (e.g. `type:article`, `primary_topic.field.id:20`, `language:ru`). Each search ≈ $0.001 of the $1/day free key budget; keyless budget is ~10× smaller and cannot page past the first page. |
| `oasem` | OpenAlex semantic (embedding) search | 1–3 natural sentences | max 50 results, 1 request/s. Strong for vocabulary mismatch across fields. |
| `arxiv` | arXiv API | plain words (→ AND of `all:` terms) or raw `ti:`, `abs:`, `au:`, `cat:` syntax | 1 request per 3 s (enforced). `--sort date` gives newest submissions; date filter is applied inside the query. |
| `crossref` | Crossref (DOIs of journals, books, proceedings) | plain keywords | relevance ranking is weak for topical queries; good for books/chapters/older journals; `--sort date`. Polite pool needs CONTACT_EMAIL. |
| `epmc` | Europe PMC (life sciences, incl. bioRxiv/medRxiv preprints) | Europe PMC syntax (`TITLE:`, `ABSTRACT:`, `AND`/`OR`) | ~10 RPS; `--sort date`. |
| `core` | CORE open-access aggregator (repositories, theses) | plain keywords | needs CORE_API_KEY; 5 requests / 10 s. |
| `asta` (via the asta CLI, not `search`) | Ai2 Paper Finder: agentic search over the S2 corpus with dense indices, citation chasing and LLM relevance judging | a rich paragraph | `asta literature find "<query>" -o file.json --timeout 600`, then `lit.py import-asta`. Needs `asta auth login`. |
| `web` (WebSearch tool) | grey literature | natural queries | register finds with `lit.py add` (metadata re-resolved via APIs). |

Not available: DBLP (bot challenge since 2026; CS venues are in S2/OpenAlex), Google Scholar (no API;
scraping is against its terms), Scopus/Web of Science (paid).

## Citation graph and recommendations
- `snowball` uses S2 references/citations (with citation contexts and "influential" flags), falls back
  to OpenAlex (`cited_by:` / `cites:` filters). Forward citations are capped by `--max-cites` (default
  500); for papers above the cap it adds OpenAlex citing works that match `plan.json` → `core_query`.
- `recommend` uses the S2 recommendations API with up to 100 included papers as positives and up to 50
  excluded papers as negatives (≤500 results).

## Full text (`fulltext`)
Order tried: arXiv HTML → arXiv PDF → Europe PMC full-text XML (PMC ids) → the record's OA PDF →
OpenAlex OA locations → Unpaywall (needs CONTACT_EMAIL). HTML landing pages/paywalls are rejected. PDF
text is extracted with PyMuPDF (via `uv run`) with `[[page N]]` markers.

## Verification (`verify`, `verify-refs`)
- Identifier check is independent of the search source: DOI → Crossref, arXiv id → arXiv API, else S2.
  Title similarity ≥ 0.9, first-author surname, year ±1 → VERIFIED. API refusals/timeouts → PENDING
  (never treated as fake). An id that resolves to a different work → FAILED.
- Quote check: normalised exact match, then a space-insensitive match (PDF spacing artefacts), then a
  fuzzy match ≥ 0.9 that must preserve every number and negation. Paraphrases fail.

## Shared rate limiting
All processes share per-host slots through `~/.cache/lit-search/rate.sqlite`, so 30 parallel agents
still send Semantic Scholar 1 request/s. Responses are cached for 7 days in `~/.cache/lit-search/cache.sqlite`
(`LIT_SEARCH_NO_CACHE=1` disables it; `LIT_SEARCH_CACHE_TTL` seconds changes it).
