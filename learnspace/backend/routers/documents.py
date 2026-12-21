from fastapi import APIRouter, Depends, UploadFile, File, HTTPException
from guard import check_faculty, rate_limit
import asyncpg
import io

from pypdf import PdfReader

from db.database import get_db
import rag

router = APIRouter()

MAX_BYTES = 8 * 1024 * 1024      # 8 MB
MAX_CHUNKS = 400                 # ~90 pages; keeps one upload bounded


@router.get("/")
async def list_documents(conn: asyncpg.Connection = Depends(get_db)):
    rows = await conn.fetch(
        """
        SELECT d.id, d.title, d.pages, d.uploaded_at, d.status, d.flags,
               count(c.id) AS chunks
        FROM documents d
        LEFT JOIN chunks c ON c.document_id = d.id
        GROUP BY d.id
        ORDER BY d.uploaded_at DESC
        """
    )
    return [dict(r) for r in rows]


@router.post("/", dependencies=[Depends(check_faculty), Depends(rate_limit("upload"))])
async def upload_document(
    file: UploadFile = File(...),
    conn: asyncpg.Connection = Depends(get_db),
):
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(400, "Only PDF files are supported.")

    raw = await file.read()
    if len(raw) > MAX_BYTES:
        raise HTTPException(400, "That file is larger than 8 MB.")
    if not raw.startswith(b"%PDF-"):
        raise HTTPException(400, "That file isn't a real PDF.")

    try:
        reader = PdfReader(io.BytesIO(raw))
        pages = [rag.clean_text(p.extract_text() or "") for p in reader.pages]
    except Exception:
        raise HTTPException(400, "Couldn't read that PDF — it may be corrupt.")

    text = "\n\n".join(pages).strip()
    if len(text) < 200:
        raise HTTPException(
            400,
            "No readable text found. Scanned PDFs need OCR before uploading.",
        )

    # Quarantine anything that reads like instructions to an AI.
    flags = rag.scan_injection(text)
    status = "pending" if flags else "approved"

    chunks = rag.chunk_text(text)
    if not chunks:
        raise HTTPException(400, "Couldn't split that document into passages.")
    truncated = len(chunks) > MAX_CHUNKS
    chunks = chunks[:MAX_CHUNKS]

    try:
        vectors = await rag.embed(chunks, "document")
    except Exception as e:
        print(f"[upload] embedding failed: {type(e).__name__}: {e}", flush=True)
        raise HTTPException(502, "Embedding service failed. Try again in a minute.")

    title = (file.filename or "document.pdf").rsplit("/", 1)[-1][:200]

    async with conn.transaction():
        doc_id = await conn.fetchval(
            "INSERT INTO documents (title, pages, status, flags) "
            "VALUES ($1, $2, $3, $4) RETURNING id",
            title,
            len(reader.pages),
            status,
            "; ".join(flags) or None,
        )
        await conn.executemany(
            "INSERT INTO chunks (document_id, idx, content, embedding) "
            "VALUES ($1, $2, $3, $4::vector)",
            [
                (doc_id, i, c, rag.to_pgvector(v))
                for i, (c, v) in enumerate(zip(chunks, vectors))
            ],
        )

    return {
        "id": doc_id,
        "title": title,
        "pages": len(reader.pages),
        "chunks": len(chunks),
        "truncated": truncated,
        "status": status,
        "flags": flags,
    }


@router.post("/{doc_id}/approve", dependencies=[Depends(check_faculty)])
async def approve_document(doc_id: int, conn: asyncpg.Connection = Depends(get_db)):
    """A faculty member has reviewed a quarantined document and releases it."""
    approved = await conn.fetchval(
        "UPDATE documents SET status = 'approved' WHERE id = $1 RETURNING id", doc_id
    )
    if not approved:
        raise HTTPException(404, "No document with that id.")
    return {"approved": doc_id}


@router.delete("/{doc_id}", dependencies=[Depends(check_faculty)])
async def delete_document(doc_id: int, conn: asyncpg.Connection = Depends(get_db)):
    deleted = await conn.fetchval(
        "DELETE FROM documents WHERE id = $1 RETURNING id", doc_id
    )
    if not deleted:
        raise HTTPException(404, "No document with that id.")
    return {"deleted": doc_id}


@router.get("/search", dependencies=[Depends(check_faculty), Depends(rate_limit("upload"))])
async def debug_search(q: str, conn: asyncpg.Connection = Depends(get_db)):
    """Diagnostic (faculty only): run retrieval in isolation and show raw scores."""
    out = {"query": q}
    try:
        out["chunks_in_db"] = await conn.fetchval("SELECT count(*) FROM chunks")
    except Exception as e:
        out["chunks_in_db_error"] = f"{type(e).__name__}: {e}"
        return out

    try:
        vecs = await rag.embed([q], "query")
        out["embedding_dim"] = len(vecs[0]) if vecs else 0
    except Exception as e:
        out["embed_error"] = f"{type(e).__name__}: {e}"
        return out

    try:
        rows = await conn.fetch(
            """
            SELECT d.title, d.status,
                   left(c.content, 120) AS preview,
                   1 - (c.embedding <=> $1::vector) AS similarity
            FROM chunks c
            JOIN documents d ON d.id = c.document_id
            ORDER BY c.embedding <=> $1::vector
            LIMIT 5
            """,
            rag.to_pgvector(vecs[0]),
        )
        out["threshold"] = rag.MIN_SIMILARITY
        out["results"] = [
            {
                "title": r["title"],
                "status": r["status"],
                "similarity": round(float(r["similarity"]), 4),
                "passes": float(r["similarity"]) >= rag.MIN_SIMILARITY and r["status"] == "approved",
                "preview": r["preview"],
            }
            for r in rows
        ]
    except Exception as e:
        out["sql_error"] = f"{type(e).__name__}: {e}"
    return out
