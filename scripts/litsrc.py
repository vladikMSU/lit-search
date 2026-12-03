"""Scholarly source adapters and record normalization for lit-search.

Every adapter returns records in one common shape (see `make_record`). Metadata always comes from an
API response, never from a model, which is the core anti-hallucination rule of the skill.
"""
from __future__ import annotations

import html
import re
import unicodedata
import xml.etree.ElementTree as ET
from difflib import SequenceMatcher

from litnet import ASTA_GATEWAY, CFG, HttpError, NetError, asta_token, eprint, qs, request

S2_DIRECT = "https://api.semanticscholar.org"
_S2_MODE = {}


def s2_mode():
    """'key' (own S2 key), 'asta' (user's Asta login via the Ai2 gateway) or 'public' (shared keyless pool)."""
    if "m" not in _S2_MODE:
        if CFG.get("S2_API_KEY"):
            _S2_MODE["m"] = "key"
        elif asta_token():
            _S2_MODE["m"] = "asta"
        else:
            _S2_MODE["m"] = "public"
    return _S2_MODE["m"]


def s2_root():
    return (ASTA_GATEWAY + "/api/semantic-scholar") if s2_mode() == "asta" else S2_DIRECT


def S2_url():
    return s2_root() + "/graph/v1"


def S2REC_url():
    return s2_root() + "/recommendations/v1"
OA = "https://api.openalex.org"
S2_FIELDS = ("paperId,externalIds,title,abstract,year,publicationDate,venue,journal,authors,citationCount,"
             "openAccessPdf,url,publicationTypes")
S2_FIELDS_LIGHT = "paperId,externalIds,title,abstract,year,publicationDate,venue,authors,citationCount,openAccessPdf,url"
OA_SELECT = ("id,doi,display_name,publication_year,publication_date,authorships,primary_location,"
             "abstract_inverted_index,cited_by_count,ids,type,best_oa_location,locations")

# ---------------------------------------------------------------- id helpers

ARXIV_NEW = re.compile(r"(\d{4}\.\d{4,5})(v\d+)?", re.I)
ARXIV_OLD = re.compile(r"([a-z\-]+(\.[A-Z]{2})?/\d{7})(v\d+)?", re.I)


def norm_doi(d):
    if not d:
        return None
    d = str(d).strip()
    d = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", d, flags=re.I)
    d = d.strip().lower()
    return d if d.startswith("10.") else None


def norm_arxiv(a):
    if not a:
        return None
    a = str(a).strip()
    a = re.sub(r"^(arxiv:|https?://(www\.)?arxiv\.org/(abs|pdf|html)/)", "", a, flags=re.I)
    a = re.sub(r"\.pdf$", "", a, flags=re.I)
    m = ARXIV_NEW.fullmatch(a) or ARXIV_NEW.search(a)
    if m and ARXIV_NEW.fullmatch(m.group(0)):
        return m.group(1)
    m = ARXIV_OLD.search(a)
    if m:
        return m.group(1).lower()
    return None


def arxiv_from_doi(doi):
    if doi and doi.startswith("10.48550/arxiv."):
        return norm_arxiv(doi.split("arxiv.", 1)[1])
    return None


def norm_title(t):
    if not t:
        return ""
    t = unicodedata.normalize("NFKD", html.unescape(str(t)))
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t.lower())
    return re.sub(r"\s+", " ", t).strip()


