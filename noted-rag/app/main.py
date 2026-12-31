"""noted-rag FastAPI app.

Endpoints:
  GET  /health                   - liveness (no model load required)
  POST /search                   - dense + rerank retrieval
  POST /ingest                   - kicks off a background re-ingest; returns job_id
  GET  /ingest/status/{job_id}   - polls an ingest job
  GET  /collections              - current collections + counts
  GET  /index/sources            - distinct source files + chunk counts (Explorer tree root)
  DELETE /index/sources/{b64}    - drop a source's chunks from Chroma (the noted side
                                    is responsible for first updating the JSON inventory)
  GET  /index/sources/{b64}/chunks - chunks for one source (Explorer tree leaves)
  GET  /index/chunks/{b64}       - single chunk detail (click-through)
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import time
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import config, cortex, ingest
from .ingest import COLLECTION_NAME, ChunkRecord, _content_hash, _slug
from .rag_service import _extract_locator
from .rag_service import RagService

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)

rag = RagService()
_jobs: dict[str, dict] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("noted-rag starting; CHROMA_DIR=%s DOC_ROOT=%s EMBED_URL=%s",
                config.CHROMA_DIR, config.DOC_ROOT, config.EMBED_URL)
    config.ensure_dirs()

    # Probe the llama-server router for our two models. The router has
    # `load-on-startup = true` for both, so by the time we reach this
    # point the upstream models are warm — but if the router is unreachable
    # or the model names don't match the router preset, we want a loud
    # crash now rather than per-request 500s once traffic arrives. Per
    # `feedback_no_silent_degradation`, partial readiness is worse than a
    # crash loop the operator can see.
    t0 = time.perf_counter()
    try:
        probe = await asyncio.to_thread(_probe_upstream_models)
        logger.info("upstream models reachable: %s", ", ".join(probe))
    except Exception as e:
        logger.exception("upstream llama-server probe failed: %s", e)
        raise
    t_probe = time.perf_counter() - t0
    # Also warm the chroma client. Without this, the FIRST /search_multi
    # call after startup races chromadb's internal `_instances` dict with
    # any concurrent caller (e.g., a speculative + chat call landing
    # near-simultaneously), surfacing as
    # `RuntimeError: dictionary changed size during iteration`.
    await asyncio.to_thread(rag._get_client)
    t_chroma = (time.perf_counter() - t0) - t_probe
    logger.info("noted-rag warm-up done: upstream_probe=%.1fs chroma=%.1fs total=%.1fs",
                t_probe, t_chroma, time.perf_counter() - t0)

    yield
    logger.info("noted-rag shutting down")


def _probe_upstream_models() -> list[str]:
    """Check that embeddings-server answers for both jobs - the embedder (config.EMBED_URL: config.EMBED_MODEL_NAME) and
    the reranker (config.RERANK_URL). Returns what was found, for logging."""
    import httpx
    with httpx.Client(base_url=config.RERANK_URL, timeout=10.0) as c:
        r = c.get("/health")
        r.raise_for_status()
        rr = r.json()
    if rr.get("status") != "ok":
        raise RuntimeError(f"embeddings-server at {config.RERANK_URL} is not ok: {rr}")
    with httpx.Client(base_url=config.EMBED_URL, timeout=10.0) as c:
        r = c.get("/health")
        r.raise_for_status()
        em = r.json()
    if em.get("status") != "ok" or em.get("dense_model") != config.EMBED_MODEL_NAME:
        raise RuntimeError(f"embeddings-server at {config.EMBED_URL} does not serve {config.EMBED_MODEL_NAME}: {em}")
    return [f"embed={config.EMBED_URL} ({em.get('dense_model')})",
            f"rerank={config.RERANK_URL} ({config.RERANK_MODEL_NAME})"]


app = FastAPI(title="noted-rag", version="0.1.0", lifespan=lifespan)


# ── Per-request trace context (turn-id / call-source) ─────────────
# Read X-Turn-Id and X-Call-Source from incoming requests and stash in
# rag_service's contextvars so EMBED_TIMING / SEARCH_TIMING log lines
# can include them. Lets us correlate noted-side and noted-rag-side
# log entries for one chat turn.
@app.middleware("http")
async def _attach_trace_context(request, call_next):
    from .rag_service import set_trace_context
    turn_id = request.headers.get("x-turn-id") or "no-turn"
    source = request.headers.get("x-call-source") or "unknown"
    tokens = set_trace_context(turn_id, source)
    try:
        return await call_next(request)
    finally:
        from .rag_service import reset_trace_context
        reset_trace_context(tokens)


# ── Schemas ──────────────────────────────────────────────────────────

class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1)
    tags: list[str] | None = Field(default=None, description="Optional 'key:value' tag filters (AND'd)")
    top_k: int = Field(default=config.FINAL_TOP_K, ge=1, le=20)
    collection: str | None = Field(
        default=None,
        description="Per-Domain corpus collection name. Defaults to legacy noted_corpus.",
    )
    source_paths: list[str] | None = Field(
        default=None,
        description="Optional restriction to chunks whose source_path is in this list (per-document scoping).",
    )
    embed_model: str | None = Field(default=None, description="Phase 12: override embed model id. Defaults to noted-rag's configured EMBED_MODEL_NAME.")
    rerank_model: str | None = Field(default=None, description="Phase 12: override rerank model id. Defaults to noted-rag's configured RERANK_MODEL_NAME.")
    rerank_min_score: float | None = Field(
        default=None,
        description="Override the global RERANK_MIN_SCORE floor for this request, on the reranker's raw "
                    "scale (config.RERANK_MIN_SCORE says what the numbers mean); a very low value "
                    "such as -100 keeps every result.",
    )


class SearchResponse(BaseModel):
    status: str
    chunks: list[dict]


class EmbedRequest(BaseModel):
    texts: list[str] = Field(..., min_length=1, description="Strings to embed")
    embed_model: str | None = Field(default=None, description="Phase 12: override embed model id. Defaults to noted-rag's configured EMBED_MODEL_NAME.")
    query: bool = Field(default=False, description="The texts are questions, to search with; false for texts to store or compare.")


class EmbedResponse(BaseModel):
    status: str
    dim: int
    vectors: list[list[float]]


class CacheUpsertRequest(BaseModel):
    """Embed and store strings in a named ChromaDB collection. Used by
    noted-graph at GraphRAG rebuild time to cache entity-name and
    community-summary embeddings, so query time becomes a vector search
    rather than a re-embed cycle."""
    collection: str = Field(..., min_length=1)
    ids: list[str] = Field(..., min_length=1)
    texts: list[str] = Field(..., min_length=1)
    replace: bool = Field(
        default=True,
        description="If true, drop the entire collection before upserting "
                    "(use for full-rebuild flows; ensures stale ids are gone).",
    )


class CacheUpsertResponse(BaseModel):
    status: str
    collection: str
    upserted: int
    replaced: bool


class CacheSearchRequest(BaseModel):
    collection: str = Field(..., min_length=1)
    query: str = Field(..., min_length=1)
    top_k: int = Field(default=10, ge=1, le=200)


class CacheSearchByVectorRequest(BaseModel):
    collection: str = Field(..., min_length=1)
    vector: list[float] = Field(..., min_length=1)
    top_k: int = Field(default=10, ge=1, le=200)


class SearchByVectorRequest(BaseModel):
    query_text: str = Field(..., min_length=1, description="Original query text - reranker pairs it with each chunk")
    vector: list[float] = Field(..., min_length=1, description="Pre-computed query embedding (from /embed with query=true)")
    tags: list[str] | None = Field(default=None)
    top_k: int = Field(default=5, ge=1, le=20)
    collection: str | None = Field(
        default=None,
        description="Per-Domain corpus collection name. Defaults to legacy noted_corpus.",
    )
    source_paths: list[str] | None = Field(
        default=None,
        description="Optional restriction to chunks whose source_path is in this list (per-document scoping).",
    )
    rerank_model: str | None = Field(default=None, description="Phase 12: override rerank model id.")


class CacheSearchHit(BaseModel):
    id: str
    score: float
    text: str | None = None


class CacheSearchResponse(BaseModel):
    status: str
    collection: str
    hits: list[CacheSearchHit]


class CacheDropRequest(BaseModel):
    collection: str = Field(..., min_length=1)


# ── Endpoints ────────────────────────────────────────────────────────

@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "embed_url": config.EMBED_URL, "rerank_url": config.RERANK_URL,
            "cortex": cortex.URL if cortex.enabled() else None}


@app.post("/search", response_model=SearchResponse)
def search(req: SearchRequest) -> SearchResponse:
    try:
        chunks = rag.search(
            req.query, tags=req.tags, top_k=req.top_k,
            collection=req.collection, source_paths=req.source_paths,
            embed_model=req.embed_model, rerank_model=req.rerank_model,
            rerank_min_score=req.rerank_min_score,
        )
        return SearchResponse(status="ok", chunks=chunks)
    except Exception as e:
        logger.exception("search failed")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


@app.post("/cache/upsert", response_model=CacheUpsertResponse)
async def cache_upsert(req: CacheUpsertRequest) -> CacheUpsertResponse:
    """Embed + store strings in a named ChromaDB collection."""
    try:
        n, replaced = rag.cache_upsert(req.collection, req.ids, req.texts, req.replace)
        return CacheUpsertResponse(
            status="ok", collection=req.collection,
            upserted=n, replaced=replaced,
        )
    except Exception as e:
        logger.exception("cache upsert failed")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


@app.post("/cache/search", response_model=CacheSearchResponse)
def cache_search(req: CacheSearchRequest) -> CacheSearchResponse:
    """Vector-search a cached collection and return ranked hits."""
    try:
        hits = rag.cache_search(req.collection, req.query, req.top_k)
        return CacheSearchResponse(
            status="ok", collection=req.collection,
            hits=[CacheSearchHit(**h) for h in hits],
        )
    except Exception as e:
        logger.exception("cache search failed")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


@app.post("/cache/search_by_vector", response_model=CacheSearchResponse)
def cache_search_by_vector(req: CacheSearchByVectorRequest) -> CacheSearchResponse:
    """Same as /cache/search but takes a pre-computed query vector,
    skipping the embed step. Used by the parallel-retrieval tool
    so we embed once in the caller and fan out to multiple stores
    without GPU contention on this service's embed model."""
    try:
        hits = rag.cache_search_by_vector(req.collection, req.vector, req.top_k)
        return CacheSearchResponse(
            status="ok", collection=req.collection,
            hits=[CacheSearchHit(**h) for h in hits],
        )
    except Exception as e:
        logger.exception("cache search_by_vector failed")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


