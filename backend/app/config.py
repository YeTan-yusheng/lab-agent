from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path

# 项目根目录
BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    # 数据库配置
    database_url: str
    test_database_url: str | None = None
    # JWT 配置
    jwt_secret_key: str
    jwt_expire_hours: int = 24
    jwt_algorithm: str = "HS256"
    # LLM 配置
    llm_api_key: str
    llm_base_url: str
    llm_model: str
    llm_timeout_seconds: int = 30
    ai_confirmation_ttl_minutes: int = 10
    # embedding配置（未启用索引时可留空，U2 索引工厂在使用时校验）
    kb_index_worker_enabled: bool = True
    embedding_backend: str = "openai_compatible"
    embedding_api_key: str | None = None
    embedding_base_url: str | None = None
    embedding_model: str = "text-embedding-v4"
    embedding_dim: int = 1024
    embedding_batch_size: int = 8
    embedding_timeout_seconds: int = 10
    embedding_max_retries: int = 2
    # Chroma配置
    chroma_db_path: str = str(BASE_DIR / "data" / "chroma")
    chroma_collection_name: str = "lab_kb_v4_1024"
    # 知识库索引配置
    kb_index_interval_seconds: int = 30
    kb_index_batch_size: int = 10
    kb_index_max_minutes: int = 10
    kb_search_top_k: int = 5
    kb_vector_top_k: int = 10
    kb_bm25_top_k: int = 10
    kb_rrf_k: int = 60
    kb_max_chunks_per_document: int = 2
    kb_vector_min_score: float = 0.35
    kb_bm25_min_score: float = 0.0
    kb_eval_dataset_path: str = str(BASE_DIR / "eval" / "kb_eval_dataset.json")
    kb_eval_output_dir: str = str(BASE_DIR / "eval" / "kb_eval_reports")
    # 种子数据
    app_env: str = "development"
    seed_default_password: str | None = None
    # 日志配置
    log_level: str = "INFO"
    log_format: str = "text"
    log_color: bool = False
    log_to_file: bool = False
    log_dir: str = "logs"
    log_max_bytes: int = 10 * 1024 * 1024
    log_backup_count: int = 5
    slow_request_ms: int = 2000
    # 邮件配置
    email_backend: str = "console"
    email_from: str = "lab-agent@lab.local"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_auth_code: str | None = None
    smtp_use_tls: bool = True
    smtp_timeout_seconds: int = 10
    email_worker_enabled: bool = True
    email_worker_interval_seconds: int = 30
    email_batch_size: int = 50
    email_max_attempts: int = 5
    email_retry_delays: str = "60,300,900,3600,21600"
    email_sending_timeout_seconds: int = 600

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
    )


settings = Settings()

MAX_FILE_SIZE = 1024 * 1024 * 100
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".zip",
}

CHUNK_SIZE = 512
CHUNK_MAX_SIZE = 800
CHUNK_MIN_SIZE = 50
CHUNK_OVERLAP = 80
SEPARATORS = ["\n\n", "\n", "。", "，", " ", ""]

KB_DIR = BASE_DIR / "data" / "kb"
CHROMA_DIR = BASE_DIR / "data" / "chroma"
