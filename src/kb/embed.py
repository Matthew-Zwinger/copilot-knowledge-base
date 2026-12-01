"""Local text embeddings (fastembed / ONNX). Nothing leaves the machine; the model is cached on disk."""

import asyncio
import logging
import threading
from typing import Any

from kb.config import settings

log = logging.getLogger(__name__)

DIM = 384
MAX_CHARS = 2000  # roughly the 512-token window of the model
status = "disabled" if not settings.embeddings else "loading"

_model: Any = None
_lock = threading.Lock()


def _load() -> Any:
    global _model, status
    with _lock:
        if _model is None:
            from fastembed import TextEmbedding

            try:
                model = TextEmbedding(settings.embed_model, cache_dir=settings.embed_cache, local_files_only=True)
            except Exception:
                log.info("embedding model not cached; downloading %s", settings.embed_model)
                model = TextEmbedding(settings.embed_model, cache_dir=settings.embed_cache)
            dim = len(next(iter(model.embed(["dimension probe"]))))
            if dim != DIM:
                raise ValueError(f"{settings.embed_model} has {dim} dimensions; the schema stores {DIM}")
            _model = model
            status = "ready"
            log.info("embedding model %s ready", settings.embed_model)
    return _model


async def ensure_loaded() -> None:
    """Load (and, the first time, download) the model off the event loop. Searches never wait for this."""
    if settings.embeddings and _model is None:
        await asyncio.to_thread(_load)


def knowledge_text(row: dict[str, Any]) -> str:
    parts = [row.get("title"), " ".join(row.get("tags") or []), " ".join(row.get("symbols") or []), row.get("body")]
    return "\n".join(p for p in parts if p)[:MAX_CHARS]


def _embed_documents(texts: list[str]) -> list[list[float]]:
    return [v.tolist() for v in _load().embed([t[:MAX_CHARS] for t in texts])]


def _embed_query(text: str) -> list[float] | None:
    if _model is None:
        return None  # still loading or failed: callers fall back to keywords instead of waiting
    return next(iter(_model.query_embed(text[:MAX_CHARS]))).tolist()


async def embed_documents(texts: list[str]) -> list[list[float]]:
    return await asyncio.to_thread(_embed_documents, texts)


async def embed_query(text: str) -> list[float] | None:
    """Query vector, or None when embeddings are off or the model is not ready (callers fall back)."""
    if not settings.embeddings:
        return None
    try:
        return await asyncio.to_thread(_embed_query, text)
    except Exception:
        log.exception("query embedding failed")
        return None


def vec(v: list[float]) -> str:
    """pgvector text literal, for use with %s::vector."""
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


# Row fingerprints: a vector is stored only if the text it was computed from is still the row's text.
_KNOWLEDGE_HASH = (
    "md5(concat_ws(E'\\x1f', title, body, array_to_string(tags, E'\\x1f'), array_to_string(symbols, E'\\x1f')))"
)


async def embed_pending(conn, batch: int = 16) -> int:
    """Embed knowledge/prompt rows that are new, edited since embedded, or from another model. Returns rows done."""
    done = 0
    cur = await conn.execute(
        f"""
        SELECT id, title, tags, symbols, body, {_KNOWLEDGE_HASH} AS h FROM knowledge
        WHERE embedding IS NULL OR embedding_model IS DISTINCT FROM %(m)s
        ORDER BY id LIMIT %(n)s
        """,  # noqa: S608 - constant fragment
        {"m": settings.embed_model, "n": batch},
    )
    rows = await cur.fetchall()
    if rows:
        for r, v in zip(rows, await embed_documents([knowledge_text(r) for r in rows]), strict=True):
            await conn.execute(
                f"UPDATE knowledge SET embedding = %s::vector, embedding_model = %s, embedded_at = now() "
                f"WHERE id = %s AND {_KNOWLEDGE_HASH} = %s",  # noqa: S608
                (vec(v), settings.embed_model, r["id"], r["h"]),
            )
        done += len(rows)
    cur = await conn.execute(
        """
        SELECT id, prompt, md5(prompt) AS h FROM prompts
        WHERE length(prompt) >= 20 AND (embedding IS NULL OR embedding_model IS DISTINCT FROM %(m)s)
        ORDER BY id DESC LIMIT %(n)s
        """,
        {"m": settings.embed_model, "n": batch},
    )
    rows = await cur.fetchall()
    if rows:
        for r, v in zip(rows, await embed_documents([r["prompt"] for r in rows]), strict=True):
            await conn.execute(
                "UPDATE prompts SET embedding = %s::vector, embedding_model = %s WHERE id = %s AND md5(prompt) = %s",
                (vec(v), settings.embed_model, r["id"], r["h"]),
            )
        done += len(rows)
    return done