@app.post("/search_by_vector", response_model=SearchResponse)
def search_by_vector(req: SearchByVectorRequest) -> SearchResponse:
    """Same as /search but takes a pre-computed query vector. The
    cross-encoder reranker still needs the original query text (it
    pairs query+chunk for relevance scoring), so the request carries
    both. Used by the parallel-retrieval tool."""
    try:
        chunks = rag.search_by_vector(
            query_text=req.query_text, query_vec=req.vector,
            tags=req.tags, top_k=req.top_k,
            collection=req.collection, source_paths=req.source_paths,
            rerank_model=req.rerank_model,
        )
        return SearchResponse(status="ok", chunks=chunks)
    except Exception as e:
        logger.exception("search_by_vector failed")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


# ── Domains held in Cortex (cortex.py) ───────────────────────────────

@app.get("/passages/{pid}")
def cortex_passage(pid: str) -> dict:
    """The passage a `[markdown_chunk:<hex>]` citation names, when it is one of Cortex's; 404 otherwise (a passage of
    the graph is noted-graph's to resolve)."""
    try:
        c = cortex.passage(pid) if cortex.enabled() else None
    except cortex.CortexError as e:
        raise HTTPException(status_code=502, detail=str(e))
    if c is None:
        raise HTTPException(status_code=404, detail="no such passage in Cortex")
    return c


