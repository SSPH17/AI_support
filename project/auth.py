import os
import json
import functools
from flask import (
    Blueprint, session, redirect, url_for, flash,
    request, jsonify, render_template
)
from sqlalchemy import text
from werkzeug.security import generate_password_hash, check_password_hash

from database.db import get_db
from database.models import User, Project, ProjectACL, Document, DocumentACL

auth_bp = Blueprint('auth', __name__, template_folder='templates')

# ============================================================
#  ДЕМО-РЕЖИМ: JSON-ХРАНИЛИЩЕ ПОЛЬЗОВАТЕЛЕЙ И ACL
# ============================================================
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_DATA_FILE = os.path.join(_BASE_DIR, "demo_data.json")

DEMO_PROJECTS = {
    "demo-project": {
        "name": "Demo Project",
        "files": [
            {
                "filename": "readme.md",
                "rel_path": "demo-project/readme.md",
                "content": "# Demo Project\n\nЭто тестовый README.\nТут можно проверить, как ИИ ищет по тексту.\n",
            },
            {
                "filename": "notes.txt",
                "rel_path": "demo-project/notes.txt",
                "content": "Заметки к проекту.\n\nЗаметка 1: тест поиска.\nЗаметка 2: проверка прав доступа.\n",
            },
        ],
    },
    "secret-project": {
        "name": "Secret Project",
        "files": [
            {
                "filename": "secret.md",
                "rel_path": "secret-project/secret.md",
                "content": "# Секретный проект\n\nДоступ только для admin и тех, кому выдали права.\n",
            },
        ],
    },
}


