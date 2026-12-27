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

# Embed goes to embeddings-server (bge-m3 dense, CLS pooled, its /embed route) since 2026-12-27: the Q8 GGUF copy of
# bge-m3 left llama-vision's preset that day (the same model was on the card twice). EMBED_MODEL_NAME is the only
# model a caller may name.
EMBED_URL: str = os.environ.get("EMBED_URL", "http://embeddings-server:8600")
EMBED_MODEL_NAME: str = os.environ.get("EMBED_MODEL_NAME", "bge-m3")
RERANK_MODEL_NAME: str = os.environ.get("RERANK_MODEL_NAME", "bge-reranker")

# Rerank goes to embeddings-server (bge-reranker-v2-m3, same raw-logit /v1/rerank contract): the reranker left
# llama-vision's preset on 2026-07-15. That server cuts each query+document pair at RERANK_MAX_TOKENS (its
# RERANK_MAX_LENGTH, 512) where llama-vision took 8192, so a longer document is scored as overlapping windows of
# that size (best window wins), counted with the reranker's own tokenizer. Measured on 26 real long chunks queried
# with a sentence from their end: cut at 512, 7 fell under RERANK_MIN_SCORE; windowed, none did.
RERANK_URL: str = os.environ.get("RERANK_URL", "http://embeddings-server:8600")
RERANK_MAX_TOKENS: int = int(os.environ.get("RERANK_MAX_TOKENS", "512"))
RERANK_TOKENIZER: str = os.environ.get("RERANK_TOKENIZER", "/models/bge-reranker-v2-m3/tokenizer.json")

DENSE_TOP_K: int = int(os.environ.get("DENSE_TOP_K", "20"))
FINAL_TOP_K: int = int(os.environ.get("FINAL_TOP_K", "5"))

# Cross-encoder reranker scores below this are treated as noise. If the top
# hit for a query is under this, /search returns no chunks - the tool layer
# then tells the LLM to decline rather than fabricate. Tune if recall suffers.
RERANK_MIN_SCORE: float = float(os.environ.get("RERANK_MIN_SCORE", "0.15"))


def ensure_dirs() -> None:
    """Create only the dirs noted-rag is allowed to write to.

    DOC_ROOT (and everything under it - SOURCES_JSON, UPLOAD_DIR) is
    bind-mounted read-only so noted-rag cannot mkdir there. Those paths
    are owned by the noted side.
    """
    CHROMA_DIR.mkdir(parents=True, exist_ok=True)