@app.put("/documents/{domain}/{name}")
async def cortex_put(domain: str, name: str, request: Request) -> dict:
    """A document added in noted to a Domain Cortex holds, sent there too. `{"held": false}` when Cortex has no such
    domain: the document is ChromaDB's alone."""
    data = await request.body()
    try:
        if domain not in await asyncio.to_thread(cortex.domains):
            return {"held": False}
        return {"held": True, **await asyncio.to_thread(cortex.put, domain, name, data)}
    except cortex.CortexError as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.get("/documents/jobs/{jid}")
def cortex_job(jid: str) -> dict:
    try:
        return cortex.job(jid)
    except cortex.CortexError as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.delete("/documents/{domain}/{name}")
def cortex_remove(domain: str, name: str) -> dict:
    """A document removed in noted: no longer returned from Cortex by this service (Cortex keeps its file)."""
    try:
        if domain not in cortex.domains():
            return {"held": False}
        cortex.mark_removed(domain, name)
        return {"held": True, "hidden": name}
    except cortex.CortexError as e:
        raise HTTPException(status_code=502, detail=str(e))


class SearchMultiRequest(BaseModel):
    query: str = Field(..., min_length=1)
    collections: list[str] = Field(..., min_length=1)
    tags: list[str] | None = None
    top_k: int = Field(default=config.FINAL_TOP_K, ge=1, le=50)
    merge_top_n: int | None = Field(
        default=None,
        description=(
            "How many candidates from the merged-by-distance union are "
            "passed to the reranker. Defaults to DENSE_TOP_K."
        ),
    )
    source_paths: list[str] | None = None
    vector: list[float] | None = Field(
        default=None,
        description="Optional pre-computed query vector to skip the embed step.",
    )
    embed_model: str | None = Field(default=None, description="Phase 12: override embed model id.")
    rerank_model: str | None = Field(default=None, description="Phase 12: override rerank model id.")


@app.post("/search_multi", response_model=SearchResponse)
def search_multi(req: SearchMultiRequest) -> SearchResponse:
    """Multi-collection search with single-batch rerank.

    See RagService.search_multi for the pipeline. Replaces N parallel
    /search_by_vector calls with one HTTP round trip and one reranker
    batch — eliminates GPU contention between concurrent rerank batches
    and trims the rerank work from N*DENSE_TOP_K pairs to merge_top_n
    pairs (typically DENSE_TOP_K, ~3x reduction for 4 active Domains).
    """
    try:
        chunks = rag.search_multi(
            query=req.query,
            collections=req.collections,
            tags=req.tags,
            top_k=req.top_k,
            merge_top_n=req.merge_top_n,
            source_paths=req.source_paths,
            query_vec=req.vector,
            embed_model=req.embed_model,
            rerank_model=req.rerank_model,
        )
        return SearchResponse(status="ok", chunks=chunks)
    except Exception as e:
        logger.exception("search_multi failed")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


@app.post("/cache/drop")
async def cache_drop(req: CacheDropRequest) -> dict:
    return {"status": "ok", "dropped": rag.cache_drop(req.collection)}


@app.post("/embed", response_model=EmbedResponse)
def embed(req: EmbedRequest) -> EmbedResponse:
    """Return dense embeddings for a list of strings.

    Used by noted-graph for GraphRAG's sameAs edges, community-summary
    routing, and local-mode entry-entity vector search.
    """
    try:
        vectors = rag.embed(req.texts, model=req.embed_model, query=req.query)
        dim = len(vectors[0]) if vectors else 0
        return EmbedResponse(status="ok", dim=dim, vectors=vectors)
    except Exception as e:
        logger.exception("embed failed")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