def title_sim(a, b):
    a, b = norm_title(a), norm_title(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def surname(name):
    if not name:
        return ""
    name = str(name).strip()
    if "," in name:
        s = name.split(",", 1)[0]
    else:
        s = name.split()[-1] if name.split() else name
    return norm_title(s)


def clean_text(s):
    if not s:
        return None
    s = html.unescape(str(s))
    s = re.sub(r"<[^>]+>", " ", s)  # JATS / HTML tags in abstracts
    s = re.sub(r"\s+", " ", s).strip()
    return s or None


def make_record(*, ids, title, authors=None, year=None, date=None, venue=None, abstract=None, citations=None,
                url=None, oa_pdf=None, rtype=None, extra=None):
    ids = {k: v for k, v in (ids or {}).items() if v}
    if ids.get("doi") and not ids.get("arxiv"):
        ax = arxiv_from_doi(ids["doi"])
        if ax:
            ids["arxiv"] = ax
    if ids.get("doi", "").startswith("10.48550/arxiv."):
        ids.pop("doi")  # arXiv DOIs duplicate the arXiv id; keep journal DOIs only
    try:
        year = int(year) if year else None
    except (TypeError, ValueError):
        year = None
    rec = {
        "key": None,
        "ids": ids,
        "title": clean_text(title),
        "authors": [a for a in (authors or []) if a][:50],
        "year": year,
        "date": date,
        "venue": clean_text(venue),
        "abstract": clean_text(abstract),
        "citations": citations,
        "url": url,
        "oa_pdf": oa_pdf,
        "type": rtype,
        "found_via": [],
    }
    if extra:
        rec.update(extra)
    rec["key"] = record_key(rec)
    return rec


def record_key(rec):
    ids = rec.get("ids", {})
    if ids.get("doi"):
        return "doi:" + ids["doi"]
    if ids.get("arxiv"):
        return "arxiv:" + ids["arxiv"]
    if ids.get("s2"):
        return "s2:" + ids["s2"]
    if ids.get("corpus"):
        return "corpus:" + str(ids["corpus"])
    if ids.get("openalex"):
        return "oa:" + ids["openalex"]
    if ids.get("pmid"):
        return "pmid:" + str(ids["pmid"])
    if ids.get("dblp"):
        return "dblp:" + ids["dblp"]
    nt = norm_title(rec.get("title"))
    return "t:" + nt[:80].replace(" ", "-") + (f"-{rec.get('year')}" if rec.get("year") else "")


# ---------------------------------------------------------------- Semantic Scholar

def s2_headers():
    m = s2_mode()
    if m == "key":
        return {"x-api-key": CFG["S2_API_KEY"]}
    if m == "asta":
        return {"Authorization": f"Bearer {asta_token()}"}
    return {}


def from_s2(p):
    if not p:
        return None
    ext = p.get("externalIds") or {}
    venue = p.get("venue") or ((p.get("journal") or {}).get("name") if isinstance(p.get("journal"), dict) else None)
    oa = p.get("openAccessPdf") or {}
    return make_record(
        ids={"s2": p.get("paperId"), "doi": norm_doi(ext.get("DOI")), "arxiv": norm_arxiv(ext.get("ArXiv")),
             "pmid": ext.get("PubMed"), "pmc": ext.get("PubMedCentral"), "corpus": ext.get("CorpusId") or p.get("corpusId"),
             "dblp": ext.get("DBLP"), "acl": ext.get("ACL"), "mag": ext.get("MAG")},
        title=p.get("title"), authors=[a.get("name") for a in (p.get("authors") or []) if isinstance(a, dict)],
        year=p.get("year"), date=p.get("publicationDate"), venue=venue, abstract=p.get("abstract"),
        citations=p.get("citationCount"), url=p.get("url"), oa_pdf=(oa.get("url") or None),
        rtype=",".join(p.get("publicationTypes") or []) or None)


def s2_year_param(date_from, date_to):
    if not date_from and not date_to:
        return {}
    return {"publicationDateOrYear": f"{date_from or ''}:{date_to or ''}"}


def s2_search(q, limit=100, date_from=None, date_to=None, fields_of_study=None, **_):
    out, offset = [], 0
    while len(out) < limit and offset < 1000:
        n = min(100, limit - len(out), 1000 - offset)
        params = {"query": q, "fields": S2_FIELDS_LIGHT, "limit": n, "offset": offset,
                  "fieldsOfStudy": fields_of_study, **s2_year_param(date_from, date_to)}
        r = request(f"{S2_url()}/paper/search?{qs(params)}", headers=s2_headers())
        data = r.get("data") or []
        out += [from_s2(p) for p in data]
        if not data or r.get("next") is None:
            break
        offset = r["next"]
    return [x for x in out if x], {"total": None}


def s2_bulk(q, limit=1000, date_from=None, date_to=None, sort=None, fields_of_study=None, **_):
    """Boolean bulk search: + AND, | OR, - NOT, "phrase", prefix*, (groups), ~N. Up to 1000 per page."""
    out, token, total = [], None, None
    sort_map = {"date": "publicationDate:desc", "citations": "citationCount:desc", None: None, "relevance": None}
    while len(out) < limit:
        params = {"query": q, "fields": S2_FIELDS_LIGHT, "token": token, "sort": sort_map.get(sort, sort),
                  "fieldsOfStudy": fields_of_study, **s2_year_param(date_from, date_to)}
        r = request(f"{S2_url()}/paper/search/bulk?{qs(params)}", headers=s2_headers())
        total = r.get("total", total)
        data = r.get("data") or []
        out += [from_s2(p) for p in data]
        token = r.get("token")
        if not data or not token:
            break
    return [x for x in out if x][:limit], {"total": total}


def s2_snippets(q, limit=100, date_from=None, date_to=None, **_):
    """Full-text snippet search (~500-word passages from titles, abstracts and paper bodies)."""
    params = {"query": q, "limit": min(limit, 1000)}
    if date_from or date_to:
        params["publicationDateOrYear"] = f"{date_from or ''}:{date_to or ''}"
    r = request(f"{S2_url()}/snippet/search?{qs(params)}", headers=s2_headers())
    out = []
    for d in r.get("data") or []:
        p = d.get("paper") or {}
        sn = d.get("snippet") or {}
        authors = []
        for a in p.get("authors") or []:
            authors.append(a.get("name") if isinstance(a, dict) else a)
        rec = make_record(ids={"corpus": p.get("corpusId")}, title=p.get("title"), authors=authors,
                          extra={"snippet": clean_text(sn.get("text")), "snippet_section": sn.get("section")})
        out.append(rec)
    return out, {"total": None}


def s2_batch(ids, fields=S2_FIELDS):
    """Resolve up to 500 ids per call. ids: 'DOI:..', 'ARXIV:..', 'CorpusId:..', 'PMID:..', or paperIds."""
    out = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        r = request(f"{S2_url()}/paper/batch?{qs({'fields': fields})}", method="POST", data={"ids": chunk},
                    headers=s2_headers())
        out += r if isinstance(r, list) else []
    return out


def s2_id_for(rec):
    ids = rec.get("ids", {})
    if ids.get("s2"):
        return ids["s2"]
    if ids.get("doi"):
        return "DOI:" + ids["doi"]
    if ids.get("arxiv"):
        return "ARXIV:" + ids["arxiv"]
    if ids.get("corpus"):
        return "CorpusId:" + str(ids["corpus"])
    if ids.get("pmid"):
        return "PMID:" + str(ids["pmid"])
    if ids.get("acl"):
        return "ACL:" + ids["acl"]
    return None


def s2_links(pid, direction, limit=1000):
    """direction 'references' (backward) or 'citations' (forward)."""
    out, offset, inner = [], 0, ("citedPaper" if direction == "references" else "citingPaper")
    while len(out) < limit:
        n = min(1000, limit - len(out))
        params = {"fields": "contexts,isInfluential," + S2_FIELDS_LIGHT, "limit": n, "offset": offset}
        try:
            r = request(f"{S2_url()}/paper/{pid}/{direction}?{qs(params)}", headers=s2_headers())
        except HttpError as e:
            if e.status == 404:
                return out, {"error": "not in S2"}
            raise
        data = r.get("data") or []
        for d in data:
            rec = from_s2(d.get(inner) or {})
            if rec and rec.get("title"):
                if d.get("isInfluential"):
                    rec["influential"] = True
                ctx = d.get("contexts") or []
                if ctx:
                    rec["contexts"] = [clean_text(c) for c in ctx[:3]]
                out.append(rec)
        if not data or r.get("next") is None:
            break
        offset = r["next"]
    return out, {}


def s2_recommend(pos, neg=None, limit=500):
    params = {"fields": S2_FIELDS_LIGHT, "limit": min(limit, 500)}
    r = request(f"{S2REC_url()}/papers/?{qs(params)}", method="POST",
                data={"positivePaperIds": pos, "negativePaperIds": neg or []}, headers=s2_headers())
    return [x for x in (from_s2(p) for p in r.get("recommendedPapers") or []) if x]


# ---------------------------------------------------------------- OpenAlex

def oa_auth():
    p = {}
    if CFG.get("OPENALEX_API_KEY"):
        p["api_key"] = CFG["OPENALEX_API_KEY"]
    if CFG.get("CONTACT_EMAIL"):
        p["mailto"] = CFG["CONTACT_EMAIL"]
    return p


def oa_abstract(inv):
    if not inv:
        return None
    pos = []
    for word, idxs in inv.items():
        for i in idxs:
            pos.append((i, word))
    return " ".join(w for _, w in sorted(pos))


def oa_short(x):
    return x.rsplit("/", 1)[-1] if x else None


def from_oa(w):
    if not w:
        return None
    ids = w.get("ids") or {}
    doi = norm_doi(w.get("doi") or ids.get("doi"))
    arx = arxiv_from_doi(doi)
    for loc in w.get("locations") or []:
        u = (loc or {}).get("landing_page_url") or ""
        if "arxiv.org" in u and not arx:
            arx = norm_arxiv(u)
    pl = w.get("primary_location") or {}
    venue = ((pl.get("source") or {}).get("display_name")) if pl else None
    best = w.get("best_oa_location") or {}
    pmid = ids.get("pmid")
    if pmid:
        pmid = pmid.rstrip("/").rsplit("/", 1)[-1]
    return make_record(
        ids={"openalex": oa_short(w.get("id")), "doi": doi, "arxiv": arx, "pmid": pmid,
             "mag": ids.get("mag"), "pmc": oa_short(ids.get("pmcid"))},
        title=w.get("display_name") or w.get("title"),
        authors=[(a.get("author") or {}).get("display_name") for a in (w.get("authorships") or [])],
        year=w.get("publication_year"), date=w.get("publication_date"), venue=venue,
        abstract=oa_abstract(w.get("abstract_inverted_index")), citations=w.get("cited_by_count"),
        url=(pl.get("landing_page_url") if pl else None) or w.get("doi"), oa_pdf=best.get("pdf_url"),
        rtype=w.get("type"))


OA_COST = {"usd": 0.0}


def _oa_get(path, params):
    r = request(f"{OA}{path}?{qs({**params, **oa_auth()})}")
    meta = r.get("meta") or {}
    c = meta.get("cost_usd")
    if isinstance(c, (int, float)):
        OA_COST["usd"] += c
    return r


def oa_filter(date_from=None, date_to=None, extra=None):
    f = []
    if date_from:
        f.append(f"from_publication_date:{date_from}")
    if date_to:
        f.append(f"to_publication_date:{date_to}")
    if extra:
        f.append(extra)
    return ",".join(f) or None


def oa_works(params, limit):
    out, cursor, total = [], "*", None
    while len(out) < limit and cursor:
        r = _oa_get("/works", {**params, "per_page": min(100, limit - len(out)) if limit < 100 else 100,
                               "cursor": cursor, "select": OA_SELECT})
        total = (r.get("meta") or {}).get("count", total)
        res = r.get("results") or []
        out += [from_oa(w) for w in res]
        cursor = (r.get("meta") or {}).get("next_cursor")
        if not res:
            break
    return [x for x in out if x][:limit], {"total": total, "cost_usd": round(OA_COST["usd"], 5)}


def oa_search(q, limit=200, date_from=None, date_to=None, sort=None, filter_extra=None, **_):
    sort_map = {"date": "publication_date:desc", "citations": "cited_by_count:desc", "relevance": None, None: None}
    if sort in ("date", "citations"):
        # `search=` also matches full text, which floods date/citation-sorted lists with unrelated papers;
        # without relevance ranking, restrict matching to title+abstract instead (commas would split filters).
        tq = q.replace(",", " ")
        f = oa_filter(date_from, date_to, filter_extra)
        params = {"filter": (f + "," if f else "") + f"title_and_abstract.search:{tq}", "sort": sort_map[sort]}
    else:
        params = {"search": q, "filter": oa_filter(date_from, date_to, filter_extra)}
    return oa_works(params, limit)


def oa_semantic(q, limit=50, date_from=None, date_to=None, filter_extra=None, **_):
    """OpenAlex embedding search (max 50 results, 1 RPS)."""
    params = {"search.semantic": q, "filter": oa_filter(date_from, date_to, filter_extra),
              "per_page": min(50, limit), "select": OA_SELECT}
    r = _oa_get("/works", params)
    res = [from_oa(w) for w in r.get("results") or []]
    return [x for x in res if x], {"total": (r.get("meta") or {}).get("count"), "cost_usd": round(OA_COST["usd"], 5)}


def oa_get_one(ident):
    """ident: W123, doi:10.x, pmid:123 ..."""
    r = _oa_get(f"/works/{ident}", {"select": OA_SELECT + ",referenced_works"})
    return r


def oa_links(work_id, direction, limit=1000, search=None):
    f = f"cited_by:{work_id}" if direction == "references" else f"cites:{work_id}"
    params = {"filter": f}
    if search:
        params["search"] = search
    return oa_works(params, limit)


# ---------------------------------------------------------------- arXiv

ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom",
        "os": "http://a9.com/-/spec/opensearch/1.1/"}
