from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: Literal["dev", "prod", "test"] = "dev"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    app_base_url: str = "http://localhost:8000"
    log_level: str = "INFO"

    database_url: str
    database_url_async: str

    redis_url: str = "redis://redis:6379/0"
    celery_broker_url: str = "redis://redis:6379/1"
    celery_result_backend: str = "redis://redis:6379/2"

    gitlab_url: str = "https://gitlab.com"
    gitlab_webhook_secret: str = Field(default="change-me")

    fernet_key: str = ""

    llm_provider: Literal[
        "anthropic", "gemini", "mock",
        # Через российский агрегатор AITunnel — один ключ на все модели.
        "aitunnel-deepseek", "aitunnel-deepseek-flash",
        "aitunnel-claude", "aitunnel-gemini",
        "aitunnel-gpt-mini", "aitunnel-qwen",
        # GPT 5.1 Codex Max в агент-режиме (multi-turn с read_file).
        "aitunnel-codex-agent",
        # Gemini-кандидаты в агент-режиме — пилотные.
        "aitunnel-gemini-25-lite-agent",
        "aitunnel-gemini-31-lite-agent",
        "aitunnel-gemini-35-flash-agent",
        # Прямой доступ к DeepSeek (api.deepseek.com) — нужен при таймаутах
        # AITunnel на V4-Pro.
        "deepseek-direct-pro", "deepseek-direct-flash",
        # Прямой доступ к YandexGPT через Yandex Cloud.
        "yandex",
        # Каскадная эскалация: первые две итерации — DeepSeek V4-Flash без
        # режима рассуждений, третья — Claude Sonnet 4.6 через AITunnel.
        # Это итоговая логика приложения.
        "cascade-flash-claude",
        # То же, но Claude работает в режиме search/replace edits — экономит
        # выходные токены 5-10x на точечных правках.
        "cascade-flash-claude-edits",
        # Каскад с агентным Claude: он сам через read_file подгружает только
        # нужные файлы. Жёсткий бюджет 25 ₽ на один вызов защищает от
        # перерасхода. Цель — снизить input на тяжёлых кейсах.
        "cascade-flash-claude-agent",
        # Финальная боевая логика: 2 итерации flash, на 3-й — GPT 5.1 Codex
        # Max в агент-режиме. Лучший баланс цены и качества по итогам
        # сравнения замыкающих моделей.
        "cascade-flash-codex-agent",
    ] = "gemini"
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-4-6"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"

    aitunnel_api_key: str = ""
    aitunnel_base_url: str = "https://api.aitunnel.ru/v1"

    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com/v1"

    yandex_api_key: str = ""
    yandex_folder_id: str = ""
    yandex_model: str = "yandexgpt/latest"

    max_heal_attempts: int = 3
    pipeline_poll_interval_sec: int = 15
    pipeline_poll_timeout_sec: int = 1800

    # НФТ-5: ограничение одновременной нагрузки на разработчика.
    # Максимум одновременно открытых для подтверждения исправлений
    # на один репозиторий. При исчерпании квоты новая попытка,
    # требующая ручного подтверждения, завершается FAILED с откатом —
    # это предотвращает поток однотипных уведомлений при массовом сбое.
    max_open_approvals_per_repo: int = 5

    heal_author_name: str = "Self-Healer Bot"
    heal_author_email: str = "self-healer@example.invalid"
    llm_log_excerpt_chars: int = 8000

    workdir: str = "/workdir"


@lru_cache
def get_settings() -> Settings:
    return Settings()
