from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, SecretStr, model_validator


class Settings(BaseSettings):
    app_name: str = "数学教学 Agent Demo"
    app_env: str = "development"
    api_v1_prefix: str = "/api/v1"
    database_url: str = (
        "postgresql+psycopg://math_agent:math_agent_dev@localhost:5432/math_agent"
    )
    database_url_file: Path | None = None

    @model_validator(mode="after")
    def load_database_secret(self):
        if self.database_url_file is not None:
            try:
                if self.database_url_file.stat().st_size > 16384:
                    raise ValueError()
                value = self.database_url_file.read_text(encoding="utf-8").strip()
                from sqlalchemy.engine import make_url
                url = make_url(value)
                if url.drivername != "postgresql+psycopg" or not all((url.host, url.database, url.username, url.password)):
                    raise ValueError()
            except Exception:
                raise ValueError("数据库连接密钥文件无法读取或格式无效") from None
            self.database_url = value
        return self
    cors_origins: str = "http://localhost:5173"
    teaching_auth_enabled: bool = True
    auth_csrf_enabled: bool = True
    stage6_production_enabled: bool = False
    auth_idle_timeout_seconds: int = Field(default=1800, ge=60, le=86400)
    auth_session_lifetime_seconds: int = Field(default=28800, ge=300, le=604800)
    auth_idle_warning_seconds: int = Field(default=60, ge=1, le=300)
    auth_activity_throttle_seconds: int = Field(default=60, ge=1, le=300)
    auth_registration_mode: Literal["invite", "closed", "open"] = "invite"
    auth_rate_limit_enabled: bool = True
    auth_login_window_seconds: int = Field(default=600, ge=60, le=3600)
    auth_login_source_limit: int = Field(default=180, ge=30, le=1000)
    auth_login_pair_limit: int = Field(default=8, ge=3, le=30)
    auth_registration_window_seconds: int = Field(default=3600, ge=60, le=86400)
    auth_registration_source_limit: int = Field(default=60, ge=30, le=500)

    @model_validator(mode="after")
    def auth_valid_timeouts(self):
        if self.auth_idle_warning_seconds >= self.auth_idle_timeout_seconds:
            raise ValueError("登录提前提醒时间必须小于闲置期限")
        if self.auth_activity_throttle_seconds > self.auth_idle_warning_seconds:
            raise ValueError("登录活动上报间隔不能超过提前提醒时间")
        if self.auth_session_lifetime_seconds < self.auth_idle_timeout_seconds:
            raise ValueError("登录绝对期限不能短于闲置期限")
        return self

    print_frontend_url: str = "http://localhost:5173"
    print_chromium_executable: str = ""
    print_export_timeout_seconds: int = Field(default=600, ge=30, le=1800)
    assignment_export_dir: Path = Path(__file__).resolve().parents[3] / "data" / "uploads" / "assignment_exports"
    assignment_export_embedded_worker: bool = True
    assignment_export_concurrency: int = Field(default=1, ge=1, le=2)
    assignment_export_teacher_pending_limit: int = Field(default=2, ge=1, le=5)
    assignment_export_retention_hours: int = Field(default=24, ge=1, le=72)
    assignment_export_lease_seconds: int = Field(default=90, ge=30, le=300)
    assignment_export_max_attempts: int = Field(default=2, ge=1, le=3)
    assignment_export_max_zip_bytes: int = Field(default=536870912, ge=10485760, le=1073741824)
    public_asset_base_url: str = "http://localhost:8000/assets"
    web_asset_dir: Path = Path(__file__).resolve().parents[3] / "data" / "web"
    public_teacher_asset_base_url: str = "http://localhost:8000/assets/teacher"
    teacher_asset_dir: Path = Path(__file__).resolve().parents[3] / "data" / "web" / "teacher"
    question_asset_max_upload_bytes: int = 8 * 1024 * 1024
    question_asset_max_pixels: int = 20_000_000
    teacher_asset_orphan_grace_hours: int = 24
    recognition_upload_dir: Path = Path(__file__).resolve().parents[3] / "data" / "uploads" / "m6"
    recognition_max_upload_bytes: int = 8 * 1024 * 1024
    recognition_max_pixels: int = 20_000_000
    recognition_retention_days: int = 30
    recognition_unreviewed_max_retention_days: int = 180
    recognition_processing_timeout_seconds: int = 300
    maintenance_interval_seconds: int = 3600
    answer_card_retention_days: int = Field(default=7, ge=1, le=365)
    answer_card_cleanup_interval_days: int = Field(default=7, ge=1, le=30)
    answer_card_cleanup_enabled: bool = True
    vision_enabled: bool = False
    vision_provider: str = "fake"
    vision_model: str = "fake-m6-v1"
    vision_api_base_url: str = ""
    vision_api_key: str = ""
    vision_timeout_seconds: float = 45.0
    vision_max_tokens: int = 2048
    stage6_enabled: bool = False
    stage6_worker_interval_seconds: int = Field(default=5, ge=1, le=300)
    stage6_answer_upload_workers: int = Field(default=3, ge=1, le=8)
    stage6_vision_workers: int = Field(default=3, ge=1, le=8)
    stage6_text_workers: int = Field(default=3, ge=1, le=8)
    stage6_grading_workers: int = Field(default=2, ge=1, le=4)
    stage6_vision_concurrency: int = Field(default=3, ge=1, le=8)
    stage6_text_concurrency: int = Field(default=3, ge=1, le=8)
    stage6_per_teacher_concurrency: int = Field(default=2, ge=1, le=8)
    stage6_timeout_seconds: int = Field(default=10, ge=1, le=120)
    stage6_lease_seconds: int = Field(default=30, ge=2, le=600)
    stage6_max_attempts: int = Field(default=3, ge=1, le=5)
    # Independent from legacy VISION_* and text equivalence; never fall back.
    stage6_vision_provider: str = "fake"
    stage6_vision_timeout_seconds: int = Field(default=45, ge=1, le=120)
    stage6_vision_lease_seconds: int = Field(default=120, ge=2, le=600)
    stage6_vision_api_key: SecretStr = SecretStr("")
    stage6_vision_base_url: str = ""
    stage6_vision_model: str = "qwen3.8-flash"
    stage6_vision_max_output_tokens: int = Field(default=8192, ge=512, le=16384)
    stage6_vision_max_pixels: int = Field(default=4194304, ge=262144, le=16777216)
    stage6_vision_max_calls: int = Field(default=30, ge=1, le=10000)
    stage6_vision_max_budget_cny: float = Field(default=2, gt=0, le=1000, allow_inf_nan=False)
    stage6_equivalence_provider: str = "fake"
    stage6_equivalence_api_key: SecretStr = SecretStr("")
    stage6_equivalence_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    stage6_equivalence_model: str = "qwen3.7-flash"
    stage6_equivalence_max_output_tokens: int = Field(default=512, ge=128, le=2048)
    # Cumulative limits for this database, including failed and cancelled calls.
    stage6_equivalence_max_calls: int = Field(default=20, ge=1, le=10000)
    stage6_equivalence_max_budget_cny: float = Field(default=1, gt=0, le=1000, allow_inf_nan=False)

    @model_validator(mode="after")
    def stage6_valid_lease(self):
        if self.stage6_lease_seconds <= self.stage6_timeout_seconds:
            raise ValueError("STAGE6_LEASE_SECONDS 必须大于 STAGE6_TIMEOUT_SECONDS")
        if self.stage6_vision_lease_seconds <= self.stage6_vision_timeout_seconds:
            raise ValueError("STAGE6_VISION_LEASE_SECONDS 必须大于 STAGE6_VISION_TIMEOUT_SECONDS")
        return self

    question_import_dir: Path = Path(__file__).resolve().parents[3] / "data" / "uploads" / "question_imports"
    question_import_auth_enabled: bool = True
    question_import_secure_cookies: bool = False
    question_import_max_file_bytes: int = 30 * 1024 * 1024
    question_import_max_batch_bytes: int = 60 * 1024 * 1024
    question_import_max_pdf_pages: int = 50
    question_import_max_files: int = 2
    question_import_max_candidates: int = 200
    question_import_retention_hours: int = 336
    question_import_recent_batches: int = 100
    question_import_worker_interval_seconds: int = 15
    question_import_lease_seconds: int = 120
    question_import_max_attempts: int = 3
    question_import_s1_workers: int = Field(default=3, ge=1, le=8)
    question_import_s2_workers: int = Field(default=3, ge=1, le=8)
    question_import_s3_dedupe_workers: int = Field(default=3, ge=1, le=8)
    question_import_s3_separate_workers: int = Field(default=3, ge=1, le=8)
    question_import_s3_match_workers: int = Field(default=3, ge=1, le=8)
    question_import_s3_generation_workers: int = Field(default=3, ge=1, le=8)
    question_import_s3_label_workers: int = Field(default=3, ge=1, le=8)
    question_import_model_task_slots: int = Field(default=6, ge=1, le=16)
    question_import_model_request_slots: int = Field(default=9, ge=3, le=24)
    question_import_s2_enabled: bool = False
    question_import_s2_api_key: str = ""
    question_import_s2_operator_token: str = ""
    question_import_s2_base_url: str = ""
    question_import_s2_model: str = "qwen3.8-flash"
    question_import_s2_timeout_seconds: float = 360.0
    question_import_s2_max_output_tokens: int = 16384
    question_import_s2_pages_per_unit: int = 4
    question_import_s2_overlap_pages: int = 1
    question_import_s2_parallel_units: int = Field(default=3, ge=1, le=3)
    question_import_s3_label_parallel_groups: int = Field(default=2, ge=1, le=2)
    question_import_s2_max_calls: int = 100
    question_import_s2_max_budget_cny: float = 20.0
    question_import_s2_pdf_page_price_cny: float = 0.02
    question_import_s2_input_million_price_cny: float = 0.8
    question_import_s2_output_million_price_cny: float = 2.7
    question_relabel_max_calls: int = Field(default=5000, ge=1, le=10000)
    question_relabel_default_budget_cny: float = Field(default=20.0, ge=0.1, le=1000, allow_inf_nan=False)
    question_relabel_parallel_groups: int = Field(default=3, ge=1, le=3)
    question_relabel_round_timeout_seconds: float = Field(default=480.0, ge=1, le=3600)
    question_relabel_retention_days: int = Field(default=7, ge=1, le=365)
    question_relabel_history_limit: int = Field(default=30, ge=1, le=1000)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


def stage6_runtime_enabled(settings=None):
    settings = settings or get_settings()
    return settings.stage6_enabled and (settings.app_env in {"development", "test"}
        or settings.app_env == "production" and settings.stage6_production_enabled)
