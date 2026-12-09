import re
import numpy as np
import traceback
from sqlalchemy import text
from database.db import get_db
from sentence_transformers import SentenceTransformer

_model = None

def get_embedding_model():
    global _model
    if _model is None:
        print("🔄 Загрузка модели семантического поиска (rubert-tiny2)...")
        _model = SentenceTransformer('cointegrated/rubert-tiny2')
    return _model

def embed_text(text_str: str) -> list[float]:
    model = get_embedding_model()
    return model.encode(text_str, convert_to_numpy=True).tolist()

def _tokenize_for_tsv(query: str) -> str:
    clean = re.sub(r'[^\w\s]', ' ', query)
    return clean.strip()

def search_context(query: str, project_ids: list[int] = None, document_id: int = None, top_k: int = 6) -> list[dict]:
    if not query or len(query.strip()) < 3:
        return []

    query_vec = embed_text(query)
    tsv_query = _tokenize_for_tsv(query)
    
    doc_filter = document_id if document_id else None
    proj_filter = project_ids if project_ids else None

    sql = text("""
        WITH candidates AS (
            SELECT
                c.id AS chunk_id,
                c.document_id,
                c.filename,
                c.project_id,
                c.section_title,
                c.content,
                1 - (c.embedding <=> CAST(:qvec AS vector)) AS vec_score,
                ts_rank_cd(c.tsv, websearch_to_tsquery('russian', :qtext)) AS txt_score
            FROM chunks c
            WHERE
                (:doc_filter IS NULL OR c.document_id = :doc_filter)
                AND (:proj_filter IS NULL OR c.project_id = ANY(:proj_filter))
        )
        SELECT *,
                (0.5 * vec_score + 0.5 * txt_score) AS final_score
        FROM candidates
        ORDER BY final_score DESC
        LIMIT :k
    """)

    try:
        with get_db() as db:
            rows = db.execute(sql, {
                "qvec": str(query_vec),
                "qtext": tsv_query,
                "doc_filter": doc_filter,
                "proj_filter": proj_filter,
                "k": top_k,
            }).mappings().all()

        return [
            {
                "chunk_id": r["chunk_id"],
                "document_id": r["document_id"],
                "filename": r["filename"], 
                "project_id": r["project_id"],
                "source": r["section_title"] or "",
                "text": r["content"],
                "score": float(r["final_score"] or 0),
            }
            for r in rows
        ]

    except Exception as e:
        print(f"❌ search_context: {e}")
        traceback.print_exc()
        return []

def search_in_file(query: str, document_id: int, top_k: int = 5) -> list[dict]:
    return search_context(query, project_ids=None, document_id=document_id, top_k=top_k)