#!/usr/bin/env python3
"""lit-search CLI: systematic literature search over free scholarly APIs.

Run `python lit.py -h` for commands. All state for one review lives in a run directory (see SKILL.md).
Metadata comes only from API responses; quotes are checked mechanically against fetched full text.
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

import litsrc as S  # noqa: E402
from litnet import CFG, CONFIG_PATH, HttpError, NetError, eprint, request  # noqa: E402

SCRIPT_DIR = Path(__file__).resolve().parent


# ================================================================ run-dir helpers

def _win_short(p: Path) -> Path:
    """Windows without LongPathsEnabled cannot open files whose full path is >= 260 characters, and run
    dirs inside deep workspaces get there quickly (fulltext/<key>.meta.json). Use the 8.3 short form of the
    run dir, or the extended-length prefix when the volume has no short names."""
    s = str(p)
    if os.name != "nt" or len(s) < 110:
        return p
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetShortPathNameW(s, buf, 32768)
        if 0 < n < 32768 and len(buf.value) < len(s) - 20:
            return Path(buf.value)
    except Exception:
        pass
    return p if s.startswith("\\\\?\\") else Path("\\\\?\\" + s)


def rd(args) -> Path:
    p = Path(args.run).expanduser().resolve()
    if not p.exists():
        sys.exit(f"run dir does not exist: {p} (create it with: lit.py init {p})")
    return _win_short(p)


def safe(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", key)[:150]


def read_jsonl(path):
    out = []
    p = Path(path)
    if not p.exists():
        return out
    with p.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    eprint(f"warning: bad JSON line in {p}")
    return out


def write_jsonl(path, rows, mode="w"):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp") if mode == "w" else p
    with tmp.open(mode, encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    if mode == "w":
        os.replace(tmp, p)


def read_json(path, default=None):
    p = Path(path)
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


def write_json(path, obj):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def read_stdin_json():
    # Agents pipe UTF-8 through bash heredocs; on Windows sys.stdin would decode it with the ANSI code page
    # (cp1251 here) and store Cyrillic as mojibake. Read bytes and decode UTF-8 explicitly.
    raw = sys.stdin.buffer.read()
    try:
        data = raw.decode("utf-8")
    except UnicodeDecodeError:
        data = raw.decode(sys.stdin.encoding or "utf-8", errors="replace")
    data = data.lstrip("\ufeff")
    if not data.strip():
        sys.exit("expected JSON on stdin")
    try:
        return json.loads(data)
    except json.JSONDecodeError as e:
        sys.exit(f"invalid JSON on stdin: {e}")


def short(rec, n_auth=3):
    au = rec.get("authors") or []
    a = ", ".join(au[:n_auth]) + (" et al." if len(au) > n_auth else "")
    return a


def fmt_line(i, rec, mark=""):
    c = rec.get("citations")
    cs = f" ({c} cit)" if c is not None else ""
    v = f" — {rec['venue']}" if rec.get("venue") else ""
    return f"{i:>3}. [{rec.get('year') or '????'}] {rec.get('title') or '(no title)'}{v}{cs}  <{rec['key']}>{mark}"


# ================================================================ registry (dedup index)

class Registry:
    """All unique records of a run (seen.jsonl) plus an id -> key index and a title index."""

    ID_FIELDS = ("doi", "arxiv", "s2", "corpus", "openalex", "pmid", "pmc", "dblp", "acl", "core", "epmc")

    def __init__(self, run: Path, with_secondary: bool = False):
        self.run = run
        self.path = run / "seen.jsonl"
        self.recs = {r["key"]: r for r in read_jsonl(self.path)}
        if with_secondary:  # never for dedup: these records were not screened
            for r in read_jsonl(run / "secondary.jsonl"):
                self.recs.setdefault(r["key"], r)
        self.idx = {}
        self.tidx = {}
        self.bucket = {}
        for r in self.recs.values():
            self._index(r)

    def _index(self, r):
        for f in self.ID_FIELDS:
            v = r.get("ids", {}).get(f)
            if v:
                self.idx[f"{f}:{str(v).lower()}"] = r["key"]
        nt = S.norm_title(r.get("title"))
        if len(nt) >= 12:
            self.tidx.setdefault(nt, []).append(r["key"])
            self.bucket.setdefault(" ".join(nt.split()[:3]), []).append(r["key"])

    def find(self, rec):
        for f in self.ID_FIELDS:
            v = rec.get("ids", {}).get(f)
            if v and f"{f}:{str(v).lower()}" in self.idx:
                return self.idx[f"{f}:{str(v).lower()}"]
        nt = S.norm_title(rec.get("title"))
        if len(nt) < 12:
            return None
        y = rec.get("year")
        for k in self.tidx.get(nt, []):
            ry = self.recs[k].get("year")
            if not y or not ry or abs(int(y) - int(ry)) <= 1:
                return k
        for k in self.bucket.get(" ".join(nt.split()[:3]), []):
            other = self.recs[k]
            ry = other.get("year")
            if y and ry and abs(int(y) - int(ry)) > 1:
                continue
            if S.title_sim(nt, other.get("title")) >= 0.93:
                fa, fb = S.surname((rec.get("authors") or [""])[0]), S.surname((other.get("authors") or [""])[0])
                if not fa or not fb or fa == fb:
                    return k
        return None

    def add(self, rec):
        """Insert or merge; returns (key, is_new)."""
        k = self.find(rec)
        if k:
            merge_into(self.recs[k], rec)
            self._index(self.recs[k])
            return k, False
        key = rec["key"]
        while key in self.recs:
            key += "+"
        rec["key"] = key
        self.recs[key] = rec
        self._index(rec)
        return key, True

    def save(self):
        write_jsonl(self.path, self.recs.values())


def merge_into(base, new):
    for f, v in (new.get("ids") or {}).items():
        if v and not base["ids"].get(f):
            base["ids"][f] = v
    for f in ("title", "year", "date", "venue", "url", "oa_pdf", "type", "snippet", "journal_ref"):
        if new.get(f) and not base.get(f):
            base[f] = new[f]
    if new.get("abstract") and len(new["abstract"]) > len(base.get("abstract") or ""):
        base["abstract"] = new["abstract"]
    if len(new.get("authors") or []) > len(base.get("authors") or []):
        base["authors"] = new["authors"]
    if new.get("citations") is not None:
        base["citations"] = max(base.get("citations") or 0, new["citations"] or 0)
    if new.get("contexts"):
        base.setdefault("contexts", [])
        base["contexts"] = (base["contexts"] + new["contexts"])[:6]
    fv = base.setdefault("found_via", [])
    for x in new.get("found_via") or []:
        if x not in fv:
            fv.append(x)
    if len(fv) > 60:  # keep provenance bounded; counts stay in logs
        base["found_via"] = fv[:60]


# ================================================================ commands

def archive_root() -> Path:
    """User-level home of finished reviews, outside any project or session folder (survives deleting a session).
    LIT_ARCHIVE_DIR in keys.env overrides the default ~/lit-runs (Windows: C:\\Users\\<you>\\lit-runs)."""
    return Path(os.path.expanduser(CFG.get("LIT_ARCHIVE_DIR") or "~/lit-runs"))


def cmd_archive(args):
    """Copy the whole run (sources, full texts, evidence, claims, judgments, reports) to the user-level archive
    and keep an index of all archived reviews. Safe to repeat: later calls update the copy."""
    run = rd(args)
    dest_root = Path(os.path.expanduser(args.dest)) if args.dest else archive_root()
    name = Path(str(Path(args.run).expanduser().resolve())).name
    dest = dest_root / name
    src_s, dst_s = str(run), str(dest.resolve() if dest.exists() else dest)
    if os.name == "nt":  # long paths inside the copy
        dst_s = dst_s if dst_s.startswith("\\\\?\\") else "\\\\?\\" + os.path.abspath(dst_s)
    shutil.copytree(src_s, dst_s, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("*.tmp", "*.new") if not args.everything else None)
    n_files, size = 0, 0
    for dp, _, fs in os.walk(dst_s):
        for f in fs:
            n_files += 1
            try:
                size += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
    title = ""
    proto = run / "protocol.md"
    if proto.exists():
        first = proto.read_text(encoding="utf-8").splitlines()[:1]
        title = first[0].lstrip("# ").strip() if first else ""
    idx = dest_root / "INDEX.md"
    lines = idx.read_text(encoding="utf-8").splitlines() if idx.exists() else \
        ["# Literature reviews (lit-search archive)", "", "| run | topic | report | archived |", "|---|---|---|---|"]
    lines = [ln for ln in lines if not ln.startswith(f"| {name} |")]
    lines.append(f"| {name} | {title} | {name}/report.md | {date.today().isoformat()} |")
    idx.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"archived_to": str(dest), "files": n_files, "size_mb": round(size / 1e6, 1),
                      "index": str(idx)}, ensure_ascii=False))


def cmd_init(args):
    p = Path(args.run).expanduser().resolve()
    for d in ("raw", "logs", "queue", "screen", "snowball", "fulltext", "evidence"):
        (p / d).mkdir(parents=True, exist_ok=True)
    if not (p / "protocol.md").exists():
        (p / "protocol.md").write_text(PROTOCOL_TEMPLATE.format(today=date.today().isoformat()), encoding="utf-8")
    print(f"run dir ready: {p}")
    print(f"finished reviews are copied with `archive` to {archive_root()} (survives deleting the session)")
    print("next: fill protocol.md and plan.json (see SKILL.md), then run searches")


PROTOCOL_TEMPLATE = """# Search protocol (created {today})

## Question
<one paragraph, as precise as possible>

## Purpose and stance
(only what the user has said — do not interrogate; background that widens the search, never a filter)
- What the result is for: ...
- Assumptions the user considers naive: ...

## Mode
quick | standard | exhaustive

