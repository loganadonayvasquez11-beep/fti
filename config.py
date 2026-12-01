import os


class Config:

    SECRET_KEY = os.environ.get("SECRET_KEY") or os.urandom(32)

    DATABASE_PATH = os.environ.get("DATABASE_PATH") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "instance", "inventario.db"
    )
    MAX_CONTENT_LENGTH = 5 * 1024 * 1024

    UTC_OFFSET_HORAS = -4
    DAILY_ARCHIVE_TOKEN = os.environ.get("DAILY_ARCHIVE_TOKEN", "")

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = 60 * 60 * 12
