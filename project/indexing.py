import hashlib
import re
from datetime import datetime
from sqlalchemy import text, func
from markdown_it import MarkdownIt
from database.db import get_db
from database.models import Document, Chunk
from rag_engine import get_embedding_model
from sqlalchemy.orm.exc import StaleDataError


# Константы для нарезки (наше "умное" разбиение)
TARGET_CHARS = 1150
OVERLAP = 250
MIN_CHUNK_CHARS = 100

def _split_plain_text(text: str, separators: list[str], target_chars: int = TARGET_CHARS) -> list[str]:
    """Иерархическое разбиение текста. Безопасное, без бесконечной рекурсии."""
    if len(text) <= target_chars:
        return [text]

    # Ищем первый разделитель, который вообще есть в тексте
    sep = None
    for s in separators:
        if s in text:
            sep = s
            break

    # Если вообще нет разделителей (например, сплошной набор букв), режем жестко
    if sep is None:
        return [text[i:i+target_chars] for i in range(0, len(text), target_chars)]

    parts = text.split(sep)
    chunks = []
    current_chunk = ""

    for part in parts:
        candidate = current_chunk + sep + part if current_chunk else part
        if len(candidate) <= target_chars:
            current_chunk = candidate
        else:
            if current_chunk:
                chunks.append(current_chunk)
            current_chunk = part

    if current_chunk:
        chunks.append(current_chunk)

    # Теперь проверяем, остались ли куски больше лимита
    final_chunks = []
    next_seps = separators[separators.index(sep)+1:]
    
    for c in chunks:
        # Если кусок всё еще слишком большой, рекурсивно режем его следующими разделителями
        if len(c) > target_chars and next_seps:
            final_chunks.extend(_split_plain_text(c, next_seps, target_chars))
        else:
            final_chunks.append(c)

    return final_chunks

def _parse_markdown_blocks(text: str) -> list[dict]:
    """Разбивает Markdown по заголовкам, не ломая блоки кода и списки."""
    md = MarkdownIt().parse(text)
    
    chunks = []
    current_text = ""
    header_stack = [] # Стек для текущего заголовка, например ["Установка", "Windows"]
    
    for token in md:
        # 1. Обработка заголовков (меняем section_title)
        if token.type == 'heading_open':
            level = int(token.tag[1]) # h1 -> 1, h2 -> 2
            # Если стек глубже текущего уровня, обрезаем его
            while header_stack and header_stack[-1][0] >= level:
                header_stack.pop()
            # Запоминаем текущий заголовок (текст возьмем из следующего inline токена)
            header_stack.append([level, ""])
            
        elif token.type == 'inline' and header_stack and header_stack[-1][1] == "":
            # Это текст заголовка
            header_stack[-1][1] = token.content.strip()
            
        # 2. Накапливаем обычный текст и блоки кода
        elif token.type == 'inline':
            current_text += token.content + "\n"
        elif token.type == 'fence':
            # Блок кода (```python ... ```) — добавляем целиком
            current_text += f"```{token.info}\n{token.content}```\n"
            
        # 3. Проверяем, не пора ли сбросить чанк
        if len(current_text) >= TARGET_CHARS:
            section_title = " > ".join([h[1] for h in header_stack if h[1]]) or "Начало файла"
            chunks.append({
                "content": current_text.strip(),
                "section_title": section_title
            })
            current_text = "" # Очищаем для следующего куска

    # Сбрасываем остатки
    if current_text.strip():
        section_title = " > ".join([h[1] for h in header_stack if h[1]]) or "Конец файла"
        chunks.append({
            "content": current_text.strip(),
            "section_title": section_title
        })
        
    return chunks

def _add_overlap(chunks: list[dict], overlap: int = OVERLAP) -> list[dict]:
    """Добавляет конец предыдущего чанка в начало следующего."""
    if len(chunks) <= 1:
        return chunks
        
    result = [chunks[0]]
    for i in range(1, len(chunks)):
        prev_text = chunks[i-1]["content"]
        
        # Берем последние overlap символов
        tail = prev_text[-overlap:]
        
        # Чтобы не оборвать слово, ищем первый пробел в этом хвосте
        space_idx = tail.find(" ")
        if space_idx != -1:
            tail = tail[space_idx+1:]
            
        new_content = tail + " " + chunks[i]["content"]
        
        result.append({
            "content": new_content,
            "section_title": chunks[i]["section_title"]
        })
        
    return result