## Inclusion criteria
- ...
- Papers from an adjacent facet (assumption violations, the purpose's own literature) are included even
  without the central method, as context; the synthesis connects them. Facets are a union, never an
  intersection.

## Exclusion criteria
- ...

## Scope
- Dates: <from> .. <to>
- Fields / communities that may use different vocabulary for the same idea: ...
- Languages: ...
- Document types: articles, preprints, theses, working papers, ...

## Facets and vocabulary
| Facet | Terms, synonyms, older names, neighbouring-field names |
|---|---|
| (methods / objects) | ... |
| (application domains) | ... |
| Assumptions and their violations | the core results' assumptions and the literature on what happens when they fail |
| (optional) Literature of the stated purpose | searched on its own, not intersected with the methods |

## Out of scope (stated explicitly, shown to the user before the run)
- ...

## Relevance tiers (used by the tier graders; specific to this question)
- 3 — core: the central object in its central setting; also papers testing it under violated assumptions
- 2 — important: key methodology the core builds on, surveys, major comparisons; adjacent-facet papers
  (assumption violations or the purpose's literature) that bear on the question without the central method
- 1 — peripheral: same techniques elsewhere, minor variants
- 0 — out: the exclusions

## Seeds
- Known seeds (used to start snowballing): ...
- Hidden seeds (held out, used only to measure recall): ...

## Targets
- Relative recall on hidden seeds >= 0.9
- Stop snowballing after 2 rounds in a row with < max(3, 2% of included) new includes, at most 4 rounds
"""


def log_query(run, task, entry):
    if not run:
        return
    write_jsonl(run / "logs" / f"{safe(task)}.jsonl", [entry], mode="a")


def cmd_search(args):
    run = rd(args) if args.run else None
    fn = S.SOURCES.get(args.src)
    if not fn:
        sys.exit(f"unknown source {args.src}; choose from {', '.join(S.SOURCES)}")
    kw = dict(limit=args.limit, date_from=args.date_from, date_to=args.date_to, sort=args.sort)
    if args.fos:
        kw["fields_of_study"] = args.fos
    if args.filter:
        kw["filter_extra"] = args.filter
    entry = {"task": args.task, "src": args.src, "q": args.q, "from": args.date_from, "to": args.date_to,
             "sort": args.sort, "limit": args.limit, "round": args.round}
    try:
        recs, meta = fn(args.q, **kw)
    except (HttpError, NetError) as e:
        entry.update({"status": "error", "error": str(e)[:500]})
        log_query(run, args.task or "adhoc", entry)
        print(f"ERROR ({args.src}): {e}")
        print("This is a tool failure, not an empty result. Retry later or use another source; do not conclude 'nothing exists'.")
        sys.exit(3)
    recs = [r for r in recs if r and r.get("title")]
    for i, r in enumerate(recs, 1):
        r["found_via"] = [{"task": args.task, "src": args.src, "q": args.q, "rank": i, "kind": args.kind,
                           "round": args.round}]
    entry.update({"status": "ok", "hits": len(recs), "total": meta.get("total")})
    if meta.get("cost_usd") is not None:
        entry["openalex_cost_usd_session"] = meta["cost_usd"]
    if meta.get("arxiv_query"):
        entry["arxiv_query"] = meta["arxiv_query"]

    new_to_task = len(recs)
    if run and args.task:
        out = run / "raw" / f"r{args.round}_{safe(args.task)}.jsonl"
        prev = set()
        for r in read_jsonl(out):
            prev.add(r["key"])
            for f in ("doi", "arxiv", "s2"):
                v = r.get("ids", {}).get(f)
                if v:
                    prev.add(f"{f}:{v}")

        def is_prev(r):
            if r["key"] in prev:
                return True
            return any(f"{f}:{r['ids'].get(f)}" in prev for f in ("doi", "arxiv", "s2") if r["ids"].get(f))

        new_to_task = sum(1 for r in recs if not is_prev(r))
        write_jsonl(out, recs, mode="a")
        entry["new_to_task"] = new_to_task
    log_query(run, args.task or "adhoc", entry)

    reg = Registry(run) if run else None
    print(f"# {args.src} | q={args.q!r} | hits={len(recs)} total={meta.get('total')} | new_to_this_task={new_to_task}"
          + (f" | arxiv_query={meta['arxiv_query']}" if meta.get("arxiv_query") else "")
          + (f" | openalex_spend_this_call_usd={meta['cost_usd']}" if meta.get("cost_usd") else ""))
    for i, r in enumerate(recs[: args.show], 1):
        mark = ""
        if reg and reg.find(r):
            mark = "  [seen in earlier rounds]"
        print(fmt_line(i, r, mark))
        if args.abstracts and r.get("abstract"):
            print("       " + r["abstract"][:400])
        if r.get("snippet"):
            print("       snippet: " + r["snippet"][:500])
    if len(recs) > args.show:
        print(f"... {len(recs) - args.show} more saved (not shown)")


def resolve_ids(idents):
    """Resolve free-form ids (DOI, arXiv, S2, CorpusId, PMID, OpenAlex W..., URLs) to records."""
    want = []
    for x in idents:
        x = x.strip()
        if not x:
            continue
        if re.match(r"^W\d+$", x, re.I) or "openalex.org/" in x:
            want.append(("oa", "W" + re.sub(r"\D", "", x.rsplit("/", 1)[-1])))
        elif S.norm_doi(x) and not S.arxiv_from_doi(S.norm_doi(x)):
            want.append(("s2", "DOI:" + S.norm_doi(x)))
        elif S.norm_arxiv(x) and (x.lower().startswith("arxiv") or "arxiv.org" in x or re.fullmatch(r"\d{4}\.\d{4,5}(v\d+)?", x)):
            want.append(("s2", "ARXIV:" + S.norm_arxiv(x)))
        elif re.fullmatch(r"[0-9a-f]{40}", x):
            want.append(("s2", x))
        elif x.lower().startswith(("corpusid:", "pmid:", "acl:", "doi:", "arxiv:")):
            pre, val = x.split(":", 1)
            pre = {"corpusid": "CorpusId", "pmid": "PMID", "acl": "ACL", "doi": "DOI", "arxiv": "ARXIV"}[pre.lower()]
            want.append(("s2", f"{pre}:{val}"))
        else:
            want.append(("title", x))
    out = []
    s2ids = [v for t, v in want if t == "s2"]
    s2res = {}
    if s2ids:
        try:
            res = S.s2_batch(s2ids)
            for q, p in zip(s2ids, res):
                s2res[q] = S.from_s2(p) if p else None
        except (HttpError, NetError) as e:
            eprint(f"S2 batch failed: {e}")
    for t, v in want:
        rec = None
        try:
            if t == "s2":
                rec = s2res.get(v)
                if rec is None and v.startswith("DOI:"):
                    w = S.oa_get_one("doi:" + v[4:])
                    rec = S.from_oa(w) or S.crossref_doi(v[4:])
                elif rec is None and v.startswith("ARXIV:"):
                    r = S.arxiv_by_ids([v[6:]])
                    rec = r[0] if r else None
            elif t == "oa":
                rec = S.from_oa(S.oa_get_one(v))
            elif t == "title":
                rec = match_title(v)
        except HttpError as e:
            if e.status != 404:
                eprint(f"{v}: {e}")
        except NetError as e:
            eprint(f"{v}: network failure, unresolved: {e}")
        out.append((v, rec))
    return out


def match_title(title, year=None):
    """Best API match for a title (S2 title-match endpoint, then OpenAlex). Returns record or None."""
    best = None
    try:
        r = request(f"{S.S2_url()}/paper/search/match?" + S.qs({"query": title, "fields": S.S2_FIELDS_LIGHT}),
                    headers=S.s2_headers())
        d = (r.get("data") or [None])[0]
        rec = S.from_s2(d) if d else None
        if rec and S.title_sim(rec["title"], title) >= 0.85:
            best = rec
    except HttpError as e:
        if e.status != 404:
            eprint(f"S2 match: {e}")
    if not best:
        recs, _ = S.oa_search(title, limit=5)
        for rec in recs:
            if S.title_sim(rec.get("title"), title) >= 0.9 and (not year or not rec.get("year") or abs(rec["year"] - int(year)) <= 1):
                best = rec
                break
    return best


def cmd_get(args):
    idents = list(args.ids)
    if args.file:
        idents += [l.strip() for l in Path(args.file).read_text(encoding="utf-8").splitlines() if l.strip()]
    res = resolve_ids(idents)
    rows = []
    for q, rec in res:
        if rec:
            rows.append(rec)
            if args.json:
                print(json.dumps(rec, ensure_ascii=False))
            else:
                print(fmt_line(len(rows), rec))
                if args.abstracts and rec.get("abstract"):
                    print("       " + rec["abstract"][:600])
        else:
            print(f"UNRESOLVED: {q}")
    if args.out:
        write_jsonl(args.out, rows, mode="a")


def cmd_seeds(args):
    run = rd(args)
    for kind, ids in (("known", args.known or []), ("hidden", args.hidden or [])):
        if not ids:
            continue
        res = resolve_ids(ids)
        rows = []
        for q, rec in res:
            if not rec:
                print(f"UNRESOLVED {kind} seed: {q}  (fix the id or drop it; never keep an unverified seed)")
                continue
            rec["found_via"] = [{"task": "seeds", "src": "seed", "kind": "seed", "round": 0}]
            rows.append(rec)
            print(f"{kind}: " + fmt_line(len(rows), rec))
        write_jsonl(run / f"seeds_{kind}.jsonl", rows, mode="a")
        if kind == "known":
            write_jsonl(run / "raw" / "r0_seeds.jsonl", rows, mode="a")
    print("hidden seeds are NOT fed into search or snowballing; they only measure recall (lit.py recall)")


def cmd_add(args):
    """Add a record found outside the APIs (e.g. via web search). Metadata is re-resolved from APIs."""
    run = rd(args)
    rec = None
    ident = args.doi or args.arxiv
    if ident:
        rec = (resolve_ids([ident]) or [(None, None)])[0][1]
    if not rec and args.title:
        rec = match_title(args.title, args.year)
    if rec:
        status = "resolved"
    else:
        status = "unresolved"
        rec = S.make_record(ids={"doi": S.norm_doi(args.doi), "arxiv": S.norm_arxiv(args.arxiv)}, title=args.title,
                            authors=[a.strip() for a in (args.authors or "").split(";") if a.strip()], year=args.year,
                            url=args.url, extra={"unresolved": True})
    rec["found_via"] = [{"task": args.task, "src": "web", "kind": "web", "round": args.round, "url": args.url}]
    write_jsonl(run / "raw" / f"r{args.round}_{safe(args.task)}.jsonl", [rec], mode="a")
    print(f"{status}: " + fmt_line(1, rec))


def cmd_import_asta(args):
    run = rd(args)
    data = json.loads(Path(args.infile).read_text(encoding="utf-8"))
    items = data.get("results") if isinstance(data, dict) else data
    items = items or (data.get("papers") if isinstance(data, dict) else []) or []
    recs, need = [], []
    for i, it in enumerate(items, 1):
        ext = it.get("externalIds") or {}
        rec = S.make_record(
            ids={"corpus": it.get("corpusId") or it.get("corpus_id") or ext.get("CorpusId"),
                 "s2": it.get("paperId"), "doi": S.norm_doi(ext.get("DOI") or it.get("doi")),
                 "arxiv": S.norm_arxiv(ext.get("ArXiv"))},
            title=it.get("title"), authors=[a.get("name") if isinstance(a, dict) else a for a in it.get("authors") or []],
            year=it.get("year"), venue=it.get("venue"), abstract=it.get("abstract"),
            citations=it.get("citationCount"),
            extra={"asta_score": it.get("relevanceScore"),
                   "asta_summary": ((it.get("relevanceJudgement") or {}).get("relevanceSummary"))})
        rec["found_via"] = [{"task": args.task, "src": "asta", "kind": "asta", "rank": i, "round": args.round,
                             "q": args.query}]
        recs.append(rec)
        sid = S.s2_id_for(rec)
        if sid:
            need.append((rec, sid))
    if need:  # enrich with full S2 metadata
        try:
            res = S.s2_batch([s for _, s in need])
            for (rec, _), p in zip(need, res):
                full = S.from_s2(p) if p else None
                if full:
                    merge_into(rec, full)
                    rec["key"] = S.record_key(rec)
        except (HttpError, NetError) as e:
            eprint(f"enrichment failed (records kept as-is): {e}")
    recs = [r for r in recs if r.get("title")]
    write_jsonl(run / "raw" / f"r{args.round}_{safe(args.task)}.jsonl", recs, mode="a")
    log_query(run, args.task, {"task": args.task, "src": "asta", "q": args.query, "hits": len(recs), "status": "ok",
                                "round": args.round})
    print(f"imported {len(recs)} Asta results into raw/r{args.round}_{safe(args.task)}.jsonl")
    for i, r in enumerate(recs[:args.show], 1):
        print(fmt_line(i, r))


def enrich(recs):
    """Fill missing abstracts/ids for new records: S2 batch first, then OpenAlex by DOI."""
    need = [(r, S.s2_id_for(r)) for r in recs if (not r.get("abstract") or not r["ids"].get("s2"))]
    need = [(r, i) for r, i in need if i]
    filled = 0
    for i in range(0, len(need), 500):
        part = need[i:i + 500]
        try:
            res = S.s2_batch([x for _, x in part], fields=S.S2_FIELDS_LIGHT)
        except (HttpError, NetError) as e:
            eprint(f"S2 enrichment failed for {len(part)} records: {e}")
            continue
        for (r, _), p in zip(part, res):
            full = S.from_s2(p) if p else None
            if full:
                had = bool(r.get("abstract"))
                merge_into(r, full)
                filled += (not had and bool(r.get("abstract")))
    still = [r for r in recs if not r.get("abstract") and r["ids"].get("doi")]
    for i in range(0, len(still), 50):
        part = still[i:i + 50]
        try:
            res, _ = S.oa_works({"filter": "doi:" + "|".join(r["ids"]["doi"] for r in part)}, 50)
        except (HttpError, NetError) as e:
            eprint(f"OpenAlex enrichment failed: {e}")
            continue
        by = {x["ids"].get("doi"): x for x in res if x}
        for r in part:
            x = by.get(r["ids"]["doi"])
            if x:
                had = bool(r.get("abstract"))
                merge_into(r, x)
                filled += (not had and bool(r.get("abstract")))
    return filled


def cmd_dedup(args):
    run = rd(args)
    reg = Registry(run)
    merged_log = run / "raw" / ".merged.json"
    merged = set(read_json(merged_log, []))
    files = sorted(glob.glob(str(run / "raw" / f"r{args.round}_*.jsonl")))
    files = [f for f in files if Path(f).name not in merged]
    if not files:
        print(f"no unmerged raw files for round {args.round}")
    batch_new, n_in = [], 0
    for f in files:
        for rec in read_jsonl(f):
            n_in += 1
            if not rec.get("title"):
                continue
            rec.setdefault("ids", {})
            rec.setdefault("found_via", [])
            key, is_new = reg.add(rec)
            if is_new:
                batch_new.append(reg.recs[key])
    filled = enrich(batch_new) if (batch_new and not args.no_enrich) else 0
    # enrichment can reveal that two "new" records are the same paper (e.g. arXiv preprint + journal DOI)
    reg2_keys = set()
    final_new = []
    batch_keys = {x["key"] for x in batch_new}
    for r in batch_new:
        dup = None
        for f in Registry.ID_FIELDS:
            v = r["ids"].get(f)
            if v:
                k = reg.idx.get(f"{f}:{str(v).lower()}")
                if k and k != r["key"] and k in reg.recs and (k not in batch_keys or k in reg2_keys):
                    dup = k
                    break
        if dup:
            merge_into(reg.recs[dup], r)
            reg.recs.pop(r["key"], None)
        else:
            reg2_keys.add(r["key"])
            reg._index(r)
            final_new.append(r)
    reg.save()
    # queue = new records of this round (append if dedup is re-run within the same round)
    qpath = run / "queue" / f"r{args.round}.jsonl"
    existing = {r["key"] for r in read_jsonl(qpath)}
    add = [r for r in final_new if r["key"] not in existing]
    write_jsonl(qpath, add, mode="a")
    write_json(merged_log, sorted(merged | {Path(f).name for f in files}))
    total_q = len(existing) + len(add)
    print(json.dumps({"round": args.round, "raw_records_in": n_in, "new_unique": len(add), "queue_total": total_q,
                      "seen_total": len(reg.recs), "abstracts_filled": filled,
                      "chunks_30": math.ceil(total_q / 30) if total_q else 0}, ensure_ascii=False))


def cmd_show(args):
    run = rd(args)
    q = read_jsonl(run / "queue" / f"r{args.round}.jsonl")
    part = q[args.chunk * args.chunk_size:(args.chunk + 1) * args.chunk_size]
    if not part:
        print("EMPTY CHUNK")
        return
    print(f"# round {args.round} chunk {args.chunk}: records {args.chunk * args.chunk_size + 1}..{args.chunk * args.chunk_size + len(part)} of {len(q)}")
    if args.titles_only:
        for r in part:
            v = f" | {r['venue']}" if r.get("venue") else ""
            print(f"KEY: {r['key']} | {r.get('year') or '????'} | {r.get('title')}{v}")
        return
    for r in part:
        print("=" * 80)
        print(f"KEY: {r['key']}")
        print(f"TITLE: {r.get('title')}")
        print(f"YEAR: {r.get('year')} | VENUE: {r.get('venue')} | TYPE: {r.get('type')} | CITATIONS: {r.get('citations')}")
        print(f"AUTHORS: {short(r, 5)}")
        if r.get("abstract"):
            print(f"ABSTRACT: {r['abstract'][:args.max_abstract]}")
        else:
            print("ABSTRACT: (none available — judge from title/venue/snippets; if plausibly relevant mark uncertain)")
        if r.get("snippet"):
            print(f"FULLTEXT SNIPPET: {r['snippet'][:600]}")
        if r.get("asta_summary"):
            print(f"ASTA RELEVANCE NOTE: {r['asta_summary'][:400]}")
        if r.get("contexts"):
            print("CITATION CONTEXTS: " + " | ".join(c for c in r["contexts"][:2] if c)[:600])
        kinds = sorted({fv.get("kind") for fv in r.get("found_via", []) if fv.get("kind")})
        print(f"FOUND VIA: {', '.join(kinds)} ({len(r.get('found_via', []))} hits)")


VALID_DEC = {"include", "uncertain", "exclude"}


def cmd_save_screen(args):
    run = rd(args)
    q = read_jsonl(run / "queue" / f"r{args.round}.jsonl")
    part = q[args.chunk * args.chunk_size:(args.chunk + 1) * args.chunk_size]
    keys = {r["key"] for r in part}
    data = read_stdin_json()
    if isinstance(data, dict):
        data = data.get("decisions", [])
    bad, got = [], {}
    for d in data:
        k, dec = d.get("key"), (d.get("decision") or "").lower()
        if k not in keys:
            bad.append(f"unknown key {k!r}")
            continue
        if dec not in VALID_DEC:
            bad.append(f"{k}: invalid decision {dec!r}")
            continue
        tier = d.get("tier")
        if tier is not None:
            try:
                tier = int(tier)
                assert 0 <= tier <= 3
            except (ValueError, TypeError, AssertionError):
                bad.append(f"{k}: tier must be 0, 1, 2 or 3")
                continue
        elif args.screener.upper() == "R":
            bad.append(f"{k}: tier is required in relevance tiering")
            continue
        got[k] = {"key": k, "decision": dec, "reason": (d.get("reason") or "")[:500], "tier": tier}
    missing = sorted(keys - set(got))
    sub = {"T": "triage", "R": "tiering"}.get(args.screener.upper(), "")
    out = run / "screen" / f"r{args.round}" / sub / f"c{args.chunk:04d}.{args.screener}.json"
    write_json(out, list(got.values()))
    counts = {x: sum(1 for v in got.values() if v["decision"] == x) for x in VALID_DEC}
    print(json.dumps({"saved": len(got), "counts": counts, "missing": missing, "errors": bad[:20]}, ensure_ascii=False))
    if missing or bad:
        print("Chunk incomplete: screen the missing keys and run save-screen again with ALL decisions.")
        sys.exit(2)


def plan_vocab(run):
    plan = read_json(run / "plan.json", {}) or {}
    terms = plan.get("vocabulary") or []
    if plan.get("core_query"):
        terms = terms + [plan["core_query"]]
    return [S.norm_title(t) for t in terms if S.norm_title(t)]


def priority(rec, vocab):
    """Cheap pre-screen ordering signal: citation-graph links, recommendation, search hits, vocabulary hits."""
    fv = rec.get("found_via") or []
    seeds = {x.get("seed") for x in fv if x.get("seed")}
    kinds = [x.get("kind") for x in fv]
    t = " " + S.norm_title(rec.get("title")) + " "
    a = " " + S.norm_title(rec.get("abstract")) + " "
    lex = sum(2 for v in vocab if f" {v} " in t) + sum(1 for v in vocab if f" {v} " in a)
    return (2 * len(seeds) + 2 * ("recommend" in kinds) + min(3, kinds.count("search")) + ("asta" in kinds)
            + ("seed" in kinds) * 10 + lex + 0.3 * math.log10(1 + (rec.get("citations") or 0)))


def cmd_triage_apply(args):
    run = rd(args)
    qpath = run / "queue" / f"r{args.round}.jsonl"
    backup = run / "queue" / f"r{args.round}_pretriage.jsonl"
    if backup.exists():
        sys.exit(f"triage already applied for round {args.round} (backup exists: {backup})")
    q = read_jsonl(qpath)
    n_chunks = math.ceil(len(q) / args.chunk_size) if q else 0
    tdec, missing = {}, []
    for c in range(n_chunks):
        f = run / "screen" / f"r{args.round}" / "triage" / f"c{c:04d}.T.json"
        if not f.exists():
            missing.append(c)
            continue
        for d in read_json(f, []):
            tdec[d["key"]] = d
    if missing and not args.allow_missing:
        print(json.dumps({"applied": False, "missing_triage_chunks": missing}))
        sys.exit(2)
    vocab = plan_vocab(run)
    keep, out_rows = [], []
    for r in q:
        d = tdec.get(r["key"])
        is_seed = any(fv.get("kind") == "seed" for fv in r.get("found_via", []))
        if d and d["decision"] == "exclude" and not is_seed:
            out_rows.append({"key": r["key"], "round": args.round, "decision": "exclude", "votes": {"T": "exclude"},
                             "reasons": {"T": d.get("reason")}, "stage": "title-triage"})
        else:
            keep.append(r)
    keep.sort(key=lambda r: -priority(r, vocab))
    deferred = []
    if args.max_queue and len(keep) > args.max_queue:
        keep, deferred = keep[:args.max_queue], keep[args.max_queue:]
    write_jsonl(backup, q)
    write_jsonl(qpath, keep)
    if deferred:
        write_jsonl(run / "queue" / f"r{args.round}_deferred.jsonl", deferred)
    write_jsonl(run / "decisions.jsonl", out_rows, mode="a")
    print(json.dumps({"applied": True, "round": args.round, "before": len(q), "triaged_out": len(out_rows),
                      "queue_after": len(keep), "deferred_unscreened": len(deferred),
                      "chunks_30": math.ceil(len(keep) / 30) if keep else 0}))
    if deferred:
        print(f"NOTE: {len(deferred)} lowest-priority candidates were deferred (not screened) to respect the "
              f"screening cap; they are listed in queue/r{args.round}_deferred.jsonl and must be reported.")


def last_decisions(run):
    return {d["key"]: d for d in read_jsonl(run / "decisions.jsonl")}


def tier_of(dec_row):
    t = (dec_row or {}).get("tier")
    return t if isinstance(t, int) else None


def cmd_tier_prepare(args):
    """Queue every included record plus every deferred (unscreened) record for relevance tiering."""
    run = rd(args)
    dec = last_decisions(run)
    reg = Registry(run)
    keys, recs = set(), []
    for r in read_jsonl(run / "included.jsonl"):
        if r["key"] not in keys and (args.retier or tier_of(dec.get(r["key"])) is None):
            keys.add(r["key"])
            recs.append(reg.recs.get(r["key"], r))
    for f in sorted(glob.glob(str(run / "queue" / "*_deferred.jsonl"))):
        for r in read_jsonl(f):
            k = reg.find(r) or r["key"]
            d = dec.get(k)
            if k in keys or (d and d.get("stage") == "relevance-tiering"):
                continue
            keys.add(k)
            recs.append(reg.recs.get(k, r))
    qpath = run / "queue" / f"r{args.round}.jsonl"
    if qpath.exists() and not args.force:
        sys.exit(f"{qpath} exists; use another --round or --force")
    vocab = plan_vocab(run)
    recs.sort(key=lambda r: -priority(r, vocab))
    write_jsonl(qpath, recs)
    print(json.dumps({"round": args.round, "to_tier": len(recs), "chunk_size": args.chunk_size,
                      "chunks": math.ceil(len(recs) / args.chunk_size) if recs else 0}))


def cmd_tier_apply(args):
    run = rd(args)
    q = read_jsonl(run / "queue" / f"r{args.round}.jsonl")
    n_chunks = math.ceil(len(q) / args.chunk_size) if q else 0
    got, missing = {}, []
    for c in range(n_chunks):
        f = run / "screen" / f"r{args.round}" / "tiering" / f"c{c:04d}.R.json"
        if not f.exists():
            missing.append(c)
            continue
        for d in read_json(f, []):
            got[d["key"]] = d
    if missing and not args.allow_missing:
        print(json.dumps({"applied": False, "missing_chunks": missing}))
        sys.exit(2)
    prev = last_decisions(run)
    rows, cnt = [], {0: 0, 1: 0, 2: 0, 3: 0, "untiered": 0}
    for r in q:
        k = r["key"]
        d = got.get(k)
        if not d:
            cnt["untiered"] += 1
            continue
        t = d["tier"]
        is_seed = any(fv.get("kind") == "seed" for fv in r.get("found_via", []))
        if is_seed:
            t = max(t, 2)
        cnt[t] += 1
        p_ = prev.get(k) or {}
        rows.append({"key": k, "round": args.round, "decision": "include" if t >= args.min_include_tier else "exclude",
                     "tier": t, "votes": {**(p_.get("votes") or {}), "R": d["decision"]},
                     "reasons": {**(p_.get("reasons") or {}), "R": d.get("reason")}, "stage": "relevance-tiering",
                     "was": p_.get("decision", "unscreened")})
    write_jsonl(run / "decisions.jsonl", rows, mode="a")
    all_dec = last_decisions(run)
    reg = Registry(run)
    inc = [reg.recs[k] for k, d in all_dec.items() if d["decision"] == "include" and k in reg.recs]
    write_jsonl(run / "included.jsonl", inc)
    by_tier = {t: sum(1 for d in all_dec.values() if d["decision"] == "include" and tier_of(d) == t) for t in (3, 2, 1)}
    print(json.dumps({"applied": True, "tiered": len(rows), "tier_counts": cnt, "missing_chunks": missing,
                      "included_total": len(inc), "included_by_tier": by_tier,
                      "included_untiered": sum(1 for d in all_dec.values() if d["decision"] == "include" and tier_of(d) is None)}))


def cmd_merge_screen(args):
    run = rd(args)
    q = read_jsonl(run / "queue" / f"r{args.round}.jsonl")
    votes = {}
    for f in glob.glob(str(run / "screen" / f"r{args.round}" / "*.json")):
        scr = Path(f).name.split(".")[1]
        for d in read_json(f, []):
            votes.setdefault(d["key"], {})[scr] = d
    decisions_path = run / "decisions.jsonl"
    prior = {d["key"]: d for d in read_jsonl(decisions_path)}
    rows, stats = [], {"include": 0, "exclude": 0, "unscreened_included": 0, "disagreements": 0, "seed_auto": 0}
    for r in q:
        k = r["key"]
        if k in prior:
            continue
        v = votes.get(k, {})
        decs = {s: d["decision"] for s, d in v.items()}
        is_seed = any(fv.get("kind") == "seed" for fv in r.get("found_via", []))
        if is_seed:
            final, stats["seed_auto"] = "include", stats["seed_auto"] + 1
        elif not decs:
            final, stats["unscreened_included"] = "include", stats["unscreened_included"] + 1
        else:
            final = "include" if any(x in ("include", "uncertain") for x in decs.values()) else "exclude"
        if len(set(decs.values())) > 1:
            stats["disagreements"] += 1
        stats[final] += 1
        tiers_given = [d.get("tier") for d in v.values() if isinstance(d.get("tier"), int)]
        rows.append({"key": k, "round": args.round, "decision": final, "votes": decs,
                     "tier": (max(tiers_given) if tiers_given else (3 if is_seed else None)),
                     "reasons": {s: d.get("reason") for s, d in v.items()}})
    write_jsonl(decisions_path, rows, mode="a")
    all_dec = {d["key"]: d for d in read_jsonl(decisions_path)}
    reg = Registry(run)
    inc = [reg.recs[k] for k, d in all_dec.items() if d["decision"] == "include" and k in reg.recs]
    write_jsonl(run / "included.jsonl", inc)
    stats.update({"round": args.round, "new_includes": stats["include"], "included_total": len(inc),
                  "screened_this_round": len(rows)})
    print(json.dumps(stats, ensure_ascii=False))


def cmd_list_included(args):
    run = rd(args)
    inc = read_jsonl(run / "included.jsonl")
    dec = last_decisions(run)

    def tier(r):
        t = tier_of(dec.get(r["key"]))
        return -1 if t is None else t
    if args.min_tier is not None:
        inc = [r for r in inc if tier(r) == -1 or tier(r) >= args.min_tier] if args.untiered_ok else \
              [r for r in inc if tier(r) >= args.min_tier]
    if args.max_tier is not None:
        inc = [r for r in inc if 0 <= tier(r) <= args.max_tier]

    def strength(r):
        v = (dec.get(r["key"]) or {}).get("votes") or {}
        return (tier(r), sum(1 for x in v.values() if x == "include"), r.get("citations") or 0)
    inc.sort(key=strength, reverse=True)
    first, versions = [], []
    seen_t = set()
    for r in inc:
        nt = S.norm_title(r.get("title"))[:90]
        if nt and len(nt) > 25 and nt in seen_t:
            versions.append(r)
        else:
            seen_t.add(nt)
            first.append(r)
    if versions:
        eprint(f"{len(versions)} other versions of already listed titles moved to the end")
    inc = first + versions
    if args.limit and args.recent_quota:
        # reserve part of the reading cap for recent work, which ranks low on citations
        since = args.recent_since or (date.today().year - 3)
        is_recent = lambda r: (r.get("year") or 0) >= since  # noqa: E731
        head, tail = inc[:args.limit], inc[args.limit:]
        need = args.recent_quota - sum(1 for r in head if is_recent(r))
        if need > 0 and head:
            floor = tier(head[-1])
            add = [r for r in tail if is_recent(r) and tier(r) >= floor][:need]
            drop = [i for i in range(len(head) - 1, -1, -1) if not is_recent(head[i])][:len(add)]
            add = add[:len(drop)]
            dropped = [head[i] for i in sorted(drop)]
            addset = {r["key"] for r in add}
            head = [r for i, r in enumerate(head) if i not in set(drop)] + add
            head.sort(key=strength, reverse=True)
            tail = dropped + [r for r in tail if r["key"] not in addset]
            eprint(f"recency quota: {len(add)} papers from {since}+ moved into the first {args.limit}")
        inc = head + tail
    if args.keys_only:
        print(json.dumps([r["key"] for r in inc]))
        return
    for i, r in enumerate(inc, 1):
        t = tier(r)
        print(fmt_line(i, r, f"  [tier {t if t >= 0 else '?'}]"))
        if args.abstracts:
            if r.get("abstract"):
                print("       " + r["abstract"][:900])
            reason = ((dec.get(r["key"]) or {}).get("reasons") or {}).get("R")
            if reason:
                print("       relevance note: " + reason)


def _rec_link(r):
    ids = r.get("ids") if isinstance(r.get("ids"), dict) else {}
    doi = ids.get("doi") or r.get("doi")
    arx = ids.get("arxiv") or r.get("arxiv")
    if doi:
        return "https://doi.org/" + doi
    if arx:
        return "https://arxiv.org/abs/" + arx
    if r.get("url"):
        return r["url"]
    if r.get("s2"):
        return "https://www.semanticscholar.org/paper/" + r["s2"]
    return ""


def cmd_further_reading(args):
    """Markdown list of included papers without an evidence record, grouped by tier, with the screeners' note."""
    run = rd(args)
    inc = read_jsonl(run / "included.jsonl")
    dec = last_decisions(run)
    read_keys = set(load_evidence(run))
    names = {3: "core", 2: "important", 1: "peripheral"}
    groups = {3: [], 2: [], 1: []}
    read_titles = {S.norm_title(r.get("title"))[:90] for r in inc if r["key"] in read_keys}
    listed_titles, n_versions = set(), 0
    for r in inc:
        if r["key"] in read_keys:
            continue
        nt = S.norm_title(r.get("title"))[:90]
        if len(nt) > 25 and (nt in read_titles or nt in listed_titles):
            n_versions += 1
            continue
        listed_titles.add(nt)
        t = tier_of(dec.get(r["key"]))
        if t is not None and t >= args.min_tier and t in groups:
            groups[t].append(r)
    out = Path(args.out) if args.out else run / "further_reading.md"
    lines = ["# Included but not read in full", "",
             "Selected at title/abstract screening only; their content is not verified.", ""]
    for t in (3, 2, 1):
        rs = sorted(groups[t], key=lambda r: (r.get("citations") or 0), reverse=True)
        if not rs:
            continue
        lines += [f"## Tier {t} — {names[t]} ({len(rs)})", ""]
        for r in rs:
            au = r.get("authors") or []
            au = [a if isinstance(a, str) else (a.get("name") or "") for a in au]
            who = ", ".join(au[:3]) + (" et al." if len(au) > 3 else "")
            v = f" *{r['venue']}*." if r.get("venue") else ""
            link = _rec_link(r)
            rs_ = (dec.get(r["key"]) or {}).get("reasons") or {}
            note = rs_.get("R") or rs_.get("A") or rs_.get("B") or ""
            ti = (r.get('title') or '(no title)').rstrip()
            ti = ti if ti[-1:] in ".?!" else ti + "."
            line = f"- {who} ({r.get('year') or 'n.d.'}). {ti}{v}"
            if link:
                line += f" {link}"
            if note:
                line += f" — {note.strip()[:220]}"
            lines.append(line)
        lines.append("")
    out.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"path": str(out), "not_read_by_tier": {str(t): len(groups[t]) for t in (3, 2, 1)},
                      "read_in_full": len(read_keys), "other_versions_skipped": n_versions}))


