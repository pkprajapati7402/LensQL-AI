"""
LensQL AI — Actian VectorAI DB Service
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Wraps the actiancortex Python client for:
  - Storing CLIP embeddings (768-dim) per event
  - Similarity search by text query or event ID
  - Filtered search (by event type, alert stage, time range)

Automatically falls back to an embedded SQLite + NumPy cosine vector store
(`event_vectors` table in vigilant.db) when the optional `cortex` package
or Actian VectorAI gRPC container (localhost:50051) is unavailable (e.g. Colab).

Collection layout:
  name      : "vigilant_events"
  dimension : 768   (CLIP ViT-L/14 output)
  metric    : COSINE
  payload   : full EventJSON fields (except the embedding itself)
"""

from __future__ import annotations
import json
from datetime import datetime
from typing import List, Dict, Any, Optional

# ─── Config ───────────────────────────────────────────────────────────────────
VECTORDB_HOST     = "localhost:50051"
COLLECTION_NAME   = "vigilant_events"
EMBEDDING_DIM     = 768                    # CLIP ViT-L/14
DISTANCE_METRIC   = "COSINE"               # best for CLIP embeddings
DEFAULT_TOP_K     = 10

_logged_fallback_notice = False


def _is_cortex_available() -> bool:
    """Return True if `cortex` is installed AND Actian VectorAI gRPC responds."""
    global _logged_fallback_notice
    try:
        from cortex import CortexClient
        with CortexClient(VECTORDB_HOST) as client:
            client.health_check()
        return True
    except Exception as exc:
        if not _logged_fallback_notice:
            print(f"ℹ️  VectorAI gRPC unavailable ({exc}) — using embedded SQLite + NumPy cosine index")
            _logged_fallback_notice = True
        return False


def _get_client():
    """Return a connected CortexClient. Import inside fn so it's not a local dep."""
    from cortex import CortexClient, DistanceMetric
    return CortexClient(VECTORDB_HOST), DistanceMetric