class UpsertChunk(BaseModel):
    chunk_index: int
    section_path: str
    text: str
    page_no: int | None = None
    bbox: list[float] | None = None  # [x0, y0, x1, y1] in PDF coords
    regions: list[dict] | None = None  # docling per-region locators:
    # [{"page_no": int, "bbox": [x0,y0,x1,y1]}, ...]. Lets a single
    # chunk highlight multiple rectangles (page-break wrap, body+figure).
    # Stored as a JSON string in Chroma metadata under `regions_json`.
    section_level: int | None = None


class UpsertChunksRequest(BaseModel):
    """Pre-chunked input from noted-graph (Plan B): noted-graph parses
    PDFs/DOCX/PPTX with Docling, then ships the resulting chunks here for
    embedding + ChromaDB upsert. noted-rag never sees the source file."""
    source_path: str
    tags: list[str] = Field(default_factory=list)
    last_modified: str  # ISO timestamp from caller
    format: str = "pdf"
    collection: str | None = Field(
        default=None,
        description="P3.2: per-KB corpus collection. Defaults to legacy noted_corpus.",
    )
    chunking_profile_id: str | None = Field(
        default=None,
        description="Named chunking profile (see chunking_profiles.json) "
                    "that produced these chunks. Stamped on chunk metadata "
                    "for traceability. None → catalog default profile.",
    )
    chunks: list[UpsertChunk]


class UpsertChunksResponse(BaseModel):
    status: str
    indexed: int
    skipped_unchanged: int
    deleted_stale: int


