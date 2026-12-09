"""
Sync Cube schema to OGX vector store.

Merge: each cube has a fingerprint chunk stored in OGX.
If the cube data hash matches → skip. If changed → re-upsert all chunks.
Cubes removed from Cube.js are deleted from OGX.
No state files. Run any time; idempotent.

Usage:
    python ogx_sync.py

Reads from .private.env:
    CUBE_URL, CUBE_API_KEY
    OGX_URL, VECTOR_STORE_ID, OGX_API_KEY
    EMBEDDING_MODEL  (default: litellm/titan-embed-v2)
    EMBEDDING_DIM    (default: 1024)
"""

import hashlib
import json
import os
import sys
import time

import jwt
import requests
from dotenv import load_dotenv

load_dotenv(".private.env")

CUBE_URL       = os.environ["CUBE_URL"].rstrip("/")
CUBE_API_KEY   = os.environ.get("CUBE_API_KEY", "")
OGX_URL        = os.environ["OGX_URL"].rstrip("/")
STORE_ID       = os.environ["VECTOR_STORE_ID"]
OGX_API_KEY    = os.environ.get("OGX_API_KEY", "")
EMBED_MODEL    = os.environ.get("EMBEDDING_MODEL", "litellm/titan-embed-v2")
EMBED_DIM      = int(os.environ.get("EMBEDDING_DIM", "1024"))
EMBED_BATCH    = 32

# ── HTTP ──────────────────────────────────────────────────────────────────────

def _ogx(method: str, path: str, **kwargs):
    headers = {"Content-Type": "application/json"}
    if OGX_API_KEY:
        headers["Authorization"] = f"Bearer {OGX_API_KEY}"
    r = requests.request(method, f"{OGX_URL}/v1{path}", headers=headers, timeout=120, **kwargs)
    r.raise_for_status()
    return r.json() if r.content else {}


def embed(texts: list[str]) -> list[list[float]]:
    data = _ogx("POST", "/embeddings", json={"model": EMBED_MODEL, "input": texts})
    return [item["embedding"] for item in data["data"]]


def search(query: str, k: int = 5) -> list[dict]:
    return _ogx("POST", "/vector-io/query", json={
        "vector_store_id": STORE_ID,
        "query": query,
        "params": {"max_chunks": k},
    }).get("chunks", [])


INSERT_BATCH = 20

def insert(chunks: list[dict]):
    for i in range(0, len(chunks), INSERT_BATCH):
        _ogx("POST", "/vector-io/insert", json={"vector_store_id": STORE_ID, "chunks": chunks[i:i + INSERT_BATCH]})


def delete_document(document_id: str):
    _ogx("DELETE", f"/vector_stores/{STORE_ID}/files/{document_id}")


# ── Cube API ──────────────────────────────────────────────────────────────────

def _cube_token() -> str:
    return jwt.encode({"exp": int(time.time()) + 86400}, CUBE_API_KEY, algorithm="HS256")


def fetch_cubes() -> list[dict]:
    headers = {"Authorization": f"Bearer {_cube_token()}"} if CUBE_API_KEY else {}
    r = requests.get(f"{CUBE_URL}/cubejs-api/v1/meta", headers=headers, timeout=30)
    r.raise_for_status()
    return r.json().get("cubes", [])


# ── Fingerprint ───────────────────────────────────────────────────────────────

def fingerprint(cube: dict) -> str:
    return hashlib.sha256(json.dumps(cube, sort_keys=True).encode()).hexdigest()[:16]


def get_stored_fingerprint(cube_name: str) -> str | None:
    prefix = f"FINGERPRINT {cube_name} "
    for chunk in search(f"FINGERPRINT {cube_name}", k=5):
        content = chunk.get("content", "")
        if content.startswith(prefix):
            return content[len(prefix):].strip()
    return None


# ── Index (tracks which cubes are stored so deletions are detected) ───────────

_INDEX_ID  = "__index__"
_INDEX_DOC = "__index__"
_INDEX_PFX = "INDEX "

def get_stored_index() -> set[str]:
    for chunk in search("INDEX stored cubes registry", k=3):
        content = chunk.get("content", "")
        if content.startswith(_INDEX_PFX):
            tail = content[len(_INDEX_PFX):].strip()
            return set(tail.split()) if tail else set()
    return set()


