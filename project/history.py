import os
import json
import uuid
from datetime import datetime, timedelta
from flask import Blueprint, render_template, request, jsonify
from sqlalchemy import text

from auth import login_required, current_user, get_user_role, is_demo_mode, db_available
from database.db import get_db
from database.models import Dialog, Message, User

history_bp = Blueprint('history', __name__, template_folder='templates')

HISTORY_DIR = 'chat_history'
os.makedirs(HISTORY_DIR, exist_ok=True)

# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---

def _json_path(chat_id):
    return os.path.join(HISTORY_DIR, f"{chat_id}.json")

def export_dialog_to_json(db, dialog_id):
    try:
        dialog = db.query(Dialog).filter_by(id=dialog_id).first()
        if not dialog:
            return
        owner = db.query(User).filter_by(id=dialog.user_id).first()
        msgs = db.query(Message).filter_by(dialog_id=dialog.id).order_by(Message.created_at).all()

        data = {
            "id": str(dialog.id),
            "title": dialog.title,
            "date": (dialog.created_at or datetime.now()).strftime("%d.%m.%Y %H:%M"),
            "owner": owner.username if owner else None,
            "messages": [{"role": m.role, "content": m.content} for m in msgs],
        }
        with open(_json_path(dialog.id), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[history] export JSON failed: {e}")


# --- РОУТЫ ---

@history_bp.route("/History")
@login_required
def history():
    if is_demo_mode():
        return render_template("index.html", title="История", chat_history=[])

    username = current_user()
    is_admin = get_user_role(username) == "admin"
    chats = []

    with get_db() as db:
        user_obj = db.query(User).filter_by(username=username).first()

        q = db.query(Dialog)
        if not is_admin and user_obj:
            q = q.filter(Dialog.user_id == user_obj.id)

        dialogs = q.order_by(Dialog.updated_at.desc()).limit(30).all()

        for d in dialogs:
            chats.append({
                "id": str(d.id),
                "title": d.title,
                "date": d.updated_at.strftime("%d.%m.%Y %H:%M") if d.updated_at else d.created_at.strftime("%d.%m.%Y %H:%M"),
                "owner": username if (user_obj and d.user_id == user_obj.id) else "Другой"
            })

    return render_template("index.html", title="История", chat_history=chats)


@history_bp.route("/api/delete_chat/<chat_id>", methods=["POST"])
@login_required
def delete_chat(chat_id):
    if is_demo_mode():
        return jsonify({"error": "Демо-режим: удаление недоступно"}), 403

    is_admin = get_user_role(current_user()) == "admin"

    with get_db() as db:
        try:
            dialog = db.query(Dialog).filter_by(id=chat_id).first()

            if dialog:
                owner = db.query(User).filter_by(id=dialog.user_id).first()
                if owner and owner.username != current_user() and not is_admin:
                    return jsonify({"error": "Нет доступа"}), 403

                db.query(Message).filter(Message.dialog_id == dialog.id).delete(synchronize_session=False)
                db.delete(dialog)
                db.commit()
                print(f"✅ Диалог {chat_id} успешно удален")
            else:
                print(f"⚠️ Диалог {chat_id} не найден")
                return jsonify({"error": "Чат не найден"}), 404

        except Exception as e:
            db.rollback()
            print(f"❌ ОШИБКА ПРИ УДАЛЕНИИ ЧАТА: {e}")
            return jsonify({"error": "Ошибка БД"}), 500

    return jsonify({"status": "ok"})


def cleanup_old_chats(days=20):
    if is_demo_mode():
        return

    cutoff = datetime.now() - timedelta(days=days)

    if db_available():
        try:
            with get_db() as db:
                old_dialogs = db.query(Dialog).filter(Dialog.created_at < cutoff).all()
                for d in old_dialogs:
                    db.query(Message).filter_by(dialog_id=d.id).delete()
                    db.delete(d)
                db.commit()

                # Чистим JSON-бэкапы
                for d in old_dialogs:
                    path = _json_path(d.id)
                    if os.path.exists(path):
                        try:
                            os.remove(path)
                        except Exception as e:
                            print(f"[cleanup] Не удалось удалить {path}: {e}")
        except Exception as e:
            print(f"[cleanup] Ошибка очистки БД: {e}")