@app.post("/upsert_chunks", response_model=UpsertChunksResponse)
def upsert_chunks(req: UpsertChunksRequest) -> UpsertChunksResponse:
    """Embed + upsert pre-chunked text into noted_corpus.

    Idempotent on content_hash like /ingest, scoped to a single source_path.
    Stale chunks for the same source (present before, absent now) are deleted.
    bbox is flattened to bbox_x0..bbox_y1 because Chroma metadata is flat.

    `chunking_profile_id` is the profile that produced the incoming
    chunks (resolved upstream in noted-graph). We stamp the id plus the
    resolved bound values on each chunk's metadata for traceability;
    that way future analysis can audit exactly what chunking the chunk
    was built with even if the catalog JSON is edited later. Unknown
    id → 400.
    """
    # Validate the profile id (resolves to default if None).
    try:
        profile = ingest.resolve_chunking_profile(req.chunking_profile_id)
    except KeyError as e:
        raise HTTPException(status_code=400, detail=str(e))

    records: list[ChunkRecord] = []
    for c in req.chunks:
        text = c.text or ""
        if not text.strip():
            continue
        section = c.section_path or "root"
        meta = {
            "source_path": req.source_path,
            "section_path": section,
            "title": section.split(" > ")[-1],
            "doc_type": req.tags[0] if req.tags else "",
            "tags": ",".join(req.tags),
            "content_hash": _content_hash(text),
            "last_modified": req.last_modified,
            "format": req.format,
            # Profile that produced these chunks (resolved upstream).
            # Store resolved values alongside the id so a later catalog
            # edit doesn't retroactively change what we think produced
            # these chunks.
            "chunking_profile_id": profile["id"],
            "chunking_max_tokens": profile["max_tokens"],
            "chunking_min_tokens": profile["min_tokens"],
            "chunking_target_tokens": profile["target_tokens"],
            "chunking_overlap_tokens": profile["overlap_tokens"],
        }
        if c.page_no is not None:
            meta["page_no"] = int(c.page_no)
        if c.bbox and len(c.bbox) == 4:
            meta["bbox_x0"] = float(c.bbox[0])
            meta["bbox_y0"] = float(c.bbox[1])
            meta["bbox_x1"] = float(c.bbox[2])
            meta["bbox_y1"] = float(c.bbox[3])
        if c.regions:
            # Chroma metadata is flat (str/int/float/bool only), so the
            # regions list is JSON-encoded. Read path decodes it back.
            import json as _json
            meta["regions_json"] = _json.dumps(
                [{"page_no": int(r.get("page_no")),
                  "bbox": [float(v) for v in (r.get("bbox") or [])]}
                 for r in c.regions
                 if r.get("page_no") is not None and r.get("bbox")]
            )
        if c.section_level is not None:
            meta["section_level"] = int(c.section_level)
        # Section paths can repeat across long-section splits; suffix the
        # chunk_index so ids stay unique within a doc.
        chunk_id = f"{req.source_path}#{_slug(section)}#{c.chunk_index}"
        records.append(ChunkRecord(id=chunk_id, document=text, metadata=meta))

    if not records:
        return UpsertChunksResponse(status="ok", indexed=0, skipped_unchanged=0, deleted_stale=0)

    client = rag._get_client()
    collection = client.get_or_create_collection(
        name=req.collection or COLLECTION_NAME,
        metadata={"hnsw:space": "cosine"},
    )

    # Existing chunks for this source (only) — scope the hash diff per-doc.
    existing = collection.get(where={"source_path": req.source_path}, include=["metadatas"])
    existing_ids = set(existing.get("ids") or [])
    existing_hashes = {
        id_: (m or {}).get("content_hash", "")
        for id_, m in zip(existing.get("ids") or [], existing.get("metadatas") or [])
    }

    to_embed = [r for r in records if existing_hashes.get(r.id) != r.metadata["content_hash"]]
    skipped = len(records) - len(to_embed)

    if to_embed:
        # Sub-batch the embed so a large document (e.g. a ~1000-page PDF that
        # chunks into ~19k pieces) never sends one oversized /v1/embeddings
        # request. bge-m3 runs batch=ubatch=8192, cls-pooled with no chunked
        # prefill, so it sizes — and retains — its attention buffer to the
        # largest batch it ever sees; an unbounded call pushes that high-water
        # mark until the embedder child is OOM-killed (the exact hazard
        # /upsert_records guards against). Bound each call by BOTH a token
        # budget and a count cap. ~4 chars/token is a rough but safe estimate.
        _EMBED_COUNT_CAP = 64
        _EMBED_TOKEN_BUDGET = 4000

        def _embed_batches(recs):
            cur: list = []
            cur_tok = 0
            for r in recs:
                est = max(1, len(r.document) // 4)
                if cur and (cur_tok + est > _EMBED_TOKEN_BUDGET
                            or len(cur) >= _EMBED_COUNT_CAP):
                    yield cur
                    cur, cur_tok = [], 0
                cur.append(r)
                cur_tok += est
            if cur:
                yield cur

        for batch in _embed_batches(to_embed):
            embeddings = rag.embed([r.document for r in batch])
            collection.upsert(
                ids=[r.id for r in batch],
                documents=[r.document for r in batch],
                embeddings=embeddings,
                metadatas=[r.metadata for r in batch],
            )

    produced_ids = {r.id for r in records}
    stale_ids = list(existing_ids - produced_ids)
    if stale_ids:
        collection.delete(ids=stale_ids)

    logger.info(
        "upsert_chunks: source=%s indexed=%d skipped=%d deleted=%d",
        req.source_path, len(to_embed), skipped, len(stale_ids),
    )
    return UpsertChunksResponse(
        status="ok",
        indexed=len(to_embed),
        skipped_unchanged=skipped,
        deleted_stale=len(stale_ids),
    )


class UpsertRecord(BaseModel):
    id: str = Field(..., min_length=1)
    text: str
    metadata: dict = Field(default_factory=dict)


class UpsertRecordsRequest(BaseModel):
    """Bulk vector upsert for pre-structured corpora (e.g. the candidate-CV
    ingest). Unlike /upsert_chunks — which is scoped to ONE source_path and
    re-derives a FIXED metadata schema for re-chunkable documents — this
    embeds an arbitrary batch of (id, text, metadata) records in one shot and
    stamps the caller's OWN flat metadata verbatim, so structured fields
    (e.g. Primary Keyword, English Level, Experience Years) survive into
    Chroma for later `where` pre-filtering. Idempotent on id; `skip_existing`
    makes a crashed run cheaply resumable — already-present ids are neither
    re-embedded nor re-written."""
    collection: str = Field(..., min_length=1)
    records: list[UpsertRecord]
    embed_batch: int = Field(default=64, ge=1, le=512,
        description="Hard cap on records per /v1/embeddings call (count).")
    embed_token_budget: int = Field(default=4000, ge=256, le=7000,
        description="Soft cap on estimated tokens per /v1/embeddings call. "
                    "The embedder (bge-m3) runs with batch=ubatch=8192 and "
                    "cls pooling (no chunked prefill), so it sizes — and "
                    "RETAINS — its attention buffer to the largest batch it "
                    "ever sees. An oversized request (e.g. 128 long CVs at "
                    "once) pushed that high-water mark to ~84GB and got the "
                    "child OOM-killed. Batching by token budget keeps every "
                    "embed call well under the 8192 window so memory stays "
                    "bounded (~1GB).")
    skip_existing: bool = True


class UpsertRecordsResponse(BaseModel):
    status: str
    collection: str
    indexed: int
    skipped_existing: int
    empty: int
    # Read-back acknowledgement: how many of `indexed` were confirmed present in
    # ChromaDB by a get(ids=...) AFTER the upsert, before this response is sent.
    # Under normal operation verified == indexed; a shortfall means a write did
    # not persist and the caller should treat the batch as failed.
    verified: int


def _clean_meta(meta: dict) -> dict:
    """Chroma metadata must be flat scalars (str/int/float/bool), non-null.
    Drop None and empty strings, coerce anything exotic to str so one stray
    nested value can't 500 the whole batch. Chroma rejects an empty metadata
    dict, so guarantee at least one key."""
    out: dict = {}
    for k, v in (meta or {}).items():
        if v is None:
            continue
        if isinstance(v, bool) or isinstance(v, (int, float)):
            out[str(k)] = v
        elif isinstance(v, str):
            if v != "":
                out[str(k)] = v
        else:
            out[str(k)] = str(v)
    if not out:
        out["_empty_meta"] = True
    return out


@app.post("/upsert_records", response_model=UpsertRecordsResponse)
def upsert_records(req: UpsertRecordsRequest) -> UpsertRecordsResponse:
    """Embed + upsert a batch of (id, text, metadata) records into `collection`.
    Embeds in slices of `embed_batch` to keep the llama-server request bounded.
    See UpsertRecordsRequest for why this exists alongside /upsert_chunks."""
    client = rag._get_client()
    collection = client.get_or_create_collection(
        name=req.collection,
        metadata={"hnsw:space": "cosine"},
    )

    # De-dup ids within the request (last wins) and drop empty text.
    seen: dict = {}
    empty = 0
    for r in req.records:
        if not (r.text or "").strip():
            empty += 1
            continue
        seen[r.id] = r
    records = list(seen.values())

    skipped = 0
    if req.skip_existing and records:
        ids = [r.id for r in records]
        existing_ids: set = set()
        for s in range(0, len(ids), 512):
            got = collection.get(ids=ids[s:s + 512])
            existing_ids.update(got.get("ids") or [])
        if existing_ids:
            before = len(records)
            records = [r for r in records if r.id not in existing_ids]
            skipped = before - len(records)

    # Sub-batch by BOTH a token budget and a count cap so the embedder never
    # receives an oversized physical batch (see embed_token_budget docs). ~4
    # chars/token is a rough but safe estimate for English CVs.
    def _sub_batches(recs):
        cur: list = []
        cur_tok = 0
        for r in recs:
            est = max(1, len(r.text) // 4)
            if cur and (cur_tok + est > req.embed_token_budget
                        or len(cur) >= req.embed_batch):
                yield cur
                cur, cur_tok = [], 0
            cur.append(r)
            cur_tok += est
        if cur:
            yield cur

    indexed = 0
    verified = 0
    for batch in _sub_batches(records):
        embeddings = rag.embed([r.text for r in batch])
        ids_b = [r.id for r in batch]
        collection.upsert(
            ids=ids_b,
            documents=[r.text for r in batch],
            embeddings=embeddings,
            metadatas=[_clean_meta(r.metadata) for r in batch],
        )
        indexed += len(batch)
        # Read-back: confirm the just-written ids are actually queryable before
        # we count them as acknowledged. ids only (no docs/embeddings) so it's a
        # cheap presence check.
        got = collection.get(ids=ids_b, include=[])
        present = set(got.get("ids") or [])
        verified += sum(1 for i in ids_b if i in present)

    status = "ok" if verified == indexed else "partial"
    logger.info(
        "upsert_records: collection=%s indexed=%d verified=%d skipped_existing=%d empty=%d status=%s",
        req.collection, indexed, verified, skipped, empty, status,
    )
    return UpsertRecordsResponse(
        status=status, collection=req.collection,
        indexed=indexed, skipped_existing=skipped, empty=empty, verified=verified,
    )


class ListRecordsRequest(BaseModel):
    """Browse/lookup raw records of a collection (no embedding). Powers
    list/detail UIs over a corpus — e.g. job2cool's Candidates browser over
    `jobs_candidates__corpus`. Either page through with limit/offset (+ an
    optional metadata `where` filter) or fetch specific `ids`."""
    collection: str = Field(..., min_length=1)
    ids: list[str] | None = None
    where: dict | None = None
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)
    include_text: bool = True


@app.post("/list_records")
def list_records(req: ListRecordsRequest) -> dict:
    """Return records (id + metadata [+ document]) plus a `total` count for
    pagination. `ids` short-circuits to a direct lookup; otherwise paginate
    with limit/offset over the (optionally where-filtered) collection."""
    client = rag._get_client()
    try:
        col = client.get_collection(req.collection)
    except Exception:
        return {"collection": req.collection, "total": 0, "records": []}

    include = ["metadatas"] + (["documents"] if req.include_text else [])
    if req.ids:
        got = col.get(ids=req.ids, include=include)
        total = len(got.get("ids") or [])
    else:
        if req.where:
            # Exact filtered total (ids only — no docs/embeddings fetched).
            total = len(col.get(where=req.where, include=[]).get("ids") or [])
            got = col.get(where=req.where, limit=req.limit, offset=req.offset,
                          include=include)
        else:
            total = col.count()
            got = col.get(limit=req.limit, offset=req.offset, include=include)

    ids = got.get("ids") or []
    metas = got.get("metadatas") or []
    docs = got.get("documents") or []
    records = []
    for i, _id in enumerate(ids):
        rec = {"id": _id, "metadata": metas[i] if i < len(metas) else {}}
        if req.include_text:
            rec["text"] = docs[i] if i < len(docs) else ""
        records.append(rec)
    return {"collection": req.collection, "total": total, "records": records}


@app.post("/ingest")
async def trigger_ingest(
    background_tasks: BackgroundTasks,
    collection: str | None = None,
    chunking_profile: str | None = None,
    source_path: str | None = None,
) -> dict:
    """Trigger a corpus re-ingest (P3.2: `collection` query param targets
    per-KB corpora; defaults to legacy noted_corpus).

    `chunking_profile` sets the run-level default profile applied to
    sources that don't have a per-source profile recorded in the
    inventory. None → falls back to chunking_profiles.json's
    default_profile.

    `source_path` (optional) scopes the run to a single inventory entry
    so uploading one file doesn't re-walk every other entry into the
    target collection. The cleanup pass is scoped to the same source
    so unrelated chunks already in the collection are left alone.
    None → walk the entire inventory (legacy bulk-rebuild behaviour)."""
    # Validate the profile up front so the caller gets a 400 instead of
    # silently falling back (validation lives in ingest.resolve...).
    if chunking_profile:
        try:
            ingest.resolve_chunking_profile(chunking_profile)
        except KeyError as e:
            raise HTTPException(status_code=400, detail=str(e))
    job_id = uuid.uuid4().hex[:8]
    _jobs[job_id] = {
        "status": "running",
        "collection": collection or COLLECTION_NAME,
        "chunking_profile": chunking_profile,
        "source_path": source_path,
    }

    def _run() -> None:
        try:
            result = ingest.run_ingest(
                rag, collection=collection,
                chunking_profile_id=chunking_profile,
                source_path=source_path,
            )
            _jobs[job_id] = {
                "status": "done",
                "collection": collection or COLLECTION_NAME,
                "chunking_profile": chunking_profile,
                "source_path": source_path,
                **result,
            }
            logger.info("ingest %s done: %s", job_id, result)
        except Exception as e:
            logger.exception("ingest %s failed", job_id)
            _jobs[job_id] = {"status": "error", "error": f"{type(e).__name__}: {e}"}

    background_tasks.add_task(_run)
    return {
        "job_id": job_id,
        "status": "running",
        "collection": collection or COLLECTION_NAME,
        "chunking_profile": chunking_profile,
        "source_path": source_path,
    }


@app.get("/chunking-profiles")
async def list_chunking_profiles() -> dict:
    """Return the catalog of named chunking profiles, plus the id of
    the default. Used by the noted backend's proxy endpoint and
    ultimately by the document-import dropdown in the frontend."""
    cfg = ingest.load_chunking_profiles()
    return {
        "default_profile": cfg["default_profile"],
        "profiles": cfg["profiles_list"],
    }


@app.get("/ingest/status/{job_id}")
async def ingest_status(job_id: str) -> dict:
    if job_id not in _jobs:
        raise HTTPException(status_code=404, detail="job not found")
    return _jobs[job_id]


@app.get("/collections")
async def collections() -> dict:
    try:
        return {"collections": rag.list_collections()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


# ── Explorer tree endpoints ──────────────────────────────────────────
# Feed the Assistant/Embeddings node. Source paths and chunk ids can
# contain '/' and '#' which FastAPI path params don't accept directly;
# we base64-urlsafe encode them for /sources/{b64}/... and /chunks/{b64}.

def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode("utf-8")).decode("ascii").rstrip("=")


def _b64_decode(s: str) -> str:
    padded = s + "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")


