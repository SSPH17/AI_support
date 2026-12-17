import os
import sys
import io
import secrets
from dotenv import load_dotenv
load_dotenv()

from flask import Flask, render_template, session, request, abort
from projects import projects_bp
from AI_chat import ai_chat_bp
from history import history_bp, cleanup_old_chats
from settings import settings_bp
from auth import auth_bp, current_user, is_demo_mode

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True, write_through=True)
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', line_buffering=True, write_through=True)

app = Flask(__name__)

# --- Секретный ключ ---
_secret = os.getenv("FLASK_SECRET_KEY")
if not _secret:
    _secret = secrets.token_hex(32)
    print("⚠️ FLASK_SECRET_KEY не задан — сгенерирован случайный. Сессии будут сбрасываться при рестарте.", flush=True)
app.secret_key = _secret

app.config['MAX_CONTENT_LENGTH'] = 512 * 1024 * 1024
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# app.config["SESSION_COOKIE_SECURE"] = True  # Включать при работе за HTTPS

# --- Рабочие папки ---
os.makedirs('uploads', exist_ok=True)
os.makedirs('.temp_uploads', exist_ok=True)
os.makedirs('chat_history', exist_ok=True)
print("📁 Рабочие папки готовы: uploads/, chat_history/, .temp_uploads/", flush=True)

# --- Инициализация БД / демо-режима ---
if not is_demo_mode():
    from database.db import init_db, create_default_admin
    init_db()
    create_default_admin()
    cleanup_old_chats(days=20)
else:
    print("⚠️ БД недоступна или включён демо-режим — работаем без сохранения в БД.", flush=True)
    try:
        from auth import demo_ensure_defaults
        demo_ensure_defaults()
    except Exception as e:
        print(f"[demo] Не удалось создать дефолтных пользователей: {e}", flush=True)

# --- CSRF ---
@app.context_processor
def inject_csrf():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_hex(32)
    return {"csrf_token": session["_csrf_token"]}


@app.before_request
def csrf_protect():
    if request.method == "POST":
        token = session.get("_csrf_token", "")
        header_token = request.headers.get("X-CSRF-Token", "")
        form_token = request.form.get("_csrf_token", "")
        provided = header_token or form_token
        if not token or not provided or not secrets.compare_digest(token, provided):
            abort(400, "CSRF token missing or invalid")


# --- Регистрация блюпринтов ---
app.register_blueprint(auth_bp)
app.register_blueprint(projects_bp)
app.register_blueprint(ai_chat_bp)
app.register_blueprint(history_bp)
app.register_blueprint(settings_bp)


@app.context_processor
def inject_user():
    return {"current_user": current_user(), "demo_mode": is_demo_mode()}


@app.errorhandler(413)
def request_entity_too_large(error):
    from flask import flash, redirect, url_for
    flash("Ошибка: размер файла превышает 0.5 ГБ (512 МБ).")
    return redirect(url_for("projects.projects"))


@app.route("/")
def home():
    return render_template("index.html", title="Главная")


if __name__ == "__main__":
    app.run(debug=True)