"""Networking layer for lit-search: config, cross-process rate limiting, HTTP with retries, response cache.

Stdlib only, so it runs the same on Windows and on a Linux VPS.
Many subagents call lit.py at the same time; the rate limiter is a small sqlite table shared by all
processes, so the per-host limits of free APIs (Semantic Scholar 1 RPS, arXiv 1 per 3 s, ...) hold
across the whole fan-out, not per process.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import random
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VERSION = "0.1.0"

HOME = Path.home()
CONFIG_PATH = Path(os.environ.get("LIT_SEARCH_CONFIG", HOME / ".config" / "lit-search" / "keys.env"))
CACHE_DIR = Path(os.environ.get("LIT_SEARCH_CACHE", HOME / ".cache" / "lit-search"))

# Minimum seconds between requests to a host, shared by all processes.
# Values follow each API's published free-tier terms (see references/apis.md).
HOST_INTERVALS = {
    "api.semanticscholar.org": 1.1,       # 1 RPS with a free key; keyless pool is shared and 429s often
    "export.arxiv.org": 3.1,              # arXiv API terms: no more than 1 request every 3 seconds
    "arxiv.org": 2.0,                     # HTML/PDF pages, be polite
    "api.openalex.org": 0.12,             # metered by $/day; semantic search has its own 1 RPS rule below
    "api.crossref.org": 0.4,              # polite pool list queries 3/s
    "www.ebi.ac.uk": 0.15,                # Europe PMC ~10 RPS
    "api.core.ac.uk": 2.1,                # 5 single requests per 10 s
    "dblp.org": 1.0,
    "api.unpaywall.org": 0.12,
    "api.biorxiv.org": 0.5,
    "asta-gateway.apps.allenai.org": 1.1,  # Ai2 gateway that proxies the Semantic Scholar API for Asta users
}
DEFAULT_INTERVAL = 0.5
SPECIAL_INTERVALS = {  # (host, path-substring) -> interval
    ("api.openalex.org", "search.semantic"): 1.05,
}


def load_config() -> dict:
    cfg = {}
    if CONFIG_PATH.exists():
        for line in CONFIG_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if v:
                cfg[k.strip()] = v
    for k in ("S2_API_KEY", "OPENALEX_API_KEY", "CORE_API_KEY", "CONTACT_EMAIL", "NCBI_API_KEY"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    return cfg


CFG = load_config()


ASTA_GATEWAY = os.environ.get("ASTA_GATEWAY_URL", "https://asta-gateway.apps.allenai.org")


def _asta_bin():
    import shutil
    for cand in (shutil.which("asta"), str(HOME / ".local" / "bin" / "asta.exe"), str(HOME / ".local" / "bin" / "asta")):
        if cand and Path(cand).exists():
            return cand
    return None


def _asta_token_file():
    """Where `asta auth login` stores tokens (platformdirs user_config_dir("asta-cli", appauthor="AI2"))."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", HOME / "AppData" / "Local")) / "AI2" / "asta-cli"
    elif sys.platform == "darwin":
        base = HOME / "Library" / "Application Support" / "asta-cli"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "asta-cli"
    return base / "tokens.json"


def _asta_token_from_file():
    """The asta CLI's stored access token while it is still valid, else None (the CLI itself refreshes it)."""
    try:
        tokens = json.loads(_asta_token_file().read_text(encoding="utf-8"))
    except Exception:
        return None
    if tokens.get("access_token") and tokens.get("expires_at", 0) - 300 > time.time():
        return tokens["access_token"]
    return None