STOP = set("a an the of in on for to and or with by from at as is are be via using under over into".split())


def arxiv_query(q, date_from=None, date_to=None):
    if not re.search(r"\b(all|ti|abs|au|cat|co|jr|id):", q):
        # plain text: AND of non-stopword terms, quoted phrases kept together
        parts = re.findall(r'"[^"]+"|\S+', q)
        terms = [p for p in parts if p.strip('"').lower() not in STOP]
        q = " AND ".join(f"all:{t}" for t in terms) if terms else q
    if date_from or date_to:
        a = (date_from or "1991-01-01").replace("-", "") + "0000"
        b = (date_to or "2100-12-31").replace("-", "") + "2359"
        q = f"({q}) AND submittedDate:[{a} TO {b}]"
    return q


def from_arxiv_entry(e):
    def t(path):
        x = e.find(path, ATOM)
        return x.text.strip() if x is not None and x.text else None
    aid = norm_arxiv(t("a:id"))
    cat = e.find("arxiv:primary_category", ATOM)
    pdf = None
    for l in e.findall("a:link", ATOM):
        if l.get("title") == "pdf":
            pdf = l.get("href")
    pub = t("a:published")
    jr = t("arxiv:journal_ref")
    return make_record(
        ids={"arxiv": aid, "doi": norm_doi(t("arxiv:doi"))},
        title=t("a:title"), authors=[a.findtext("a:name", None, ATOM) for a in e.findall("a:author", ATOM)],
        year=pub[:4] if pub else None, date=pub[:10] if pub else None,
        venue=("arXiv " + cat.get("term")) if cat is not None else "arXiv",
        abstract=t("a:summary"), url=f"https://arxiv.org/abs/{aid}" if aid else None, oa_pdf=pdf, rtype="preprint",
        extra={"journal_ref": jr} if jr else None)


