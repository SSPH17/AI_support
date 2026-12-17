import os
import re
import shutil
import threading
from datetime import datetime
from werkzeug.utils import secure_filename
from flask import Blueprint, render_template, request, redirect, url_for, flash

from auth import login_required, current_user, get_allowed_projects, is_demo_mode
from database.db import get_db
from database.models import User, Project, ProjectACL, Document, Chunk, DocumentACL
from indexing import index_document

# Настройки
UPLOAD_FOLDER = 'uploads'
TEMP_FOLDER = '.temp_uploads'
ALLOWED_EXTENSIONS = {'.md', '.markdown', '.txt'}
VALID_STATUSES = ["Ожидает обработки", "Обрабатывается", "Готов к поиску", "Ошибка обработки"]

projects_bp = Blueprint('projects', __name__, template_folder='templates')

# --- Вспомогательные функции ---
def safe_filename(filename):
    filename = os.path.basename(filename.strip())
    filename = "".join(c for c in filename if c.isprintable() and c not in r'\/:*?"<>|')
    return filename

def is_allowed_file(filename):
    ext = os.path.splitext(filename)[1].lower()
    return ext in ALLOWED_EXTENSIONS

def slugify(name: str) -> str:
    slug = re.sub(r'[^a-zA-Z0-9а-яА-ЯёЁ]+', '-', name).strip('-').lower()
    return slug or "project"

def format_size(bytes_size):
    for unit in ['Б', 'КБ', 'МБ']:
        if bytes_size < 1024:
            return f"{bytes_size:.1f} {unit}" if unit != 'Б' else f"{bytes_size} Б"
        bytes_size /= 1024
    return f"{bytes_size:.2f} ГБ"

_active_processing = set()

def start_file_processing(doc_id: int, full_path: str):
    # Если этот файл УЖЕ в процессе, не запускаем второй поток
    if doc_id in _active_processing:
        print(f"⚠️ Поток для файла {doc_id} уже запущен. Пропускаем дубликат.")
        return
        
    _active_processing.add(doc_id)
    
    # Создаем функцию-обертку, чтобы в конце удалить ID из списка активных
    def _run_indexing():
        try:
            index_document(doc_id, full_path)
        finally:
            _active_processing.discard(doc_id) # Убираем из списка после завершения

    thread = threading.Thread(target=_run_indexing, daemon=True)
    thread.start()

def get_document_permission(db, user, doc):
    if not doc: return None
    if user.role == "admin": return "owner"

    doc_acl = db.query(DocumentACL).filter_by(document_id=doc.id, user_id=user.id).first()
    if doc_acl:
        return doc_acl.level

    if doc.project_id:
        proj = db.query(Project).filter_by(id=doc.project_id).first()
        return get_user_permission(db, user, proj)

    return None

def get_user_permission(db, user, project):
    if not project: return None
    if user.role == "admin" or project.owner_id == user.id: return "owner"
    acl = db.query(ProjectACL).filter_by(project_id=project.id, user_id=user.id).first()
    if acl: return acl.level
    return None

def can_read(db, user, project):
    return get_user_permission(db, user, project) in ("owner", "editor", "viewer")

def can_write(db, user, project):
    return get_user_permission(db, user, project) in ("owner", "editor")

def can_delete(db, user, project):
    return get_user_permission(db, user, project) == "owner"


