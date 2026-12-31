"""Runtime configuration for noted-rag.

All knobs are env-driven. Defaults match the compose mounts so a fresh
container works out of the box.
"""

from __future__ import annotations

import os
from pathlib import Path


CHROMA_DIR: Path = Path(os.environ.get("CHROMA_DIR", "/data/chroma"))
DOC_ROOT: Path = Path(os.environ.get("DOC_ROOT", "/docs"))

# Persistent source inventory (lives under DOC_ROOT so it bind-mounts with
# the noted repo and survives container rebuilds). Each entry describes one
# indexed file with its user-authored tag list.
SOURCES_JSON: Path = Path(os.environ.get(
    "RAG_SOURCES_JSON",
    str(DOC_ROOT / "data/documents/rag_sources.json"),
))

# Destination for user-uploaded markdown files. noted writes here via the
# upload endpoint; noted-rag reads via the ingest walk. Sibling of the
# existing Knowledge Base files/ folder.
UPLOAD_DIR: Path = Path(os.environ.get(
    "RAG_UPLOAD_DIR",
    str(DOC_ROOT / "data/documents/rag_sources"),
))

# Embed goes to embeddings-server's /embed route, its Nemotron-3-Embed-1B (2,048 numbers) since 2026-12-31, when
# bge-m3 was switched off there. EMBED_MODEL_NAME is sent with every request and is the only model a caller may name.
# This model reads a question and a passage differently: rag_service.embed(query=True) for a question. The vectors of
# two models cannot be mixed, so CHROMA_DIR names a folder filled by this model (scripts/reembed_chroma.py).
EMBED_URL: str = os.environ.get("EMBED_URL", "http://embeddings-server:8600")
EMBED_MODEL_NAME: str = os.environ.get("EMBED_MODEL_NAME", "Nemotron-3-Embed-1B-BF16")
# The reranker: embeddings-server's Nemotron-3.5-Rerank-1B, named in every request (that server gives another
# model to any other name). It reads 8,192 tokens a pair, so documents are scored whole.
RERANK_MODEL_NAME: str = os.environ.get("RERANK_MODEL_NAME", "Nemotron-3.5-Rerank-1B-BF16")
RERANK_URL: str = os.environ.get("RERANK_URL", "http://embeddings-server:8600")

DENSE_TOP_K: int = int(os.environ.get("DENSE_TOP_K", "20"))
FINAL_TOP_K: int = int(os.environ.get("FINAL_TOP_K", "5"))

# The reranker's best score under this is treated as noise: /search then returns no chunks, and the tool layer
# tells the LLM to decline rather than fabricate. It is on the reranker's RAW scale (about -3.4 strong, -3.8 none).
# Fitted 2026-12-29 on noted's own candidates for 55 questions a collection can answer (cv's golden questions,
# job2cool's section searches with a passage graded useful) and 80 it cannot (20 off-topic questions on 4
# collections), each through the running /search: at -3.68, 48 of the 55 are kept and 5 of the 80 let through. The floor it replaces (0.15 on
# bge-reranker's sigmoid) kept 27 and let 3 through. The score moves by up to 0.01 with the batch it is computed
# in, so the limit is not meaningful to finer than 0.02. -3.66 keeps 40 and lets 3 through; -3.70 keeps 50, 12. What gets through is junk
# passages (a two-word fragment, a row of numbers), which this reranker scores high against anything.
RERANK_MIN_SCORE: float = float(os.environ.get("RERANK_MIN_SCORE", "-3.68"))


def ensure_dirs() -> None:
    """Create only the dirs noted-rag is allowed to write to.

    DOC_ROOT (and everything under it - SOURCES_JSON, UPLOAD_DIR) is
    bind-mounted read-only so noted-rag cannot mkdir there. Those paths
    are owned by the noted side.
    """
    CHROMA_DIR.mkdir(parents=True, exist_ok=True)
