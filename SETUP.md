# Setup

You need Claude Code, Python 3.10+, and [uv](https://docs.astral.sh/uv/) for PDF text extraction.

## 1. Install the skill

```bash
git clone https://github.com/vladikMSU/lit-search ~/.claude/skills/lit-search
```

Skills in `~/.claude/skills` are available in all projects on the machine.

## 2. Add keys (all free)

Create `~/.config/lit-search/keys.env` (Windows: `C:\Users\<you>\.config\lit-search\keys.env`). Never commit
this file.

```
OPENALEX_API_KEY=
CONTACT_EMAIL=
S2_API_KEY=
CORE_API_KEY=
LIT_ARCHIVE_DIR=
```

| Key | Needed? | What for |
|---|---|---|
| `OPENALEX_API_KEY` | yes | https://openalex.org → Settings → API key. Free daily budget of 1 USD. |
| `CONTACT_EMAIL` | yes | Crossref polite pool and Unpaywall. It is sent to these services in requests. |
| `S2_API_KEY` | recommended | [Semantic Scholar API key](https://www.semanticscholar.org/product/api#api-key-form). Without it and without Asta, the shared public pool often answers 429. |
| `CORE_API_KEY` | optional | https://core.ac.uk/services/api |
| `LIT_ARCHIVE_DIR` | optional | Where finished reviews are copied. Default: `~/lit-runs`. |

## 3. Ai2 Asta (optional)

Adds Asta Paper Finder. If you have no `S2_API_KEY`, Semantic Scholar is reached through your own Asta login.

```bash
uv tool install "git+https://github.com/allenai/asta-plugins.git@v0.127.0"
asta auth login
```

If `lit.py keys` shows `Semantic Scholar route: public`, the login has probably expired: run
`asta auth login` again.

**Windows, Claude desktop app:** the app may read its own copy of the token from
`%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Local\AI2\asta-cli\tokens.json`, while a login in an ordinary
terminal updates `%LOCALAPPDATA%\AI2\asta-cli\`. If the route stays `public` after logging in, rename the old
copy.

## 4. Check

```bash
python3 ~/.claude/skills/lit-search/scripts/lit.py keys --test
```

On Windows use `python` instead of `python3`.

## Use

Ask for a literature review, or type `/lit-search <topic>`. The skill shows a plan with a cost estimate and
waits for your approval. Results go to `lit-runs/<date>-<topic>/` in the current project (the report is
`report.md`) and are copied to the archive folder.

## Windows: Smart App Control

Smart App Control blocks unsigned programs, including the `asta` CLI and PyMuPDF. The scripts themselves use
only the Python standard library and keep working. For PDFs, install `pypdf` (`pip install pypdf`).
