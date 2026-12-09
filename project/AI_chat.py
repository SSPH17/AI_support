import uuid
import requests
import os
import json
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

GIGACHAT_AUTH_KEY = os.getenv("GIGACHAT_AUTH_KEY")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")

# Демо-данные (только для отображения, не сохраняются)
DEMO_FOLDERS = ["demo-project"]
DEMO_FILES = ["demo-project/readme.md", "demo-project/notes.txt"]


def get_user_projects(username):
    if is_demo_mode():
        return DEMO_FOLDERS, DEMO_FILES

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
        "Ты — ИИ-ассистент системы TeamDocs AI. Твоя задача — отвечать на вопросы, ИСПОЛЬЗУЯ ТОЛЬКО ПРЕДОСТАВЛЕННЫЙ КОНТЕКСТ.\n\n"
        "КАТЕГОРИЧЕСКИЕ ПРАВИЛА:\n"
        "1. Если вопрос касается содержимого файлов, ты ОБЯЗАН найти ответ ВНУТРИ блоков <<< ... >>> в разделе КОНТЕКСТ.\n"
        "2. ЗАПРЕЩЕНО использовать твои внутренние знания об окружающем мире или книгах, если их нет в контексте. Если в контексте написано 'Тарас убил Андрия', ты пишешь это. Если в контексте написано 'Тарас убил инопланетянина', ты пишешь это, даже если знаешь, что это неправда.\n"
        "3. Если в предоставленном КОНТЕКСТЕ нет прямого ответа на вопрос, ты должен ответить ровно одну фразу: «В загруженных документах этой информации нет». Никаких 'однако' или 'известно, что'.\n"
        "4. ОБЯЗАТЕЛЬНОЕ ПРАВИЛО: Если ты используешь информацию из блока КОНТЕКСТ, ты ОБЯЗАН в самом конце ответа написать источник и ТОЧНУЮ ЦИТАТУ из текста (ровно 5-10 слов), строго в формате:\n"
        "[[SOURCE: имя_файла | ТОЧНАЯ ЦИТАТА]]\n"
        "Пример: [[SOURCE: Тарас Бульба.txt | Стой и не шевелись! Я тебя породил]]\n"
        "Цитата должна быть скопирована БЕЗ ИЗМЕНЕНИЙ из предоставленного текста. Не пересказывай, копируй символ в символ. Если не можешь скопировать, напиши 'ЦИТАТА'.\n"
        "5. Если вопрос про структуру (сколько файлов, какие папки), отвечай, используя блоки «ИНФОРМАЦИЯ О ФАЙЛАХ» и «СПИСОК РЕАЛЬНЫХ ПАПОК», и НЕ ставь тег [[SOURCE]].\n\n"
        "6. Если в разных кусках контекста встречаются разные формы имени одного персонажа (например, «Маша» и «Мария Кириловна»), используй наиболее полный вариант из текста.\n\n"
        "7. Если прямого ответа в одном куске нет, но он складывается из логики нескольких кусков контекста (например, в одном упоминается имя, а в другом событие), собери ответ из этих фактов.\n\n"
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
            # Берем только последние 4 сообщения (2 пары "вопрос-ответ")
            for msg in history[-4:]:
                messages.append({"role": msg["role"], "content": msg["content"]})
        messages.append({"role": "user", "content": user_message})

        chat_payload = {"model": model_id, "messages": messages, "temperature": 0.1, "max_tokens": 1500}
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
            # Берем только последние 4 сообщения (2 пары "вопрос-ответ")
            for msg in history[-4:]:
                messages.append({"role": msg["role"], "content": msg["content"]})
        messages.append({"role": "user", "content": user_message})

        response = client.chat.completions.create(
            model="deepseek-chat", messages=messages, temperature=0.1, max_tokens=1500
        )
        return response.choices[0].message.content
    except Exception as e:
        return f"Ошибка DeepSeek: {str(e)}"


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

            config = get_config()
            current_model = config.get("ai_model", "gigachat")

            # ---------- ДЕМО-РЕЖИМ: без БД, без RAG ----------
            if demo:
                folder_list_str = "\n".join(f"- {f}" for f in DEMO_FOLDERS)
                file_list_str = "\n".join(f"- {f}" for f in DEMO_FILES)
                files_count = len(DEMO_FILES)
                context = ""

                if current_model == "deepseek":
                    answer = generate_deepseek_response(user_message, history, context, file_list_str, files_count, folder_list_str)
                else:
                    answer = generate_gigachat_response(user_message, history, context, file_list_str, files_count, folder_list_str)

                return jsonify({
                    "response": answer,
                    "model": current_model,
                    "dialog_id": None,
                    "demo": True,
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

                # --- Полный список доступных файлов ---
                docs = []
                if allowed_ids:
                    docs = db.query(Document).filter(Document.project_id.in_(allowed_ids)).all()
                root_docs = db.query(Document).filter(Document.project_id.is_(None)).all()

                files_list = []
                for d in docs + root_docs:
                    if d.id in denied_ids:
                        continue
                    files_list.append(d.rel_path)

                # --- Файлы в выбранной области (для промпта) ---
                if selected_file:
                    scoped_files = [selected_file] if selected_file in files_list else []
                elif selected_folder:
                    prefix = f"{selected_folder}/"
                    scoped_files = [f for f in files_list if f.startswith(prefix)]
                else:
                    scoped_files = list(files_list)

                # --- Папки в выбранной области ---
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

                # --- Автоопределение файла по имени ---
                target_doc = None
                user_msg_lower = user_message.lower()

                for f in files_list:
                    clean_f = f.split('/')[-1].lower()
                    if len(clean_f) < 4 or clean_f not in user_msg_lower:
                        continue
                    candidate = db.query(Document).filter_by(rel_path=f).first()
                    if not candidate:
                        continue
                    if candidate.project_id is None or candidate.project_id in allowed_ids:
                        target_doc = candidate
                        break

                doc_to_read = target_doc_id or (target_doc.id if target_doc else None)

                # --- Сбор контекста (RAG) ---
                context = ""
                chunks = []

                structural_keywords = ["сколько", "какие файлы", "список файлов", "какие есть", "всего файлов", "какие папки"]
                is_structural = (
                    len(user_msg_lower) < 60
                    and any(kw in user_msg_lower for kw in structural_keywords)
                    and not any(f.split('/')[-1].lower() in user_msg_lower for f in files_list)
                )

                if not is_structural:
                    # Если выбран конкретный файл - ищем только в нем (doc_to_read)
                    # Если выбрана папка - ищем в ее файлах (target_project_id)
                    search_doc_id = doc_to_read
                    search_proj_ids = [target_project_id] if target_project_id else None
                    
                    # ВСЕГДА используем умный поиск по векторам!
                    chunks = search_context(user_message, project_ids=search_proj_ids, document_id=search_doc_id, top_k=6)

                    if chunks:
                        # --- УМНОЕ СКЛЕИВАНИЕ СОСЕДНИХ КУСКОВ ---
                        expanded_chunks = []
                        for c in chunks:
                            expanded_chunks.append(c)
                            
                            # Достаем объект чанка из БД по его ID, чтобы узнать chunk_index
                            curr_chunk_obj = db.query(Chunk).filter_by(id=c["chunk_id"]).first()
                            if not curr_chunk_obj:
                                continue
                                
                            doc_id = curr_chunk_obj.document_id
                            chunk_idx = curr_chunk_obj.chunk_index
                            
                            # Берем предыдущий кусок
                            prev_chunk = db.query(Chunk).filter_by(document_id=doc_id, chunk_index=chunk_idx - 1).first()
                            if prev_chunk:
                                expanded_chunks.append({
                                    "chunk_id": prev_chunk.id, # <--- ДОБАВИЛИ ID
                                    "filename": prev_chunk.filename,
                                    "section_title": prev_chunk.section_title,
                                    "text": prev_chunk.content
                                })
                            
                            # Берем следующий кусок
                            next_chunk = db.query(Chunk).filter_by(document_id=doc_id, chunk_index=chunk_idx + 1).first()
                            if next_chunk:
                                expanded_chunks.append({
                                    "chunk_id": next_chunk.id, # <--- ДОБАВИЛИ ID
                                    "filename": next_chunk.filename,
                                    "section_title": next_chunk.section_title,
                                    "text": next_chunk.content
                                })

                        # Убираем дубликаты
                        unique_chunks = []
                        seen_texts = set()
                        for c in expanded_chunks:
                            if c["text"] not in seen_texts:
                                unique_chunks.append(c)
                                seen_texts.add(c["text"])

                        # Формируем контекст
                        context_parts = []
                        for c in unique_chunks:
                            file_name = c.get('filename', 'Неизвестный файл')
                            section = c.get('section_title')
                            if not section or section == "None" or section == "null":
                                section = "Основной текст"
                            
                            text = c.get('text', '')
                            context_parts.append(f"--- ИСТОЧНИК: {file_name} (Раздел: {section}) ---\n<<<\n{text}\n>>>")
                        
                        context = "\n\n".join(context_parts)

                # --- Генерация ответа ---
                if current_model == "deepseek":
                    answer = generate_deepseek_response(user_message, history, context, file_list_str, files_count, folder_list_str)
                else:
                    answer = generate_gigachat_response(user_message, history, context, file_list_str, files_count, folder_list_str)

                # --- Сохранение в БД ---
                dialog_id = data.get("dialog_id")
                dialog = None

                if dialog_id:
                    try:
                        dialog = db.query(Dialog).filter_by(id=dialog_id, user_id=user.id).first()
                    except Exception as e:
                        print(f"Ошибка поиска диалога: {e}")

                if not dialog:
                    title = user_message[:30] + "..." if len(user_message) > 30 else user_message
                    dialog = Dialog(user_id=user.id, title=title)
                    db.add(dialog)
                    db.flush()

                db.add(Message(dialog_id=dialog.id, role="user", content=user_message))
                db.add(Message(dialog_id=dialog.id, role="assistant", content=answer, model=current_model))

                from datetime import datetime, timezone
                dialog.updated_at = datetime.now(timezone.utc)

                db.commit()

                return jsonify({
                    "response": answer,
                    "model": current_model,
                    "dialog_id": str(dialog.id),
                    "sources": unique_chunks
                })
        except Exception as e:
            print(f"КРИТИЧЕСКАЯ ОШИБКА В ЧАТЕ: {e}")
            return jsonify({"error": str(e)}), 500

    # ---------- GET ----------
    config = get_config()

    if demo:
        return render_template(
            "index.html",
            title="AI-чат",
            current_model=config.get("ai_model", "gigachat"),
            project_folders=DEMO_FOLDERS,
            project_files=DEMO_FILES,
            loaded_chat_messages=None,
            loaded_chat_id=None,
        )

    load_chat_id = request.args.get("load")
    loaded_chat_messages = None
    loaded_chat_id = None

    if load_chat_id:
        with get_db() as db:
            user = db.query(User).filter_by(username=username).one()
            dialog = db.query(Dialog).filter_by(id=load_chat_id, user_id=user.id).first()
            if dialog:
                msgs = db.query(Message).filter_by(dialog_id=dialog.id).order_by(Message.id).all()
                loaded_chat_messages = [{"role": m.role, "content": m.content} for m in msgs]
                loaded_chat_id = str(dialog.id)

    folders, files = get_user_projects(username)

    return render_template(
        "index.html",
        title="AI-чат",
        current_model=config.get("ai_model", "gigachat"),
        project_folders=folders,
        project_files=files,
        loaded_chat_messages=loaded_chat_messages,
        loaded_chat_id=loaded_chat_id
    )