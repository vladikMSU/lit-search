# lit-search

A Claude Code skill for systematic, high-recall scientific literature reviews in any field, built only on
free and open scholarly APIs.

Ask Claude for a literature review and the skill runs the whole process: it plans the search, queries
several indexes, screens the results, follows citations, reads the papers, writes the review, and checks
every claim against quotes from the sources.

## How it works

| Stage | What happens |
|---|---|
| 1. Plan | A protocol with the question, inclusion criteria, facets and vocabulary. A critic looks for gaps in it. You approve the plan before anything runs. |
| 2. Search | Two independent passes over several sources. Some known relevant papers are kept hidden to measure recall. |
| 3. Screen | Deduplication, a title triage for large sets, then two independent screeners on title and abstract. A record stays if either one keeps it. |
| 4. Rank | Each kept paper gets a relevance tier: core, important, peripheral or out. |
| 5. Snowball | References, citing papers and recommendations of the core papers go through the same screening. |
| 6. Read | One agent per paper extracts findings with verbatim quotes. A script checks that each quote is really in the text. |
| 7. Write and judge | Sections are drafted from the findings only. Three judges check each claim: literal meaning, scope, counter-evidence. |
| 8. Audit | Statements in the final text are checked again, because conditions get lost when text is summarised. |

Everything is saved to disk as plain files: queries, raw records, screening decisions, full texts, quotes,
verdicts. Any sentence of the report can be traced back to a quote.

## Sources

- **Search:** Semantic Scholar, OpenAlex (keyword and semantic), arXiv, Crossref, Europe PMC, CORE, and
  Ai2 Asta Paper Finder.
- **Full text:** open copies only (arXiv, Europe PMC, Unpaywall, OpenAlex locations, CORE, repositories),
  or a PDF you obtained yourself. No Sci-Hub and no paywall circumvention.
- **Metadata checks:** Crossref, DataCite, arXiv, Semantic Scholar.

Semantic Scholar is central to the pipeline: relevance search, bulk boolean search, passage search in full
texts, the citation graph, and recommendations. All parallel agents share one rate limiter (about one
request per second for Semantic Scholar), and responses are cached for 7 days.

## One pilot run

A broad review across finance and statistics, November 2026:

| | |
|---|---|
| Search queries | 294 |
| Records collected / unique | 64,415 / 33,823 |
| Included after screening | 8,477 |
| Papers included after reading | 202 (119 in full text, 64 through papers that describe them, 19 from the abstract) |
| Findings with verbatim quotes | 1,308 |
| Claims judged | 894 (592 supported, 302 reworded, 0 unsupported) |
| Hidden known papers found | 8 of 8 |

## Limits

- **It is expensive.** The pilot used roughly 5,000 agent runs and 350–380 million tokens, including
  debugging and reruns. An `economy` mode (fewer queries and papers, one snowball round, one judge per
  claim, an audit of the short answer only) is meant to cost several times less; its cost has not been
  measured yet.
- **It still makes mistakes.** After the judges had finished, an outside reviewer found four substantive
  errors in the pilot's short summary. The audit stage was added because of that. Check a number against its
  source before you rely on it.
- **One pilot is not a benchmark.** Recall was estimated from 8 hidden papers and the overlap of two passes.
- **Semantic Scholar access matters.** The pilot had steady access. Without an API key, the shared public
  pool is often unavailable, and results will be weaker.
- **Coverage.** Snowballing in the pilot stopped at its two-round limit, not at saturation. Searches were in
  English, and many older papers had no open copy.

## Install

See [SETUP.md](SETUP.md). In short:

```bash
git clone https://github.com/vladikMSU/lit-search ~/.claude/skills/lit-search
python3 ~/.claude/skills/lit-search/scripts/lit.py keys --test
```

Then ask Claude Code, for example, "do a literature review on …" or type `/lit-search <topic>`.

## Layout

- [SKILL.md](SKILL.md): the protocol Claude follows
- [scripts/](scripts): the command-line tool (Python standard library only, plus an optional PDF extractor)
- [prompts/](prompts): one prompt per agent role
- [workflows/](workflows): orchestration scripts for the Claude Code Workflow tool
- [references/apis.md](references/apis.md): API syntax and limits

## Acknowledgements

Paper data, citation links and recommendations come in large part from
[Semantic Scholar](https://www.semanticscholar.org/), through its API. Thanks to Ai2 for making it available.

If you publish work that used Semantic Scholar through this tool, name Semantic Scholar as a source. In a
scientific publication, cite: Kinney et al. (2023), *The Semantic Scholar Open Data Platform*,
[arXiv:2301.10140](https://arxiv.org/abs/2301.10140).

Thanks also to OpenAlex, arXiv, Crossref, Europe PMC, CORE, Unpaywall and DataCite.

## Licence

MIT, see [LICENSE](LICENSE). PDF extraction installs PyMuPDF on demand; it has its own licence (AGPL or
commercial). This project is not affiliated with Ai2, Semantic Scholar, OpenAlex or Anthropic. Follow each
API's terms of use.
