import os
import re
import numpy as np
from sqlalchemy import text
from database.db import get_db
from database.models import Chunk  # Импортируем модель Chunk
from sentence_transformers import SentenceTransformer
from symspellpy import SymSpell, Verbosity

_model = None
_sym_spell = None

def get_embedding_model():
    global _model
    if _model is None:
        # Добавляем os.environ, чтобы полностью отключить проверку обновлений в интернете
        os.environ["HF_HUB_OFFLINE"] = "1" 
        
        print("🔄 Загрузка модели семантического поиска (e5-small)...")
        # Добавляем local_files_only=True - заставляет использовать только локальные файлы
        _model = SentenceTransformer('intfloat/multilingual-e5-small', local_files_only=True)
    return _model

# Глобальный кэш слов из базы (чтобы не лазить в БД каждый раз)
_db_words_cache = None

def _get_db_words() -> set:
    """Возвращает множество всех слов из загруженных документов (кэшируется)."""
    global _db_words_cache
    if _db_words_cache is not None:
        return _db_words_cache
    try:
        with get_db() as db:
            rows = db.query(Chunk.content).all()
            all_text = " ".join([r[0] for r in rows if r[0]])
        words = set(re.findall(r'[а-яА-ЯёЁa-zA-Z]{4,}', all_text.lower()))
        _db_words_cache = words
        return words
    except Exception as e:
        print(f"⚠️ Не удалось прочитать слова из базы: {e}", flush=True)
        _db_words_cache = set()
        return _db_words_cache


def init_symspell():
    global _sym_spell
    if _sym_spell is not None:
        return _sym_spell

    _sym_spell = SymSpell(max_dictionary_edit_distance=1, prefix_length=7)

    current_dir = os.path.dirname(os.path.abspath(__file__))
    dictionary_path = os.path.join(current_dir, 'data', 'ru_50k.txt')

    if os.path.exists(dictionary_path):
        try:
            _sym_spell.load_dictionary(dictionary_path, term_index=0, count_index=1, encoding='utf-8')
            print("✅ Базовый словарь SymSpell загружен", flush=True)
        except Exception as e:
            print(f"⚠️ ОШИБКА ЧТЕНИЯ СЛОВАРЯ: {e}", flush=True)

    # Добавляем слова из базы с ОЧЕНЬ высоким приоритетом
    db_words = _get_db_words()
    for w in db_words:
        _sym_spell.create_dictionary_entry(w, 1_000_000)

    print(f"✅ В SymSpell добавлено {len(db_words)} слов из базы (приоритет 1 000 000)", flush=True)
    return _sym_spell


def correct_query(query: str) -> str:
    """Исправляет опечатки. Слова из базы и короткие слова не трогаем."""
    try:
        sym_spell = init_symspell()
        if not sym_spell or not query:
            return query

        db_words = _get_db_words()
        words = query.split()
        corrected_words = []

        for word in words:
            # Не трогаем короткие слова
            if len(word) <= 3:
                corrected_words.append(word)
                continue

            # Не трогаем слова, которые уже есть в базе (это имена/термины из книг)
            if word.lower() in db_words:
                corrected_words.append(word)
                continue

            suggestions = sym_spell.lookup(word, Verbosity.CLOSEST, max_edit_distance=1)
            if suggestions:
                corrected_word = suggestions[0].term
                if word[0].isupper():
                    corrected_word = corrected_word.capitalize()
                corrected_words.append(corrected_word)
            else:
                corrected_words.append(word)

        return " ".join(corrected_words)
    except Exception as e:
        print(f"⚠️ Ошибка в SymSpell: {e}", flush=True)
        return query

def embed_text(text_str: str) -> list[float]:
    model = get_embedding_model()
    return model.encode("query: " + text_str, convert_to_numpy=True, normalize_embeddings=True).tolist()

def _tokenize_for_tsv(query: str) -> str:
    words = re.sub(r'[^\w\s]', ' ', query).split()
    # Убираем слишком короткие слова и стоп-слова
    words = [w for w in words if len(w) >= 3 and w.lower() not in ('как', 'что', 'где', 'кто', 'это', 'для', 'или', 'его', 'она', 'они')]
    if not words:
        return query.strip()
    # OR-семантика: «тарас OR бульба OR убил»
    return " OR ".join(words)

def search_context(query: str, project_ids: list[int] = None, document_id: int = None, top_k: int = 6, deny_ids: list[int] = None) -> list[dict]:
    if not query or len(query.strip()) < 3:
        return []

    corrected_query = correct_query(query)
    print(f"[RAG] Оригинал: {query} -> Исправлено: {corrected_query}")

    doc_filter = document_id if document_id else None
    proj_filter = project_ids if project_ids else None
    deny_filter = list(deny_ids) if deny_ids else None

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
                AND (:deny_filter IS NULL OR c.document_id != ALL(:deny_filter))
        )
        SELECT *,
               (0.85 * vec_score + 0.15 * txt_score) AS final_score
        FROM candidates
        ORDER BY final_score DESC
        LIMIT :k
    """)

    def _run_search(q_for_vec: str, q_for_tsv: str, limit: int) -> list[dict]:
        try:
            vec = embed_text(q_for_vec)
            tsv = _tokenize_for_tsv(q_for_tsv)
            with get_db() as db:
                rows = db.execute(sql, {
                    "qvec": str(vec),
                    "qtext": tsv,
                    "doc_filter": doc_filter,
                    "proj_filter": proj_filter,
                    "deny_filter": deny_filter,
                    "k": limit,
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
            print(f"❌ Ошибка поиска в БД: {e}")
            return []

    results = _run_search(corrected_query, corrected_query, top_k)
    best_score = max((r["score"] for r in results), default=0)
    print(f"[RAG] Первый проход (исправленный): лучший score = {best_score:.3f}, найдено {len(results)}")

    if best_score < 0.35:
        print(f"[RAG] Результаты слабые, пробуем ОРИГИНАЛЬНЫЙ запрос...")
        original_results = _run_search(query, query, top_k)
        original_best = max((r["score"] for r in original_results), default=0)
        print(f"[RAG] Второй проход (оригинал): лучший score = {original_best:.3f}")

        seen_ids = set()
        combined = []
        for r in sorted(results + original_results, key=lambda x: -x["score"]):
            if r["chunk_id"] not in seen_ids:
                combined.append(r)
                seen_ids.add(r["chunk_id"])
        results = combined[:top_k]

    return results

def search_in_file(query: str, document_id: int, top_k: int = 5) -> list[dict]:
    return search_context(query, project_ids=None, document_id=document_id, top_k=top_k)