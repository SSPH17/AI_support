import os
import functools
from flask import (
    Blueprint, session, redirect, url_for, flash,
    request, jsonify, render_template
)

from database.db import get_db
from database.models import User, Project, ProjectACL, Document, DocumentACL

auth_bp = Blueprint('auth', __name__, template_folder='templates')

# ============================================================
#  ТЕКУЩИЙ ПОЛЬЗОВАТЕЛЬ + ДЕКОРАТОР
# ============================================================
def current_user():
    return session.get("user")

def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            if request.is_json or request.path.startswith("/api/"):
                return jsonify({"error": "Требуется вход"}), 401
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)
    return wrapped

# ============================================================
#  ПРОВЕРКА РОЛЕЙ И ПРАВ
# ============================================================
def get_user_role(username):
    if not username:
        return "viewer"
    with get_db() as db:
        user = db.query(User).filter_by(username=username).first()
        return user.role if user else "viewer"

def get_folder_permission(username, folder_rel_path):
    """Возвращает 'owner' | 'editor' | 'viewer' | None для папки."""
    if not username:
        return None
        
    with get_db() as db:
        user = db.query(User).filter_by(username=username).first()
        if not user:
            return None
        if user.role == "admin":
            return "owner"

        project = db.query(Project).filter_by(slug=folder_rel_path).first()
        if not project:
            return None
            
        if project.owner_id == user.id:
            return "owner"

        acl = db.query(ProjectACL).filter_by(project_id=project.id, user_id=user.id).first()
        if acl:
            return acl.level
            
        return None

def can_read(username, folder_rel_path):
    return get_folder_permission(username, folder_rel_path) in ("owner", "editor", "viewer")

def can_write(username, folder_rel_path):
    return get_folder_permission(username, folder_rel_path) in ("owner", "editor")

def can_delete(username, folder_rel_path):
    return get_folder_permission(username, folder_rel_path) == "owner"

# ============================================================
#  МАРШРУТЫ (Blueprint)
# ============================================================
@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        
        with get_db() as db:
            user = db.query(User).filter_by(username=username).first()
            
            # Проверяем, есть ли пользователь и совпадает ли пароль
            if user and user.password_hash == password:
                session["user"] = username
                flash(f"Добро пожаловать, {username}!", "success")
                return redirect(request.args.get("next") or url_for("home"))
                
        flash("Неверный логин или пароль.", "error")
    return render_template("index.html", title="Вход", login_page=True)

@auth_bp.route("/logout")
def logout():
    session.pop("user", None)
    flash("Вы вышли из системы.", "success")
    return redirect(url_for("home"))

@auth_bp.route("/admin/create_user", methods=["POST"])
@login_required
def create_user():
    if get_user_role(current_user()) != "admin":
        flash("Доступ запрещен.", "error")
        return redirect(url_for("home"))

    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    
    if username and password:
        with get_db() as db:
            if db.query(User).filter_by(username=username).first():
                flash(f"Пользователь {username} уже существует.", "error")
            else:
                new_user = User(username=username, password_hash=password, role="viewer")
                db.add(new_user)
                flash(f"Пользователь {username} создан с правами просмотра.", "success")
    
    return redirect(url_for("settings.settings"))