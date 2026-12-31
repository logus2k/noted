"""The Domains whose documents live in Cortex, searched there (2026-12-31).

Every reader of noted-rag (noted, kb-service, the WhatsApp runner, bulario's page) asks for collections named
`<domain>__corpus`. When Cortex holds a domain of that name, the passages come from Cortex's search, in the same shape
as ChromaDB's; every other collection is searched in ChromaDB as before. The rows of both carry the same reranker's raw
score, so they are merged by it.

A passage from Cortex has the id `markdown_chunk:<hex>`, which is also its citation; its file is named alone (as in
ChromaDB: `eu_ai_act.pdf`) and lies in the folder CORTEX_FOLDER of the domain.

The credential is a machine client issued in Cortex (CORTEX_CLIENT_ID, CORTEX_CLIENT_SECRET), held to named domains.
Without it nothing here is used. A domain Cortex holds and cannot answer for raises: never an older copy in silence.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time

import httpx

from . import config

logger = logging.getLogger(__name__)

URL = os.environ.get("CORTEX_URL", "https://logus2k.com/cortex").rstrip("/")
CLIENT_ID = os.environ.get("CORTEX_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("CORTEX_CLIENT_SECRET", "")
FOLDER = os.environ.get("CORTEX_FOLDER", "documents")
SUFFIX = "__corpus"
# Documents added in noted are sent on to Cortex only with CORTEX_WRITES=true. Set it only while noted's public address
# asks for the administrator's sign-in for changes (noted/backend/app/access.py), or a stranger could write into Cortex.
WRITES = os.environ.get("CORTEX_WRITES", "false").strip().lower() == "true"
MAX_TOP_K = 20            # what Cortex's search returns at most
DOMAINS_FOR = 300.0       # seconds the list of domains is kept

_http = httpx.Client(timeout=httpx.Timeout(60.0, connect=5.0))
_lock = threading.Lock()
_token = {"value": "", "until": 0.0}
_domains: dict = {"ids": frozenset(), "until": 0.0}


class CortexError(RuntimeError):
    pass


def enabled() -> bool:
    return bool(CLIENT_ID and CLIENT_SECRET)


def _bearer(fresh: bool = False) -> dict:
    with _lock:
        if fresh or not _token["value"] or time.time() >= _token["until"]:
            r = _http.post(f"{URL}/oauth/token", data={
                "grant_type": "client_credentials", "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET, "scope": "kb:read kb:write"})
            if r.status_code != 200:
                raise CortexError(f"Cortex refused the credential ({r.status_code})")
            j = r.json()
            _token["value"] = j["access_token"]
            _token["until"] = time.time() + max(int(j.get("expires_in") or 0) - 60, 30)
        return {"Authorization": "Bearer " + _token["value"]}


def _call(method: str, path: str, **kw) -> httpx.Response:
    try:
        r = _http.request(method, URL + path, headers=_bearer(), **kw)
        if r.status_code == 401:              # the token ended early (Cortex restarted): once more with a new one
            r = _http.request(method, URL + path, headers=_bearer(fresh=True), **kw)
        return r
    except httpx.HTTPError as e:
        raise CortexError(f"Cortex not reached: {type(e).__name__}: {e}") from e


def domains() -> frozenset:
    """The domains the credential reads in Cortex. When Cortex does not answer, the last list known; with none, raises."""
    if not enabled():
        return frozenset()
    if time.time() < _domains["until"]:
        return _domains["ids"]
    try:
        r = _call("GET", "/api/v1/domains")
        if r.status_code != 200:
            raise CortexError(f"Cortex refused the list of domains ({r.status_code})")
        _domains["ids"] = frozenset(d["id"] for d in r.json().get("domains") or [])
        _domains["until"] = time.time() + DOMAINS_FOR
    except CortexError:
        if not _domains["ids"]:
            raise
        logger.warning("the list of Cortex's domains could not be read again: the last one is used")
    return _domains["ids"]


def domain_of(collection: str | None) -> str | None:
    """The Cortex domain a collection's passages are searched in, None when they are ChromaDB's."""
    if not collection or not collection.endswith(SUFFIX):
        return None
    d = collection[:-len(SUFFIX)]
    return d if d in domains() else None


# ── Documents removed in noted ───────────────────────────────────────
# Cortex's integration API has no removal, so a document removed in noted is left out of what is returned here, until
# it is added again. One file beside ChromaDB: {domain: [file name, ...]}.

def _removed_file():
    return config.CHROMA_DIR / "cortex_removed.json"


def removed(domain: str) -> set:
    try:
        return set(json.loads(_removed_file().read_text(encoding="utf-8")).get(domain) or [])
    except FileNotFoundError:
        return set()


def mark_removed(domain: str, name: str, gone: bool = True) -> None:
    with _lock:
        try:
            all_ = json.loads(_removed_file().read_text(encoding="utf-8"))
        except FileNotFoundError:
            all_ = {}
        names = set(all_.get(domain) or [])
        (names.add if gone else names.discard)(name)
        all_[domain] = sorted(names)
        tmp = _removed_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(all_, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(_removed_file())


# ── Passages ─────────────────────────────────────────────────────────

def _name(document: str) -> str:
    return (document or "").rsplit("/", 1)[-1]


def _regions(items) -> list:
    return [{"page_no": x.get("page"), "bbox": x.get("bbox")} for x in items or [] if x.get("bbox")]


def _row(p: dict) -> dict:
    regions = _regions(p.get("regions"))
    first = regions[0] if regions else {}
    section = p.get("section") or ""
    return {
        "id": "markdown_chunk:" + (p.get("id") or ""),
        "source_path": _name(p.get("document")),
        "section_path": section,
        "title": section.split(" > ")[-1],
        "doc_type": p.get("domain") or "",
        "score": float(p["score"]) if p.get("score") is not None else 0.0,
        "text": p.get("text") or "",
        "kb_id": p.get("domain") or "",
        "page_no": first.get("page_no") or p.get("page"),
        "bbox": first.get("bbox"),
        "regions": regions or None,
    }


def _ask(query: str, ids: list[str], top_k: int, document: str = "") -> list[dict] | None:
    """One search; None when `document` is not in the domain, or is too long to be searched on its own."""
    body: dict = {"query": query, "domains": ids, "top_k": min(top_k, MAX_TOP_K)}
    if document:
        body["documents"] = [{"domain": ids[0], "path": f"{FOLDER}/{document}"}]
    r = _call("POST", "/api/v1/search", json=body)
    if document and r.status_code in (400, 404):
        return None
    if r.status_code != 200:
        raise CortexError(f"Cortex refused the search ({r.status_code}): {r.text[:200]}")
    return [_row(p) for p in r.json().get("passages") or []]


def _whole(rows: list[dict]) -> list[dict]:
    """The rows without those whose words another row of the same document holds entire. Cortex keeps a section both
    whole and in pieces, and a piece read alone can say the opposite of the section: the list of cases in which the AI
    Act ALLOWS biometric identification comes headed "Prohibited AI practices" (a noted answer listed them as
    prohibited, 2026-12-31). The whole one takes the best place either had."""
    def words(c: dict) -> str:
        lines = c["text"].split("\n")
        while len(lines) > 1 and (" > " in lines[0] or not lines[0].strip()):   # its place in the document, not its text
            lines.pop(0)
        said = []
        for line in lines:
            w = line.split()
            if len(w) > 1 and (w[0] in ("-", "*") or (w[0].endswith(".") and w[0][:-1].isdigit())):
                w = w[1:]                            # a list's mark: the pieces carry "-" where the section has "2."
            said += w
        return " ".join(said)
    text = [words(c) for c in rows]
    inside: dict[int, int] = {}
    for i, c in enumerate(rows):
        for j, d in enumerate(rows):
            if i != j and j not in inside and c["kb_id"] == d["kb_id"] and c["source_path"] == d["source_path"] \
                    and text[i] in text[j]:
                inside[i] = j
                break
    out = []
    for i, c in enumerate(rows):
        if i not in inside:
            out.append({**c, "score": max([c["score"]] + [rows[k]["score"] for k, j in inside.items() if j == i])})
    return out


def search(query: str, ids: list[str], top_k: int, source_paths: list[str] | None = None) -> list[dict]:
    """The best passages of those domains together, best first; with `source_paths`, of those files only."""
    gone = {d: removed(d) for d in ids}
    out: list[dict] = []
    if source_paths:
        for d in ids:
            for name in dict.fromkeys(_name(s) for s in source_paths):
                if name in gone[d]:
                    continue
                rows = _ask(query, [d], MAX_TOP_K, name)
                if rows is None:       # not there, or over the 1,500 passages Cortex ranks: what the domain's own search finds
                    rows = [c for c in _ask(query, [d], MAX_TOP_K) or [] if c["source_path"] == name]
                out += rows
    else:
        out = _ask(query, ids, MAX_TOP_K) or []      # all it gives: a section often comes after its own pieces
        if len(ids) > 1 and out:
            # A search over many domains brings few passages of each, often a section's pieces without the section
            # itself; one more in the best one's domain brings it (0.5 s, measured 2026-12-31).
            have = {c["id"] for c in out}
            lead = max(out, key=lambda c: c["score"])["kb_id"]
            out += [c for c in _ask(query, [lead], MAX_TOP_K) or [] if c["id"] not in have]
        out = [c for c in out if c["source_path"] not in gone.get(c["kb_id"], ())]
    out = _whole(out)
    out.sort(key=lambda c: c["score"], reverse=True)
    return out[:top_k]


def passage(pid: str) -> dict | None:
    """One passage by the id a citation carries, None when Cortex has none (or its document was removed in noted)."""
    r = _call("GET", f"/api/v1/passages/{pid.removeprefix('markdown_chunk:')}")
    if r.status_code in (400, 404):
        return None
    if r.status_code != 200:
        raise CortexError(f"Cortex refused the passage ({r.status_code})")
    c = _row(r.json())
    return None if c["source_path"] in removed(c["kb_id"]) else c


def put(domain: str, name: str, data: bytes) -> dict:
    """Send a document's file; Cortex ingests it in the background and answers with a job."""
    if not WRITES:
        raise CortexError("documents are not sent on to Cortex (CORTEX_WRITES is off): add this one in Cortex's page")
    r = _call("PUT", "/api/v1/documents", params={"domain": domain, "path": f"{FOLDER}/{name}", "curate": "false"},
              content=data)
    if r.status_code != 202:
        raise CortexError(f"Cortex did not take the document ({r.status_code}): {r.text[:200]}")
    mark_removed(domain, name, gone=False)
    return r.json()


def job(jid: str) -> dict:
    r = _call("GET", f"/api/v1/documents/jobs/{jid}")
    if r.status_code != 200:
        raise CortexError(f"Cortex has no such job ({r.status_code})")
    return r.json()