def arxiv_search(q, limit=200, date_from=None, date_to=None, sort=None, **_):
    sq = arxiv_query(q, date_from, date_to)
    sort_by = {"date": "submittedDate", "relevance": "relevance", None: "relevance"}.get(sort, "relevance")
    out, start, total = [], 0, None
    while len(out) < limit:
        n = min(200, limit - len(out))
        url = "https://export.arxiv.org/api/query?" + qs({"search_query": sq, "start": start, "max_results": n,
                                                          "sortBy": sort_by, "sortOrder": "descending"})
        b = request(url, raw=True, accept="application/atom+xml")
        root = ET.fromstring(b)
        tr = root.find("os:totalResults", ATOM)
        total = int(tr.text) if tr is not None and tr.text else total
        entries = root.findall("a:entry", ATOM)
        recs = [from_arxiv_entry(e) for e in entries]
        recs = [r for r in recs if r.get("ids", {}).get("arxiv")]
        out += recs
        start += len(entries)
        if not entries or (total is not None and start >= total):
            break
    return out[:limit], {"total": total, "arxiv_query": sq}


def arxiv_by_ids(aids):
    out = []
    for i in range(0, len(aids), 100):
        url = "https://export.arxiv.org/api/query?" + qs({"id_list": ",".join(aids[i:i + 100]), "max_results": 100})
        root = ET.fromstring(request(url, raw=True, accept="application/atom+xml"))
        out += [from_arxiv_entry(e) for e in root.findall("a:entry", ATOM)]
    return [r for r in out if r.get("title") and r.get("title") != "Error"]