def _ensure_local_vector_table() -> None:
    """Create the embedded `event_vectors` table if init_db hasn't run yet."""
    from services.db import get_conn
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS event_vectors (
                clip_id      TEXT PRIMARY KEY,
                video_id     TEXT NOT NULL,
                vector_blob  BLOB NOT NULL,
                payload_json TEXT NOT NULL,
                updated_at   TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_evvec_video_id ON event_vectors(video_id)")


def _flatten_embedding(emb) -> Optional[List[float]]:
    """Flatten [[768 floats]] -> [768 floats], parse JSON strings, and reject all-zero vectors."""
    if not emb:
        return None
    if isinstance(emb, str):
        try:
            emb = json.loads(emb)
        except Exception:
            return None
    if isinstance(emb, list) and len(emb) > 0 and isinstance(emb[0], list):
        emb = emb[0]
    if not (isinstance(emb, list) and len(emb) == EMBEDDING_DIM):
        return None
    try:
        flat = [float(x) for x in emb]
    except (TypeError, ValueError):
        return None
    # Skip placeholder zero vectors so cosine similarity stays valid
    if sum(x * x for x in flat) <= 1e-12:
        return None
    return flat


def _build_payload(event: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize nested event dicts into a clean VectorAI payload."""
    payload = {k: v for k, v in event.items()
               if not k.startswith("_") and k != "clip_embedding"}
    if "event" in payload and isinstance(payload["event"], dict):
        payload["event_label"] = payload["event"].get("label", "")
        payload["event_confidence"] = payload["event"].get("confidence", 0)
    if "alert" in payload and isinstance(payload["alert"], dict):
        payload["alert_score"] = payload["alert"].get("score", 0)
        payload["alert_stage"] = payload["alert"].get("stage", "none")
    if "time" in payload and isinstance(payload["time"], dict):
        payload["start_ms"] = payload["time"].get("start_ms")
        payload["end_ms"] = payload["time"].get("end_ms")
    if not payload.get("video_id") and "video_source" in payload:
        payload["video_id"] = payload["video_source"].replace(".", "_").replace(" ", "_").lower()
    elif payload.get("video_id"):
        payload["video_id"] = str(payload["video_id"]).lower()
    return payload


def _backfill_missing_vectors(video_id: Optional[str] = None) -> int:
    """Index existing SQLite events into `event_vectors` via caption CLIP text embeddings if missing."""
    from services.db import get_conn
    _ensure_local_vector_table()
    with get_conn() as conn:
        if video_id:
            missing_rows = conn.execute(
                """
                SELECT e.clip_id, e.video_id, e.caption, e.raw_json
                FROM events e
                LEFT JOIN event_vectors v ON e.clip_id = v.clip_id
                WHERE LOWER(e.video_id) = LOWER(?) AND v.clip_id IS NULL
                """,
                (video_id,),
            ).fetchall()
        else:
            missing_rows = conn.execute(
                """
                SELECT e.clip_id, e.video_id, e.caption, e.raw_json
                FROM events e
                LEFT JOIN event_vectors v ON e.clip_id = v.clip_id
                WHERE v.clip_id IS NULL
                LIMIT 200
                """
            ).fetchall()

    if not missing_rows:
        return 0

    try:
        from services.clip_search import encode_text
    except Exception:
        return 0

    events_to_index: List[Dict[str, Any]] = []
    for row in missing_rows:
        try:
            event_dict = json.loads(row["raw_json"])
        except Exception:
            event_dict = {"clip_id": row["clip_id"], "caption": row["caption"] or ""}
        caption = (event_dict.get("caption") or row["caption"] or "").strip()
        if not caption:
            continue
        try:
            event_dict["video_id"] = str(row["video_id"]).lower()
            event_dict["_clip_embedding"] = encode_text(caption)
            events_to_index.append(event_dict)
        except Exception:
            continue

    if not events_to_index:
        return 0
    return _local_ingest_events(events_to_index)


# ─── Collection Setup ─────────────────────────────────────────────────────────

def ensure_collection() -> None:
    """
    Create the 'vigilant_events' collection in Actian VectorAI or initialize
    the embedded SQLite vector table when Actian gRPC is unavailable.
    """
    if not _is_cortex_available():
        _ensure_local_vector_table()
        return

    from cortex import CortexClient, DistanceMetric

    with CortexClient(VECTORDB_HOST) as client:
        version, uptime = client.health_check()
        print(f"✅ Actian VectorAI connected | version={version} uptime={uptime:.0f}s")

        if not client.has_collection(COLLECTION_NAME):
            client.create_collection(
                name            = COLLECTION_NAME,
                dimension       = EMBEDDING_DIM,
                distance_metric = DistanceMetric.COSINE,
            )
            print(f"✅ Collection '{COLLECTION_NAME}' created (dim={EMBEDDING_DIM}, COSINE)")
        else:
            print(f"ℹ️  Collection '{COLLECTION_NAME}' already exists")


# ─── Ingest ───────────────────────────────────────────────────────────────────

def _local_ingest_events(events: List[Dict[str, Any]]) -> int:
    """Upsert event vectors and payloads into the embedded SQLite `event_vectors` table."""
    import numpy as np
    from services.db import get_conn

    _ensure_local_vector_table()
    now = datetime.utcnow().isoformat() + "Z"
    rows = []

    for e in events:
        flat = _flatten_embedding(e.get("_clip_embedding") or e.get("clip_embedding"))
        if not flat:
            continue
        payload = _build_payload(e)
        vid = payload.get("video_id") or "unknown"
        vec_blob = np.asarray(flat, dtype=np.float32).tobytes()
        rows.append((e["clip_id"], vid, vec_blob, json.dumps(payload), now))

    if not rows:
        return 0

    with get_conn() as conn:
        conn.executemany(
            """
            INSERT OR REPLACE INTO event_vectors
              (clip_id, video_id, vector_blob, payload_json, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            rows,
        )
    print(f"✅ Inserted {len(rows)} embeddings into embedded Vector Store")
    return len(rows)


def ingest_events(events: List[Dict[str, Any]]) -> int:
    """
    Batch-insert a list of EventJSON dicts into VectorAI DB (or embedded store).
    Each event should have a '_clip_embedding' (768-dim list) and 'clip_id'.
    """
    if not _is_cortex_available():
        return _local_ingest_events(events)

    from cortex import CortexClient

    valid = []
    for e in events:
        flat = _flatten_embedding(e.get("_clip_embedding") or e.get("clip_embedding"))
        if flat:
            e["_flat_embedding"] = flat
            valid.append(e)

    if not valid:
        print("⚠️  No valid embeddings to insert")
        return 0

    ids:      List[int]         = []
    vectors:  List[List[float]] = []
    payloads: List[Dict]        = []

    for e in valid:
        vec_id = abs(hash(e["clip_id"])) % (2**31)
        ids.append(vec_id)
        vectors.append(e["_flat_embedding"])
        payloads.append(_build_payload(e))

    with CortexClient(VECTORDB_HOST) as client:
        client.batch_upsert(
            COLLECTION_NAME,
            ids      = ids,
            vectors  = vectors,
            payloads = payloads,
        )
        client.flush(COLLECTION_NAME)

    print(f"✅ Inserted {len(valid)} events into VectorAI (skipped {len(events)-len(valid)} errors)")
    return len(valid)


# ─── Search ───────────────────────────────────────────────────────────────────

def _local_search_by_vector(
    query_vector: List[float],
    top_k: int = DEFAULT_TOP_K,
    min_alert_score: Optional[float] = None,
    event_type: Optional[str] = None,
    video_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Cosine KNN search over embedded `event_vectors` using NumPy."""
    import numpy as np
    from services.db import get_conn

    _backfill_missing_vectors(video_id)

    with get_conn() as conn:
        if video_id:
            rows = conn.execute(
                "SELECT clip_id, video_id, vector_blob, payload_json FROM event_vectors WHERE LOWER(video_id) = LOWER(?)",
                (video_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT clip_id, video_id, vector_blob, payload_json FROM event_vectors"
            ).fetchall()

    if not rows:
        return []

    filtered_vecs: List[np.ndarray] = []
    filtered_payloads: List[Dict[str, Any]] = []

    for r in rows:
        try:
            payload = json.loads(r["payload_json"])
        except Exception:
            continue
        if min_alert_score is not None and float(payload.get("alert_score", 0) or 0) < float(min_alert_score):
            continue
        if event_type is not None and payload.get("event_label") != event_type:
            continue
        vec = np.frombuffer(r["vector_blob"], dtype=np.float32)
        if vec.shape[0] != EMBEDDING_DIM:
            continue
        filtered_vecs.append(vec)
        filtered_payloads.append(payload)

    if not filtered_vecs:
        return []

    q = np.asarray(query_vector, dtype=np.float32)
    q_norm = np.linalg.norm(q)
    if q_norm <= 1e-12:
        return []
    q = q / q_norm

    mat = np.vstack(filtered_vecs)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.where(norms > 1e-12, norms, 1.0)
    mat_norm = mat / norms
    sims = mat_norm @ q

    k = min(top_k, len(filtered_payloads))
    top_indices = np.argsort(-sims)[:k]

    return [
        {
            "clip_id":     filtered_payloads[i].get("clip_id"),
            "video_id":    filtered_payloads[i].get("video_id"),
            "start":       filtered_payloads[i].get("start"),
            "end":         filtered_payloads[i].get("end"),
            "caption":     filtered_payloads[i].get("caption"),
            "alert_score": filtered_payloads[i].get("alert_score"),
            "alert_stage": filtered_payloads[i].get("alert_stage"),
            "similarity":  round(float(sims[i]), 4),
            "payload":     filtered_payloads[i],
        }
        for i in top_indices
    ]


def search_by_vector(
    query_vector: List[float],
    top_k: int = DEFAULT_TOP_K,
    min_alert_score: Optional[float] = None,
    event_type: Optional[str] = None,
    video_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Find the top-k most similar events to a query embedding.
    Uses Actian VectorAI gRPC when available, or embedded SQLite+NumPy cosine search.
    """
    if not _is_cortex_available():
        return _local_search_by_vector(
            query_vector=query_vector,
            top_k=top_k,
            min_alert_score=min_alert_score,
            event_type=event_type,
            video_id=video_id,
        )

    from cortex import CortexClient
    from cortex.filters import Filter, Field

    with CortexClient(VECTORDB_HOST) as client:
        if min_alert_score is not None or event_type is not None or video_id is not None:
            f = Filter()
            if min_alert_score is not None:
                f = f.must(Field("alert_score").range(gte=float(min_alert_score)))
            if event_type is not None:
                f = f.must(Field("events_json").eq(event_type))
            if video_id is not None:
                f = f.must(Field("video_id").eq(video_id.lower()))
            results = client.search_filtered(COLLECTION_NAME, query_vector, f, top_k=top_k)
        else:
            results = client.search(COLLECTION_NAME, query_vector, top_k=top_k)

    return [
        {
            "clip_id":     r.payload.get("clip_id"),
            "video_id":    r.payload.get("video_id"),
            "start":       r.payload.get("start"),
            "end":         r.payload.get("end"),
            "caption":     r.payload.get("caption"),
            "alert_score": r.payload.get("alert_score"),
            "alert_stage": r.payload.get("alert_stage"),
            "similarity":  round(float(r.score), 4),
            "payload":     r.payload,
        }
        for r in results
        if r.payload is not None
    ]


def search_similar_to_event(
    clip_id: str,
    top_k: int = DEFAULT_TOP_K,
) -> List[Dict[str, Any]]:
    """
    'Find similar events' — given a clip_id, find the most similar events.
    """
    if not _is_cortex_available():
        import numpy as np
        from services.db import get_conn

        _ensure_local_vector_table()
        with get_conn() as conn:
            row = conn.execute(
                "SELECT vector_blob FROM event_vectors WHERE clip_id = ?",
                (clip_id,),
            ).fetchone()
        if not row:
            return []
        qvec = np.frombuffer(row["vector_blob"], dtype=np.float32).tolist()
        candidates = _local_search_by_vector(qvec, top_k=top_k + 1)
        return [c for c in candidates if c.get("clip_id") != clip_id][:top_k]

    from cortex import CortexClient

    vec_id = abs(hash(clip_id)) % (2**31)
    with CortexClient(VECTORDB_HOST) as client:
        record = client.get(COLLECTION_NAME, vec_id)
        if record is None:
            return []
        candidates = client.search(COLLECTION_NAME, record.vector, top_k=top_k + 1)
        return [
            {
                "clip_id":    r.payload.get("clip_id"),
                "start":      r.payload.get("start"),
                "end":        r.payload.get("end"),
                "caption":    r.payload.get("caption"),
                "similarity": round(float(r.score), 4),
            }
            for r in candidates
            if r.payload.get("clip_id") != clip_id
        ][:top_k]


# ─── Stats ────────────────────────────────────────────────────────────────────

def collection_stats() -> Dict[str, Any]:
    """Return stats about the active vector collection (Actian or embedded)."""
    if not _is_cortex_available():
        from services.db import get_conn
        _ensure_local_vector_table()
        with get_conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM event_vectors").fetchone()
        return {
            "collection": COLLECTION_NAME,
            "count": row["n"] if row else 0,
            "backend": "Embedded SQLite + NumPy Cosine Index",
        }

    from cortex import CortexClient
    with CortexClient(VECTORDB_HOST) as client:
        stats = client.get_stats(COLLECTION_NAME)
        count = client.count(COLLECTION_NAME)
        return {
            "collection": COLLECTION_NAME,
            "count": count,
            "backend": "Actian VectorAI (gRPC)",
            "stats": str(stats),
        }


# ─── CLI test ─────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("🔌 Testing VectorAI connection / fallback...")
    ensure_collection()
    stats = collection_stats()
    print(f"📊 Collection stats: {stats}")
    print("✅ VectorAI service ready")
