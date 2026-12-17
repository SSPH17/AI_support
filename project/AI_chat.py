import uuid
import requests
import os
import re
import json
import numpy as np
from datetime import datetime, timezone
from flask import Blueprint, render_template, request, jsonify
from openai import OpenAI
from settings import get_config
from rag_engine import search_context, search_in_file
from auth import login_required, current_user, get_user_role, get_allowed_projects, is_demo_mode
from database.db import get_db
from database.models import User, Project, ProjectACL, Document, Dialog, Message, Chunk, DocumentACL
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ai_chat_bp = Blueprint('ai_chat', __name__, template_folder='templates')

SERVER_RUN_ID = str(uuid.uuid4())
GIGACHAT_AUTH_KEY = os.getenv("GIGACHAT_AUTH_KEY")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")

DEMO_FOLDERS = ["demo-project"]
DEMO_FILES = ["demo-project/readme.md", "demo-project/notes.txt"]


def get_user_projects(username):
    if is_demo_mode():
        from auth import demo_ensure_defaults, demo_get_folders_for_user, demo_get_files_for_user
        demo_ensure_defaults()
        folders = [f["path"] for f in demo_get_folders_for_user(username)]
        files = demo_get_files_for_user(username)
        return sorted(folders), sorted(files)

    with get_db() as db:
        user = db.query(User).filter_by(username=username).one_or_none()
        if not user:
            return [], []

        projects = get_allowed_projects(db, user)
        project_ids = [p.id for p in projects]
        folders = [p.slug for p in projects]

        docs = []
        if project_ids:
            docs = db.query(Document).filter(Document.project_id.in_(project_ids)).all()

        root_docs = db.query(Document).filter(Document.project_id.is_(None)).all()

        denied_ids = set()
        if user.role != "admin":
            denied_ids = {
                row.document_id
                for row in db.query(DocumentACL.document_id)
                    .filter(DocumentACL.user_id == user.id, DocumentACL.level == "deny")
                    .all()
            }

        files = []
        for d in docs + root_docs:
            if d.id in denied_ids:
                continue
            files.append(d.rel_path)

        return sorted(folders), sorted(files)