def parse_chunks(text: str, filename: str = "") -> list[dict]:
    """Главная функция, которая решает, как разбивать текст."""
    if not text or not text.strip():
        return []
        
    # Проверяем, похож ли текст на Markdown
    is_md = filename.endswith(('.md', '.markdown')) or bool(re.search(r'^#{1,6}\s', text, re.MULTILINE))
    
    if is_md:
        chunks = _parse_markdown_blocks(text)
    else:
        raw_chunks = _split_plain_text(text, separators=["\n\n", "\n", ". ", "! ", "? ", " "])
        chunks = [{"content": c, "section_title": "Текст"} for c in raw_chunks]
        
    # Удаляем слишком короткие куски (меньше MIN_CHUNK_CHARS)
    filtered_chunks = []
    for c in chunks:
        if len(c["content"]) < MIN_CHUNK_CHARS and filtered_chunks:
            # Приклеиваем к предыдущему
            filtered_chunks[-1]["content"] += "\n" + c["content"]
        else:
            filtered_chunks.append(c)
            
    # Добавляем перекрытие
    return _add_overlap(filtered_chunks)


def index_document(document_id: int, full_path: str):
    print(f"🚀 [Индексация] НАЧАЛО для файла {full_path}")
    
    with get_db() as db:
        doc = db.get(Document, document_id)
        if not doc:
            print("❌ [Индексация] Документ не найден в БД!")
            return
            
        # --- ЗАЩИТА ОТ ЗАЦИКЛИВАНИЯ ---
        if doc.status == "ready":
            print(f"⚠️ [Индексация] Файл уже готов. Пропускаем дубликат потока.")
            return
        if doc.status == "processing":
            print(f"⚠️ [Индексация] Файл уже обрабатывается другим потоком. Пропускаем.")
            return
        # ------------------------------

        doc.status = "processing"
        db.commit()

        try:
            try:
                with open(full_path, "r", encoding="utf-8") as f:
                    raw = f.read()
            except UnicodeDecodeError:
                with open(full_path, "r", encoding="cp1251", errors="replace") as f:
                    raw = f.read()
            print(f"📖 [Индексация] Файл прочитан. Размер: {len(raw)} символов")

            raw = raw.replace('\x00', '')

            # --- ПРОВЕРКА ХЕША (ЗАЩИТА ОТ ПОВТОРНОЙ ОБРАБОТКИ) ---
            new_hash = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()
            if doc.content_hash == new_hash:
                print("⚠️ [Индексация] Содержимое файла не изменилось. Пропускаем переиндексацию.")
                doc.status = "ready"
                db.commit()
                return
            # ------------------------------------------------------

            db.execute(text("DELETE FROM chunks WHERE document_id = :doc_id"), {"doc_id": document_id})
            db.commit()
            print("🗑️ [Индексация] Старые чанки удалены")

            # ВОТ ЗДЕСЬ МОЖЕТ БЫТЬ ЗАВИСАНИЕ (нарезка)
            print("✂️ [Индексация] Начинаем нарезку...")
            parsed = parse_chunks(raw, filename=doc.filename)
            print(f"✅ [Индексация] Нарезка завершена. Получено чанков: {len(parsed)}")

            if not parsed:
                doc.status = "ready"
                doc.processed_at = datetime.utcnow()
                db.commit() 
                print("ℹ️ [Индексация] Файл пуст — проиндексирован без чанков")
                return
            
            # ВОТ ЗДЕСЬ МОЖЕТ БЫТЬ ЗАВИСАНИЕ (эмбеддинги)
            texts = [p["content"] for p in parsed]
            print("🧠 [Индексация] Загрузка модели и вычисление эмбеддингов (может занять время)...")
            model = get_embedding_model()
            # Включаем прогресс-бар и ограничиваем батч
            embeddings = model.encode(
                texts, 
                convert_to_numpy=True, 
                show_progress_bar=True, 
                batch_size=16 
            )
            print("✅ [Индексация] Эмбеддинги вычислены")

            for i, (p, vec) in enumerate(zip(parsed, embeddings)):
                clean_content = p["content"].replace('\x00', '')
                db.add(Chunk(
                    document_id=document_id,
                    project_id=doc.project_id,
                    filename=doc.filename,
                    chunk_index=i,
                    section_title=p["section_title"],
                    content=clean_content,
                    embedding=vec.tolist(),
                    tsv=func.to_tsvector('russian', clean_content)
                ))
            print("💾 [Индексация] Чанки добавлены в сессию БД")

            try:
                doc.status = "ready"
                doc.processed_at = datetime.utcnow()
                doc.content_hash = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()
                db.commit()
                print(f"🎉 [Индексация] УСПЕХ! Файл {full_path} готов.")
            except StaleDataError:
                print("⚠️ [Индексация] Документ был удален из БД во время обработки! Отменяем сохранение.")
                db.rollback()

        except Exception as e:
            print(f"❌ [Индексация] ОШИБКА: {e}")
            import traceback
            traceback.print_exc() # Это покажет полный стек ошибки в консоли!
            db.rollback()
            doc = db.get(Document, document_id)
            if doc:
                doc.status = "error"
                doc.error_message = str(e)[:500]
                db.commit()