def _get_corpus_collection(name: str | None = None):
    """Return a corpus ChromaDB collection, or None if it doesn't exist.

    P3.2: takes an optional `name` so per-KB callers can target their
    own collection (e.g. `<kb_id>__corpus`). Default is `COLLECTION_NAME`
    (legacy `noted_corpus`) for backward compat with non-KB-aware callers.
    """
    client = rag._get_client()
    try:
        return client.get_collection(name or COLLECTION_NAME)
    except Exception:
        return None


@app.delete("/index/sources/{source_b64}")
async def delete_source(source_b64: str, collection: str | None = None) -> dict:
    """Drop every chunk for a source from a Chroma collection (P3.2:
    `collection` query param targets per-KB collections; default is
    legacy `noted_corpus`).

    noted-rag's view of the source list is read-only (DOC_ROOT is mounted
    ro), so this endpoint only handles the Chroma-side cleanup. The noted
    side must remove the entry from `rag_sources.json` BEFORE calling
    here (otherwise the next `/ingest` will re-create the chunks)."""
    try:
        source_path = _b64_decode(source_b64)
    except Exception:
        raise HTTPException(status_code=400, detail="invalid source id (bad base64)")
    deleted_chunks = ingest.delete_source_chunks(rag, source_path, collection=collection)
    return {
        "source_path": source_path,
        "deleted_chunks": deleted_chunks,
        "collection": collection or COLLECTION_NAME,
    }