def build_system_prompt(context: str, folder_list_str: str = "", file_list_str: str = "", files_count: int = 0) -> str:
    ctx = context if context else "(Контекст из файлов не предоставлен)."
    files_info = f"В системе загружено файлов: {files_count}.\nСписок файлов:\n{file_list_str}" if file_list_str else "Файлов нет."
    folders_info = f"СПИСОК РЕАЛЬНЫХ ПАПОК (ПРОЕКТОВ) В СИСТЕМЕ:\n{folder_list_str}" if folder_list_str else "Папок нет."

    return (
        "Ты — ИИ-ассистент системы TeamDocs AI. Твоя задача — отвечать на вопросы пользователя, ИСПОЛЬЗУЯ ТОЛЬКО ПРЕДОСТАВЛЕННЫЙ КОНТЕКСТ.\n\n"
        "ГЛАВНЫЕ ПРАВИЛА:\n"
        "1. Если вопрос касается содержимого документов, ответ должен быть найден ВНУТРИ блоков <<< ... >>> в разделе КОНТЕКСТ.\n"
        "2. ЗАПРЕЩЕНО использовать твои внешние знания (об окружающем мире, книгах, истории, науке), если их нет в контексте.\n"
        "3. Если в контексте нет информации по вопросу — ответь ровно одну фразу: «В загруженных документах этой информации нет». Никаких «однако» и «известно, что».\n"
        "4. Если в контексте есть факты, из которых ответ следует логически (например, в одном куске — имя, в другом — событие), ты можешь сложить ответ из этих фактов. Это НЕ считается использованием внешних знаний.\n\n"
        "ФОРМАТ ОТВЕТА (обязательно):\n"
        "5. Сначала напиши ПОЛНЫЙ ответ на вопрос обычными словами — с именами, фактами, числами. НЕ заменяй ответ цитатой.\n"
        "6. В самом конце ответа добавь от одного до трёх блоков-источников. Каждый блок — две строки:\n"
        "   [[SOURCE: имя_файла | цитата]]\n"
        "   [[CHUNK_ID: число]]\n"
        "7. ЧТО ТАКОЕ ЦИТАТА:\n"
        "   - Это ДОСЛОВНАЯ подстрока из блока КОНТЕКСТ (от 5 до 12 слов).\n"
        "   - Копируй символ в символ. Не пересказывай, не сокращай, не меняй порядок слов, не заменяй синонимами.\n"
        "   - ЗАПРЕЩЕНО: «он выстрелил в него», «Андрий был убит», «Тарас убил сына» и т.п. — это ПЕРЕСКАЗ, а не цитата.\n"
        "   - РАЗРЕШЕНО: только фрагмент, который реально есть в тексте.\n"
        "   - Если в контексте нет дословной фразы — напиши [[SOURCE: имя_файла]] БЕЗ вертикальной черты и БЕЗ цитаты.\n"
        "   - ЗАПРЕЩЕНО писать в поле «цитата» пересказ или описание сцены — только дословный фрагмент.\n"
        "8. Число в CHUNK_ID — это ID куска, указанный в блоке ИСТОЧНИК как «ID=...». Указывай ID того куска, откуда взята цитата. CHUNK_ID должен быть отдельным тегом [[CHUNK_ID: N]], а не внутри цитаты.\n"
        "9. Если ответ состоит из нескольких фактов из разных мест — добавь отдельный блок [[SOURCE: ...]] + [[CHUNK_ID: ...]] для каждого факта.\n\n"
        "ПРОЧЕЕ:\n"
        "10. Вопросы о структуре («сколько файлов», «какие папки») — отвечай по блокам ИНФОРМАЦИЯ О ФАЙЛАХ и СПИСОК РЕАЛЬНЫХ ПАПОК, без тегов [[SOURCE]].\n"
        "11. Если в разных кусках встречаются разные формы имени (например, «Маша» и «Мария»), используй более полный вариант.\n"
        "12. История диалога — только контекст для понимания местоимений. Не повторяй прошлые ответы, отвечай на текущий вопрос заново.\n\n"
        "ПРИМЕР СИНТАКСИСА (только формат, не содержание):\n"
        "«Краткий ответ обычными словами.\n"
        "[[SOURCE: имя_файла.txt | дословная фраза из текста (5-12 слов)]]\n"
        "[[CHUNK_ID: 00000]]»\n\n"
        f"--- ИНФОРМАЦИЯ О ФАЙЛАХ ---\n{files_info}\n\n"
        f"--- {folders_info} ---\n\n"
        f"--- КОНТЕКСТ ИЗ ДОКУМЕНТОВ ---\n{ctx}\n--- КОНЕЦ КОНТЕКСТА ---"
    )


def generate_gigachat_response(user_message, history, context, file_list_str, files_count, folder_list_str):
    try:
        auth_url = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
        headers = {
            'Content-Type': 'application/x-www-form-urlencoded',
            'Accept': 'application/json',
            'RqUID': str(uuid.uuid4()),
            'Authorization': f'Basic {GIGACHAT_AUTH_KEY}'
        }
        payload = {'scope': 'GIGACHAT_API_PERS'}
        auth_response = requests.post(auth_url, headers=headers, data=payload, verify=False, timeout=30)
        auth_response.raise_for_status()
        access_token = auth_response.json()['access_token']

        chat_headers = {'Accept': 'application/json', 'Authorization': f'Bearer {access_token}'}
        models_response = requests.get("https://gigachat.devices.sberbank.ru/api/v1/models", headers=chat_headers, verify=False, timeout=30)
        model_id = models_response.json()['data'][0]['id']

        chat_url = "https://gigachat.devices.sberbank.ru/api/v1/chat/completions"
        chat_headers['Content-Type'] = 'application/json'

        system_prompt = build_system_prompt(context, folder_list_str, file_list_str, files_count)

        messages = [{"role": "system", "content": system_prompt}]
        if history:
            for msg in history[-4:]:
                messages.append({"role": msg["role"], "content": msg["content"]})
        messages.append({"role": "user", "content": user_message})

        chat_payload = {"model": model_id, "messages": messages, "temperature": 0.01, "max_tokens": 1500}
        chat_response = requests.post(chat_url, headers=chat_headers, json=chat_payload, verify=False, timeout=60)
        chat_response.raise_for_status()
        return chat_response.json()['choices'][0]['message']['content']
    except Exception as e:
        return f"Ошибка GigaChat: {str(e)}"