# ---------------------------------------------------------------- Crossref

def from_crossref(it):
    issued = (it.get("issued") or it.get("published") or {}).get("date-parts") or [[None]]
    y = issued[0][0] if issued and issued[0] else None
    date = "-".join(f"{x:02d}" if i else str(x) for i, x in enumerate(issued[0]) if x) if issued and issued[0] and issued[0][0] else None
    authors = []
    for a in it.get("author") or []:
        nm = " ".join(x for x in (a.get("given"), a.get("family")) if x) or a.get("name")
        authors.append(nm)
    return make_record(ids={"doi": norm_doi(it.get("DOI"))}, title=(it.get("title") or [None])[0], authors=authors,
                       year=y, date=date, venue=(it.get("container-title") or [None])[0] or it.get("publisher"),
                       abstract=it.get("abstract"), citations=it.get("is-referenced-by-count"), url=it.get("URL"),
                       rtype=it.get("type"))


def crossref_params():
    return {"mailto": CFG.get("CONTACT_EMAIL")}


def crossref_search(q, limit=200, date_from=None, date_to=None, sort=None, **_):
    f = []
    if date_from:
        f.append(f"from-pub-date:{date_from}")
    if date_to:
        f.append(f"until-pub-date:{date_to}")
    # NB: Crossref cursors drop relevance ordering, so relevance queries page with offset (max 10k).
    out, offset, total = [], 0, None
    while len(out) < limit and offset < 10000:
        params = {"query": q, "rows": min(200, limit - len(out)), "offset": offset,
                  "filter": ",".join(f) or None,
                  "select": "DOI,title,author,issued,published,container-title,publisher,abstract,is-referenced-by-count,type,URL",
                  **crossref_params()}
        if sort == "date":
            params.update({"sort": "published", "order": "desc"})
        elif sort == "citations":
            params.update({"sort": "is-referenced-by-count", "order": "desc"})
        r = request("https://api.crossref.org/works?" + qs(params))
        msg = r.get("message") or {}
        total = msg.get("total-results", total)
        items = msg.get("items") or []
        out += [from_crossref(i) for i in items if i.get("title")]
        offset += len(items)
        if not items:
            break
    return out[:limit], {"total": total}


