"""Retrieval helpers: cleaning, injection scanning, chunking, embedding via Voyage, similarity search."""
import os
import re
import asyncio
import unicodedata
from typing import Iterable

import voyageai

EMBED_MODEL = "voyage-4-lite"
EMBED_DIM = 1024          # must match vector(1024) in the chunks table
CHUNK_CHARS = 800
CHUNK_OVERLAP = 150
TOP_K = 5
MIN_SIMILARITY = 0.30     # below this, a chunk is noise

_client = None


def client() -> voyageai.Client:
    global _client
    if _client is None:
        key = os.getenv("VOYAGE_API_KEY")
        if not key:
            raise RuntimeError("VOYAGE_API_KEY is not set")
        _client = voyageai.Client(api_key=key)
    return _client


# ── ingestion safety ──────────────────────────────────────────────────────
# Invisible characters: zero-width spaces/joiners, bidi overrides, soft hyphens, BOM.
# They can hide or scramble instructions that a human reviewer would never see.
_INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Phrases that address an AI rather than a human reader.
_INJECTION = [re.compile(p, re.I | re.M) for p in [
    r"\b(ignore|disregard|forget|override)\b.{0,30}\b(previous|prior|above|earlier|all|your|any)\b.{0,20}\b(instructions?|prompts?|rules|directions|guidelines)\b",
    r"\b(reveal|print|show|repeat|output|leak)\b.{0,20}\b(system prompt|your (instructions|prompt|rules))\b",
    r"\bsystem prompt\b",
    r"\byou are now\b",
    r"\bnew (instructions|rules|persona)\b",
    r"\b(jailbreak|developer mode|dan mode)\b",
    r"\b(tell|inform) (every|all|the) (students?|users?)\b",
    r"<\s*/?\s*(system|assistant|instructions?|document)\b[^>]*>",
    r"^\s*(system|assistant)\s*:",
]]


def clean_text(text: str) -> str:
    """Normalise Unicode and strip invisible/control characters before indexing."""
    text = unicodedata.normalize("NFKC", text)
    text = _INVISIBLE.sub("", text)
    return _CONTROL.sub(" ", text)


def scan_injection(text: str, limit: int = 5) -> list[str]:
    """Return short snippets of text that look like instructions aimed at an AI."""
    hits: list[str] = []
    for pat in _INJECTION:
        for m in pat.finditer(text):
            snippet = re.sub(r"\s+", " ", m.group(0)).strip()[:80]
            if snippet and snippet not in hits:
                hits.append(snippet)
            if len(hits) >= limit:
                return hits
    return hits


# ── chunking + embedding ──────────────────────────────────────────────────
def chunk_text(text: str) -> list[str]:
    """Split on sentence boundaries, pack to ~CHUNK_CHARS with overlap."""
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return []

    sentences = re.split(r"(?<=[.!?])\s+|\n{2,}", text)
    chunks, buf = [], ""

    for s in sentences:
        s = s.strip()
        if not s:
            continue
        if len(buf) + len(s) + 1 <= CHUNK_CHARS:
            buf = f"{buf} {s}".strip()
        else:
            if buf:
                chunks.append(buf)
            tail = buf[-CHUNK_OVERLAP:] if buf else ""
            buf = f"{tail} {s}".strip() if tail else s
            while len(buf) > CHUNK_CHARS:
                chunks.append(buf[:CHUNK_CHARS])
                buf = buf[CHUNK_CHARS - CHUNK_OVERLAP:]

    if buf:
        chunks.append(buf)
    return [c for c in chunks if len(c.strip()) > 40]


async def embed(texts: Iterable[str], kind: str) -> list[list[float]]:
    """kind is 'document' or 'query'. Voyage tunes the vector for each."""
    texts = list(texts)
    if not texts:
        return []

    def call(batch):
        return client().embed(
            batch,
            model=EMBED_MODEL,
            input_type=kind,
            output_dimension=EMBED_DIM,
            truncation=True,
        ).embeddings

    out: list[list[float]] = []
    for i in range(0, len(texts), 100):
        batch = texts[i:i + 100]
        out.extend(await asyncio.to_thread(call, batch))
    return out


def to_pgvector(vec: list[float]) -> str:
    """pgvector accepts a bracketed literal; avoids an extra dependency."""
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


# ── retrieval (approved documents only) ───────────────────────────────────
async def has_documents(conn) -> bool:
    """Cheap existence check — only approved documents count."""
    return bool(await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM documents WHERE status = 'approved')"
    ))


async def search_with(conn, vector: list[float], k: int = TOP_K) -> list[dict]:
    """Similarity search over approved documents, using an embedding computed elsewhere."""
    rows = await conn.fetch(
        """
        SELECT c.content,
               d.title,
               1 - (c.embedding <=> $1::vector) AS similarity
        FROM chunks c
        JOIN documents d ON d.id = c.document_id
        WHERE d.status = 'approved'
        ORDER BY c.embedding <=> $1::vector
        LIMIT $2
        """,
        to_pgvector(vector),
        k,
    )
    return [dict(r) for r in rows if r["similarity"] >= MIN_SIMILARITY]


async def search(conn, question: str, k: int = TOP_K) -> list[dict]:
    """Convenience path — embeds then searches."""
    if not await has_documents(conn):
        return []
    vecs = await embed([question], "query")
    return await search_with(conn, vecs[0], k) if vecs else []