def _load_data():
    if not os.path.exists(_DATA_FILE):
        return {"users": {}, "acl": {}}
    try:
        with open(_DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if "users" not in data:
            data["users"] = {}
        if "acl" not in data:
            data["acl"] = {}
        return data
    except Exception:
        return {"users": {}, "acl": {}}


def _save_data(data):
    with open(_DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def demo_load_users():
    return _load_data().get("users", {})


def demo_save_users(users):
    data = _load_data()
    data["users"] = users
    _save_data(data)


def demo_load_acl():
    return _load_data().get("acl", {})


def demo_save_acl(acl):
    data = _load_data()
    data["acl"] = acl
    _save_data(data)


def demo_ensure_defaults():
    data = _load_data()
    changed = False

    users = data.get("users", {})
    if "admin" not in users:
        users["admin"] = {
            "password_hash": generate_password_hash("admin"),
            "role": "admin",
        }
        changed = True

    acl = data.get("acl", {})
    for slug in DEMO_PROJECTS:
        if slug not in acl:
            acl[slug] = {}
            changed = True
        if "admin" not in acl[slug]:
            acl[slug]["admin"] = "owner"
            changed = True

    if changed:
        data["users"] = users
        data["acl"] = acl
        _save_data(data)
        print("✅ Демо-режим: demo_data.json обновлён (admin + ACL по умолчанию)")


def demo_verify_password(username, password):
    users = demo_load_users()
    u = users.get(username)
    if not u:
        return False
    h = u.get("password_hash", "")
    if h.startswith(("pbkdf2:", "scrypt:", "argon2:")):
        return check_password_hash(h, password)
    return h == password


def demo_create_user(username, password, role="viewer"):
    data = _load_data()
    users = data.get("users", {})
    if username in users:
        return False
    users[username] = {
        "password_hash": generate_password_hash(password),
        "role": role,
    }
    data["users"] = users
    _save_data(data)
    return True


def demo_get_role(username):
    users = demo_load_users()
    u = users.get(username)
    return u.get("role", "viewer") if u else None


def demo_get_folder_permission(username, slug):
    if not username:
        return None
    users = demo_load_users()
    u = users.get(username)
    if not u:
        return None
    if u.get("role") == "admin":
        return "owner"
    acl = demo_load_acl()
    return acl.get(slug, {}).get(username)


def demo_set_folder_permission(username, slug, level):
    data = _load_data()
    acl = data.get("acl", {})
    if slug not in acl:
        acl[slug] = {}
    acl[slug][username] = level
    data["acl"] = acl
    _save_data(data)


def demo_get_allowed_projects(username):
    users = demo_load_users()
    u = users.get(username)
    if not u:
        return []
    if u.get("role") == "admin":
        return list(DEMO_PROJECTS.keys())
    acl = demo_load_acl()
    result = []
    for slug in DEMO_PROJECTS:
        if acl.get(slug, {}).get(username) in ("owner", "editor", "viewer"):
            result.append(slug)
    return result


def demo_get_folders_for_user(username):
    allowed = demo_get_allowed_projects(username)
    return [
        {"name": DEMO_PROJECTS[slug]["name"], "path": slug, "is_empty": False}
        for slug in allowed
    ]


def demo_get_files_for_user(username):
    allowed = demo_get_allowed_projects(username)
    result = []
    for slug in allowed:
        for f in DEMO_PROJECTS[slug]["files"]:
            result.append(f["rel_path"])
    return result

# ============================================================
#  ХОЛОДНЫЙ СТАРТ / ДЕМО-РЕЖИМ
# ============================================================
_db_cache = {"checked": False, "available": False}


def db_available(force: bool = False) -> bool:
    if _db_cache["available"] and not force:
        return True
    try:
        with get_db() as db:
            db.execute(text("SELECT 1"))
        _db_cache["checked"] = True
        _db_cache["available"] = True
        return True
    except Exception as e:
        _db_cache["checked"] = True
        _db_cache["available"] = False
        print(f"[db] Недоступна: {e}")
        return False


def is_demo_mode() -> bool:
    env = os.getenv("DEMO_MODE", "").lower()
    if env in ("1", "true", "yes"):
        return True
    if env in ("0", "false", "no"):
        return False
    try:
        from settings import get_config
        setting = get_config().get("demo_mode", None)
        if setting is True:
            return True
        if setting is False:
            return False
    except Exception:
        pass
    return not db_available()


# ============================================================
#  ПРОВЕРКА ПАРОЛЕЙ (обычный режим)
# ============================================================
def _verify_password(stored_hash: str, password: str) -> tuple[bool, bool]:
    if not stored_hash:
        return False, False
    if stored_hash.startswith(("pbkdf2:", "scrypt:", "argon2:")):
        return check_password_hash(stored_hash, password), False
    return stored_hash == password, True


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
    if is_demo_mode():
        return demo_get_role(username) or "viewer"
    with get_db() as db:
        user = db.query(User).filter_by(username=username).first()
        return user.role if user else "viewer"


def get_allowed_projects(db, user):
    if not user:
        return []
    if user.role == "admin":
        return db.query(Project).all()
    acl_ids = db.query(ProjectACL.project_id).filter_by(user_id=user.id).subquery()
    return db.query(Project).filter(
        (Project.owner_id == user.id) | (Project.id.in_(acl_ids))
    ).all()


def get_folder_permission(username, folder_rel_path):
    if is_demo_mode():
        return demo_get_folder_permission(username, folder_rel_path)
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
        return acl.level if acl else None


def can_read(username, folder_rel_path):
    return get_folder_permission(username, folder_rel_path) in ("owner", "editor", "viewer")


def can_write(username, folder_rel_path):
    return get_folder_permission(username, folder_rel_path) in ("owner", "editor")


def can_delete(username, folder_rel_path):
    return get_folder_permission(username, folder_rel_path) == "owner"


# ============================================================
#  МАРШРУТЫ
# ============================================================
@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        authenticated = False

        if is_demo_mode():
            demo_ensure_defaults()
            if demo_verify_password(username, password):
                authenticated = True
        else:
            with get_db() as db:
                user = db.query(User).filter_by(username=username).first()
                if user:
                    is_valid, needs_upgrade = _verify_password(user.password_hash, password)
                    if is_valid:
                        if needs_upgrade:
                            user.password_hash = generate_password_hash(password)
                        authenticated = True

        if authenticated:
            session["user"] = username
            flash(f"Добро пожаловать, {username}!", "success")
            next_url = request.args.get("next", "")
            # Разрешаем только относительные пути, начинающиеся с одного "/"
            if next_url.startswith("/") and not next_url.startswith("//"):
                return redirect(next_url)
            return redirect(url_for("home"))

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
        return redirect(url_for("settings.settings"))

    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")

    if not username or not password:
        flash("Логин и пароль обязательны.", "error")
        return redirect(url_for("settings.settings"))

    if len(password) < 4:
        flash("Пароль должен быть не короче 4 символов.", "error")
        return redirect(url_for("settings.settings"))

    if is_demo_mode():
        if demo_create_user(username, password, role="viewer"):
            flash(f"Пользователь {username} создан с правами просмотра.", "success")
        else:
            flash(f"Пользователь {username} уже существует.", "error")
        return redirect(url_for("settings.settings"))

    with get_db() as db:
        if db.query(User).filter_by(username=username).first():
            flash(f"Пользователь {username} уже существует.", "error")
        else:
            new_user = User(
                username=username,
                password_hash=generate_password_hash(password),
                role="viewer"
            )
            db.add(new_user)
            flash(f"Пользователь {username} создан с правами просмотра.", "success")

    return redirect(url_for("settings.settings"))