def crossref_doi(doi):
    try:
        r = request("https://api.crossref.org/works/" + doi + "?" + qs(crossref_params()))
    except HttpError as e:
        if e.status == 404:
            return None
        raise
    return from_crossref(r.get("message") or {})


# ---------------------------------------------------------------- Europe PMC (life sciences + preprints)

def from_epmc(d):
    venue = d.get("journalTitle") or ((d.get("bookOrReportDetails") or {}).get("publisher"))
    if d.get("source") == "PPR" and not venue:
        venue = "preprint"
    pdf = None
    for u in ((d.get("fullTextUrlList") or {}).get("fullTextUrl") or []):
        if u.get("documentStyle") == "pdf" and u.get("availabilityCode") in ("OA", "F"):
            pdf = u.get("url")
            break
    return make_record(ids={"doi": norm_doi(d.get("doi")), "pmid": d.get("pmid"), "pmc": d.get("pmcid"),
                            "epmc": f"{d.get('source')}:{d.get('id')}"},
                       title=d.get("title"), authors=[a.strip() for a in (d.get("authorString") or "").split(",") if a.strip()],
                       year=d.get("pubYear"), date=d.get("firstPublicationDate"), venue=venue,
                       abstract=d.get("abstractText"), citations=d.get("citedByCount"), oa_pdf=pdf,
                       rtype="preprint" if d.get("source") == "PPR" else d.get("pubType"))