def asta_token():
    """Bearer token of the user's own `asta auth login` session (cached until shortly before expiry), or None."""
    if os.environ.get("ASTA_TOKEN"):
        return os.environ["ASTA_TOKEN"]
    if os.environ.get("LIT_SEARCH_NO_ASTA") == "1":
        return None
    cache = CACHE_DIR / "asta_token.json"
    try:
        c = json.loads(cache.read_text(encoding="utf-8"))
        if c.get("exp", 0) - 300 > time.time():
            return c["token"]
    except Exception:
        pass
    tok = _asta_token_from_file()
    if tok:
        return tok
    b = _asta_bin()
    if not b:
        return None
    import subprocess
    try:
        r = subprocess.run([b, "auth", "print-token", "--raw", "--refresh"], capture_output=True, text=True, timeout=60,
                           encoding="utf-8", errors="replace",
                           env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
    except Exception:
        return None
    tok = (r.stdout or "").strip().splitlines()[-1].strip() if r.returncode == 0 and r.stdout.strip() else ""
    if not tok or " " in tok:
        return None
    exp = time.time() + 1800
    try:  # read the JWT expiry claim (signature is verified by the gateway, not here)
        import base64
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = float(json.loads(base64.urlsafe_b64decode(payload)).get("exp", exp))
    except Exception:
        pass
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"token": tok, "exp": exp}), encoding="utf-8")
    try:
        os.chmod(cache, 0o600)
    except Exception:
        pass
    return tok


def user_agent() -> str:
    email = CFG.get("CONTACT_EMAIL")
    return f"lit-search/{VERSION} (research tool; mailto:{email})" if email else f"lit-search/{VERSION} (research tool)"


# ---------------------------------------------------------------- sqlite helpers

def _db(name: str) -> sqlite3.Connection:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(CACHE_DIR / name), timeout=120, isolation_level=None)
    conn.execute("PRAGMA busy_timeout=120000")
    return conn


def _rate_db() -> sqlite3.Connection:
    conn = _db("rate.sqlite")
    conn.execute("CREATE TABLE IF NOT EXISTS rl (host TEXT PRIMARY KEY, next REAL NOT NULL)")
    return conn


def _interval_for(url: str) -> tuple[str, float]:
    p = urllib.parse.urlsplit(url)
    host = p.netloc.lower()
    for (h, frag), iv in SPECIAL_INTERVALS.items():
        if host == h and frag in url:
            return host + "#" + frag, iv
    return host, HOST_INTERVALS.get(host, DEFAULT_INTERVAL)


def acquire_slot(url: str) -> None:
    """Reserve the next free time slot for this host across all processes, then sleep until it."""
    key, interval = _interval_for(url)
    conn = _rate_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT next FROM rl WHERE host=?", (key,)).fetchone()
        now = time.time()
        start = max(now, row[0] if row else 0.0)
        conn.execute("INSERT OR REPLACE INTO rl(host, next) VALUES(?, ?)", (key, start + interval))
        conn.execute("COMMIT")
    finally:
        conn.close()
    wait = start - time.time()
    if wait > 0:
        time.sleep(wait)


def penalize_host(url: str, seconds: float) -> None:
    """After a 429, push the host's next slot forward so every process backs off together."""
    key, _ = _interval_for(url)
    conn = _rate_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT next FROM rl WHERE host=?", (key,)).fetchone()
        nxt = max(time.time() + seconds, row[0] if row else 0.0)
        conn.execute("INSERT OR REPLACE INTO rl(host, next) VALUES(?, ?)", (key, nxt))
        conn.execute("COMMIT")
    finally:
        conn.close()


# ---------------------------------------------------------------- cache

def _cache_db() -> sqlite3.Connection:
    conn = _db("cache.sqlite")
    conn.execute("CREATE TABLE IF NOT EXISTS c (k TEXT PRIMARY KEY, ts REAL, status INTEGER, body BLOB, ctype TEXT)")
    return conn


def _cache_key(method: str, url: str, body: bytes | None) -> str:
    # API keys are never part of the stored key text; they are stripped from the URL first.
    clean = strip_secrets(url)
    h = hashlib.sha256((method + " " + clean).encode() + (body or b"")).hexdigest()
    return h


def strip_secrets(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
         if k.lower() not in ("api_key", "apikey", "key", "mailto", "email")]
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q), ""))


def cache_get(k: str, ttl: float):
    conn = _cache_db()
    try:
        row = conn.execute("SELECT ts, status, body, ctype FROM c WHERE k=?", (k,)).fetchone()
    finally:
        conn.close()
    if row and (time.time() - row[0]) < ttl:
        return row[1], row[2], row[3]
    return None


def cache_put(k: str, status: int, body: bytes, ctype: str) -> None:
    conn = _cache_db()
    try:
        conn.execute("INSERT OR REPLACE INTO c(k, ts, status, body, ctype) VALUES(?,?,?,?,?)",
                     (k, time.time(), status, body, ctype))
    finally:
        conn.close()