@projects_bp.route("/Projects", methods=["GET", "POST"])
@login_required
def projects():
    username = current_user()

        # ---------- ДЕМО-РЕЖИМ ----------
    if is_demo_mode():
        username = current_user()
        if not username:
            return redirect(url_for("auth.login", next=request.path))

        from auth import (
            demo_ensure_defaults,
            demo_load_users,
            demo_get_folder_permission as demo_fp,
            demo_set_folder_permission,
            demo_get_folders_for_user,
            DEMO_PROJECTS,
        )
        demo_ensure_defaults()

        current_folder = request.args.get("folder", "").strip("/\\")

        if request.method == "POST":
            action = request.form.get("action")

            if action == "set_acl":
                folder_path = request.form.get("folder_path", "").strip("/")
                target_user = request.form.get("username", "").strip()
                level = request.form.get("level", "viewer")
                if demo_fp(username, folder_path) == "owner":
                    if target_user in demo_load_users():
                        demo_set_folder_permission(target_user, folder_path, level)
                        flash(f"Доступ выдан: {target_user} → {level}.", "success")
                    else:
                        flash("Пользователь не найден.", "error")
                else:
                    flash("Нет прав на управление этой папкой.", "error")
                return redirect(url_for("projects.projects", folder=current_folder))

            flash("Демо-режим: изменение файлов и папок не сохраняется.", "error")
            return redirect(url_for("projects.projects", folder=current_folder))

        # GET
        folders = demo_get_folders_for_user(username)
        allowed_slugs = [f["path"] for f in folders]

        files = []
        for slug in allowed_slugs:
            for f in DEMO_PROJECTS[slug]["files"]:
                files.append({
                    "doc_id": f["rel_path"],
                    "rel_path": f["rel_path"],
                    "name": (f["filename"] if current_folder else f"{DEMO_PROJECTS[slug]['name']} / {f['filename']}"),
                    "size": f"{len(f.get('content', ''))} Б",
                    "date": "01.01.2025 00:00",
                    "status": "Готов к поиску",
                    "status_index": 2,
                    "folder": slug,
                })

        view_filename = request.args.get("path", "") or request.args.get("view", "")
        viewed_file = None
        if view_filename:
            for slug in allowed_slugs:
                for f in DEMO_PROJECTS[slug]["files"]:
                    if f["rel_path"] == view_filename:
                        viewed_file = {
                            "doc_id": f["rel_path"],
                            "name": f["rel_path"],
                            "content": f.get("content", ""),
                            "can_edit": demo_fp(username, slug) in ("owner", "editor"),
                        }
                        break

        all_users = list(demo_load_users().keys())

        return render_template(
            "index.html", title="Проекты",
            folders=folders, files=files,
            current_folder=current_folder, parent_folder=None,
            valid_statuses=VALID_STATUSES, viewed_file=viewed_file,
            conflict_data=None, descriptions={},
            get_folder_permission=lambda u, p: demo_fp(u, p),
            all_users=all_users,
        )

    # ---------- ОБЫЧНЫЙ РЕЖИМ ----------
    current_folder = request.args.get("folder", "").strip("/\\")

    with get_db() as db:
        user = db.query(User).filter_by(username=username).first()

        current_project = None
        if current_folder:
            current_project = db.query(Project).filter_by(slug=current_folder).first()
            if not current_project or not can_read(db, user, current_project):
                flash("Нет доступа к этой папке.", "error")
                return redirect(url_for("projects.projects"))

        if request.method == "POST":
            action = request.form.get("action")

            if action == "create_folder":
                folder_name = request.form.get("folder_name", "").strip()
                if folder_name:
                    slug = slugify(folder_name)
                    base_slug = slug
                    counter = 1
                    while db.query(Project).filter_by(slug=slug).first():
                        slug = f"{base_slug}-{counter}"
                        counter += 1
                    new_project = Project(name=folder_name, slug=slug, owner_id=user.id)
                    db.add(new_project)
                    os.makedirs(os.path.join(UPLOAD_FOLDER, slug), exist_ok=True)
                    flash(f"Проект «{folder_name}» создан.", "success")
                return redirect(url_for("projects.projects", folder=current_folder))

            elif action == "upload_file":
                uploaded_files = request.files.getlist("files")
                valid_files = [f for f in uploaded_files if f and f.filename]
                if not valid_files:
                    flash("Не выбрано ни одного файла.", "error")
                    return redirect(url_for("projects.projects", folder=current_folder))

                success_count = 0
                docs_to_process = []
                for file in valid_files:
                    raw_path = file.filename.replace("\\", "/")
                    path_parts = [safe_filename(p) for p in raw_path.split("/") if p]
                    if not path_parts: continue

                    filename = path_parts[-1]
                    if not is_allowed_file(filename) or filename.startswith("."):
                        continue

                    if len(path_parts) > 1:
                        project_name = path_parts[0]
                        rel_file_path = "/".join(path_parts[1:])
                        proj_slug = slugify(project_name)
                        proj = db.query(Project).filter_by(slug=proj_slug).first()
                        if not proj:
                            proj = Project(name=project_name, slug=proj_slug, owner_id=user.id)
                            db.add(proj)
                            db.flush()
                            os.makedirs(os.path.join(UPLOAD_FOLDER, proj_slug), exist_ok=True)
                        proj_id = proj.id
                        dest_dir = os.path.join(UPLOAD_FOLDER, proj_slug, os.path.dirname(rel_file_path))
                        dest_path = os.path.join(UPLOAD_FOLDER, proj_slug, rel_file_path)
                        rel_path_db = f"{proj_slug}/{rel_file_path}"
                    elif current_folder:
                        proj = current_project
                        proj_id = proj.id
                        rel_file_path = filename
                        dest_dir = os.path.join(UPLOAD_FOLDER, proj.slug)
                        dest_path = os.path.join(UPLOAD_FOLDER, proj.slug, rel_file_path)
                        rel_path_db = f"{proj.slug}/{rel_file_path}"
                    else:
                        proj_id = None
                        rel_file_path = filename
                        dest_dir = UPLOAD_FOLDER
                        dest_path = os.path.join(dest_dir, filename)
                        rel_path_db = filename

                    os.makedirs(dest_dir, exist_ok=True)
                    file.save(dest_path)

                    doc = db.query(Document).filter_by(rel_path=rel_path_db).first()
                    if doc:
                        doc.status = "pending"
                        doc.version += 1
                        doc.size_bytes = os.path.getsize(dest_path)
                        doc.project_id = proj_id
                    else:
                        doc = Document(
                            project_id=proj_id,
                            filename=filename,
                            rel_path=rel_path_db,
                            size_bytes=os.path.getsize(dest_path),
                            status="pending"
                        )
                        db.add(doc)

                    db.flush()
                    docs_to_process.append({"id": doc.id, "path": dest_path}) 
                    success_count += 1


                if success_count > 0:
                    db.commit()
                    flash(f"Успешно загружено файлов: {success_count}.", "success")
                    for item in docs_to_process:
                        start_file_processing(item["id"], item["path"])
                else:
                    flash("Нет подходящих файлов (.md, .txt).", "error")
                    
                return redirect(url_for("projects.projects", folder=current_folder)) # <--- ДОБАВИТЬ ЭТО

            elif action == "delete_file":
                doc_id = request.form.get("doc_id")
                filename_from_form = request.form.get("filename", "").strip()

                doc = None
                if doc_id:
                    doc = db.query(Document).filter_by(id=doc_id).first()

                if not doc and filename_from_form:
                    if current_project:
                        doc = db.query(Document).filter_by(project_id=current_project.id, filename=filename_from_form).first()
                    else:
                        doc = db.query(Document).filter_by(project_id=None, filename=filename_from_form).first()

                if doc:
                    proj = db.query(Project).filter_by(id=doc.project_id).first() if doc.project_id else None
                    if (proj is None and user.role == "admin") or (proj and can_write(db, user, proj)):
                        file_path = os.path.join(UPLOAD_FOLDER, doc.rel_path)
                        if os.path.exists(file_path):
                            try:
                                os.remove(file_path)
                            except Exception as e:
                                print(f"Не удалось удалить файл с диска: {e}")

                        try:
                            db.query(Chunk).filter(Chunk.document_id == doc.id).delete(synchronize_session=False)
                            db.query(DocumentACL).filter(DocumentACL.document_id == doc.id).delete(synchronize_session=False)
                            db.delete(doc)
                            db.commit()
                        except Exception as e:
                            db.rollback()
                            print(f"❌ Ошибка удаления файла {doc.rel_path}: {e}")
                            flash("Ошибка при удалении файла. Изменения отменены.", "error")
                            return redirect(url_for("projects.projects", folder=current_folder))

                        flash("Файл удалён.", "success")
                    else:
                        flash("Нет прав на удаление.", "error")
                else:
                    flash("Файл не найден.", "error")
                return redirect(url_for("projects.projects", folder=current_folder))

            elif action == "delete_folder":
                folder_slug = request.form.get("folder_slug") or request.form.get("folder_name")
                if folder_slug:
                    proj = db.query(Project).filter_by(slug=folder_slug).first()
                    if proj and can_delete(db, user, proj):
                        proj_id = proj.id
                        proj_path = os.path.join(UPLOAD_FOLDER, proj.slug)

                        try:
                            doc_ids = [d.id for d in db.query(Document.id).filter_by(project_id=proj_id).all()]

                            if doc_ids:
                                db.query(Chunk).filter(Chunk.document_id.in_(doc_ids)).delete(synchronize_session=False)
                            db.query(Chunk).filter(Chunk.project_id == proj_id).delete(synchronize_session=False)

                            if doc_ids:
                                db.query(DocumentACL).filter(DocumentACL.document_id.in_(doc_ids)).delete(synchronize_session=False)

                            db.query(Document).filter(Document.project_id == proj_id).delete(synchronize_session=False)
                            db.query(ProjectACL).filter(ProjectACL.project_id == proj_id).delete(synchronize_session=False)

                            db.delete(proj)
                            db.commit()
                        except Exception as e:
                            db.rollback()
                            print(f"❌ Ошибка удаления проекта {folder_slug}: {e}")
                            flash("Ошибка при удалении проекта. Изменения отменены.", "error")
                            return redirect(url_for("projects.projects"))

                        if os.path.exists(proj_path):
                            try:
                                shutil.rmtree(proj_path, ignore_errors=True)
                            except Exception as e:
                                print(f"⚠️ Не удалось удалить папку с диска {proj_path}: {e}")

                        flash("Проект удалён.", "success")
                    else:
                        flash("Нет прав или папка не найдена.", "error")
                return redirect(url_for("projects.projects"))

            elif action == "rename_folder":
                old_name = request.form.get("old_name")
                new_name = request.form.get("new_name", "").strip()
                if old_name and new_name:
                    proj = db.query(Project).filter_by(slug=old_name).first()
                    if proj and can_write(db, user, proj):
                        old_slug = proj.slug
                        new_slug = slugify(new_name)

                        old_dir = os.path.join(UPLOAD_FOLDER, old_slug)
                        new_dir = os.path.join(UPLOAD_FOLDER, new_slug)
                        if os.path.exists(old_dir):
                            os.rename(old_dir, new_dir)

                        proj.name = new_name
                        proj.slug = new_slug

                        docs = db.query(Document).filter_by(project_id=proj.id).all()
                        for d in docs:
                            d.rel_path = d.rel_path.replace(f"{old_slug}/", f"{new_slug}/", 1)

                        flash("Папка успешно переименована.", "success")
                    else:
                        flash("Ошибка прав или папка не найдена.", "error")
                return redirect(url_for("projects.projects"))

            elif action == "set_acl":
                folder_path = request.form.get("folder_path", "").strip("/")
                target_user = request.form.get("username", "").strip()
                level = request.form.get("level", "viewer")

                project = db.query(Project).filter_by(slug=folder_path).first()
                if project and can_delete(db, user, project):
                    target_u = db.query(User).filter_by(username=target_user).first()
                    if target_u:
                        acl = db.query(ProjectACL).filter_by(project_id=project.id, user_id=target_u.id).first()
                        if acl:
                            acl.level = level
                        else:
                            db.add(ProjectACL(project_id=project.id, user_id=target_u.id, level=level))
                        flash(f"Доступ выдан: {target_user} → {level}.", "success")
                    else:
                        flash("Пользователь не найден.", "error")
                else:
                    flash("Нет прав на управление этой папкой.", "error")
                return redirect(url_for("projects.projects", folder=current_folder))

            elif action == "save_file":
                doc_id = request.form.get("doc_id")
                new_content = request.form.get("content", "")

                new_content = new_content.replace('\r\n', '\n')
                new_content = new_content.strip()

                doc = db.query(Document).filter_by(id=doc_id).first()
                if doc:
                    can_edit = False
                    if doc.project_id is None:
                        if user.role == "admin":
                            can_edit = True
                    else:
                        proj = db.query(Project).filter_by(id=doc.project_id).first()
                        if proj and can_write(db, user, proj):
                            can_edit = True

                    if can_edit:
                        file_path = os.path.join(UPLOAD_FOLDER, doc.rel_path)
                        if os.path.exists(file_path):
                            with open(file_path, "w", encoding="utf-8", newline='\n') as f:
                                f.write(new_content)

                            doc.status = "ready"
                            doc.version += 1
                            doc.size_bytes = os.path.getsize(file_path)
                            db.commit()

                            start_file_processing(doc.id, file_path)
                            flash("Файл сохранён и отправлен на переиндексацию.", "success")
                        else:
                            flash("Файл не найден на диске.", "error")
                    else:
                        flash("Нет прав на редактирование файла.", "error")
                return redirect(url_for("projects.projects", folder=current_folder, view=doc.rel_path if doc else ""))

            elif action == "set_file_acl":
                doc_id = request.form.get("doc_id")
                target_user = request.form.get("username", "").strip()
                level = request.form.get("level", "viewer")

                doc = db.query(Document).filter_by(id=doc_id).first()
                if doc:
                    perm = get_document_permission(db, user, doc)
                    if user.role == "admin" or perm == "owner":
                        target_u = db.query(User).filter_by(username=target_user).first()
                        if target_u:
                            acl = db.query(DocumentACL).filter_by(document_id=doc.id, user_id=target_u.id).first()
                            if acl:
                                acl.level = level
                            else:
                                db.add(DocumentACL(document_id=doc.id, user_id=target_u.id, level=level))
                            flash(f"Права на файл {doc.filename} для {target_user} изменены на {level}.", "success")
                        else:
                            flash("Пользователь не найден.", "error")
                    else:
                        flash("Нет прав на управление этим файлом.", "error")
                return redirect(url_for("projects.projects", folder=current_folder))

        # ===== GET =====
        view_filename = request.args.get("path", "") or request.args.get("view", "")
        highlight_text = request.args.get("highlight", "")
        chunk_id = request.args.get("chunk_id")
        
        # Инициализируем пустой строкой, чтобы не было ошибки
        chunk_text = "" 
        viewed_file = None

        # Если пришел ID куска, достаем его из базы
        if chunk_id:
            chunk = db.query(Chunk).filter_by(id=chunk_id).first()
            if chunk:
                chunk_text = chunk.content
                if not highlight_text:
                    highlight_text = chunk_text

        if view_filename:
            doc = db.query(Document).filter_by(rel_path=view_filename).first()

            if doc:
                perm = get_document_permission(db, user, doc)

                if perm not in ("owner", "editor", "viewer"):
                    flash("Файл не найден или у вас нет прав на его просмотр.", "error")
                    return redirect(url_for("projects.projects", folder=current_folder))

                view_path = os.path.join(UPLOAD_FOLDER, doc.rel_path)
                if os.path.isfile(view_path):
                    try:
                        with open(view_path, "r", encoding="utf-8") as f:
                            content = f.read()
                    except UnicodeDecodeError:
                        with open(view_path, "r", encoding="cp1251", errors="replace") as f:
                            content = f.read()

                    can_edit = perm in ("owner", "editor")

                    viewed_file = {
                        "doc_id": doc.id,
                        "name": doc.rel_path,
                        "content": content,
                        "can_edit": can_edit
                    }

        folders = []
        files = []

        if current_project:
            docs = db.query(Document).filter_by(project_id=current_project.id).all()
        else:
            access_ids = [p.id for p in get_allowed_projects(db, user)]
            query = db.query(Document)
            if user.role != "admin":
                query = query.filter((Document.project_id.is_(None)) | (Document.project_id.in_(access_ids)))
            docs = query.all()

        for d in docs:
            perm = get_document_permission(db, user, d)
            if perm == "deny":
                continue

            status_idx = VALID_STATUSES.index("Ожидает обработки")
            if d.status == "ready": status_idx = 2
            elif d.status == "processing": status_idx = 1
            elif d.status == "error": status_idx = 3

            proj = db.query(Project).filter_by(id=d.project_id).first() if d.project_id else None

            if proj is None:
                display_name = d.filename
            elif current_project:
                display_name = d.filename
            else:
                display_name = f"{proj.name} / {d.filename}"

            files.append({
                "doc_id": d.id,
                "rel_path": d.rel_path,
                "name": display_name,
                "size": format_size(d.size_bytes),
                "date": d.uploaded_at.strftime("%d.%m.%Y %H:%M"),
                "status": "Готов к поиску" if d.status == "ready" else d.status,
                "status_index": status_idx,
                "folder": proj.slug if proj else ""
            })

        if not current_project:
            for p in get_allowed_projects(db, user):
                folders.append({"name": p.name, "path": p.slug, "is_empty": False})

        all_users = [u.username for u in db.query(User).all()]

        return render_template(
            "index.html", title="Проекты", folders=folders, files=files,
            current_folder=current_folder, parent_folder=None,
            valid_statuses=VALID_STATUSES, viewed_file=viewed_file,
            conflict_data=None, descriptions={},
            get_folder_permission=lambda u, p: get_user_permission(db, user, db.query(Project).filter_by(slug=p).first()),
            all_users=all_users,
            highlight_text=highlight_text,
            chunk_text=chunk_text
        )