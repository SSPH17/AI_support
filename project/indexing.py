import hashlib
from datetime import datetime
from sqlalchemy import delete, text
import re
from database.db import get_db
from database.models import Document, Chunk
from rag_engine import embed_text, get_embedding_model


def parse_markdown_chunks(text: str, target_chars: int = 1200, overlap: int = 200) -> list[dict]:
    """
    Умное разбиение текста на чанки.
    Если есть Markdown-заголовки — режет по ним.
    Если обычный текст (txt) — режет по абзацам и предложениям.
    """
    if not text or not text.strip():
        return []

    chunks = []
    
    # Проверяем, есть ли в тексте Markdown-заголовки
    has_markdown_headers = bool(re.search(r'^#{1,3}\s', text, re.MULTILINE))
    
    if has_markdown_headers:
        # === ЛОГИКА ДЛЯ MARKDOWN ===
        sections = re.split(r'\n(?=#{1,3}\s)', text)
        
        for section in sections:
            section = section.strip()
            if not section: continue
                
            lines = section.split('\n')
            current_title = "Фрагмент"
            
            if lines[0].startswith('#'):
                current_title = lines[0].strip('# ').strip()
                section_body = '\n'.join(lines[1:]).strip()
            else:
                section_body = section

            if not section_body: continue

            paragraphs = re.split(r'\n\s*\n', section_body)
            current_chunk = ""
            
            for p in paragraphs:
                p = p.strip()
                if not p: continue
                
                if len(p) > target_chars:
                    if current_chunk:
                        chunks.append({"content": current_chunk.strip(), "section_title": current_title})
                        current_chunk = ""
                    
                    sentences = re.split(r'(?<=[.!?])\s+', p)
                    for sentence in sentences:
                        if len(current_chunk) + len(sentence) < target_chars:
                            current_chunk += sentence + " "
                        else:
                            if current_chunk.strip():
                                chunks.append({"content": current_chunk.strip(), "section_title": current_title})
                            current_chunk = sentence + " "
                else:
                    if len(current_chunk) + len(p) < target_chars:
                        current_chunk += p + "\n\n"
                    else:
                        if current_chunk.strip():
                            chunks.append({"content": current_chunk.strip(), "section_title": current_title})
                        current_chunk = p + "\n\n"
                        
            if len(current_chunk.strip()) > 20:
                chunks.append({"content": current_chunk.strip(), "section_title": current_title})
                
    else:
        # === ЛОГИКА ДЛЯ ОБЫЧНОГО ТЕКСТА (TXT) ===
        paragraphs = re.split(r'\n\s*\n', text)
        current_chunk = ""
        chunk_index = 1
        
        for p in paragraphs:
            p = p.strip()
            if not p: continue
            
            if len(p) > target_chars:
                if current_chunk:
                    chunks.append({"content": current_chunk.strip(), "section_title": f"Часть {chunk_index}"})
                    chunk_index += 1
                    current_chunk = ""
                
                sentences = re.split(r'(?<=[.!?])\s+', p)
                for sentence in sentences:
                    if len(current_chunk) + len(sentence) < target_chars:
                        current_chunk += sentence + " "
                    else:
                        if current_chunk.strip():
                            chunks.append({"content": current_chunk.strip(), "section_title": f"Часть {chunk_index}"})
                            chunk_index += 1
                        current_chunk = sentence + " "
            else:
                if len(current_chunk) + len(p) < target_chars:
                    current_chunk += p + "\n\n"
                else:
                    if current_chunk.strip():
                        chunks.append({"content": current_chunk.strip(), "section_title": f"Часть {chunk_index}"})
                        chunk_index += 1
                    current_chunk = p + "\n\n"
                    
        if len(current_chunk.strip()) > 20:
            chunks.append({"content": current_chunk.strip(), "section_title": f"Часть {chunk_index}"})

    return chunks


def index_document(document_id: int, full_path: str):
    """Читает файл, делает эмбеддинги и сохраняет в БД."""
    with get_db() as db:
        doc = db.get(Document, document_id)
        if not doc:
            return

        doc.status = "processing"
        db.commit()

        try:
            try:
                with open(full_path, "r", encoding="utf-8") as f:
                    raw = f.read()
            except UnicodeDecodeError:
                with open(full_path, "r", encoding="cp1251", errors="replace") as f:
                    raw = f.read()

            # ОЧИСТКА ОТ МУСОРА (NUL-байты и прочее)
            # Это спасет базу данных от ошибки "string literal cannot contain NUL"
            raw = raw.replace('\x00', '')

            # 1. Удаляем старые чанки
            db.execute(text("DELETE FROM chunks WHERE document_id = :doc_id"), {"doc_id": document_id})
            db.commit()

            # 2. Нарезаем
            parsed = parse_markdown_chunks(raw)

            # 3. Пустой/крошечный файл — не ошибка, просто нет чанков
            if not parsed:
                doc.status = "ready"
                doc.processed_at = datetime.utcnow()
                doc.content_hash = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()
                db.commit() 
                print(f"ℹ️ Файл {full_path} пуст — проиндексирован без чанков")
                return
            
            # 4. Эмбеддинги
            texts = [p["content"] for p in parsed]
            model = get_embedding_model()
            embeddings = model.encode(texts, convert_to_numpy=True, show_progress_bar=False)

            # 5. Сохраняем
            for i, (p, vec) in enumerate(zip(parsed, embeddings)):
                # На всякий случай чистим и сам кусок перед вставкой в базу
                clean_content = p["content"].replace('\x00', '')
                
                db.add(Chunk(
                    document_id=document_id,
                    project_id=doc.project_id,
                    filename=doc.filename,
                    chunk_index=i,
                    section_title=p["section_title"],
                    content=clean_content,
                    embedding=vec.tolist(),
                ))

            doc.status = "ready"
            doc.processed_at = datetime.utcnow()
            doc.content_hash = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()
            db.commit()
            print(f"✅ Файл {full_path} успешно проиндексирован")

        except Exception as e:
            print(f"❌ Ошибка индексации {full_path}: {e}")
            db.rollback()
            doc = db.get(Document, document_id)
            if doc:
                doc.status = "error"
                doc.error_message = str(e)[:500]
                db.commit()