# ---------------------------------------------------------------- snowballing

def core_terms(run):
    plan = read_json(run / "plan.json", {}) or {}
    return plan.get("core_query")


def cmd_snowball_plan(args):
    run = rd(args)
    inc = read_jsonl(run / "included.jsonl")
    done = set()
    for f in glob.glob(str(run / "snowball" / "*_done_*.json")):
        done |= set(read_json(f, []))
    dec = last_decisions(run)

    def eligible(r):
        if not args.min_tier:
            return True
        t = tier_of(dec.get(r["key"]))
        return t is not None and t >= args.min_tier
    src = [r["key"] for r in inc if r["key"] not in done and eligible(r)]
    write_json(run / "snowball" / f"r{args.round}_sources.json", src)
    n = math.ceil(len(src) / args.batch_size) if src else 0
    print(json.dumps({"round": args.round, "sources": len(src), "batches": n, "batch_size": args.batch_size}))


def cmd_snowball(args):
    run = rd(args)
    src = read_json(run / "snowball" / f"r{args.round}_sources.json", [])
    part = src[args.batch * args.batch_size:(args.batch + 1) * args.batch_size]
    reg = Registry(run)
    out_path = run / "raw" / f"r{args.round}_snow_b{args.batch:03d}.jsonl"
    dirs = set(args.dirs.split(","))
    core = core_terms(run)
    n_out, errors, done = 0, [], []
    for key in part:
        rec = reg.recs.get(key)
        if not rec:
            continue
        sid = S.s2_id_for(rec)
        key_ok = True
        for d, kind, lim in (("references", "backward", 1000), ("citations", "forward", args.max_cites)):
            if (kind == "backward" and "back" not in dirs) or (kind == "forward" and "fwd" not in dirs):
                continue
            recs, used, errs_here = [], None, []
            if sid:
                try:
                    recs, meta = S.s2_links(sid, d, limit=lim)
                    used = "s2"
                    if meta.get("error"):
                        recs, used = [], None
                except (HttpError, NetError) as e:
                    errs_here.append(f"s2: {str(e)[:160]}")
            if not recs:  # fall back to OpenAlex when S2 fails, lacks the paper, or lacks its links
                try:
                    wid = rec["ids"].get("openalex")
                    if not wid and rec["ids"].get("doi"):
                        w = S.oa_get_one("doi:" + rec["ids"]["doi"])
                        wid = S.oa_short(w.get("id")) if w else None
                        if wid:
                            rec["ids"]["openalex"] = wid
                    if wid:
                        recs, _ = S.oa_links(wid, d, limit=lim)
                        used = "openalex"
                except HttpError as e:
                    if e.status != 404:
                        errs_here.append(f"openalex: {str(e)[:160]}")
                except NetError as e:
                    errs_here.append(f"openalex: NETWORK {str(e)[:160]}")
            if used is None and errs_here:
                key_ok = False
                errors.append(f"{key} {d}: " + "; ".join(errs_here))
            for i, r in enumerate(recs, 1):
                r["found_via"] = [{"task": f"snow-r{args.round}", "src": used, "kind": kind,
                                   "seed": key, "rank": i, "round": args.round}]
            write_jsonl(out_path, recs, mode="a")
            n_out += len(recs)
        # very highly cited seed: forward list was truncated; add citing papers that also match the core query
        if "fwd" in dirs and core and (rec.get("citations") or 0) > args.max_cites:
            try:
                wid = rec["ids"].get("openalex")
                if not wid and rec["ids"].get("doi"):
                    w = S.oa_get_one("doi:" + rec["ids"]["doi"])
                    wid = S.oa_short(w.get("id")) if w else None
                if wid:
                    recs, _ = S.oa_links(wid, "citations", limit=400, search=core)
                    for i, r in enumerate(recs, 1):
                        r["found_via"] = [{"task": f"snow-r{args.round}", "src": "openalex", "kind": "forward-filtered",
                                           "seed": key, "rank": i, "round": args.round, "q": core}]
                    write_jsonl(out_path, recs, mode="a")
                    n_out += len(recs)
            except (HttpError, NetError) as e:
                errors.append(f"{key} forward-filtered: {e}")
        if key_ok:
            done.append(key)
    write_json(run / "snowball" / f"r{args.round}_done_b{args.batch:03d}.json", done)
    print(json.dumps({"round": args.round, "batch": args.batch, "sources": len(part), "expanded": len(done),
                      "records_out": n_out, "errors": errors[:15], "n_errors": len(errors)}, ensure_ascii=False))
    if errors:
        print("Some expansions failed (network/rate limit). They are NOT marked done and will be retried next round.")


