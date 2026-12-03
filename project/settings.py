import os
import json
from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify

settings_bp = Blueprint('settings', __name__, template_folder='templates')

CONFIG_FILE = 'config.json'

def get_config():
    """Читает настройки из файла или возвращает дефолтные"""
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
            cfg.setdefault("ai_model", "gigachat")
            cfg.setdefault("demo_mode", None)  # None = автоопределение
            return cfg
        except Exception:
            pass
    return {"ai_model": "gigachat", "demo_mode": None}

def save_config(config):
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)

@settings_bp.route("/Settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        config = get_config()

        if "ai_model" in request.form:
            new_model = request.form.get("ai_model")
            if new_model in ["gigachat", "deepseek"]:
                config["ai_model"] = new_model
            else:
                return jsonify({"error": "Неверная модель"}), 400

        if "demo_mode" in request.form:
            val = request.form.get("demo_mode")
            if val == "auto":
                config["demo_mode"] = None
            elif val == "1":
                config["demo_mode"] = True
            else:
                config["demo_mode"] = False

        save_config(config)
        return jsonify({"status": "ok", "config": config})

    config = get_config()
    from auth import is_demo_mode
    return render_template(
        "index.html",
        title="Настройки",
        current_model=config.get("ai_model", "gigachat"),
        demo_mode=is_demo_mode(),
        demo_mode_setting=config.get("demo_mode", None),
    )