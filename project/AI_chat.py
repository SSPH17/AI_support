import uuid
import requests
import os
import json
from flask import Blueprint, render_template, request, jsonify
from openai import OpenAI
from settings import get_config
from rag_engine import search_context, search_in_file
from auth import login_required, current_user, get_user_role
from database.db import get_db
from database.models import User, Project, ProjectACL, Document, Dialog, Message, Chunk
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ai_chat_bp = Blueprint('ai_chat', __name__, template_folder='templates')

GIGACHAT_AUTH_KEY = os.getenv("GIGACHAT_AUTH_KEY")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")

def get_user_projects(username):
    with get_db() as db:
        user = db.query(User).filter_by(username=username).one_or_none()
        if not user:
            return [], []
        
        if user.role == "admin":
            projects = db.query(Project).all()
        else:
            acl_ids = db.query(ProjectACL.project_id).filter_by(user_id=user.id).subquery()
            projects = db.query(Project).filter(
                (Project.owner_id == user.id) | (Project.id.in_(acl_ids))
            ).all()
            
        folders = []
        files = []
        
        for p in projects:
            folders.append(p.slug)
            docs = db.query(Document).filter_by(project_id=p.id).all()
            for d in docs:
                files.append(f"{p.slug}/{d.filename}")
                
        root_docs = db.query(Document).filter(Document.project_id.is_(None)).all()
        for d in root_docs:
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
        "3. Если пользователь просит прочитать файл, ты ДОЛЖЕН выдать текст из блока КОНТЕКСТ. ЗАПРЕЩЕНО отвечать фразами вроде 'я не могу прочитать файл без перезагрузки', 'у меня нет доступа к файлу' или 'я не вижу изменений'. Система уже передала тебе актуальный текст файла в блоке КОНТЕКСТ ниже!\n" # <--- ДОБАВЛЕНА ЭТА СТРОКА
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
        auth_response = requests.post(auth_url, headers=headers, data=payload, verify=False)
        auth_response.raise_for_status()
        access_token = auth_response.json()['access_token']

        chat_headers = {'Accept': 'application/json', 'Authorization': f'Bearer {access_token}'}
        models_response = requests.get("https://gigachat.devices.sberbank.ru/api/v1/models", headers=chat_headers, verify=False)
        model_id = models_response.json()['data'][0]['id']

        chat_url = "https://gigachat.devices.sberbank.ru/api/v1/chat/completions"
        chat_headers['Content-Type'] = 'application/json'

        system_prompt = build_system_prompt(context, folder_list_str, file_list_str, files_count)
        messages = [{"role": "system", "content": system_prompt}]

        if history:
            # История уже содержит последнее сообщение пользователя
            for msg in history:
                messages.append({"role": msg["role"], "content": msg["content"]})
        else:
            # Если истории нет, добавляем только текущее сообщение
            messages.append({"role": "user", "content": user_message})

        messages.append({"role": "user", "content": user_message})

        chat_payload = {"model": model_id, "messages": messages, "temperature": 0.6, "max_tokens": 1500}
        chat_response = requests.post(chat_url, headers=chat_headers, json=chat_payload, verify=False)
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
            # История уже содержит последнее сообщение пользователя
            for msg in history:
                messages.append({"role": msg["role"], "content": msg["content"]})
        else:
            # Если истории нет, добавляем только текущее сообщение
            messages.append({"role": "user", "content": user_message})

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

            with get_db() as db:
                user = db.query(User).filter_by(username=username).one()

                if user.role == "admin":
                    allowed_projects = db.query(Project).all()
                else:
                    acl_ids = db.query(ProjectACL.project_id).filter_by(user_id=user.id).subquery()
                    allowed_projects = db.query(Project).filter(
                        (Project.owner_id == user.id) | (Project.id.in_(acl_ids))
                    ).all()
                
                allowed_ids = [p.id for p in allowed_projects]

                target_project_id = None
                target_doc_id = None

                if selected_file:
                    doc = db.query(Document).filter_by(rel_path=selected_file).first()
                    if doc and (doc.project_id is None or doc.project_id in allowed_ids):
                        target_doc_id = doc.id
                    else:
                        return jsonify({"error": "Нет доступа к выбранному файлу"}), 403
                elif selected_folder:
                    proj = db.query(Project).filter_by(slug=selected_folder).first()
                    if proj and proj.id in allowed_ids:
                        target_project_id = proj.id
                    else:
                        return jsonify({"error": "Нет доступа к выбранной папке"}), 403

                # Формируем данные о файлах ЗАРАНЕЕ
                folder_list_str = "\n".join([f"- {p.name}" for p in allowed_projects])
                files_list = []
                
                for p in allowed_projects:
                    docs = db.query(Document).filter_by(project_id=p.id).all()
                    for d in docs:
                        files_list.append(f"{p.slug}/{d.filename}")
                        
                root_docs = db.query(Document).filter(Document.project_id.is_(None)).all()
                for d in root_docs:
                    files_list.append(d.rel_path)
                    
                file_list_str = "\n".join([f"- {f}" for f in files_list])
                files_count = len(files_list)

                # 3. Сбор контекста (RAG)
                context = ""
                chunks = []
                
                target_doc = None
                user_msg_lower = user_message.lower()
                
                for f in files_list:
                    clean_f = f.split('/')[-1] 
                    if clean_f.lower() in user_msg_lower:
                        target_doc = db.query(Document).filter(Document.rel_path.like(f"%{f}%")).first()
                        break
                
                doc_to_read = target_doc_id or (target_doc.id if target_doc else None)

                if doc_to_read:
                    doc_obj = db.query(Document).filter_by(id=doc_to_read).first()
                    if doc_obj:
                        view_path = os.path.join('uploads', doc_obj.rel_path)
                        if os.path.exists(view_path):
                            try:
                                with open(view_path, 'r', encoding='utf-8', errors='replace') as f:
                                    raw_text = f.read()
                            except UnicodeDecodeError:
                                with open(view_path, 'r', encoding='cp1251', errors='replace') as f:
                                    raw_text = f.read()
                            
                            # Берем текст прямо с диска, игнорируя базу
                            context = f"[Из файла {doc_obj.rel_path}]:\n{raw_text}"
                            chunks = [{"source": doc_obj.rel_path, "text": raw_text}]
                        else:
                            # Если файла нет на диске, только тогда идем в базу
                            db_chunks = db.query(Chunk).filter_by(document_id=doc_to_read).order_by(Chunk.chunk_index).all()
                            if db_chunks:
                                context = f"[Из файла {doc_obj.rel_path}]:\n" + "\n\n".join([c.content for c in db_chunks])
                                chunks = [{"source": doc_obj.rel_path, "text": c.content} for c in db_chunks]
                else:
                    structural_keywords = ["сколько", "какие файлы", "список файлов", "какие есть", "всего файлов", "какие папки"]
                    is_structural = any(kw in user_msg_lower for kw in structural_keywords)
                    
                    if not is_structural:
                        search_proj_ids = [target_project_id] if target_project_id else allowed_ids
                        chunks = search_context(user_message, project_ids=search_proj_ids, top_k=6)
                        
                        if chunks:
                            context = "\n\n".join(f"[Из файла {c['source']}]:\n{c['text']}" for c in chunks)

                # 5. Генерация ответа
                config = get_config()
                current_model = config.get("ai_model", "gigachat")

                if current_model == "deepseek":
                    answer = generate_deepseek_response(user_message, history, context, file_list_str, files_count, folder_list_str)
                else:
                    answer = generate_gigachat_response(user_message, history, context, file_list_str, files_count, folder_list_str)

                # 6. Сохранение в БД
                dialog_id = data.get("dialog_id")
                dialog = None
                
                if dialog_id:
                    try:
                        dialog = db.query(Dialog).filter_by(id=dialog_id, user_id=user.id).first()
                    except Exception as e:
                        print(f"Ошибка поиска диалога: {e}")

                # Если диалог не найден (или его не передали) - создаем новый
                if not dialog:
                    title = user_message[:30] + "..." if len(user_message) > 30 else user_message
                    dialog = Dialog(user_id=user.id, title=title)
                    db.add(dialog)
                    db.flush() # Чтобы dialog.id присвоился сразу
                
                # Добавляем сообщения
                db.add(Message(dialog_id=dialog.id, role="user", content=user_message))
                db.add(Message(dialog_id=dialog.id, role="assistant", content=answer, model=current_model))
                
                # Обновляем время диалога, чтобы он поднялся вверх в истории
                from datetime import datetime
                dialog.updated_at = datetime.utcnow()
                
                db.commit() # Финальное сохранение
                
                return jsonify({
                    "response": answer,
                    "model": current_model,
                    "dialog_id": str(dialog.id)
                })
        except Exception as e:
            print(f"КРИТИЧЕСКАЯ ОШИБКА В ЧАТЕ: {e}")
            return jsonify({"error": str(e)}), 500

    # GET запрос
    config = get_config()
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