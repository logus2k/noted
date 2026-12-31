"""Copy every collection of one Chroma folder into another, with new vectors from the embedding model in use.

A Chroma collection holds vectors of one size and one model, so changing the model means a new folder: ids, texts,
metadata and collection settings are copied as they are, only the vectors are new. The old folder's collections are
read, never changed. Smallest collections first; one already complete in the new folder is skipped, so the script can
be stopped and started again. Run it in the noted-rag image, from the noted folder:

    docker run -d --name noted-reembed --network noted-network \
      -v $PWD/data/vectordb:/old -v $PWD/data/vectordb-nemotron:/new \
      -v $PWD/noted-rag/scripts:/scripts:ro services-noted-rag python /scripts/reembed_chroma.py /old /new
"""
import json
import os
import sys
import time
import urllib.request

import chromadb
import numpy as np

URL = os.environ.get("EMBED_URL", "http://embeddings-server:8600").rstrip("/") + "/embed"
MODEL = "Nemotron-3-Embed-1B-BF16"
PAGE = 1024      # records read and written at a time
MAX_TEXTS = 64   # texts in one request
MAX_CHARS = 60000


def embed(texts):
    body = json.dumps({"texts": texts, "dense": True, "sparse": False, "dense_model": MODEL, "query": False}).encode()
    req = urllib.request.Request(URL, body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        out = json.load(r)
    if out.get("dense_model") != MODEL:
        raise RuntimeError(f"asked for {MODEL}, got {out.get('dense_model')}")
    v = np.asarray(out["vectors"], dtype=np.float32)
    if len(v) != len(texts):
        raise RuntimeError(f"{len(v)} vectors for {len(texts)} texts")
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def batches(order, texts):
    cur, chars = [], 0
    for i in order:
        if cur and (len(cur) >= MAX_TEXTS or chars + len(texts[i]) > MAX_CHARS):
            yield cur
            cur, chars = [], 0
        cur.append(i)
        chars += len(texts[i])
    if cur:
        yield cur


def main(old_path, new_path):
    old, new = chromadb.PersistentClient(old_path), chromadb.PersistentClient(new_path)
    cols = sorted(old.list_collections(), key=lambda c: c.count())
    for c in cols:
        n, t0 = c.count(), time.time()
        d = new.get_or_create_collection(c.name, metadata=c.metadata)
        if d.count() == n:
            print(f"{c.name} already complete ({n})", flush=True)
            continue
        have = set(d.get(include=[])["ids"])
        todo = [i for i in c.get(include=[])["ids"] if i not in have]
        for s in range(0, len(todo), PAGE):
            g = c.get(ids=todo[s:s + PAGE], include=["documents", "metadatas"])
            texts = [t or " " for t in g["documents"]]
            vecs = [None] * len(texts)
            # texts of like length together: less padding on the card
            for b in batches(sorted(range(len(texts)), key=lambda i: len(texts[i])), texts):
                for i, v in zip(b, embed([texts[i] for i in b])):
                    vecs[i] = v.tolist()
            metas = g["metadatas"]
            kw = {"metadatas": metas} if metas and all(metas) else {}
            d.upsert(ids=g["ids"], documents=g["documents"], embeddings=vecs, **kw)
            if n > 5000:
                print(f"  {c.name} {len(have) + s + len(texts)}/{n} in {time.time() - t0:.0f} s", flush=True)
        print(f"{c.name} DONE {d.count()} of {n} in {time.time() - t0:.0f} s", flush=True)
    bad = [c.name for c in cols if new.get_collection(c.name).count() != c.count()]
    print("ALL DONE" if not bad else f"INCOMPLETE: {bad}", flush=True)


main(*sys.argv[1:3])
