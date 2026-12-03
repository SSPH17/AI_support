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
    ctx = context if context else "(Контекст из файлов не предоставлен или файлы пусты)."
    files_info = f"В системе загружено файлов: {files_count}.\nСписок файлов:\n{file_list_str}" if file_list_str else "Файлов нет."
    folders_info = f"СПИСОК РЕАЛЬНЫХ ПАПОК (ПРОЕКТОВ) В СИСТЕМЕ:\n{folder_list_str}" if folder_list_str else "Папок нет."

    return (
        "Ты — умный и дружелюбный ИИ-ассистент системы TeamDocs AI. Твоя задача — помогать пользователю.\n\n"
        "ПРАВИЛА ОБЩЕНИЯ:\n"
        "1. Ты можешь свободно общаться, здороваться и отвечать на общие вопросы.\n"
        "2. КРИТИЧЕСКИ ВАЖНО: Если вопрос касается содержимого файлов (что написано, о чем текст, перескажи, найди), ты ОБЯЗАН отвечать ТОЛЬКО на основе блока КОНТЕКСТ.\n"
        "3. Если пользователь просит прочитать файл, ты ДОЛЖЕН выдать текст из блока КОНТЕКСТ. ЗАПРЕЩЕНО отвечать фразами вроде 'я не могу прочитать файл без перезагрузки', 'у меня нет доступа к файлу' или 'я не вижу изменений'. Система уже передала тебе актуальный текст файла в блоке КОНТЕКСТ ниже!\n"
        "4. ОБЯЗАТЕЛЬНОЕ ПРАВИЛО: Если ты используешь информацию из блока КОНТЕКСТ, ты ОБЯЗАН в самом конце ответа написать источник строго в формате:\n"
        "[[SOURCE: имя_файла]]\n"
        "Пример: [[SOURCE: README.md]]\n"
        "Если ты берешь информацию из нескольких файлов, напиши тег для каждого файла с новой строки.\n"
        "5. Если в КОНТЕКСТЕ нет ответа, честно скажи: «В загруженных документах этой информации нет».\n"
        "6. Если вопрос про структуру (сколько файлов, какие папки), отвечай, используя блоки «ИНФОРМАЦИЯ О ФАЙЛАХ» и «СПИСОК РЕАЛЬНЫХ ПАПОК», и НЕ ставь тег [[SOURCE]].\n\n"
        f"--- ИНФОРМАЦИЯ О ФАЙЛАХ ---\n{files_info}\n\n"
        f"--- {folders_info} ---\n\n"
        f"--- ТЕКСТОВЫЙ КОНТЕКСТ ИЗ ФАЙЛОВ ---\n{ctx}\n--- КОНЕЦ КОНТЕКСТА ---"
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
            for msg in history:
                messages.append({"role": msg["role"], "content": msg["content"]})
        else:
            messages.append({"role": "user", "content": user_message})

        chat_payload = {"model": model_id, "messages": messages, "temperature": 0.6, "max_tokens": 1500}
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
            for msg in history:
                messages.append({"role": msg["role"], "content": msg["content"]})
        else:
            messages.append({"role": "user", "content": user_message})

        response = client.chat.completions.create(
            model="deepseek-chat", messages=messages, temperature=0.6, max_tokens=1500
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
                    if len(clean_f) < 4:
                        continue
                    if clean_f not in user_msg_lower:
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

                if doc_to_read:
                    doc_obj = db.query(Document).filter_by(id=doc_to_read).first()
                    if doc_obj:
                        if doc_obj.project_id is not None and doc_obj.project_id not in allowed_ids:
                            return jsonify({"error": "Нет доступа к выбранному файлу"}), 403

                        view_path = os.path.join('uploads', doc_obj.rel_path)
                        if os.path.exists(view_path):
                            try:
                                with open(view_path, 'r', encoding='utf-8', errors='replace') as f:
                                    raw_text = f.read()
                            except UnicodeDecodeError:
                                with open(view_path, 'r', encoding='cp1251', errors='replace') as f:
                                    raw_text = f.read()

                            context = f"[Из файла {doc_obj.rel_path}]:\n{raw_text}"
                            chunks = [{"source": doc_obj.rel_path, "text": raw_text}]
                        else:
                            db_chunks = db.query(Chunk).filter_by(document_id=doc_to_read).order_by(Chunk.chunk_index).all()
                            if db_chunks:
                                context = f"[Из файла {doc_obj.rel_path}]:\n" + "\n\n".join([c.content for c in db_chunks])
                                chunks = [{"source": doc_obj.rel_path, "text": c.content} for c in db_chunks]
                else:
                    structural_keywords = ["сколько", "какие файлы", "список файлов", "какие есть", "всего файлов", "какие папки"]
                    is_structural = any(kw in user_msg_lower for kw in structural_keywords)

                    if not is_structural:
                        search_proj_ids = [target_project_id] if target_project_id else None
                        chunks = search_context(user_message, project_ids=search_proj_ids, top_k=6)

                        if chunks:
                            context = "\n\n".join(f"[Из файла {c['source']}]:\n{c['text']}" for c in chunks)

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

                from datetime import datetime
                dialog.updated_at = datetime.utcnow()

                db.commit()

                return jsonify({
                    "response": answer,
                    "model": current_model,
                    "dialog_id": str(dialog.id)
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
                msgs = db.query(Message).filter_by(dialog_id=dialog.id).order_by(Message.created_at).all()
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