# ---------------------------------------------------------------- HTTP

class HttpError(Exception):
    def __init__(self, status: int, url: str, body: str = ""):
        super().__init__(f"HTTP {status} for {strip_secrets(url)}: {body[:300]}")
        self.status = status
        self.url = url
        self.body = body


class NetError(Exception):
    """Network failure after retries: the caller must treat the result as UNKNOWN, never as 'not found'."""


NO_CACHE = os.environ.get("LIT_SEARCH_NO_CACHE") == "1"
DEFAULT_TTL = float(os.environ.get("LIT_SEARCH_CACHE_TTL", 7 * 24 * 3600))


def request(url: str, *, method: str = "GET", headers: dict | None = None, data: dict | list | bytes | None = None,
            ttl: float | None = None, retries: int = 7, timeout: float = 90, accept: str = "application/json",
            raw: bool = False):
    """HTTP request with shared rate limiting, retries with backoff, and a response cache.

    Returns parsed JSON (default) or raw bytes (raw=True). Raises HttpError for definitive 4xx
    (except 429), NetError when retries are exhausted.
    """
    body = None
    hdrs = {"User-Agent": user_agent(), "Accept": accept, "Accept-Encoding": "gzip"}
    if headers:
        hdrs.update(headers)
    if data is not None:
        if isinstance(data, (dict, list)):
            body = json.dumps(data).encode()
            hdrs["Content-Type"] = "application/json"
        else:
            body = data
    ttl = DEFAULT_TTL if ttl is None else ttl
    ck = _cache_key(method, url, body)
    if not NO_CACHE and ttl > 0:
        hit = cache_get(ck, ttl)
        if hit:
            status, b, ctype = hit
            return b if raw else json.loads(b.decode("utf-8"))

    last_err = None
    host = urllib.parse.urlsplit(url).netloc.lower()
    if host == "api.semanticscholar.org" and not CFG.get("S2_API_KEY"):
        retries = min(retries, 4)  # the keyless pool is shared worldwide; fail fast and say why
    for attempt in range(retries):
        acquire_slot(url)
        req = urllib.request.Request(url, data=body, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                b = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    b = gzip.decompress(b)
                ctype = resp.headers.get("Content-Type", "")
                if not NO_CACHE and ttl > 0:
                    cache_put(ck, resp.status, b, ctype)
                if raw:
                    return b
                return json.loads(b.decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                eb = e.read()
                if e.headers.get("Content-Encoding") == "gzip":
                    eb = gzip.decompress(eb)
                etext = eb.decode("utf-8", "replace")
            except Exception:
                etext = ""
            if e.code == 429 or e.code >= 500 or e.code == 408:
                ra = e.headers.get("Retry-After")
                try:
                    delay = float(ra) if ra else 0
                except ValueError:
                    delay = 0
                delay = max(delay, min(120, (2 ** attempt) * 2 + random.random() * 2))
                penalize_host(url, delay if e.code == 429 else 0)
                last_err = HttpError(e.code, url, etext)
                time.sleep(delay if e.code != 429 else 0.1)
                continue
            raise HttpError(e.code, url, etext) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last_err = e
            time.sleep(min(60, (2 ** attempt) + random.random()))
            continue
        except json.JSONDecodeError as e:
            raise HttpError(0, url, f"invalid JSON: {e}") from None
    hint = ""
    if host == "api.semanticscholar.org" and not CFG.get("S2_API_KEY") and isinstance(last_err, HttpError) \
            and last_err.status == 429:
        hint = (" — the keyless Semantic Scholar pool is exhausted; log in to Ai2 Asta (`asta auth login`, "
                "S2 is then used through the Asta gateway) or set S2_API_KEY, or use other sources")
    raise NetError(f"gave up after {retries} attempts: {strip_secrets(url)} ({last_err}){hint}")


def qs(params: dict) -> str:
    return urllib.parse.urlencode({k: v for k, v in params.items() if v is not None and v != ""}, doseq=True)


def eprint(*a):
    print(*a, file=sys.stderr, flush=True)