def cmd_recommend(args):
    run = rd(args)
    reg = Registry(run)
    inc = read_jsonl(run / "included.jsonl")
    dec = {d["key"]: d for d in read_jsonl(run / "decisions.jsonl")}
    if args.min_tier:
        inc = [r for r in inc if isinstance((dec.get(r["key"]) or {}).get("tier"), int)
               and dec[r["key"]]["tier"] >= args.min_tier]
    exc = [reg.recs[k] for k, d in dec.items() if d["decision"] == "exclude" and k in reg.recs]

    def s2ids(rs, n):
        ids = [r["ids"].get("s2") for r in rs if r["ids"].get("s2")]
        return ids[:n]
    # prefer the most cited and the most recent includes as positives
    inc_sorted = sorted(inc, key=lambda r: (r.get("citations") or 0), reverse=True)
    recent = sorted(inc, key=lambda r: (r.get("year") or 0), reverse=True)
    pos = list(dict.fromkeys(s2ids(inc_sorted, 60) + s2ids(recent, 40)))[:100]
    neg = s2ids(exc[::max(1, len(exc) // 50)], 50) if exc else []
    if not pos:
        print("no included records with S2 ids; nothing to recommend from")
        return
    try:
        recs = S.s2_recommend(pos, neg, limit=args.limit)
    except (HttpError, NetError) as e:
        print(f"ERROR recommendations: {e}")
        sys.exit(3)
    for i, r in enumerate(recs, 1):
        r["found_via"] = [{"task": f"rec-r{args.round}", "src": "s2rec", "kind": "recommend", "rank": i,
                           "round": args.round}]
    write_jsonl(run / "raw" / f"r{args.round}_rec.jsonl", recs, mode="a")
    log_query(run, f"rec-r{args.round}", {"task": f"rec-r{args.round}", "src": "s2rec", "hits": len(recs),
                                          "positives": len(pos), "negatives": len(neg), "status": "ok",
                                          "round": args.round})
    print(json.dumps({"round": args.round, "positives": len(pos), "negatives": len(neg), "recommended": len(recs)}))


# ---------------------------------------------------------------- full text

def html_to_text(b: bytes) -> str:
    from html.parser import HTMLParser

    class P(HTMLParser):
        SKIP = {"script", "style", "nav", "header", "footer", "noscript", "button", "svg"}
        BLOCK = {"p", "div", "section", "article", "li", "tr", "br", "table", "figure", "figcaption", "blockquote",
                 "dd", "dt"}

        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.out, self.skip = [], 0

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if tag in self.SKIP:
                self.skip += 1
            elif tag == "math" and not self.skip:
                alt = a.get("alttext")
                if alt:
                    self.out.append(f" ${alt}$ ")
                self.skip += 1
            elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
                self.out.append("\n\n## ")
            elif tag in self.BLOCK:
                self.out.append("\n")

        def handle_endtag(self, tag):
            if tag in self.SKIP or tag == "math":
                self.skip = max(0, self.skip - 1)
            elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
                self.out.append("\n")
            elif tag in self.BLOCK:
                self.out.append("\n")

        def handle_data(self, data):
            if not self.skip:
                self.out.append(data)

    p = P()
    p.feed(b.decode("utf-8", "replace"))
    t = "".join(p.out)
    t = re.sub(r"[ \t\r\f\v]+", " ", t)
    # arXiv's HTML viewer UI (report-an-issue form, skip links) is not paper text
    ui = re.compile(r"^\s*(skip to main content|content selection saved\..*|describe the issue below:?|title:|"
                    r"description:|report (an )?issue.*|back to (top|arxiv).*|why html\?.*|"
                    r"license: (cc|arxiv).*|##\s*)\s*$", re.I)
    t = "\n".join(line for line in t.split("\n") if not ui.match(line))
    t = re.sub(r"\n\s*\n\s*\n+", "\n\n", t)
    return t.strip()


UV_BLOCKED_MARK = Path.home() / ".cache" / "lit-search" / "pymupdf_blocked"


def _pdf_with_pypdf(pdf: Path, txt: Path) -> tuple[bool, str]:
    """Pure-Python fallback (works where application-control policies block compiled extensions)."""
    try:
        import pypdf
    except ImportError:
        return False, "pypdf is not installed (pip install pypdf)"
    try:
        reader = pypdf.PdfReader(str(pdf))
        parts = []
        for i, page in enumerate(reader.pages, 1):
            parts.append(f"\n\n[[page {i}]]\n")
            try:
                parts.append(page.extract_text() or "")
            except Exception:
                parts.append("")
        txt.write_text("".join(parts), encoding="utf-8")
        return True, str(len(reader.pages))
    except Exception as e:
        return False, f"pypdf failed: {e}"


def pdf_to_text(pdf: Path, txt: Path) -> tuple[bool, str]:
    """PyMuPDF (best layout) in-process or via `uv run`; falls back to pypdf.

    On machines where Windows Smart App Control / WDAC blocks PyMuPDF's unsigned DLLs, the failure is
    remembered and later calls go straight to pypdf."""
    py_script = SCRIPT_DIR / "pdftext.py"
    cmd = None
    try:
        import fitz  # noqa: F401  (PyMuPDF importable in this interpreter)
        cmd = [sys.executable, str(py_script), str(pdf), str(txt)]
    except Exception:  # ImportError, or DLL load blocked
        uv = shutil.which("uv")
        if uv and not UV_BLOCKED_MARK.exists():
            cmd = [uv, "run", "--quiet", "--script", str(py_script), str(pdf), str(txt)]
    if cmd:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600, encoding="utf-8", errors="replace")
            if r.returncode == 0:
                return True, r.stdout.strip()
            err = (r.stderr or r.stdout or "")
            if "DLL load failed" in err or "Application Control" in err or "blocked" in err.lower():
                UV_BLOCKED_MARK.parent.mkdir(parents=True, exist_ok=True)
                UV_BLOCKED_MARK.write_text("PyMuPDF blocked by an application-control policy; using pypdf\n")
        except (subprocess.TimeoutExpired, OSError):
            pass
    return _pdf_with_pypdf(pdf, txt)


_PUBLISHER_LANDING = re.compile(r"^https?://(dx\.)?doi\.org/|^https?://hdl\.handle\.net/10\.", re.I)
_CITESEERX = re.compile(r"citeseerx\.ist\.psu\.edu/viewdoc/summary\?doi=([0-9.]+)", re.I)


def _landing_pdf_links(b: bytes, base: str):
    """PDF links a repository landing page declares (Highwire/EPrints meta tags, RePEc download form)."""
    from urllib.parse import urljoin
    head = b[:400000]
    out = []
    for m in re.finditer(rb'<meta[^>]+>', head, re.I):
        tag = m.group(0)
        if re.search(rb'name=["\'](citation_pdf_url|eprints\.document_url|bepress_citation_pdf_url)["\']', tag, re.I):
            c = re.search(rb'content=["\']([^"\']+)', tag, re.I)
            if c:
                out.append(c.group(1).decode("utf-8", "replace"))
    for m in re.finditer(rb'name=["\']url["\'][^>]*value=["\'](https?://[^"\']+)', head, re.I):  # IDEAS/RePEc
        out.append(m.group(1).decode("utf-8", "replace"))
    seen, res = set(), []
    for u in out:
        u = urljoin(base, u.replace("&amp;", "&"))
        if u not in seen:
            seen.add(u)
            res.append(u)
    return res[:4]


def _title_in_text(title, text):
    words = [w for w in S.norm_title(title).split() if len(w) > 3]
    if not words:
        return True
    head = set(S.norm_title(text[:20000]).split())
    return sum(w in head for w in words) / len(words) >= 0.7


def cmd_fulltext(args):
    run = rd(args)
    reg = Registry(run, with_secondary=True)
    rec = reg.recs.get(args.key)
    if not rec:
        sys.exit(f"unknown key {args.key}")
    ftdir = run / "fulltext"
    sk = safe(args.key)
    txt, pdf_path, meta_path = ftdir / f"{sk}.txt", ftdir / f"{sk}.pdf", ftdir / f"{sk}.meta.json"
    if txt.exists() and not args.force:
        meta = read_json(meta_path, {})
        print(json.dumps({"key": args.key, "status": "ok", "text_path": str(txt), "chars": txt.stat().st_size,
                          "source": meta.get("source"), "cached": True}))
        return
    if pdf_path.exists() and not txt.exists() and not args.force:
        print(json.dumps({"key": args.key, "status": "PDF_ONLY", "pdf_path": str(pdf_path), "text_path": str(txt),
                          "hint": "a PDF without a usable text layer (scan): read it with the Read tool (pages, at most 20 "
                                  "per call), then save the text you read to text_path so quotes can be verified"}))
        return
    tried, ids = [], rec.get("ids", {})
    cands, landings = [], []
    if ids.get("arxiv"):
        cands.append(("arxiv-html", f"https://arxiv.org/html/{ids['arxiv']}"))
        cands.append(("arxiv-pdf", f"https://arxiv.org/pdf/{ids['arxiv']}"))
    if ids.get("pmc"):
        pmc = ids["pmc"] if str(ids["pmc"]).upper().startswith("PMC") else "PMC" + str(ids["pmc"])
        cands.append(("epmc-xml", f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmc}/fullTextXML"))
        cands.append(("pmc-html", f"https://pmc.ncbi.nlm.nih.gov/articles/{pmc}/"))
    if rec.get("oa_pdf"):
        cands.append(("oa-pdf", rec["oa_pdf"]))
    if ids.get("doi"):
        try:
            w = S.oa_get_one("doi:" + ids["doi"])
            landings = [(loc or {}).get("landing_page_url") for loc in (w.get("locations") or [])]
            for loc in [w.get("best_oa_location") or {}] + (w.get("locations") or []):
                if (loc or {}).get("pdf_url"):
                    cands.append(("openalex-oa", loc["pdf_url"]))
        except (HttpError, NetError) as e:
            tried.append(f"openalex lookup: {e}")
        if CFG.get("CONTACT_EMAIL"):
            try:
                u = request(f"https://api.unpaywall.org/v2/{ids['doi']}?email={CFG['CONTACT_EMAIL']}")
                for loc in [u.get("best_oa_location") or {}] + (u.get("oa_locations") or []):
                    if (loc or {}).get("url_for_pdf"):
                        cands.append(("unpaywall", loc["url_for_pdf"]))
            except (HttpError, NetError) as e:
                tried.append(f"unpaywall: {e}")
    # Semantic Scholar knows author-hosted and repository PDFs that OpenAlex and Unpaywall miss
    sid = S.s2_id_for(rec)
    if sid:
        try:
            sp = request(f"{S.S2_url()}/paper/{sid}?fields=openAccessPdf,externalIds", headers=S.s2_headers(),
                         retries=4) or {}
            u = (sp.get("openAccessPdf") or {}).get("url")
            if u:
                cands.append(("s2-oa", u))
            ax = (sp.get("externalIds") or {}).get("ArXiv")
            if ax and not ids.get("arxiv"):
                cands += [("arxiv-html", f"https://arxiv.org/html/{ax}"), ("arxiv-pdf", f"https://arxiv.org/pdf/{ax}")]
        except (HttpError, NetError) as e:
            tried.append(f"s2 lookup: {str(e)[:100]}")
    # other versions of the same work (working paper, preprint, reprint): in this run, then in OpenAlex
    nt = S.norm_title(rec.get("title"))
    if len(nt) > 25:
        for k2 in reg.tidx.get(nt, []):
            o = reg.recs.get(k2) or {}
            oi = o.get("ids", {})
            if k2 == args.key:
                continue
            if o.get("oa_pdf"):
                cands.append(("version-oa-pdf", o["oa_pdf"]))
            if oi.get("arxiv"):
                cands.append(("version-arxiv-pdf", f"https://arxiv.org/pdf/{oi['arxiv']}"))
        try:
            tq = re.sub(r"[,:|!()]", " ", rec.get("title") or "")
            r = S._oa_get("/works", {"filter": f"title.search:{tq}", "per_page": 25,
                                     "select": "id,display_name,publication_year,best_oa_location,locations"})
            for w in r.get("results") or []:
                if S.norm_title(w.get("display_name")) != nt:
                    continue
                for loc in [w.get("best_oa_location") or {}] + (w.get("locations") or []):
                    if (loc or {}).get("pdf_url"):
                        cands.append(("version-openalex", loc["pdf_url"]))
                    landings.append((loc or {}).get("landing_page_url"))
        except (HttpError, NetError) as e:
            tried.append(f"openalex versions: {str(e)[:100]}")
    # repository copies listed only as landing pages: CiteSeerX (author-hosted PDFs), EPrints/DSpace, RePEc
    n_land = 0
    for lp in dict.fromkeys(x for x in landings if x):
        m = _CITESEERX.search(lp)
        mp = re.search(r"(?:pmc\.ncbi\.nlm\.nih\.gov/articles|ncbi\.nlm\.nih\.gov/pmc/articles)/(PMC\d+)", lp, re.I)
        if mp:
            cands.append(("pmc-html", f"https://pmc.ncbi.nlm.nih.gov/articles/{mp.group(1).upper()}/"))
        elif m:
            cands.append(("citeseerx", f"https://citeseerx.ist.psu.edu/viewdoc/download?doi={m.group(1)}&rep=rep1&type=pdf"))
        elif not _PUBLISHER_LANDING.search(lp) and n_land < 5 and not lp.lower().endswith(".pdf"):
            cands.append(("landing", lp))
            n_land += 1
        elif lp.lower().endswith(".pdf"):
            cands.append(("version-pdf", lp))
    if CFG.get("CORE_API_KEY") and rec.get("title"):
        cands.append(("core-search", "core:" + args.key))
    seen_urls = set()
    for kind, url in cands:
        if url in seen_urls:
            continue
        seen_urls.add(url)
        if kind == "core-search":
            try:
                tq = re.sub(r'["\\:]', " ", rec["title"])
                cr = request("https://api.core.ac.uk/v3/search/works?" + S.qs({"q": f'title:"{tq}"', "limit": 10}),
                             headers={"Authorization": f"Bearer {CFG['CORE_API_KEY']}"}, retries=3, timeout=120)
            except (HttpError, NetError) as e:
                tried.append(f"core: {str(e)[:100]}")
                continue
            got = None
            for d in cr.get("results") or []:
                if S.title_sim(S.norm_title(rec["title"]), d.get("title")) < 0.93:
                    continue
                if d.get("downloadUrl"):
                    cands.append(("core-pdf", d["downloadUrl"]))
                ft = d.get("fullText") or ""
                if not got and len(ft) > 3000 and _title_in_text(rec["title"], ft):
                    got = (ft, f"https://core.ac.uk/works/{d.get('id')}")
            if not got:
                tried.append("core: no matching full text (download links queued)")
                continue
            text, url = got
            txt.write_text(text, encoding="utf-8")
            note = ("this text is a REPOSITORY COPY from CORE (often the author's manuscript): say so in notes, "
                    "and if its content clearly differs from the published version, rely on what this text says")
            write_json(meta_path, {"key": args.key, "source": "core", "url": url, "pages": None, "note": note})
            print(json.dumps({"key": args.key, "status": "ok", "text_path": str(txt), "chars": len(text),
                              "source": "core", "url": url, "pages": None, "note": note}))
            return
        try:
            b = request(url, raw=True, accept="*/*", ttl=30 * 24 * 3600, retries=3, timeout=120)
        except (HttpError, NetError) as e:
            tried.append(f"{kind} {url}: {str(e)[:120]}")
            continue
        text, pages = None, None
        if b[:5] == b"%PDF-":
            pdf_path.write_bytes(b)
            ok, msg = pdf_to_text(pdf_path, txt)
            if not ok:
                tried.append(f"{kind}: PDF saved at {pdf_path} but text extraction failed: {msg}")
                continue
            text = txt.read_text(encoding="utf-8")
            pages = msg
        elif kind == "epmc-xml" or b.lstrip()[:5] in (b"<?xml", b"<arti"):
            text = html_to_text(b)
        elif b"<html" in b[:2000].lower() or b"<!doctype html" in b[:2000].lower():
            if kind == "landing":
                links = _landing_pdf_links(b, url)
                cands += [("landing-pdf", u) for u in links]
                tried.append(f"landing {url[:90]}: {len(links)} pdf link(s)")
                continue
            if kind not in ("arxiv-html", "pmc-html"):
                tried.append(f"{kind}: got an HTML page instead of a PDF (paywall or landing page)")
                continue
            text = html_to_text(b)
            if len(text) < (8000 if kind == "pmc-html" else 3000) or "No HTML for" in text[:3000]:
                tried.append(f"{kind}: no HTML rendering")
                continue
        else:
            tried.append(f"{kind}: unrecognised content")
            continue
        if not text or len(text) < 1500:
            tried.append(f"{kind}: text too short ({len(text or '')} chars)")
            continue
        if kind not in ("arxiv-html", "arxiv-pdf", "epmc-xml", "oa-pdf", "openalex-oa", "unpaywall") \
                and not _title_in_text(rec.get("title"), text):
            tried.append(f"{kind} {url[:90]}: document does not carry this paper's title; skipped")
            continue
        txt.write_text(text, encoding="utf-8")
        note = ("this text is ANOTHER VERSION of the work (working paper / preprint / reprint): say so in notes, "
                "and if its content clearly differs from the published version, rely on what this text says"
                if kind.startswith("version-") or kind in ("citeseerx", "landing-pdf", "core-pdf") else None)
        write_json(meta_path, {"key": args.key, "source": kind, "url": url, "pages": pages, "note": note})
        print(json.dumps({"key": args.key, "status": "ok", "text_path": str(txt), "chars": len(text), "source": kind,
                          "url": url, "pages": pages, "note": note}))
        return
    write_json(meta_path, {"key": args.key, "source": None, "tried": tried})
    print(json.dumps({"key": args.key, "status": "NO_FULLTEXT", "tried": tried[:10],
                      "abstract_available": bool(rec.get("abstract"))}, ensure_ascii=False))


def cmd_ingest_pdf(args):
    """Use a PDF the user obtained legitimately (SSRN download, author's site, library) as the paper's text."""
    run = rd(args)
    reg = Registry(run, with_secondary=True)
    rec = reg.recs.get(args.key)
    if not rec:
        sys.exit(f"unknown key {args.key}")
    src = Path(args.file)
    b = src.read_bytes()
    if b[:5] != b"%PDF-":
        print(json.dumps({"key": args.key, "status": "NOT_A_PDF", "file": str(src)}))
        sys.exit(2)
    ftdir = run / "fulltext"
    ftdir.mkdir(exist_ok=True)
    sk = safe(args.key)
    pdf_path, txt, meta_path = ftdir / f"{sk}.pdf", ftdir / f"{sk}.txt", ftdir / f"{sk}.meta.json"
    pdf_path.write_bytes(b)
    ok, msg = pdf_to_text(pdf_path, txt)
    if not ok:
        print(json.dumps({"key": args.key, "status": "EXTRACT_FAILED", "error": str(msg)[:200]}))
        sys.exit(2)
    text = txt.read_text(encoding="utf-8")
    if len(re.sub(r"\[\[page \d+\]\]|\s+", "", text)) < 2000:  # a scan: keep the PDF for reading page images
        txt.unlink()
        write_json(meta_path, {"key": args.key, "source": args.source or "manual", "url": args.url, "pages": msg,
                               "scan": True, "file": src.name})
        print(json.dumps({"key": args.key, "status": "PDF_ONLY", "pdf_path": str(pdf_path), "pages": msg,
                          "hint": "no text layer; readers will read the page images"}))
        return
    if not _title_in_text(rec.get("title"), text) and not args.force:
        txt.unlink()
        print(json.dumps({"key": args.key, "status": "TITLE_MISMATCH", "file": str(src),
                          "hint": "the PDF does not carry this paper's title; use --force only if you checked it"}))
        sys.exit(2)
    note = (f"text from a PDF supplied by the user ({args.source or 'manual'}); it may be a working-paper version: "
            "say so in notes, and if its content clearly differs from the published version, rely on this text")
    write_json(meta_path, {"key": args.key, "source": args.source or "manual", "url": args.url, "pages": msg,
                           "note": note, "file": src.name})
    print(json.dumps({"key": args.key, "status": "ok", "text_path": str(txt), "chars": len(text), "pages": msg,
                      "source": args.source or "manual"}))


def cmd_claim_status(args):
    """Ids of claims whose cited quotes all passed the mechanical check (reads verify.json; run verify first)."""
    run = rd(args)
    cm = (read_json(run / "verify.json", {}) or {}).get("claims_mechanical") or {}
    print(json.dumps({"n": len(cm), "verified": sorted(k for k, st in cm.items() if st == "VERIFIED")}))



# ---------------------------------------------------------------- corpus checks and final-text audit

def _corpus_rows(run):
    inc = read_jsonl(run / "included.jsonl")
    dec = last_decisions(run)
    evs = load_evidence(run)
    return inc, dec, evs


def _match(text, terms, any_mode):
    t = (text or "").lower()
    hits = [re.search(x, t, re.I) is not None for x in terms]
    return any(hits) if any_mode else all(hits)


def cmd_find_in_corpus(args):
    """Search the WHOLE included corpus (read and unread) by title/abstract, to check 'no work on X' claims."""
    run = rd(args)
    inc, dec, evs = _corpus_rows(run)
    terms = [x.strip() for x in args.q.split(";") if x.strip()]
    rows = []
    for r in inc:
        blob = " ".join([r.get("title") or "", r.get("abstract") or "", (evs.get(r["key"]) or {}).get("summary") or ""])
        if _match(blob, terms, args.any):
            e = evs.get(r["key"])
            rows.append((tier_of(dec.get(r["key"])) or 0, r.get("citations") or 0, r, e))
    sec_hits = []
    for r in read_jsonl(run / "secondary.jsonl"):
        if _match(" ".join([r.get("title") or "", r.get("abstract") or ""]), terms, args.any):
            sec_hits.append(r)
    rows.sort(key=lambda x: (x[0], x[1]), reverse=True)
    n_read = sum(1 for x in rows if x[3])
    print(f"# {len(rows)} included works match ({n_read} read, {len(rows) - n_read} not read); "
          f"{len(sec_hits)} secondary sources match. Terms ({'any' if args.any else 'all'}): {terms}")
    for t, c, r, e in rows[:args.limit]:
        status = f"READ basis={e.get('basis')} {e.get('eligibility')}" if e else "not read"
        print(f"  tier {t} | {status} | {r.get('year')} | {c} cit | {(r.get('title') or '')[:110]} <{r['key']}>")
    for r in sec_hits[:10]:
        print(f"  secondary source | {r.get('year')} | {(r.get('title') or '')[:110]} <{r['key']}>")
    print(json.dumps({"matches": len(rows), "read": n_read, "unread": len(rows) - n_read, "secondary": len(sec_hits)}))


def cmd_coverage(args):
    """Per protocol facet: how many included works match, how many were read, and the best unread ones."""
    run = rd(args)
    inc, dec, evs = _corpus_rows(run)
    out = {}
    for spec in args.facet:
        label, _, rx = spec.partition("=")
        terms = [x for x in rx.split("|") if x]
        rows = []
        for r in inc:
            t = tier_of(dec.get(r["key"])) or 0
            if t < args.min_tier:
                continue
            if _match((r.get("title") or "") + " " + (r.get("abstract") or ""), terms, True):
                rows.append((t, r.get("citations") or 0, r))
        read = [x for x in rows if x[2]["key"] in evs]
        unread = sorted([x for x in rows if x[2]["key"] not in evs], key=lambda x: (x[0], x[1]), reverse=True)
        out[label] = {"included": len(rows), "read": len(read), "unread_top": [x[2]["key"] for x in unread[:args.top]]}
        print(f"== {label}: {len(rows)} included (tier>={args.min_tier}), {len(read)} read")
        for t, c, r in unread[:args.top]:
            print(f"   unread tier {t} | {r.get('year')} | {c} cit | {(r.get('title') or '')[:100]} <{r['key']}>")
    print(json.dumps(out, ensure_ascii=False))


def _report_refs(run, report=None):
    """Numbered reference list of report.md -> {n: key or None}."""
    rp = Path(report) if report else run / "report.md"
    s = rp.read_text(encoding="utf-8")
    m = re.search(r"^## (Список литературы|References)\s*$", s, re.M)
    seg = s[m.end():] if m else s
    nxt = re.search(r"^## (?!#)", seg, re.M)
    seg = seg[:nxt.start()] if nxt else seg
    reg = Registry(run, with_secondary=True)
    refs = {}
    for line in seg.splitlines():
        mm = re.match(r"^\s*\[?(\d{1,4})[\].]\s+(.*)", line)
        if not mm:
            continue
        n, body = int(mm.group(1)), mm.group(2)
        doi = re.search(r"10\.\d{4,9}/[^\s<>]+", body)
        arx = re.search(r"arXiv:\s*([\w.\-/]+\d)", body)
        rec = {"ids": {"doi": S.norm_doi(doi.group(0).rstrip(".,;")) if doi else None,
                       "arxiv": S.norm_arxiv(arx.group(1)) if arx else None},
               "title": None}
        refs[n] = (reg.find(rec) if (rec["ids"]["doi"] or rec["ids"]["arxiv"]) else None, body[:160])
    return refs


def cmd_ref_lookup(args):
    """Map report reference numbers to keys, evidence ids, and the judged claims that cite them."""
    run = rd(args)
    refs = _report_refs(run, args.report)
    evs = load_evidence(run)
    verdicts = read_json(run / "claim_verdicts.json", []) or []
    for n in [int(x) for x in re.split(r"[,\s]+", args.refs) if x.strip().isdigit()]:
        key, body = refs.get(n, (None, "(not in the reference list)"))
        print(f"[{n}] {body}")
        if not key:
            print("    key: not resolved (search seen.jsonl by title if needed)")
            continue
        e = evs.get(key) or {}
        print(f"    key: {key} | basis: {e.get('basis')} | evidence file: evidence/{safe(key)}.json"
              f" | full text: fulltext/{safe(key)}.txt")
        for f in (e.get("findings") or [])[:args.max_findings]:
            via = f" (via {f.get('source_key')})" if f.get("source_key") else ""
            print(f"    {key}#{f['id']}{via}: {f.get('finding')}")
        cl = [v for v in verdicts if any(str(x).startswith(key + "#") for x in v.get("evidence") or [])]
        for v in cl[:args.max_claims]:
            print(f"    judged claim {v['id']} [{v['verdict']}] {v.get('text')}")
            for fx in (v.get("fixes") or [])[:2]:
                print(f"        judge fix: {fx}")


def cmd_save_audit_items(args):
    run = rd(args)
    items = read_stdin_json()
    items = items.get("items") if isinstance(items, dict) else items
    errs = [f"item {i}: need id and text" for i, it in enumerate(items or []) if not (it.get("id") and it.get("text"))]
    if errs or not items:
        print(json.dumps({"saved": False, "errors": errs or ["no items"]}))
        sys.exit(2)
    write_json(run / "audit" / "items.json", items)
    print(json.dumps({"saved": True, "items": len(items)}))


def cmd_audit_task(args):
    run = rd(args)
    items = read_json(run / "audit" / "items.json", []) or []
    if not 0 <= args.index < len(items):
        sys.exit(f"index {args.index} out of range ({len(items)} items)")
    it = items[args.index]
    print(json.dumps(it, ensure_ascii=False, indent=1))


def cmd_save_audit_verdict(args):
    run = rd(args)
    d = read_stdin_json()
    errs = []
    if d.get("status") not in ("ok", "fix", "remove"):
        errs.append("status must be ok | fix | remove")
    if d.get("status") in ("fix", "remove") and not (d.get("problems") and (d.get("fix") or d.get("status") == "remove")):
        errs.append("fix/remove need problems (and fix text for fix)")
    if errs:
        print(json.dumps({"saved": False, "errors": errs}))
        sys.exit(2)
    d["id"] = args.id
    write_json(run / "audit" / "verdicts" / f"{safe(args.id)}.json", d)
    print(json.dumps({"saved": True, "id": args.id}))


def cmd_audit_summary(args):
    run = rd(args)
    items = {it["id"]: it for it in read_json(run / "audit" / "items.json", []) or []}
    vs = [read_json(f) for f in sorted(glob.glob(str(run / "audit" / "verdicts" / "*.json")))]
    vs = [v for v in vs if v]
    cnt = {"ok": 0, "fix": 0, "remove": 0}
    lines = ["# Audit of the reader-facing text", ""]
    for v in vs:
        cnt[v["status"]] = cnt.get(v["status"], 0) + 1
        if v["status"] == "ok":
            continue
        it = items.get(v["id"], {})
        lines += [f"## {v['id']} ({it.get('section', '?')}) — {v['status']}", "", f"Original: {it.get('text')}", "",
                  "Problems:"] + [f"- {x}" for x in v.get("problems") or []] + ["", f"Fix: {v.get('fix') or '(remove)'}", ""]
    missing = [i for i in items if not (run / "audit" / "verdicts" / f"{safe(i)}.json").exists()]
    write_text = "\n".join(lines)
    (run / "audit" / "audit.md").write_text(write_text, encoding="utf-8")
    print(json.dumps({"items": len(items), "audited": len(vs), "missing": len(missing), **cnt,
                      "audit_file": str(run / "audit" / "audit.md")}))


def cmd_secondary(args):
    """Citing works that describe a paper that has no open full text: citation contexts, influence, OA.
    Registers them in RUN/secondary.jsonl so that `fulltext --key` can fetch their text."""
    run = rd(args)
    reg = Registry(run, with_secondary=True)
    rec = reg.recs.get(args.key)
    if not rec:
        sys.exit(f"unknown key {args.key}")
    sid = S.s2_id_for(rec)
    if not sid:
        print(json.dumps({"key": args.key, "status": "NO_S2_ID"}))
        return
    try:
        cites, info = S.s2_links(sid, "citations", limit=1000)
    except (HttpError, NetError) as e:
        print(json.dumps({"key": args.key, "status": "ERROR", "error": str(e)[:200]}))
        return

    def has_oa(r):
        i = r.get("ids", {})
        return bool(r.get("oa_pdf") or i.get("arxiv") or i.get("pmc"))
    cites.sort(key=lambda r: (bool(r.get("contexts")), bool(r.get("influential")), has_oa(r),
                              len(r.get("contexts") or []), r.get("citations") or 0), reverse=True)
    top = cites[:args.limit]
    new, keys = [], []
    for r in top:
        k = reg.find(r)
        if not k:
            r["key"] = r.get("key") or S.record_key(r)
            r["found_via"] = [{"task": "secondary", "src": "s2cites", "kind": "secondary", "of": args.key}]
            new.append(r)
            reg.recs[r["key"]] = r
            reg._index(r)
            k = r["key"]
        keys.append(k)
    if new:
        write_jsonl(run / "secondary.jsonl", new, mode="a")
    print(f"# {len(cites)} citing works in Semantic Scholar{' (' + info['error'] + ')' if info.get('error') else ''}; "
          f"top {len(top)} by citation contexts, influence, open access")
    for i, (r, k) in enumerate(zip(top, keys), 1):
        au = ", ".join((r.get("authors") or [])[:2])
        print(f"{i:>3}. <{k}> [{r.get('year')}] {r.get('title')} — {au} | influential={bool(r.get('influential'))} "
              f"open_copy={'yes' if has_oa(r) else 'maybe'} cit={r.get('citations')}")
        for c in list(dict.fromkeys(c.strip(" .…") for c in (r.get("contexts") or [])))[:3]:
            print(f"       ctx: {c[:320]}")


# ---------------------------------------------------------------- evidence, claims

def cmd_save_evidence(args):
    run = rd(args)
    reg = Registry(run)
    ev = read_stdin_json()
    k = ev.get("key")
    errs = []
    if k not in reg.recs:
        errs.append(f"unknown key {k!r}")
    if ev.get("eligibility") not in ("include", "exclude", "unclear"):
        errs.append("eligibility must be include|exclude|unclear")
    if ev.get("basis") not in ("fulltext", "abstract", "secondary"):
        errs.append("basis must be fulltext|abstract|secondary")
    fids = set()
    reg2 = None
    for i, f in enumerate(ev.get("findings") or []):
        fid = f.get("id") or f"E{i + 1}"
        f["id"] = fid
        if fid in fids:
            errs.append(f"duplicate finding id {fid}")
        fids.add(fid)
        if not (f.get("finding") and f.get("quote")):
            errs.append(f"{fid}: finding and quote are both required")
        if f.get("source_key"):
            reg2 = reg2 or Registry(run, with_secondary=True)
            sr = reg2.recs.get(f["source_key"])
            if not sr:
                errs.append(f"{fid}: unknown source_key {f['source_key']!r} (list candidates with `secondary` first)")
            elif ev.get("basis") == "fulltext":
                errs.append(f"{fid}: secondary sources are only for papers without a full text")
            elif not (run / "fulltext" / f"{safe(f['source_key'])}.txt").exists():
                errs.append(f"{fid}: fetch the source's text first (fulltext --key {f['source_key']}) and quote from it")
            else:
                f.update({"strength": "secondary", "source_title": sr.get("title"), "source_year": sr.get("year"),
                          "source_authors": (sr.get("authors") or [])[:3], "source_ids": sr.get("ids"),
                          "source_venue": sr.get("venue")})
    if any(f.get("source_key") for f in ev.get("findings") or []) and ev.get("basis") == "abstract":
        ev["basis"] = "secondary"
    if ev.get("eligibility") == "include" and not ev.get("findings"):
        errs.append("an included paper needs at least one finding with a verbatim quote")
    if errs:
        print(json.dumps({"saved": False, "errors": errs}))
        sys.exit(2)
    rec = reg.recs[k]
    ev.update({"title": rec.get("title"), "year": rec.get("year"), "venue": rec.get("venue"),
               "authors": rec.get("authors", [])[:8], "ids": rec.get("ids")})
    write_json(run / "evidence" / f"{safe(k)}.json", ev)
    print(json.dumps({"saved": True, "key": k, "findings": len(ev.get("findings") or [])}))


def load_evidence(run):
    out = {}
    for f in glob.glob(str(run / "evidence" / "*.json")):
        ev = read_json(f)
        if ev and ev.get("key"):
            out[ev["key"]] = ev
    return out


def cmd_evidence_table(args):
    run = rd(args)
    evs = load_evidence(run)
    inc = [e for e in evs.values() if e.get("eligibility") == "include"]
    inc.sort(key=lambda e: (-(e.get("relevance") or 0), -(e.get("year") or 0)))
    print(f"# {len(inc)} included papers with evidence ({len(evs)} assessed in full text)")
    for e in inc:
        print("=" * 80)
        au = ", ".join((e.get("authors") or [])[:3])
        print(f"{e['key']} | {au} ({e.get('year')}) {e.get('title')} — {e.get('venue')} | basis={e.get('basis')} relevance={e.get('relevance')}")
        if e.get("summary"):
            print(f"SUMMARY: {e['summary']}")
        for fld in ("method", "data", "limitations"):
            if e.get(fld):
                print(f"{fld.upper()}: {e[fld]}")
        for f in e.get("findings") or []:
            q = f.get("quote", "")
            if not args.full and len(q) > 400:
                q = q[:400] + "..."
            via = (f"\n      via secondary source: {', '.join((f.get('source_authors') or [])[:2])} ({f.get('source_year')}) "
                   f"{f.get('source_title')}") if f.get("source_key") else ""
            print(f"  [{e['key']}#{f['id']}] {f.get('finding')}\n      quote ({f.get('location', '?')}): \"{q}\"{via}")
    excl = [e for e in evs.values() if e.get("eligibility") != "include"]
    if excl:
        print("=" * 80)
        print(f"# {len(excl)} excluded/unclear at full text:")
        for e in excl:
            print(f"  {e['key']}: {e.get('eligibility')} — {e.get('exclusion_reason') or ''}")


def find_finding(evs, ref):
    if "#" not in ref:
        return None, None
    k, fid = ref.rsplit("#", 1)
    e = evs.get(k)
    if not e:
        return None, None
    for f in e.get("findings") or []:
        if f.get("id") == fid:
            return e, f
    return e, None


def cmd_show_evidence(args):
    run = rd(args)
    evs = load_evidence(run)
    for ref in args.ids.split(","):
        ref = ref.strip()
        e, f = find_finding(evs, ref)
        if not f:
            print(f"[{ref}] NOT FOUND")
            continue
        au = ", ".join((e.get("authors") or [])[:3])
        print(f"[{ref}] {au} ({e.get('year')}) {e.get('title')} | basis={e.get('basis')}")
        print(f"  finding: {f.get('finding')}")
        print(f"  quote ({f.get('location', '?')}): \"{f.get('quote')}\"")
        if f.get("source_key"):
            print(f"  VIA SECONDARY SOURCE <{f['source_key']}>: {', '.join(f.get('source_authors') or [])} "
                  f"({f.get('source_year')}) {f.get('source_title')} — this is how that work describes the paper; "
                  f"the quote is from ITS text (RUN/fulltext/{safe(f['source_key'])}.txt)")
        if f.get("context"):
            print(f"  context: {f['context']}")


def load_claims(run):
    claims = list(read_json(run / "claims.json", []) or [])
    for f in sorted(glob.glob(str(run / "claims" / "*.json"))):
        claims += read_json(f, []) or []
    return claims


def cmd_save_claims(args):
    run = rd(args)
    evs = load_evidence(run)
    data = read_stdin_json()
    claims = data.get("claims") if isinstance(data, dict) else data
    errs = []
    for i, c in enumerate(claims or []):
        c.setdefault("id", f"C{i + 1}")
        if args.section and not str(c["id"]).startswith(args.section + "-"):
            c["id"] = f"{args.section}-{c['id']}"
            c["section"] = args.section
        if not c.get("text"):
            errs.append(f"{c['id']}: empty text")
        for ref in c.get("evidence") or []:
            if not find_finding(evs, ref)[1]:
                errs.append(f"{c['id']}: evidence {ref} does not exist")
        if not c.get("evidence"):
            errs.append(f"{c['id']}: every claim must cite at least one evidence id (key#E1)")
    if errs:
        print(json.dumps({"saved": False, "errors": errs[:30]}, ensure_ascii=False))
        sys.exit(2)
    if args.section:
        write_json(run / "claims" / f"{safe(args.section)}.json", claims)
    else:
        write_json(run / "claims.json", claims)
    print(json.dumps({"saved": True, "claims": len(claims), "ids": [c["id"] for c in claims]}))


JUDGE_LENSES = {
    1: "literal: does each cited quote state this, without extrapolation?",
    2: "scope: are qualifiers (population, conditions, method, strength of evidence) preserved, or is the claim "
       "broader than the evidence?",
    3: "counter-evidence: look at the cited papers' evidence records for limitations or contradicting findings "
       "that the claim ignores",
}
VERDICTS = ("supported", "partial", "unsupported")


def _judgment_path(run, cid, j):
    return run / "judgments" / f"{safe(cid)}.{j}.json"


def cmd_judge_queue(args):
    """Freeze the list of missing (claim, judge number) pairs into RUN/judge_queue.json."""
    run = rd(args)
    claims = load_claims(run)
    q = [[c["id"], j] for c in claims for j in range(1, args.judges + 1) if not _judgment_path(run, c["id"], j).exists()]
    write_json(run / "judge_queue.json", q)
    print(json.dumps({"claims": len(claims), "queue": len(q)}))


def cmd_judge_task(args):
    """Print one judging task (claim, lens, evidence ids) from the frozen queue."""
    run = rd(args)
    q = read_json(run / "judge_queue.json", []) or []
    if not 0 <= args.index < len(q):
        sys.exit(f"queue index {args.index} out of range (queue has {len(q)} items)")
    cid, j = q[args.index]
    c = next((x for x in load_claims(run) if x["id"] == cid), None)
    if not c:
        sys.exit(f"claim {cid} not found")
    print(f"CLAIM_ID={cid}\nJUDGE_NO={j}\nLENS={JUDGE_LENSES.get(j, JUDGE_LENSES[1])}\nCLAIM={c.get('text')}\n"
          f"EVIDENCE_IDS={','.join(c.get('evidence') or [])}")


def cmd_save_judgment(args):
    run = rd(args)
    d = read_stdin_json()
    errs = []
    if d.get("verdict") not in VERDICTS:
        errs.append("verdict must be exactly one of: supported, partial, unsupported")
    if not (d.get("reason") or "").strip():
        errs.append("reason is required")
    if not any(x["id"] == args.claim for x in load_claims(run)):
        errs.append(f"unknown claim id {args.claim!r}")
    if errs:
        print(json.dumps({"saved": False, "errors": errs}))
        sys.exit(2)
    write_json(_judgment_path(run, args.claim, args.judge),
               {"claim": args.claim, "judge": args.judge, "lens": JUDGE_LENSES.get(args.judge), "verdict": d["verdict"],
                "reason": d["reason"], "fix": d.get("fix") or ""})
    print(json.dumps({"saved": True, "claim": args.claim, "judge": args.judge}))


def cmd_tally_verdicts(args):
    """Combine the saved judgments per claim into RUN/claim_verdicts.json (majority rule, any 'unsupported' blocks)."""
    run = rd(args)
    out, cnt = [], {"supported": 0, "partial": 0, "unsupported": 0, "unjudged": 0, "incomplete": 0}
    for c in load_claims(run):
        js = [read_json(f) for f in sorted(glob.glob(str(run / "judgments" / f"{safe(c['id'])}.*.json")))]
        js = [x for x in js if x and x.get("verdict") in VERDICTS]
        if not js:
            cnt["unjudged"] += 1
            final = "unjudged"
        else:
            sup = sum(x["verdict"] == "supported" for x in js)
            uns = sum(x["verdict"] == "unsupported" for x in js)
            final = "supported" if (sup > len(js) / 2 and uns == 0) else ("unsupported" if uns > len(js) / 2 else "partial")
            cnt[final] += 1
            cnt["incomplete"] += len(js) < args.judges
        out.append({"id": c["id"], "section": c.get("section"), "text": c.get("text"), "evidence": c.get("evidence"),
                    "verdict": final, "votes": [x["verdict"] for x in js], "reasons": [x["reason"] for x in js],
                    "fixes": [x["fix"] for x in js if x.get("fix")]})
    write_json(run / "claim_verdicts.json", out)
    print(json.dumps({"claims": len(out), **cnt}))


def cmd_save_themes(args):
    run = rd(args)
    d = read_stdin_json()
    if not (isinstance(d, dict) and d.get("outline") and d.get("themes")):
        print(json.dumps({"saved": False, "errors": ["need {outline, themes}"]}))
        sys.exit(2)
    if args.append:
        old = read_json(run / "themes.json", {}) or {}
        have = {t["id"] for t in old.get("themes") or []}
        rnd = 1 + max([t.get("round", 1) for t in old.get("themes") or []] or [1])
        dup = [t["id"] for t in d["themes"] if t["id"] in have]
        if dup:
            print(json.dumps({"saved": False, "errors": [f"theme ids already exist: {dup}"]}))
            sys.exit(2)
        for t in d["themes"]:
            t["round"] = rnd
        d = {"outline": (old.get("outline") or "") + f"\n\n[round {rnd}] " + d["outline"],
             "themes": (old.get("themes") or []) + d["themes"]}
    write_json(run / "themes.json", d)
    print(json.dumps({"saved": True, "themes": len(d["themes"])}))


def cmd_save_verdicts(args):
    run = rd(args)
    data = read_stdin_json()
    write_json(run / "claim_verdicts.json", data)
    print(json.dumps({"saved": True, "n": len(data) if isinstance(data, list) else None}))


# ---------------------------------------------------------------- verification

def norm_for_quote(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    s = s.replace("­", "")
    s = re.sub(r"-\s*\n\s*", "", s)           # hyphenation at line breaks
    s = re.sub(r"\[\[page \d+\]\]", " ", s)   # page markers inserted by pdftext.py
    s = s.translate(str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-",
                                   "—": "-", "−": "-", "ﬁ": "fi", "ﬂ": "fl", " ": " "}))
    s = s.lower()
    s = re.sub(r"[^\w%.,;:()+=<>/'\"-]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def quote_in_text(quote: str, text: str) -> tuple[str, float]:
    from difflib import SequenceMatcher
    q, t = norm_for_quote(quote), norm_for_quote(text)
    if not q:
        return "EMPTY", 0.0
    if q in t:
        return "OK", 1.0
    # PDF text often has broken spacing ("metho d prop osed") and lost ligatures ("di erent"):
    # compare with all spaces removed, then fuzzily around anchor positions.
    qn, tn = q.replace(" ", ""), t.replace(" ", "")
    if len(qn) < 25:
        return "MISMATCH", 0.0
    if qn in tn:
        return "OK", 0.99
    best = 0.0
    starts = set()
    for plen in (14, 9):
        for off in (0, len(qn) // 4, len(qn) // 2, (3 * len(qn)) // 4, len(qn) - plen):
            probe = qn[off:off + plen]
            j, hits = tn.find(probe), 0
            while j >= 0 and hits < 40:
                starts.add(max(0, j - off))
                hits += 1
                j = tn.find(probe, j + 1)
        if starts:
            break
    span = len(qn) + max(10, len(qn) // 8)
    best_win = ""
    for s0 in starts:
        for shift in (-8, 0, 8):
            a = max(0, s0 + shift)
            win = tn[a:a + span]
            r = SequenceMatcher(None, qn, win, autojunk=False).ratio()
            if r > best:
                best, best_win = r, win
    if best >= 0.9:
        # a fuzzy match must not hide a changed number or a flipped negation
        nums_q = re.findall(r"\d+(?:[.,]\d+)?", qn)
        if any(n not in best_win for n in nums_q):
            return "MISMATCH", best
        # strings have no spaces here, so compare substring counts of negation markers (conservative)
        for w in ("not", "never", "without", "neither", "n't"):
            if qn.count(w) != best_win[:len(qn) + 4].count(w) and qn.count(w) != best_win.count(w):
                return "MISMATCH", best
        return "OK_FUZZY", best
    return "MISMATCH", best


def _title_match(a, b):
    """Title similarity that tolerates a missing subtitle (Crossref often stores only the part before ':')."""
    ts = S.title_sim(a, b)
    na, nb = S.norm_title(a), S.norm_title(b)
    if na and nb:
        short, long_ = sorted((na, nb), key=len)
        if len(short.split()) >= 2 and len(short) >= 8 and long_.startswith(short + " "):
            ts = max(ts, 0.9)
        ma, mb = S.norm_title((a or "").split(":")[0]), S.norm_title((b or "").split(":")[0])
        if len(ma) >= 12 and ma == mb:
            ts = max(ts, 0.9)
    return ts


def _datacite(doi):
    """DOIs registered with DataCite (Zenodo, theses, repositories) are not in Crossref."""
    try:
        r = request(f"https://api.datacite.org/dois/{doi}", retries=2)
    except HttpError as e:
        if e.status == 404:
            return None
        raise
    a = ((r or {}).get("data") or {}).get("attributes") or {}
    if not a:
        return None
    titles = a.get("titles") or [{}]
    authors = []
    for c in a.get("creators") or []:
        if c.get("familyName"):
            authors.append(" ".join(x for x in (c.get("givenName"), c.get("familyName")) if x))
        elif c.get("name"):
            n = c["name"]
            authors.append(" ".join(reversed([x.strip() for x in n.split(",", 1)])) if "," in n else n)
    return {"title": titles[0].get("title"), "year": a.get("publicationYear"), "authors": authors}


def check_metadata(rec):
    """Independent re-resolution: Crossref (then DataCite) for DOIs, arXiv API for arXiv ids, else S2."""
    ids = rec.get("ids", {})
    title, year = rec.get("title"), rec.get("year")
    fa = S.surname((rec.get("authors") or [""])[0])
    other, src = None, None
    try:
        if ids.get("doi"):
            other, src = S.crossref_doi(ids["doi"]), "crossref"
            if other is None:
                other, src = _datacite(ids["doi"]), "crossref+datacite"
        elif ids.get("arxiv"):
            r = S.arxiv_by_ids([ids["arxiv"]])
            other, src = (r[0] if r else None), "arxiv"
        elif S.s2_id_for(rec):
            res = S.s2_batch([S.s2_id_for(rec)], fields=S.S2_FIELDS_LIGHT)
            other, src = (S.from_s2(res[0]) if res and res[0] else None), "s2"
        else:
            return "PENDING", "no persistent identifier to check"
    except NetError as e:
        return "PENDING", f"network: {e}"
    except HttpError as e:
        if e.status in (403, 406, 429):
            return "PENDING", f"{src or 'api'} refused the request ({e.status}); not evidence of a fake"
        return "PENDING", str(e)[:200]
    if other is None:
        return "FAILED", f"identifier not found in {src}"
    ts = _title_match(title, other.get("title"))
    ofa = S.surname((other.get("authors") or [""])[0])
    yok = (not year or not other.get("year") or abs(int(year) - int(other["year"])) <= 1)
    aok = (not fa or not ofa or fa == ofa or fa in S.norm_title(" ".join(other.get("authors") or [])))
    if ts >= 0.9 and aok and yok:
        return "VERIFIED", f"{src}: title {ts:.2f}"
    if ts >= 0.75 and (aok or yok):
        why = "years differ: probably another version or a reprint" if (ts >= 0.9 and aok and not yok) else "check by hand"
        return "PENDING", f"{src}: partial match (title {ts:.2f}, author_ok={aok}, year_ok={yok}) — {why}"
    return "FAILED", f"{src}: id points to a different work: {other.get('title')!r} ({other.get('year')})"


def cmd_verify(args):
    run = rd(args)
    evs = load_evidence(run)
    prev = read_json(run / "verify.json", {}) or {}
    claims = load_claims(run)
    cited = {ref.rsplit("#", 1)[0] for c in claims for ref in (c.get("evidence") or [])}
    out = {"papers": {}, "summary": {}}
    reg = Registry(run)
    for k, e in evs.items():
        if e.get("eligibility") != "include" and k not in cited:
            continue
        p = prev.get("papers", {}).get(k)
        if p and p.get("meta_status") == "VERIFIED" and not args.recheck:
            meta_status, meta_detail = p["meta_status"], p["meta_detail"]
        else:
            meta_status, meta_detail = check_metadata(e)
        txtp = run / "fulltext" / f"{safe(k)}.txt"
        text = txtp.read_text(encoding="utf-8") if txtp.exists() else None
        rec_abs = (reg.recs.get(k) or {}).get("abstract") if not text else None
        quotes = {}
        for f in e.get("findings") or []:
            if f.get("source_key"):
                sp_ = run / "fulltext" / f"{safe(f['source_key'])}.txt"
                if not sp_.exists():
                    quotes[f["id"]] = {"status": "NO_TEXT", "score": None, "secondary": True}
                    continue
                st, sc = quote_in_text(f.get("quote", ""), sp_.read_text(encoding="utf-8"))
                quotes[f["id"]] = {"status": st, "score": round(sc, 3), "secondary": True}
                continue
            src_text = text if e.get("basis") == "fulltext" else (rec_abs or e.get("abstract") or "")
            if e.get("basis") == "fulltext" and not text:
                quotes[f["id"]] = {"status": "NO_TEXT", "score": None}
                continue
            if not src_text:
                quotes[f["id"]] = {"status": "NO_TEXT", "score": None}
                continue
            st, sc = quote_in_text(f.get("quote", ""), src_text)
            quotes[f["id"]] = {"status": st, "score": round(sc, 3)}
        qbad = [fid for fid, q in quotes.items() if q["status"] in ("MISMATCH", "EMPTY")]
        qpend = [fid for fid, q in quotes.items() if q["status"] == "NO_TEXT"]
        if meta_status == "FAILED" or qbad:
            status = "FAILED"
        elif meta_status == "PENDING" or qpend:
            status = "PENDING"
        else:
            status = "VERIFIED"
        out["papers"][k] = {"status": status, "meta_status": meta_status, "meta_detail": meta_detail,
                            "quotes": quotes, "bad_quotes": qbad, "pending_quotes": qpend}
    claim_status = {}
    for c in claims:
        sts = []
        for ref in c.get("evidence") or []:
            k, fid = ref.rsplit("#", 1)
            p = out["papers"].get(k)
            if not p:
                sts.append("FAILED")
            else:
                qs_ = p["quotes"].get(fid, {}).get("status")
                sts.append("FAILED" if p["status"] == "FAILED" and (fid in p["bad_quotes"] or p["meta_status"] == "FAILED")
                           else "PENDING" if (p["status"] == "PENDING" or qs_ == "NO_TEXT") else "VERIFIED")
        claim_status[c["id"]] = ("VERIFIED" if sts and all(s == "VERIFIED" for s in sts)
                                 else "FAILED" if sts and all(s == "FAILED" for s in sts) else "PENDING")
    out["claims_mechanical"] = claim_status
    cnt = {}
    for p in out["papers"].values():
        cnt[p["status"]] = cnt.get(p["status"], 0) + 1
    out["summary"] = {"papers": cnt, "claims": {s: list(claim_status.values()).count(s) for s in set(claim_status.values())}}
    write_json(run / "verify.json", out)
    failed = {k: {"meta": p["meta_detail"] if p["meta_status"] == "FAILED" else None, "bad_quotes": p["bad_quotes"]}
              for k, p in out["papers"].items() if p["status"] == "FAILED"}
    print(json.dumps({"summary": out["summary"], "failed": failed}, ensure_ascii=False)[:6000])
    if failed:
        sys.exit(1)


def parse_bib(text):
    entries = []
    for m in re.finditer(r"@(\w+)\s*\{\s*([^,]+),(.*?)\n\}", text, re.S):
        body = m.group(3)
        fields = {}
        for fm in re.finditer(r"(\w+)\s*=\s*(\{(?:[^{}]|\{[^{}]*\})*\}|\"[^\"]*\"|\d+)", body):
            v = fm.group(2).strip("{}\"")
            fields[fm.group(1).lower()] = re.sub(r"[{}]", "", v)
        entries.append({"id": m.group(2).strip(), "title": fields.get("title"), "year": fields.get("year"),
                        "authors": [a.strip() for a in (fields.get("author") or "").split(" and ") if a.strip()],
                        "doi": fields.get("doi"), "arxiv": fields.get("eprint") if "arxiv" in (fields.get("archiveprefix") or fields.get("eprinttype") or "").lower() else None})
    return entries


def cmd_verify_refs(args):
    """Check an arbitrary reference list (.bib, .json, .jsonl with title/authors/year/doi/arxiv)."""
    p = Path(args.infile)
    txt = p.read_text(encoding="utf-8")
    if p.suffix == ".bib":
        refs = parse_bib(txt)
    elif p.suffix == ".jsonl":
        refs = [json.loads(l) for l in txt.splitlines() if l.strip()]
    else:
        refs = json.loads(txt)
    results = []
    for i, r in enumerate(refs, 1):
        rid = r.get("id") or str(i)
        ident = r.get("doi") or r.get("arxiv")
        rec = S.make_record(ids={"doi": S.norm_doi(r.get("doi")), "arxiv": S.norm_arxiv(r.get("arxiv"))},
                            title=r.get("title"), authors=r.get("authors") or [], year=r.get("year"))
        if ident:
            st, det = check_metadata(rec)
        elif r.get("title"):
            try:
                m = match_title(r["title"], r.get("year"))
            except NetError as e:
                m, st, det = None, "PENDING", f"network: {e}"
            else:
                if m:
                    fa, mfa = S.surname((rec.get("authors") or [""])[0]), S.surname((m.get("authors") or [""])[0])
                    yok = not rec.get("year") or not m.get("year") or abs(rec["year"] - m["year"]) <= 1
                    if (not fa or fa == mfa) and yok:
                        st, det = "VERIFIED", f"matched {m['key']}"
                    else:
                        st, det = "PENDING", f"title matches {m['key']} but author/year differ ({m.get('authors', [''])[0]}, {m.get('year')})"
                else:
                    st, det = "FAILED", "no work with this title in S2/OpenAlex (could be very new, a book chapter, or non-indexed — check by hand)"
        else:
            st, det = "PENDING", "no title or identifier"
        results.append({"id": rid, "title": r.get("title"), "status": st, "detail": det})
        print(f"{st:9} {rid}: {(r.get('title') or '')[:90]} — {det}")
    cnt = {s: sum(1 for x in results if x["status"] == s) for s in ("VERIFIED", "PENDING", "FAILED")}
    print(json.dumps(cnt))
    if args.out:
        write_json(args.out, results)


# ---------------------------------------------------------------- recall & stats

def cmd_recall(args):
    run = rd(args)
    reg = Registry(run)
    inc_keys = {r["key"] for r in read_jsonl(run / "included.jsonl")}
    hidden = read_jsonl(run / "seeds_hidden.jsonl")
    res = {}
    if hidden:
        found = included = 0
        missed = []
        for h in hidden:
            k = reg.find(h)
            if k:
                found += 1
                included += k in inc_keys
            if not k or k not in inc_keys:
                missed.append({"title": h.get("title"), "year": h.get("year"), "found": bool(k),
                               "included": bool(k and k in inc_keys)})
        res["hidden_seeds"] = {"n": len(hidden), "retrieved": found, "included": included,
                               "recall_retrieved": round(found / len(hidden), 3),
                               "recall_included": round(included / len(hidden), 3), "missed": missed}
    a, b = set(), set()
    for k in inc_keys:
        r = reg.recs.get(k) or {}
        for fv in r.get("found_via", []):
            if fv.get("round") == 0 and fv.get("kind") in ("search", "asta", "web"):
                t = str(fv.get("task") or "")
                if t.startswith("A"):
                    a.add(k)
                elif t.startswith("B"):
                    b.add(k)
    if a and b:
        m = len(a & b)
        n_hat = (len(a) + 1) * (len(b) + 1) / (m + 1) - 1
        union = len(a | b)
        res["capture_recapture"] = {"pass_A": len(a), "pass_B": len(b), "both": m, "union": union,
                                    "chapman_N_hat": round(n_hat, 1),
                                    "est_recall_of_search_phase": round(min(1.0, union / n_hat), 3) if n_hat > 0 else None,
                                    "note": "assumes A and B are independent searches; correlated passes inflate this"}
    print(json.dumps(res, ensure_ascii=False, indent=1))


def cmd_stats(args):
    run = rd(args)
    by_src, n_queries, errors = {}, 0, 0
    for f in glob.glob(str(run / "logs" / "*.jsonl")):
        for e in read_jsonl(f):
            n_queries += 1
            if e.get("status") == "error":
                errors += 1
                continue
            by_src[e.get("src")] = by_src.get(e.get("src"), 0) + (e.get("hits") or 0)
    raw_total = 0
    for f in glob.glob(str(run / "raw" / "*.jsonl")):
        with open(f, encoding="utf-8") as fh:
            raw_total += sum(1 for line in fh if line.strip())
    seen = read_jsonl(run / "seen.jsonl")
    dec = read_jsonl(run / "decisions.jsonl")
    rounds = {}
    for d in dec:
        r = rounds.setdefault(d["round"], {"screened": 0, "included": 0})
        r["screened"] += 1
        r["included"] += d["decision"] == "include"
    triaged = sum(1 for d in dec if d.get("stage") == "title-triage")
    deferred = deferred_graded = 0
    last = {x["key"]: x for x in dec}
    dfiles = glob.glob(str(run / "queue" / "*_deferred.jsonl"))
    reg = Registry(run) if dfiles else None
    for f in dfiles:
        for r in read_jsonl(f):
            k = reg.find(r) or r["key"]
            if k in last and last[k].get("stage") != "title-triage":
                deferred_graded += 1
            else:
                deferred += 1
    evs = load_evidence(run)
    ft = {"assessed": len(evs), "included": 0, "excluded": 0, "unclear": 0, "abstract_only": 0}
    reasons = {}
    for e in evs.values():
        ft[{"include": "included", "exclude": "excluded"}.get(e.get("eligibility"), "unclear")] += 1
        ft["abstract_only"] += e.get("basis") == "abstract"
        ft["secondary"] = ft.get("secondary", 0) + (e.get("basis") == "secondary")
        if e.get("eligibility") == "exclude":
            rs = (e.get("exclusion_reason") or "unspecified")[:80]
            reasons[rs] = reasons.get(rs, 0) + 1
    out = {"queries_run": n_queries, "query_errors": errors, "records_identified_by_source": by_src,
           "records_identified_total": raw_total, "unique_after_dedup": len(seen),
           "screening_by_round": rounds, "excluded_by_title_triage": triaged, "deferred_unscreened": deferred,
           "deferred_then_graded": deferred_graded,
           "included_after_screening": len(read_jsonl(run / "included.jsonl")),
           "included_by_tier": {str(t): sum(1 for d in {x["key"]: x for x in dec}.values()
                                            if d["decision"] == "include" and d.get("tier") == t) for t in (3, 2, 1)},
           "fulltext": ft, "fulltext_exclusion_reasons": dict(sorted(reasons.items(), key=lambda x: -x[1])[:15])}
    v = read_json(run / "verify.json")
    if v:
        out["verification"] = v.get("summary")
    print(json.dumps(out, ensure_ascii=False, indent=1))


def cmd_keys(args):
    print(f"config file: {CONFIG_PATH} ({'exists' if CONFIG_PATH.exists() else 'MISSING'})")
    print(f"  Semantic Scholar route: {S.s2_mode()}  (key = own S2 key; asta = via your Ai2 Asta login; "
          f"public = shared keyless pool, usually rate-limited)")
    for k, why in (("S2_API_KEY", "Semantic Scholar: dedicated 1 RPS instead of the shared keyless pool"),
                   ("OPENALEX_API_KEY", "OpenAlex: required since Feb 2026 for a usable daily budget"),
                   ("CONTACT_EMAIL", "Crossref polite pool, Unpaywall, OpenAlex/arXiv etiquette"),
                   ("CORE_API_KEY", "CORE open-access aggregator (optional)")):
        print(f"  {k:17} {'set' if CFG.get(k) else 'not set':8} — {why}")
    print(f"  uv               {'found' if shutil.which('uv') else 'not found'} — PDF text extraction")
    asta = shutil.which("asta") or (str(Path.home() / ".local" / "bin" / "asta.exe") if (Path.home() / ".local" / "bin" / "asta.exe").exists() else None)
    print(f"  asta CLI         {asta or 'not found'} — Ai2 Paper Finder (needs `asta auth login`)")
    if not args.test:
        return
    tests = [("s2", lambda: S.s2_search("empirical bayes shrinkage", limit=3)),
             ("openalex", lambda: S.oa_search("empirical bayes shrinkage", limit=3)),
             ("oasem", lambda: S.oa_semantic("borrowing strength across groups to improve noisy estimates", limit=3)),
             ("arxiv", lambda: S.arxiv_search("shrinkage estimator", limit=3)),
             ("crossref", lambda: S.crossref_search("James-Stein estimator", limit=3)),
             ("epmc", lambda: S.epmc_search("hierarchical bayesian model", limit=3)),
             ("s2snip", lambda: S.s2_snippets("partial pooling of estimates across groups", limit=3))]
    if CFG.get("CORE_API_KEY"):
        tests.append(("core", lambda: S.core_search("shrinkage estimator", limit=3)))
    for name, fn in tests:
        try:
            recs, meta = fn()
            extra = f" cost_usd_so_far={meta.get('cost_usd')}" if meta.get("cost_usd") is not None else ""
            print(f"  {name:9} OK   {len(recs)} hits; first: {(recs[0]['title'] if recs else '')[:70]!r}{extra}")
        except (HttpError, NetError) as e:
            print(f"  {name:9} FAIL {str(e)[:200]}")


# ================================================================ argparse

def main():
    ap = argparse.ArgumentParser(prog="lit.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def p(name, fn, help_):
        sp = sub.add_parser(name, help=help_)
        sp.set_defaults(fn=fn)
        return sp

    sp = p("init", cmd_init, "create a run directory")
    sp.add_argument("run")

    sp = p("search", cmd_search, "query one source; saves records to raw/ and prints a compact list")
    sp.add_argument("--src", required=True, help="|".join(S.SOURCES))
    sp.add_argument("--q", required=True)
    sp.add_argument("--run")
    sp.add_argument("--task", default="adhoc", help="task id; pass A tasks start with 'A', pass B with 'B'")
    sp.add_argument("--round", type=int, default=0)
    sp.add_argument("--kind", default="search")
    sp.add_argument("--from", dest="date_from")
    sp.add_argument("--to", dest="date_to")
    sp.add_argument("--limit", type=int, default=100)
    sp.add_argument("--sort", choices=["relevance", "date", "citations"])
    sp.add_argument("--fos", help="S2 fieldsOfStudy filter, e.g. 'Economics,Mathematics'")
    sp.add_argument("--filter", help="extra OpenAlex filter, e.g. 'type:article' or 'primary_topic.field.id:20'")
    sp.add_argument("--show", type=int, default=30)
    sp.add_argument("--abstracts", action="store_true", help="also print the first 400 chars of each abstract")

    sp = p("get", cmd_get, "resolve ids (DOI, arXiv, S2, CorpusId:, PMID:, W..., or a title) to records")
    sp.add_argument("ids", nargs="*")
    sp.add_argument("--file")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--abstracts", action="store_true")
    sp.add_argument("--out")

    sp = p("seeds", cmd_seeds, "register known seeds (fed into the run) and hidden seeds (recall test only)")
    sp.add_argument("--run", required=True)
    sp.add_argument("--known", nargs="*")
    sp.add_argument("--hidden", nargs="*")

    sp = p("add", cmd_add, "add a work found outside the APIs (web); metadata is re-resolved from APIs")
    sp.add_argument("--run", required=True)
    sp.add_argument("--task", required=True)
    sp.add_argument("--round", type=int, default=0)
    sp.add_argument("--title")
    sp.add_argument("--year", type=int)
    sp.add_argument("--authors", help="semicolon-separated")
    sp.add_argument("--doi")
    sp.add_argument("--arxiv")
    sp.add_argument("--url")

    sp = p("import-asta", cmd_import_asta, "import an `asta literature find` JSON result")
    sp.add_argument("--run", required=True)
    sp.add_argument("--task", required=True)
    sp.add_argument("--round", type=int, default=0)
    sp.add_argument("--in", dest="infile", required=True)
    sp.add_argument("--query")
    sp.add_argument("--show", type=int, default=30)

    sp = p("dedup", cmd_dedup, "merge raw/r<round>_*.jsonl into seen.jsonl; new records -> queue/r<round>.jsonl")
    sp.add_argument("--run", required=True)
    sp.add_argument("--round", type=int, required=True)
    sp.add_argument("--no-enrich", action="store_true")

    sp = p("show", cmd_show, "print one screening chunk")
    sp.add_argument("--run", required=True)
    sp.add_argument("--round", type=int, required=True)
    sp.add_argument("--chunk", type=int, required=True)
    sp.add_argument("--chunk-size", type=int, default=30)
    sp.add_argument("--max-abstract", type=int, default=2500)
    sp.add_argument("--titles-only", action="store_true", help="compact title list for title triage (use --chunk-size 100)")

    sp = p("save-screen", cmd_save_screen, "save one screener's decisions for a chunk (JSON array on stdin)")
    sp.add_argument("--run", required=True)
    sp.add_argument("--round", type=int, required=True)
    sp.add_argument("--chunk", type=int, required=True)
    sp.add_argument("--chunk-size", type=int, default=30)
    sp.add_argument("--screener", required=True)

    sp = p("triage-apply", cmd_triage_apply, "apply title-triage (screener T) to a round's queue; optional cap")
    sp.add_argument("--run", required=True)
    sp.add_argument("--round", type=int, required=True)
    sp.add_argument("--chunk-size", type=int, default=100)
    sp.add_argument("--max-queue", type=int, default=0, help="screen at most N survivors (highest priority first)")
    sp.add_argument("--allow-missing", action="store_true")

    sp = p("tier-prepare", cmd_tier_prepare, "queue included + deferred records for relevance tiering (0-3)")
    sp.add_argument("--run", required=True)
    sp.add_argument("--round", type=int, default=90)
    sp.add_argument("--chunk-size", type=int, default=40)
    sp.add_argument("--retier", action="store_true", help="also re-grade records that already have a tier")
    sp.add_argument("--force", action="store_true")

    sp = p("tier-apply", cmd_tier_apply, "apply relevance tiers (screener R); tier < --min-include-tier is excluded")
    sp.add_argument("--run", required=True)
    sp.add_argument("--round", type=int, default=90)
    sp.add_argument("--chunk-size", type=int, default=40)
    sp.add_argument("--min-include-tier", type=int, default=1)
    sp.add_argument("--allow-missing", action="store_true")

    sp = p("merge-screen", cmd_merge_screen, "combine screeners (OR rule) into decisions.jsonl and included.jsonl")
    sp.add_argument("--run", required=True)
    sp.add_argument("--round", type=int, required=True)

    sp = p("list-included", cmd_list_included, "list included records, best tier first")
    sp.add_argument("--run", required=True)
    sp.add_argument("--keys-only", action="store_true")
    sp.add_argument("--min-tier", type=int)
    sp.add_argument("--max-tier", type=int)
    sp.add_argument("--untiered-ok", action="store_true", help="with --min-tier, keep records that have no tier yet")
    sp.add_argument("--abstracts", action="store_true")
    sp.add_argument("--limit", type=int, help="size of the reading cap (used with --recent-quota)")
    sp.add_argument("--recent-quota", type=int, help="ensure at least N recent papers among the first --limit")
    sp.add_argument("--recent-since", type=int, help="year from which a paper counts as recent (default: this year - 3)")

    sp = p("ingest-pdf", cmd_ingest_pdf, "use a PDF the user obtained (SSRN, author site, library) as a paper's full text")
    sp.add_argument("--run", required=True)
    sp.add_argument("--key", required=True)
    sp.add_argument("--file", required=True)
    sp.add_argument("--source", help="e.g. ssrn")
    sp.add_argument("--url")
    sp.add_argument("--force", action="store_true", help="skip the title check")

    sp = p("claim-status", cmd_claim_status, "claims whose quotes all passed the mechanical check (after verify)")
    sp.add_argument("--run", required=True)

    sp = p("archive", cmd_archive, "copy the run to the user-level archive (default ~/lit-runs) and update INDEX.md")
    sp.add_argument("--run", required=True)
    sp.add_argument("--dest", help="archive root (default: LIT_ARCHIVE_DIR from keys.env or ~/lit-runs)")
    sp.add_argument("--everything", action="store_true", help="also copy temporary files")

    sp = p("judge-queue", cmd_judge_queue, "freeze the missing (claim, judge) pairs into judge_queue.json")
    sp.add_argument("--run", required=True)
    sp.add_argument("--judges", type=int, default=3)

    sp = p("judge-task", cmd_judge_task, "print one judging task from judge_queue.json")
    sp.add_argument("--run", required=True)
    sp.add_argument("--index", type=int, required=True)

    sp = p("save-judgment", cmd_save_judgment, "save one judge's verdict (JSON on stdin)")
    sp.add_argument("--run", required=True)
    sp.add_argument("--claim", required=True)
    sp.add_argument("--judge", type=int, required=True)

    sp = p("tally-verdicts", cmd_tally_verdicts, "combine judgments into claim_verdicts.json")
    sp.add_argument("--run", required=True)
    sp.add_argument("--judges", type=int, default=3)

    sp = p("save-themes", cmd_save_themes, "save the theme plan {outline, themes} (JSON on stdin)")
    sp.add_argument("--run", required=True)
    sp.add_argument("--append", action="store_true", help="add themes (new sections / addenda) to an existing plan")

    sp = p("find-in-corpus", cmd_find_in_corpus, "search the whole included corpus (read and unread) to check absence claims")
    sp.add_argument("--run", required=True)
    sp.add_argument("--q", required=True, help="regex terms separated by ';' (all must match unless --any)")
    sp.add_argument("--any", action="store_true")
    sp.add_argument("--limit", type=int, default=25)

    sp = p("coverage", cmd_coverage, "per facet: included vs read works and the best unread ones")
    sp.add_argument("--run", required=True)
    sp.add_argument("--facet", action="append", required=True, help='label=regex1|regex2 (repeatable)')
    sp.add_argument("--min-tier", type=int, default=2)
    sp.add_argument("--top", type=int, default=5)

    sp = p("ref-lookup", cmd_ref_lookup, "report reference numbers -> keys, evidence, judged claims and judges' fixes")
    sp.add_argument("--run", required=True)
    sp.add_argument("--refs", required=True, help="e.g. 9,66,180")
    sp.add_argument("--report")
    sp.add_argument("--max-findings", type=int, default=12)
    sp.add_argument("--max-claims", type=int, default=8)

    sp = p("save-audit-items", cmd_save_audit_items, "save the statements to audit (JSON list on stdin)")
    sp.add_argument("--run", required=True)

    sp = p("audit-task", cmd_audit_task, "print one statement to audit")
    sp.add_argument("--run", required=True)
    sp.add_argument("--index", type=int, required=True)

    sp = p("save-audit-verdict", cmd_save_audit_verdict, "save an auditor's verdict (JSON on stdin)")
    sp.add_argument("--run", required=True)
    sp.add_argument("--id", required=True)

    sp = p("audit-summary", cmd_audit_summary, "collect audit verdicts into audit/audit.md")
    sp.add_argument("--run", required=True)

    sp = p("secondary", cmd_secondary, "citing works (with citation contexts) that can describe a closed paper")
    sp.add_argument("--run", required=True)
    sp.add_argument("--key", required=True)
    sp.add_argument("--limit", type=int, default=25)

    sp = p("further-reading", cmd_further_reading, "write the included papers that were not read in full to a markdown file")
    sp.add_argument("--run", required=True)
    sp.add_argument("--min-tier", type=int, default=1)
    sp.add_argument("--out")

    sp = p("snowball-plan", cmd_snowball_plan, "pick included papers not yet expanded; prints batch count")
    sp.add_argument("--run", required=True)
    sp.add_argument("--round", type=int, required=True)
    sp.add_argument("--min-tier", type=int, default=0, help="only expand papers with relevance tier >= N")
    sp.add_argument("--batch-size", type=int, default=25)

    sp = p("snowball", cmd_snowball, "expand one batch: references (backward) + citations (forward)")
    sp.add_argument("--run", required=True)
    sp.add_argument("--round", type=int, required=True)
    sp.add_argument("--batch", type=int, required=True)
    sp.add_argument("--batch-size", type=int, default=25)
    sp.add_argument("--max-cites", type=int, default=500)
    sp.add_argument("--dirs", default="back,fwd")

    sp = p("recommend", cmd_recommend, "Semantic Scholar recommendations from included (+) and excluded (-) papers")
    sp.add_argument("--run", required=True)
    sp.add_argument("--round", type=int, required=True)
    sp.add_argument("--limit", type=int, default=500)
    sp.add_argument("--min-tier", type=int, default=0, help="use only included papers with tier >= N as positives")

    sp = p("fulltext", cmd_fulltext, "fetch open full text (arXiv HTML/PDF, OA PDF, Europe PMC) -> fulltext/<key>.txt")
    sp.add_argument("--run", required=True)
    sp.add_argument("--key", required=True)
    sp.add_argument("--force", action="store_true")

    sp = p("save-evidence", cmd_save_evidence, "save a reader's evidence JSON (stdin)")
    sp.add_argument("--run", required=True)

    sp = p("evidence-table", cmd_evidence_table, "print all evidence")
    sp.add_argument("--run", required=True)
    sp.add_argument("--full", action="store_true")

    sp = p("show-evidence", cmd_show_evidence, "print specific findings: --ids key#E1,key#E2")
    sp.add_argument("--run", required=True)
    sp.add_argument("--ids", required=True)

    sp = p("save-claims", cmd_save_claims, "save synthesis claims (stdin JSON); --section for per-section files")
    sp.add_argument("--run", required=True)
    sp.add_argument("--section")

    sp = p("save-verdicts", cmd_save_verdicts, "save claim verdicts (stdin JSON)")
    sp.add_argument("--run", required=True)

    sp = p("verify", cmd_verify, "mechanical check: ids resolve to the same work, quotes appear verbatim in the text")
    sp.add_argument("--run", required=True)
    sp.add_argument("--recheck", action="store_true")

    sp = p("verify-refs", cmd_verify_refs, "check any bibliography (.bib/.json/.jsonl)")
    sp.add_argument("--in", dest="infile", required=True)
    sp.add_argument("--out")

    sp = p("recall", cmd_recall, "recall on hidden seeds + capture-recapture between passes A and B")
    sp.add_argument("--run", required=True)

    sp = p("stats", cmd_stats, "PRISMA-style counts")
    sp.add_argument("--run", required=True)

    sp = p("keys", cmd_keys, "show configured keys; --test pings every API")
    sp.add_argument("--test", action="store_true")

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