@app.get("/index/sources")
async def index_sources(collection: str | None = None) -> dict:
    """Distinct source files in the corpus with chunk counts.

    Feeds the 'Embeddings' tree root. Each entry's `id` is the opaque
    token the client passes back to /index/sources/{id}/chunks.

    P3.2: `collection` query param targets per-KB corpora; default is
    legacy `noted_corpus`.
    """
    coll = _get_corpus_collection(collection)
    if coll is None or coll.count() == 0:
        return {"total_chunks": 0, "sources": []}

    all_meta = coll.get(include=["metadatas"])
    metas = all_meta.get("metadatas") or []

    # All chunks for a source share the same tag set; a single chunk's
    # value is representative. We surface both `tags` (list) and the
    # legacy `doc_type` (first tag) so older callers keep working.
    bucket: dict[str, dict] = defaultdict(lambda: {
        "count": 0, "last_modified_utc": "", "tags": [], "doc_type": "",
    })
    for meta in metas:
        if not meta:
            continue
        sp = meta.get("source_path") or ""
        if not sp:
            continue
        entry = bucket[sp]
        entry["count"] += 1
        lm = meta.get("last_modified") or ""
        if lm > entry["last_modified_utc"]:
            entry["last_modified_utc"] = lm
        if not entry["tags"]:
            tags_csv = meta.get("tags") or ""
            entry["tags"] = [t for t in tags_csv.split(",") if t]
            if not entry["tags"] and meta.get("doc_type"):
                entry["tags"] = [meta["doc_type"]]
        if not entry["doc_type"]:
            entry["doc_type"] = meta.get("doc_type") or (entry["tags"][0] if entry["tags"] else "")

    sources = [
        {
            "id": _b64(sp),
            "source_path": sp,
            "name": os.path.basename(sp) or sp,
            "chunk_count": info["count"],
            "tags": info["tags"],
            "doc_type": info["doc_type"],
            "last_modified_utc": info["last_modified_utc"],
        }
        for sp, info in bucket.items()
    ]
    # Alphabetical by basename (then full path to disambiguate collisions)
    sources.sort(key=lambda s: (s["name"].lower(), s["source_path"]))
    return {"total_chunks": coll.count(), "sources": sources}


