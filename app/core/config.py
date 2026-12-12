import json
import os
from functools import lru_cache
from typing import List, Optional

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Application
    APP_NAME: str = "SPMS Academic Hub"
    APP_ENV: str = "development"
    DEBUG: bool = True
    SECRET_KEY: str
    API_VERSION: str = "v1"
    ALLOWED_EXTENSIONS: str = "pdf,jpg,jpeg,png,doc,docx"

    # Documentation Auth
    DOCS_USERNAME: Optional[str] = None
    DOCS_PASSWORD: Optional[str] = None

    # ALLOWED_HOSTS: List[str] = ["localhost", "127.0.0.1"]

    # Database
    POSTGRES_USER: str
    POSTGRES_PASSWORD: str
    POSTGRES_DB: str
    POSTGRES_HOST: str = "postgres"
    POSTGRES_PORT: int = 5432
    DATABASE_URL: str

    # Redis
    REDIS_HOST: str = "redis"
    REDIS_PORT: int = 6379
    REDIS_PASSWORD: str
    REDIS_DB: int = 0
    REDIS_URL: str

    # Celery
    CELERY_BROKER_URL: str
    CELERY_RESULT_BACKEND: str

    # 8x8 Jitsi as a Service. Keep the original local app ID name as an alias.
    JAAS_APP_ID: str = ""
    JITSI_APP_ID: str = ""
    JAAS_API_KEY_ID: str = ""
    JAAS_PRIVATE_KEY_BASE64: str = ""
    JAAS_WEBHOOK_SECRET: str = ""

    @property
    def jaas_app_id(self) -> str:
        return self.JAAS_APP_ID or self.JITSI_APP_ID

    # JWT
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # 2FA
    TWILIO_ACCOUNT_SID: Optional[str] = None
    TWILIO_AUTH_TOKEN: Optional[str] = None
    TWILIO_PHONE_NUMBER: Optional[str] = None
    OTP_EXPIRE_MINUTES: int = 5

    # External APIs
    GOOGLE_MAPS_API_KEY: Optional[str] = None

    # File Upload
    MAX_UPLOAD_SIZE: int = 10485760  # 10MB
    # ALLOWED_EXTENSIONS: List[str] = ["pdf", "jpg", "jpeg", "png", "doc", "docx"]
    UPLOAD_DIR: str = "./uploads"

    # Logging
    LOG_LEVEL: str = "INFO"
    LOGSTASH_HOST: Optional[str] = None
    LOGSTASH_PORT: int = 5000

    # Email
    SMTP_HOST: Optional[str] = None
    SMTP_PORT: int = 587
    SMTP_USER: Optional[str] = None
    SMTP_PASSWORD: Optional[str] = None
    EMAIL_FROM: Optional[str] = None

    # Security
    BCRYPT_ROUNDS: int = 12
    SESSION_TIMEOUT_MINUTES: int = 60
    MAX_LOGIN_ATTEMPTS: int = 5
    LOCKOUT_DURATION_MINUTES: int = 30

    SUPPORT_EMAIL: str = "support@example.com"

    # CORS
    # CORS_ORIGINS: str = ["http://localhost:3000"]

    # Rate Limiting
    RATE_LIMIT_PER_MINUTE: int = 60

    FRONTEND_URL: str = "http://localhost:3000"

    CORS_ORIGINS: Optional[str] = None
    ALLOWED_HOSTS: Optional[str] = None

    # Mailtrap
    MAILTRAP_API_KEY: Optional[str] = None
    MAILTRAP_SENDER_EMAIL: str = "no-reply@example.com"
    MAILTRAP_SENDER_NAME: str = "SPMS Academic Hub"

    # Email / third-party keys (legacy)
    SENDGRID_API_KEY: Optional[str] = None

    class Config:
        env_file = ".env"
        case_sensitive = True
        extra = "ignore"

    @staticmethod
    def _parse_list_str(value: Optional[str], default: List[str]) -> List[str]:
        if not value or not str(value).strip():
            return default
        s = str(value).strip()
        try:
            if s.startswith("[") or s.startswith("{"):
                return json.loads(s)
        except Exception:
            pass
        return [item.strip() for item in s.split(",") if item.strip()]

    @property
    def cors_origins(self) -> List[str]:
        return self._parse_list_str(self.CORS_ORIGINS, ["http://localhost:3000"])

    @property
    def allowed_hosts(self) -> List[str]:
        return self._parse_list_str(self.ALLOWED_HOSTS, ["localhost", "127.0.0.1"])

    @property
    def allowed_extensions_list(self) -> List[str]:
        return [ext.strip() for ext in self.ALLOWED_EXTENSIONS.split(",")]


@lru_cache()
def get_settings() -> Settings:
    for k in ("CORS_ORIGINS", "ALLOWED_HOSTS", "ALLOWED_EXTENSIONS"):
        if k in os.environ and os.environ.get(k, "").strip() == "":
            os.environ.pop(k, None)
    return Settings()


settings = get_settings()