def upsert_index(cube_names: set[str]):
    text = _INDEX_PFX + " ".join(sorted(cube_names))
    emb  = embed([text])[0]
    insert([to_embedded(
        {"id": _INDEX_ID, "doc": _INDEX_DOC, "text": text,
         "meta": {"cube": _INDEX_DOC, "member": "", "type": "index"}},
        emb,
    )])


# ── Chunk builder ─────────────────────────────────────────────────────────────

def build_raw_chunks(cube: dict, fp: str, synced_at: str = "") -> list[dict]:
    name  = cube["name"]
    title = cube.get("title", name)
    out   = []
    base_meta = {"last_synced": synced_at} if synced_at else {}

    for m in cube.get("measures", []):
        member = m["name"].split(".")[-1]
        agg    = m.get("aggType", m.get("type", "number"))
        desc   = m.get("description", "")
        text   = f"{member}: {m.get('title', member)}. Cube: {name}. Type: measure. AggType: {agg}."
        if desc:
            text += f" {desc}"
        out.append({"id": f"{name}::measure::{member}", "doc": name, "text": text,
                    "meta": {"cube": name, "member": member, "type": "measure", **base_meta}})

    for d in cube.get("dimensions", []):
        member = d["name"].split(".")[-1]
        dtype  = d.get("type", "string")
        desc   = d.get("description", "")
        text   = f"{member}: {d.get('title', member)}. Cube: {name}. Type: dimension. DataType: {dtype}."
        if desc:
            text += f" {desc}"
        out.append({"id": f"{name}::dimension::{member}", "doc": name, "text": text,
                    "meta": {"cube": name, "member": member, "type": "dimension", **base_meta}})

    # Cube overview
    cube_desc = cube.get("description", "")
    cube_text = f"{name}: {title}. Contains {len(cube.get('measures', []))} measures and {len(cube.get('dimensions', []))} dimensions."
    if cube_desc:
        cube_text += f" {cube_desc}"
    out.append({"id": f"{name}::cube", "doc": name,
                "text": cube_text,
                "meta": {"cube": name, "member": name, "type": "cube", **base_meta}})

    # Fingerprint — stored in OGX so we can detect changes on next run
    out.append({"id": f"{name}::fp", "doc": name,
                "text": f"FINGERPRINT {name} {fp}",
                "meta": {"cube": name, "member": "", "type": "fingerprint", **base_meta}})

    return out


def to_embedded(raw: dict, embedding: list[float]) -> dict:
    return {
        "chunk_id":       raw["id"],
        "content":        raw["text"],
        "metadata":       raw["meta"],
        "chunk_metadata": {"document_id": raw["doc"], "chunk_id": raw["id"]},
        "embedding":      embedding,
        "embedding_model": EMBED_MODEL,
        "embedding_dimension": EMBED_DIM,
    }


# ── Sync ──────────────────────────────────────────────────────────────────────

def sync():
    print(f"Fetching cubes from {CUBE_URL} ...")
    cubes = fetch_cubes()
    print(f"Found {len(cubes)} cubes\n")

    live_names   = {c["name"] for c in cubes}
    stored_names = get_stored_index()

    synced_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    skipped = synced = deleted = 0

    for cube in cubes:
        name = cube["name"]
        fp   = fingerprint(cube)

        if get_stored_fingerprint(name) == fp:
            print(f"  skip    {name}")
            skipped += 1
            continue

        raw = build_raw_chunks(cube, fp, synced_at=synced_at)
        texts = [c["text"] for c in raw]

        embeddings = []
        for i in range(0, len(texts), EMBED_BATCH):
            embeddings.extend(embed(texts[i:i + EMBED_BATCH]))

        insert([to_embedded(c, e) for c, e in zip(raw, embeddings)])
        print(f"  sync    {name}  ({len(raw)} chunks)")
        synced += 1

    for name in sorted(stored_names - live_names):
        try:
            delete_document(name)
            print(f"  delete  {name}")
            deleted += 1
        except Exception as e:
            print(f"  delete  {name}  FAILED: {e}")

    upsert_index(live_names)

    print(f"\nDone — {synced} synced, {skipped} skipped, {deleted} deleted.")


def main():
    try:
        sync()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
