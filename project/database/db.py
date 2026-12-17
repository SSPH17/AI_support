import os
from contextlib import contextmanager
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool
from werkzeug.security import generate_password_hash

# Загружаем переменные из .env
load_dotenv()

# Берем настройки ТОЛЬКО из переменных окружения
DB_USER = os.getenv("DB_USER")
DB_PASS = os.getenv("DB_PASS")
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_NAME = os.getenv("DB_NAME", "AI_support")

if not DB_USER or not DB_PASS:
    raise ValueError("❌ Ошибка: DB_USER и DB_PASS должны быть заданы в файле .env!")

# URL для подключения к самой базе
DATABASE_URL = f"postgresql+psycopg2://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}"

# URL для подключения к системной базе (чтобы создать нашу, если её нет)
SYS_DATABASE_URL = f"postgresql+psycopg2://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/postgres"

engine = create_engine(
    DATABASE_URL,
    poolclass=QueuePool,
    pool_size=10,
    max_overflow=20,
    pool_pre_ping=True,
    echo=False,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@contextmanager
def get_db():
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def db_available() -> bool:
    """Быстрая проверка: можно ли выполнить SELECT 1."""
    try:
        with get_db() as db:
            db.execute(text("SELECT 1"))
        return True
    except Exception as e:
        print(f"[db] Недоступна: {e}")
        return False


def init_db():
    """Холодный старт: создает БД (если нет), расширения и таблицы."""

    # Проверяем существование базы данных и создаем её, если нужно
    try:
        sys_engine = create_engine(SYS_DATABASE_URL, isolation_level="AUTOCOMMIT")
        with sys_engine.connect() as conn:
            result = conn.execute(text(f"SELECT 1 FROM pg_database WHERE datname='{DB_NAME}'"))
            if not result.fetchone():
                print(f"⏳ База данных '{DB_NAME}' не найдена. Создаем...")
                conn.execute(text(f'CREATE DATABASE "{DB_NAME}"'))
                print(f"✅ База данных '{DB_NAME}' успешно создана.")
    except Exception as e:
        print(f"⚠️ Не удалось проверить/создать базу данных (возможно, нет прав): {e}")
        print("Попытка подключиться к существующей базе...")

    # Включаем расширение pgvector
    with engine.connect() as conn:
        try:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector;"))
            conn.commit()
            print("✅ Расширение pgvector активировано.")
        except Exception as e:
            print(f"⚠️ Предупреждение: не удалось создать расширение vector. {e}")

    # Создаем все таблицы на основе моделей
    from .models import Base
    Base.metadata.create_all(bind=engine)
    print("✅ Таблицы успешно созданы/проверены.")


def create_default_admin():
    """Создает базового админа с хешированным паролем и мигрирует все открытые пароли."""
    from .models import User

    admin_password = os.getenv("ADMIN_PASSWORD", "admin")
    using_custom = bool(os.getenv("ADMIN_PASSWORD"))

    with SessionLocal() as db:
        admin = db.query(User).filter_by(username='admin').first()
        if not admin:
            admin = User(
                username='admin',
                password_hash=generate_password_hash(admin_password),
                role='admin'
            )
            db.add(admin)
            db.commit()
            print(f"✅ Создан пользователь admin с паролем {'из ADMIN_PASSWORD' if using_custom else 'admin (по умолчанию)'}", flush=True)
        else:
            print("ℹ️ Пользователь admin уже существует.", flush=True)

        migrated = 0
        for u in db.query(User).all():
            stored = u.password_hash or ""
            if not stored.startswith(("pbkdf2:", "scrypt:", "argon2:")):
                u.password_hash = generate_password_hash(stored if stored else 'admin')
                migrated += 1
        if migrated:
            db.commit()
            print(f"✅ Автоматически захешировано старых паролей: {migrated}", flush=True)