@app.get("/index/format_breakdown")
async def index_format_breakdown(collection: str | None = None) -> dict:
    """Per-format chunk counts for the corpus collection (P3.2:
    `collection` query param targets per-KB corpora).

    Powers the KB Monitor's "by format" chips. Chunks ingested through
    the legacy `/ingest` markdown path do NOT carry a `format` metadata
    field (it predates the field); they're bucketed under `md`. Chunks
    written by `/upsert_chunks` (PDF / DOCX / PPTX via noted-graph) carry
    an explicit `format`. The `total` field matches the collection count
    so the UI can verify it sums correctly.
    """
    coll = _get_corpus_collection(collection)
    if coll is None:
        return {"total": 0, "by_format": {}}
    total = coll.count()
    if total == 0:
        return {"total": 0, "by_format": {}}
    all_meta = coll.get(include=["metadatas"])
    counts: dict[str, int] = defaultdict(int)
    for meta in all_meta.get("metadatas") or []:
        fmt = (meta or {}).get("format") or "md"
        counts[fmt] += 1
    return {"total": total, "by_format": dict(counts)}


@app.get("/index/sources/{source_b64}/chunks")
async def index_source_chunks(source_b64: str, collection: str | None = None) -> dict:
    """Chunks belonging to one source, sorted by section_path.

    Today's ingest does not stamp an ordinal per chunk, so the ordering
    approximates document structure via lexical sort of `section_path`.
    Re-ingest with an `ord` field can be added later without breaking
    this response shape.
    """
    try:
        source_path = _b64_decode(source_b64)
    except Exception:
        raise HTTPException(status_code=400, detail="invalid source id (bad base64)")

    coll = _get_corpus_collection(collection)
    if coll is None:
        raise HTTPException(status_code=503, detail="index not available")

    got = coll.get(
        where={"source_path": source_path},
        include=["metadatas"],
    )
    ids = got.get("ids") or []
    metas = got.get("metadatas") or []
    if not ids:
        raise HTTPException(status_code=404, detail=f"no chunks for source {source_path!r}")

    chunks = []
    for chunk_id, meta in zip(ids, metas):
        meta = meta or {}
        tags_csv = meta.get("tags") or ""
        tags = [t for t in tags_csv.split(",") if t]
        if not tags and meta.get("doc_type"):
            tags = [meta["doc_type"]]
        chunks.append({
            "id": _b64(chunk_id),
            "chunk_id": chunk_id,
            "section_path": meta.get("section_path") or "",
            "title": meta.get("title") or "",
            "tags": tags,
            "doc_type": meta.get("doc_type") or (tags[0] if tags else ""),
            "last_modified_utc": meta.get("last_modified") or "",
            **_extract_locator(meta),
        })
    chunks.sort(key=lambda c: c["section_path"].lower())
    return {
        "source_path": source_path,
        "chunk_count": len(chunks),
        "chunks": chunks,
    }


@app.get("/index/chunks/{chunk_b64}")
async def index_chunk(chunk_b64: str, collection: str | None = None) -> dict:
    """Full text + metadata for a single chunk (click-through from the tree)."""
    try:
        chunk_id = _b64_decode(chunk_b64)
    except Exception:
        raise HTTPException(status_code=400, detail="invalid chunk id (bad base64)")

    coll = _get_corpus_collection(collection)
    if coll is None:
        raise HTTPException(status_code=503, detail="index not available")

    got = coll.get(ids=[chunk_id], include=["documents", "metadatas"])
    if not got.get("ids"):
        raise HTTPException(status_code=404, detail="chunk not found")

    docs = got.get("documents") or [""]
    metas = got.get("metadatas") or [{}]
    text = docs[0] or ""
    meta = metas[0] or {}
    tags_csv = meta.get("tags") or ""
    tags = [t for t in tags_csv.split(",") if t]
    if not tags and meta.get("doc_type"):
        tags = [meta["doc_type"]]
    return {
        "id": _b64(chunk_id),
        "chunk_id": chunk_id,
        "source_path": meta.get("source_path") or "",
        "section_path": meta.get("section_path") or "",
        "title": meta.get("title") or "",
        "tags": tags,
        "doc_type": meta.get("doc_type") or (tags[0] if tags else ""),
        # Approximate token count; cheap enough at read time that we do
        # not need to persist it in the ingest metadata.
        "token_count": len(text) // 4,
        "text": text,
        "last_modified_utc": meta.get("last_modified") or "",
        **_extract_locator(meta),
    }