def epmc_search(q, limit=200, date_from=None, date_to=None, sort=None, **_):
    query = q
    if date_from or date_to:
        query = f"({q}) AND FIRST_PDATE:[{date_from or '1900-01-01'} TO {date_to or '2100-12-31'}]"
    if sort == "date":
        query += " sort_date:y"
    out, cursor, total = [], "*", None
    while len(out) < limit:
        r = request("https://www.ebi.ac.uk/europepmc/webservices/rest/search?" + qs(
            {"query": query, "format": "json", "resultType": "core", "pageSize": min(1000, limit - len(out)),
             "cursorMark": cursor}))
        total = r.get("hitCount", total)
        res = (r.get("resultList") or {}).get("result") or []
        out += [from_epmc(d) for d in res]
        nxt = r.get("nextCursorMark")
        if not res or not nxt or nxt == cursor:
            break
        cursor = nxt
    return out[:limit], {"total": total}


# ---------------------------------------------------------------- DBLP (computer science)

def dblp_search(q, limit=200, date_from=None, date_to=None, **_):
    r = request("https://dblp.org/search/publ/api?" + qs({"q": q, "format": "json", "h": min(1000, limit)}))
    hits = (((r.get("result") or {}).get("hits") or {}).get("hit")) or []
    out = []
    y0 = int(date_from[:4]) if date_from else None
    y1 = int(date_to[:4]) if date_to else None
    for h in hits:
        i = h.get("info") or {}
        au = (i.get("authors") or {}).get("author") or []
        if isinstance(au, dict):
            au = [au]
        names = [re.sub(r"\s\d{4}$", "", a.get("text", "")) for a in au]
        try:
            y = int(i.get("year")) if i.get("year") else None
        except ValueError:
            y = None
        if (y0 and y and y < y0) or (y1 and y and y > y1):
            continue
        ee = i.get("ee")
        ax = norm_arxiv(ee) if isinstance(ee, str) and "arxiv" in ee else None
        out.append(make_record(ids={"doi": norm_doi(i.get("doi")), "dblp": i.get("key"), "arxiv": ax},
                               title=(i.get("title") or "").rstrip("."), authors=names, year=y, venue=i.get("venue"),
                               url=ee if isinstance(ee, str) else None, rtype=i.get("type")))
    total = ((r.get("result") or {}).get("hits") or {}).get("@total")
    return out, {"total": total}


# ---------------------------------------------------------------- CORE (open-access full texts; needs free key)

def core_search(q, limit=100, date_from=None, date_to=None, **_):
    key = CFG.get("CORE_API_KEY")
    if not key:
        raise NetError("CORE_API_KEY is not set (free key: https://core.ac.uk/services/api)")
    query = q
    if date_from:
        query += f" AND yearPublished>={date_from[:4]}"
    if date_to:
        query += f" AND yearPublished<={date_to[:4]}"
    r = request("https://api.core.ac.uk/v3/search/works?" + qs({"q": query, "limit": min(100, limit)}),
                headers={"Authorization": f"Bearer {key}"})
    out = []
    for d in r.get("results") or []:
        out.append(make_record(ids={"doi": norm_doi(d.get("doi")), "arxiv": norm_arxiv(d.get("arxivId")),
                                    "core": str(d.get("id"))},
                               title=d.get("title"), authors=[a.get("name") for a in d.get("authors") or []],
                               year=d.get("yearPublished"), date=(d.get("publishedDate") or "")[:10] or None,
                               venue=(d.get("publisher") or None), abstract=d.get("abstract"),
                               oa_pdf=d.get("downloadUrl"), url=(d.get("links") or [{}])[0].get("url") if d.get("links") else None))
    return out, {"total": r.get("totalHits")}


SOURCES = {
    "s2": s2_search,           # Semantic Scholar relevance search (<=1000)
    "s2bulk": s2_bulk,         # Semantic Scholar boolean bulk search, sortable
    "s2snip": s2_snippets,     # Semantic Scholar full-text snippet search
    "openalex": oa_search,     # OpenAlex keyword search, filters, sortable
    "oasem": oa_semantic,      # OpenAlex semantic (embedding) search
    "arxiv": arxiv_search,     # arXiv API
    "crossref": crossref_search,
    "epmc": epmc_search,       # Europe PMC incl. bioRxiv/medRxiv preprints (life sciences)
    "core": core_search,       # CORE open-access aggregator (needs CORE_API_KEY)
    # dblp_search is kept for reference but disabled: since 2026 dblp.org serves a proof-of-work bot
    # challenge to API clients; DBLP-indexed CS venues are covered by S2 and OpenAlex.
}