def generate_deepseek_response(user_message, history, context, file_list_str, files_count, folder_list_str):
    try:
        client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url="https://api.deepseek.com")
        system_prompt = build_system_prompt(context, folder_list_str, file_list_str, files_count)

        messages = [{"role": "system", "content": system_prompt}]
        if history:
            for msg in history[-4:]:
                messages.append({"role": msg["role"], "content": msg["content"]})
        messages.append({"role": "user", "content": user_message})

        response = client.chat.completions.create(
            model="deepseek-chat", messages=messages, temperature=0.01, max_tokens=1500
        )
        return response.choices[0].message.content
    except Exception as e:
        return f"Ошибка DeepSeek: {str(e)}"


def _strip_chunk_id_tags(text: str) -> str:
    """Убирает из текста любые варианты тега CHUNK_ID."""
    if not text:
        return text
    text = re.sub(r'\[+\s*CHUNK_ID:\s*\d+\s*\]+', '', text, flags=re.IGNORECASE)
    text = re.sub(r'(?<!\[)\[?\s*CHUNK_ID:\s*\d+\s*\]?(?!\])', '', text, flags=re.IGNORECASE)
    return text


@ai_chat_bp.route("/AI-Chat", methods=["GET", "POST"])
@login_required
def chat():
    username = current_user()
    demo = is_demo_mode()

    if request.method == "POST":
        try:
            data = request.get_json()
            if not data:
                return jsonify({"error": "Неверный формат запроса"}), 400

            user_message = data.get("message", "")
            history = data.get("history", [])
            selected_folder = data.get("folder", "")
            selected_file = data.get("file", "")

            if not user_message:
                return jsonify({"error": "Пустое сообщение"}), 400

            clean_history = []
            for msg in history[-4:]:
                content = re.sub(
                    r'\[\[SOURCE:\s*[^\]]*\]\]',
                    '',
                    msg.get("content", ""),
                    flags=re.IGNORECASE | re.DOTALL
                ).strip()
                if content:
                    clean_history.append({"role": msg["role"], "content": content})

            config = get_config()
            current_model = config.get("ai_model", "gigachat")

            # ---------- ДЕМО-РЕЖИМ ----------
            if demo:
                demo_folders, demo_files = get_user_projects(username)
                folder_list_str = "\n".join(f"- {f}" for f in demo_folders)
                file_list_str = "\n".join(f"- {f}" for f in demo_files)
                files_count = len(demo_files)
                context = ""

                if current_model == "deepseek":
                    answer = generate_deepseek_response(user_message, clean_history, context, file_list_str, files_count, folder_list_str)
                else:
                    answer = generate_gigachat_response(user_message, clean_history, context, file_list_str, files_count, folder_list_str)

                return jsonify({
                    "response": answer,
                    "model": current_model,
                    "dialog_id": None,
                    "demo": True,
                    "sources": [],
                    "best_chunk_id": None
                })

            # ---------- ОБЫЧНЫЙ РЕЖИМ ----------
            with get_db() as db:
                user = db.query(User).filter_by(username=username).one()

                allowed_projects = get_allowed_projects(db, user)
                allowed_ids = [p.id for p in allowed_projects]

                denied_ids = set()
                if user.role != "admin":
                    denied_ids = {
                        row.document_id
                        for row in db.query(DocumentACL.document_id)
                            .filter(DocumentACL.user_id == user.id, DocumentACL.level == "deny")
                            .all()
                    }

                target_project_id = None
                target_doc_id = None

                if selected_file:
                    doc = db.query(Document).filter_by(rel_path=selected_file).first()
                    if doc and doc.id not in denied_ids and (doc.project_id is None or doc.project_id in allowed_ids):
                        target_doc_id = doc.id
                    else:
                        return jsonify({"error": "Нет доступа к выбранному файлу"}), 403
                elif selected_folder:
                    proj = db.query(Project).filter_by(slug=selected_folder).first()
                    if proj and proj.id in allowed_ids:
                        target_project_id = proj.id
                    else:
                        return jsonify({"error": "Нет доступа к выбранной папке"}), 403

                docs = []
                if allowed_ids:
                    docs = db.query(Document).filter(Document.project_id.in_(allowed_ids)).all()
                root_docs = db.query(Document).filter(Document.project_id.is_(None)).all()

                files_list = []
                for d in docs + root_docs:
                    if d.id in denied_ids:
                        continue
                    files_list.append(d.rel_path)

                if selected_file:
                    scoped_files = [selected_file] if selected_file in files_list else []
                elif selected_folder:
                    prefix = f"{selected_folder}/"
                    scoped_files = [f for f in files_list if f.startswith(prefix)]
                else:
                    scoped_files = list(files_list)

                if selected_file:
                    file_folder_slug = selected_file.split('/')[0] if '/' in selected_file else None
                    scoped_projects = [p for p in allowed_projects if p.slug == file_folder_slug]
                elif selected_folder:
                    scoped_projects = [p for p in allowed_projects if p.slug == selected_folder]
                else:
                    scoped_projects = allowed_projects

                folder_list_str = "\n".join([f"- {p.name}" for p in scoped_projects])
                file_list_str = "\n".join([f"- {f}" for f in scoped_files])
                files_count = len(scoped_files)

                target_doc = None
                user_msg_lower = user_message.lower()

                for f in files_list:
                    clean_f = f.split('/')[-1].lower()
                    if len(clean_f) < 4 or clean_f not in user_msg_lower:
                        continue
                    candidate = db.query(Document).filter_by(rel_path=f).first()
                    if not candidate:
                        continue
                    if candidate.id in denied_ids:
                        continue
                    if candidate.project_id is None or candidate.project_id in allowed_ids:
                        target_doc = candidate
                        break

                doc_to_read = target_doc_id or (target_doc.id if target_doc else None)

                # --- Сбор контекста (RAG) ---
                context = ""
                chunks = []
                unique_chunks = []

                structural_keywords = ["сколько", "какие файлы", "список файлов", "какие есть", "всего файлов", "какие папки"]
                is_structural = (
                    len(user_msg_lower) < 60
                    and any(kw in user_msg_lower for kw in structural_keywords)
                    and not any(f.split('/')[-1].lower() in user_msg_lower for f in files_list)
                )
                print(f"[CHAT] Запрос: '{user_message[:60]}', is_structural = {is_structural}", flush=True)

                if not is_structural:
                    search_doc_id = doc_to_read
                    search_proj_ids = [target_project_id] if target_project_id else None

                    chunks = search_context(
                        user_message,
                        project_ids=search_proj_ids,
                        document_id=search_doc_id,
                        top_k=6,
                        deny_ids=list(denied_ids) if denied_ids else None
                    )

                    if chunks:
                        expanded_chunks = []
                        for idx, c in enumerate(chunks):
                            expanded_chunks.append(c)

                            if idx >= 5:
                                continue

                            curr_chunk_obj = db.query(Chunk).filter_by(id=c["chunk_id"]).first()
                            if not curr_chunk_obj:
                                continue

                            doc_id = curr_chunk_obj.document_id
                            chunk_idx = curr_chunk_obj.chunk_index
                            base_score = c.get("score", 0) * 0.95

                            prev_chunk = db.query(Chunk).filter_by(document_id=doc_id, chunk_index=chunk_idx - 1).first()
                            if prev_chunk:
                                expanded_chunks.append({
                                    "chunk_id": prev_chunk.id,
                                    "filename": prev_chunk.filename,
                                    "section_title": prev_chunk.section_title,
                                    "text": prev_chunk.content,
                                    "score": base_score
                                })

                            next_chunk = db.query(Chunk).filter_by(document_id=doc_id, chunk_index=chunk_idx + 1).first()
                            if next_chunk:
                                expanded_chunks.append({
                                    "chunk_id": next_chunk.id,
                                    "filename": next_chunk.filename,
                                    "section_title": next_chunk.section_title,
                                    "text": next_chunk.content,
                                    "score": base_score
                                })

                        seen_texts = set()
                        for c in expanded_chunks:
                            if c["text"] not in seen_texts:
                                unique_chunks.append(c)
                                seen_texts.add(c["text"])

                        unique_chunks.sort(key=lambda x: x.get("score", 0), reverse=True)
                        unique_chunks = unique_chunks[:16]

                        context_parts = []
                        for c in unique_chunks:
                            file_name = c.get("filename", "Неизвестный файл")
                            section = c.get("section_title") or c.get("source") or "Основной текст"
                            text = c.get("text", "")
                            cid = c.get("chunk_id", "")
                            context_parts.append(f"--- ИСТОЧНИК: {file_name} (Раздел: {section}, ID={cid}) ---\n<<<\n{text}\n>>>")

                        context = "\n\n".join(context_parts)

                # --- Генерация ответа с retry ---
                def _generate(model, history_arg, ctx_arg):
                    if model == "deepseek":
                        return generate_deepseek_response(user_message, history_arg, ctx_arg, file_list_str, files_count, folder_list_str)
                    return generate_gigachat_response(user_message, history_arg, ctx_arg, file_list_str, files_count, folder_list_str)

                def _is_bad_answer(a: str) -> bool:
                    if not a or not a.strip():
                        return True
                    if a.startswith("Ошибка"):
                        return True
                    cleaned = re.sub(r'\[\[SOURCE:\s*[^\]]*\]\]', '', a, flags=re.IGNORECASE).strip()
                    if len(cleaned) < 5:
                        return True
                    return False

                answer = _generate(current_model, clean_history, context)

                if _is_bad_answer(answer):
                    print("[CHAT] Пустой/битый ответ LLM, пробуем ещё раз (без истории)...", flush=True)
                    answer = _generate(current_model, [], context)

                if _is_bad_answer(answer):
                    print("[CHAT] Второй раз пустой. Пробуем с урезанным контекстом...", flush=True)
                    short_ctx_parts = context.split("--- ИСТОЧНИК:")[1:4]
                    short_ctx = "--- ИСТОЧНИК:" + "--- ИСТОЧНИК:".join(short_ctx_parts) if short_ctx_parts else context
                    answer = _generate(current_model, [], short_ctx)

                if _is_bad_answer(answer):
                    answer = "Извините, не удалось сгенерировать ответ. Попробуйте переформулировать вопрос."

                # --- Валидация цитат ---
                def _validate_quotes(text: str, ctx_chunks: list[dict]) -> str:
                    if not ctx_chunks or not text:
                        return text
                    all_texts_norm = [re.sub(r'\s+', ' ', c.get("text", "").lower()) for c in ctx_chunks]

                    def _replace(match):
                        file_part = match.group(1).strip()
                        if "|" not in file_part:
                            return match.group(0)
                        fname, quote = file_part.split("|", 1)
                        fname = fname.strip()
                        quote = quote.strip()

                        quote = re.sub(r'\[\[.*?\]\]', '', quote).strip()
                        quote = re.sub(r'\[\s*CHUNK_ID:.*', '', quote, flags=re.IGNORECASE).strip()

                        if not quote:
                            return f"[[SOURCE: {fname}]]"

                        q_lower = re.sub(r'\s+', ' ', quote.lower()).strip()

                        if any(q_lower in t for t in all_texts_norm):
                            return f"[[SOURCE: {fname} | {quote}]]"

                        q_words = re.findall(r'\w+', q_lower)
                        if len(q_words) >= 6:
                            for t in all_texts_norm:
                                if re.search(r'\W+'.join(re.escape(w) for w in q_words[:6]), t):
                                    return f"[[SOURCE: {fname} | {quote}]]"

                        return f"[[SOURCE: {fname}]]"

                    return re.sub(r'\[\[SOURCE:\s*((?:[^\[\]]|\[(?!\[)[^\]]*\])+)\]\]?', _replace, text, flags=re.IGNORECASE)

                answer = _validate_quotes(answer, unique_chunks if unique_chunks else chunks)
                answer = _strip_chunk_id_tags(answer)

                # --- Сохранение в БД ---
                dialog_id = data.get("dialog_id")
                dialog = None

                if dialog_id:
                    try:
                        dialog = db.query(Dialog).filter_by(id=dialog_id, user_id=user.id).first()
                    except Exception as e:
                        print(f"Ошибка поиска диалога: {e}", flush=True)

                if not dialog:
                    title = user_message[:30] + "..." if len(user_message) > 30 else user_message
                    dialog = Dialog(user_id=user.id, title=title)
                    db.add(dialog)
                    db.flush()

                db.add(Message(dialog_id=dialog.id, role="user", content=user_message))
                db.add(Message(
                    dialog_id=dialog.id,
                    role="assistant",
                    content=answer,
                    model=current_model,
                    sources=unique_chunks if unique_chunks else chunks,
                ))

                dialog.updated_at = datetime.now(timezone.utc)

                answer_for_search = re.sub(r'\[\[.*?\]\]', '', answer, flags=re.DOTALL).strip()
                answer_for_search = re.sub(r'\[\[?CHUNK_ID:.*', '', answer_for_search, flags=re.IGNORECASE).strip()

                best_chunk_id = chunks[0]["chunk_id"] if chunks else None
                print(f"[CHAT] best_chunk_id (top-1 search_context) = {best_chunk_id}", flush=True)

                if answer_for_search and len(answer_for_search) >= 15:
                    try:
                        re_chunks = search_context(
                            answer_for_search,
                            project_ids=search_proj_ids,
                            document_id=search_doc_id,
                            top_k=3,
                            deny_ids=list(denied_ids) if denied_ids else None
                        )
                        if re_chunks:
                            best_chunk_id = re_chunks[0]["chunk_id"]
                            print(f"[CHAT] best_chunk_id (по ответу LLM) = {best_chunk_id}", flush=True)

                            # Добавляем найденный кусок в unique_chunks, если его там нет
                            existing_ids = {c.get("chunk_id") for c in unique_chunks}
                            if best_chunk_id not in existing_ids:
                                rc = re_chunks[0]
                                unique_chunks.insert(0, {
                                    "chunk_id": rc["chunk_id"],
                                    "filename": rc["filename"],
                                    "section_title": rc.get("source") or "Основной текст",
                                    "text": rc["text"],
                                    "score": 999.0
                                })
                    except Exception as e:
                        print(f"[CHAT] Ошибка пере-поиска по ответу: {e}", flush=True)

                if best_chunk_id:
                    for lst in (unique_chunks, chunks):
                        for c in lst:
                            if c.get('chunk_id') == best_chunk_id:
                                c['score'] = 999.0

                db.commit()

                return jsonify({
                    "response": answer,
                    "model": current_model,
                    "dialog_id": str(dialog.id),
                    "sources": unique_chunks if unique_chunks else chunks,
                    "best_chunk_id": best_chunk_id
                })
        except Exception as e:
            print(f"КРИТИЧЕСКАЯ ОШИБКА В ЧАТЕ: {e}", flush=True)
            return jsonify({"error": str(e)}), 500

    # ---------- GET ----------
    config = get_config()

    if demo:
        demo_folders, demo_files = get_user_projects(username)
        return render_template(
            "index.html",
            title="AI-чат",
            current_model=config.get("ai_model", "gigachat"),
            project_folders=demo_folders,
            project_files=demo_files,
            loaded_chat_messages=None,
            loaded_chat_id=None,
            server_run_id=SERVER_RUN_ID,
        )

    load_chat_id = request.args.get("load")
    loaded_chat_messages = None
    loaded_chat_id = None

    if load_chat_id:
        with get_db() as db:
            user = db.query(User).filter_by(username=username).one()
            dialog = db.query(Dialog).filter_by(id=load_chat_id, user_id=user.id).first()
            if dialog:
                msgs = db.query(Message).filter_by(dialog_id=dialog.id).order_by(Message.created_at).all()
                loaded_chat_messages = [
                    {"role": m.role, "content": m.content, "sources": m.sources or []}
                    for m in msgs
                ]
                loaded_chat_id = str(dialog.id)

    folders, files = get_user_projects(username)

    return render_template(
        "index.html",
        title="AI-чат",
        current_model=config.get("ai_model", "gigachat"),
        project_folders=folders,
        project_files=files,
        loaded_chat_messages=loaded_chat_messages,
        loaded_chat_id=loaded_chat_id,
        server_run_id=SERVER_RUN_ID,
    )