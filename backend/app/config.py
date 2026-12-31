# AronaArchive - 自循环 AI
# Copyright (C) 2026 xia_hy456
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
# SPDX-License-Identifier: GPL-3.0-or-later

"""Load and validate backend configuration from YAML."""

from __future__ import annotations

import logging
import os
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


def resolve_backend_dir() -> Path:
    """Directory that owns config.yaml, data/, logs/, and models/.

    Override with ARONA_BACKEND_DIR. Frozen (PyInstaller) builds use the
    executable directory. Source checkouts use the backend/ folder.
    """
    override = os.environ.get("ARONA_BACKEND_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


BACKEND_DIR = resolve_backend_dir()


class NapcatConfig(BaseModel):
    user_qq_id: str = ""
    napcat_ws_path: str = "/arona"
    napcat_token: str = ""
    # Quiet after the last inbound message before a draft is generated.
    idle_generate_sec: float = 4.0
    # Quiet after the last inbound message before that draft is sent, clause by clause.
    idle_deliver_sec: float = 16.0

    @field_validator("user_qq_id", "napcat_token", mode="before")
    @classmethod
    def _as_text(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).strip()

    @field_validator("napcat_ws_path", mode="before")
    @classmethod
    def _ws_path(cls, value: object) -> str:
        text = str(value or "").strip() or "/arona"
        if not text.startswith("/"):
            text = "/" + text
        return text

    @field_validator("idle_generate_sec", "idle_deliver_sec", mode="before")
    @classmethod
    def _non_negative(cls, value: object) -> float:
        try:
            seconds = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, seconds)

    @model_validator(mode="after")
    def _deliver_after_generate(self) -> NapcatConfig:
        if self.idle_deliver_sec <= self.idle_generate_sec:
            raise ValueError(
                "napcat.idle_deliver_sec must be greater than napcat.idle_generate_sec"
            )
        return self


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 20456
    ws_path: str = "/ws"
    # True when a reverse proxy publishes this process. Requires token
    # even if host stays on loopback.
    public: bool = False
    token: str = ""
    ssl_certfile: str = ""
    ssl_keyfile: str = ""


class ModelConfig(BaseModel):
    enabled: bool = True
    gguf_path: str = "../models/AronaLM-Generator-V2.0/AronaLM-Generator-V2.0.Q4_K_M.gguf"
    n_ctx: int = 2048
    n_gpu_layers: int = -1
    max_new_tokens: int = 128
    temperature: float = 0.6
    top_p: float = 0.85
    repeat_penalty: float = 1.1


class PromptConfig(BaseModel):
    local_system_prompt: str = ""


class ConversationConfig(BaseModel):
    max_history_turns: int = 6
    planner_history_hours: float = 6.0
    persist_path: str = "data/memory/dialogue.db"
    keep_forever: bool = Field(default=True, strict=True)
    retention_days: int = Field(default=500, strict=True, gt=0, le=999_999_999)

    @model_validator(mode="before")
    @classmethod
    def _legacy_limit(cls, data):
        if isinstance(data, dict) and "max_entries" in data:
            logging.getLogger(__name__).warning("conversation.max_entries 已弃用并忽略，不会换算成保留天数")
        return data


class KnowledgeConfig(BaseModel):
    enabled: bool = False
    corpus_dir: str = "data/knowledge/corpus"
    chroma_path: str = "data/knowledge/chroma"
    collection: str = "arona_lore"
    embedding_model_path: str = "../models/bge-small-zh-v1.5"
    retrieve_top_k: int = 3
    candidate_top_k: int = 8
    max_inject_chars: int = 400
    min_score: float = 0.45
    min_score_no_overlap: float = 0.62
    score_margin: float = 0.08
    query_cache_enabled: bool = True
    query_cache_size: int = 64
    query_cache_min_cosine: float = 0.92


class ExtractorConfig(BaseModel):
    enabled: bool = True
    base_url: str = "https://api.deepseek.com"
    api_key: str = ""
    model: str = "deepseek-flash"
    timeout_sec: float = 15
    max_calls_per_day: int = 1000
    every_n_turns: int = 6
    extract_buffer_turns: int = 6
    fallback: str = "regex"
    gate_enabled: bool = True
    gate_model: str = "deepseek-flash"
    gate_timeout_sec: float = 5
    gate_max_tokens: int = 64
    extract_retry_max: int = 2


class MemoryConfig(BaseModel):
    db_path: str = "data/memory/memory.db"
    chroma_path: str = "data/memory/chroma"
    collection: str = "arona_memory"
    retrieve_top_k: int = 3
    candidate_top_k: int = 10
    min_score: float = 0.35
    min_score_no_overlap: float = 0.60
    max_inject_chars: int = 400
    inject_cooldown_sec: float = 3600
    inject_cooldown_bypass_score: float = 0.55
    extract_context_top_k: int = 8
    extract_context_max_items: int = 24
    extract_conflict_min_score: float = 0.70
    reconcile_enabled: bool = True
    reconcile_min_score: float = 0.82
    reconcile_top_k: int = 5
    dedup_enabled: bool = True
    dedup_min_score: float = 0.88
    state_enabled: bool = True
    state_max_items: int = 12
    state_max_chars_per_item: int = 32
    state_confirm_after_hours: float = 48
    commitment_enabled: bool = True
    commitment_mute_sec: float = 604800
    rerank_enabled: bool = True
    rerank_model_path: str = "../models/bge-reranker-base"
    rerank_candidates: int = 30
    llm_filter_enabled: bool = True
    llm_filter_timeout_sec: float = 5
    llm_filter_max_candidates: int = 16
    time_window_past_days: int = 3
    time_window_future_days: int = 7
    summary_enabled: bool = True
    summary_max_chars: int = 200
    extractor: ExtractorConfig = Field(default_factory=ExtractorConfig)


class MemoryV2StorageConfig(BaseModel):
    db_path: str = "data/memory/memory.db"
    events_fts: str = "data/memory/events_fts"
    chroma_path: str = "data/memory/chroma"


class MemoryV2ExtractorConfig(BaseModel):
    enabled: bool = True
    base_url: str = "https://api.deepseek.com"
    api_key: str = ""
    model: str = "deepseek-flash"
    timeout_sec: float = 15
    state_model: str = ""
    commitment_model: str = ""
    window_max_turns: int = 40
    window_max_chars: int = 8000
    retry_max: int = 2
    calls_per_day: int = 3000


class MemoryV2StatesConfig(BaseModel):
    enabled: bool = True
    max_items: int = 12
    max_chars_per_item: int = 48
    key_max_chars: int = 24
    lookback_hours: float = 6
    catchup_after_hours: float = 12
    temperature: float = Field(default=0.1, ge=0.0, le=2.0, allow_inf_nan=False)
    thinking: bool = False


class MemoryV2EventsConfig(BaseModel):
    enabled: bool = True
    inject_top_k: int = 3
    summary_max_chars: int = 300
    vector_enabled: bool = False
    rerank_enabled: bool = False
    rerank_candidates: int = 12
    temperature: float = Field(default=0.1, ge=0.0, le=2.0, allow_inf_nan=False)
    thinking: bool = False


class MemoryV2CommitmentConfig(BaseModel):
    enabled: bool = True
    scan_default_sec: int = 14400
    scan_max_sec: int = 14400
    scan_min_sec: int = 300
    scan_after_dialogue_sec: int = Field(default=240, gt=0)
    scan_lookback_hours: int = 24
    scan_model: str = ""
    scan_timeout_sec: float = 20
    inject_max: int = 2
    extract_max_new: int = 3
    current_max_chars: int = 200
    stale_after_sec: int = 2592000
    temperature: float = Field(default=0.1, ge=0.0, le=2.0, allow_inf_nan=False)
    thinking: bool = False


class MemoryV2Config(BaseModel):
    enabled: bool = True
    storage: MemoryV2StorageConfig = Field(default_factory=MemoryV2StorageConfig)
    extractor: MemoryV2ExtractorConfig = Field(default_factory=MemoryV2ExtractorConfig)
    states: MemoryV2StatesConfig = Field(default_factory=MemoryV2StatesConfig)
    events: MemoryV2EventsConfig = Field(default_factory=MemoryV2EventsConfig)
    commitment: MemoryV2CommitmentConfig = Field(default_factory=MemoryV2CommitmentConfig)
    trace_enabled: bool = True


class StyleConfig(BaseModel):
    enabled: bool = Field(default=True, strict=True)
    backfill_enabled: bool = Field(default=True, strict=True)
    thinking: bool = Field(default=True, strict=True)
    base_url: str = ""
    api_key: str = Field(default="", repr=False, exclude=True)
    model: str = ""

    @field_validator("base_url", "api_key", "model", mode="before")
    @classmethod
    def _connection_field(cls, value):
        return value.strip() if isinstance(value, str) else ""

    @property
    def missing(self) -> tuple[str, ...]:
        fields = []
        for key in ("base_url", "api_key", "model"):
            value = getattr(self, key)
            if (not value or value.upper().startswith(("YOUR_", "<", "${"))
                    or value.casefold() in {"placeholder", "changeme", "your-api-key", "your-model"}):
                fields.append(key)
        if "base_url" not in fields:
            try:
                url = urlsplit(self.base_url)
                if (url.scheme not in ("http", "https") or not url.hostname or url.username
                        or url.query or url.fragment or url.port == 0 or any(c.isspace() for c in self.base_url)
                        or url.hostname.startswith("your_") or url.hostname.endswith(".invalid")
                        or url.hostname in {"example.com", "api.example.com"}):
                    fields.append("base_url")
            except ValueError:
                fields.append("base_url")
        return tuple(fields)

    @property
    def api_ready(self) -> bool:
        return self.enabled and not self.missing


class PlannerConfig(BaseModel):
    """Big-LLM intent planner (separate from memory extractor)."""

    enabled: bool = True
    base_url: str = "https://api.deepseek.com"
    api_key: str = ""
    model: str = "deepseek-flash"
    timeout_sec: float = 20
    temperature: float = 0.3
    max_tokens: int = 512
    thinking: bool = False
    vision_model: str = "deepseek-flash"
    router_enabled: bool = False
    router_timeout_sec: float = 3.0
    router_max_tokens: int = 64


class ListenConfig(BaseModel):
    """Continuous-listen turn taking (silence commit + addressee router)."""

    silence_commit_ms: int = 1000
    incomplete_commit_ms: int = 1800
    continuation_window_sec: float = 8.0


class TokenBudgetConfig(BaseModel):
    state: int = 400
    memory: int = 250
    knowledge: int = 250
    history: int = 700


class LoggingConfig(BaseModel):
    dir: str = "logs"
    filename: str = "arona-backend.log"
    level: str = "INFO"
    max_bytes: int = 10_485_760
    backup_count: int = 5


class WelcomeConfig(BaseModel):
    enabled: bool = True
    persist_path: str = "data/memory/welcome.json"


class IdleConfig(BaseModel):
    enabled: bool = True
    after_sec: float = 900
    cooldown_sec: float = 1800
    max_per_day: int = 3


class CareConfig(BaseModel):
    enabled: bool = True
    persist_path: str = "data/memory/proactive.json"
    breakfast_start: str = "06:30"
    breakfast_end: str = "08:00"
    lunch_start: str = "11:30"
    lunch_end: str = "13:00"
    dinner_start: str = "17:30"
    dinner_end: str = "19:00"
    sleep_start: str = "23:00"
    sleep_end: str = "23:20"


class GoalConfig(BaseModel):
    enabled: bool = True
    min_after_user_sec: float = 300
    cooldown_sec: float = 21600
    important_horizon_hours: float = 36
    important_cooldown_sec: float = 1800
    due_soon_sec: float = 3600
    mute_sec: float = 604800
    max_per_day: int = 1


class MoodFollowupConfig(BaseModel):
    enabled: bool = True
    min_after_user_sec: float = 900
    min_age_sec: float = 7200
    max_age_hours: float = 72
    cooldown_sec: float = 21600
    mute_sec: float = 604800
    max_per_day: int = 1


class FestivalConfig(BaseModel):
    enabled: bool = True


DEFAULT_RECENT_TALK_HOURS = 12.0


class ThoughtConfig(BaseModel):
    """Thought ledger and the step-2 gate clock. Later steps add their own fields."""

    enabled: bool = True
    thinking: bool = False
    timeout_sec: float = 120
    failure_backoff_sec: float = 600
    persist_path: str = "data/memory/thought.json"
    notes_max: int = 8
    notes_max_age_hours: float = 24
    recent_talk_hours: float = Field(
        default=DEFAULT_RECENT_TALK_HOURS, gt=0, allow_inf_nan=False, strict=True
    )
    tick_sec: float = 60
    revisit_after_sec: float = 1200
    spontaneous_online_min_sec: float = 240
    spontaneous_online_max_sec: float = 600
    spontaneous_away_min_sec: float = 600
    spontaneous_away_max_sec: float = 1200
    spontaneous_night_min_sec: float = 1200
    spontaneous_night_max_sec: float = 2400
    refractory_sec: float = 180
    simmer_sec: float = 30
    impulse_priority: int = 30
    aftertaste_min_sec: float = 120
    aftertaste_max_sec: float = 180
    arrived_fallback_sec: float = 2


class LifeConfig(BaseModel):
    """Wall-clock inner state. Does not speak; presence and teacher-as-event come later."""

    enabled: bool = True
    persist_path: str = "data/memory/life.json"
    journal_path: str = "data/memory/life_journal.json"
    arona_memory_path: str = "data/memory/arona.json"
    tick_sec: float = 5
    look_hold_sec: float = 180
    think_hold_sec: float = 120
    glance_interval_sec: float = 1200
    thought: ThoughtConfig = Field(default_factory=ThoughtConfig)


class InteractConfig(BaseModel):
    enabled: bool = True


class ComputerUseConfig(BaseModel):
    enabled: bool = False
    probe_enabled: bool = True
    probe_token: str = "__cu_probe__"
    observation_timeout_sec: float = 8
    max_steps: int = 8
    route_timeout_sec: float = 3
    vision_timeout_sec: float = 20
    vision_max_tokens: int = 2048
    vision_thinking: bool = True


class RelationshipConfig(BaseModel):
    enabled: bool = True
    persist_path: str = "data/memory/relationship.json"
    alpha: float = 0.3
    beta: float = 0.02
    daily_abs_cap: float = 0.35
    makeup_tension: float = 0.7
    makeup_trust_scale: float = 1.5
    cling_dependence: float = 0.55
    high_dependence: float = 0.7
    climate_stick_turns: int = 3
    baseline_trust: float = 0.55
    baseline_dependence: float = 0.30
    baseline_tension: float = 0.25


class StanceConfig(BaseModel):
    """Daily stage-decision LLM (friend / steady / lover)."""

    enabled: bool = True
    persist_path: str = "data/memory/stance.json"
    history_days: int = 14
    promote_days: int = 3
    demote_days: int = 30
    timeout_sec: float = 120


class ProactiveConfig(BaseModel):
    welcome: WelcomeConfig = Field(default_factory=WelcomeConfig)
    relationship: RelationshipConfig = Field(default_factory=RelationshipConfig)
    idle: IdleConfig = Field(default_factory=IdleConfig)
    care: CareConfig = Field(default_factory=CareConfig)
    goal: GoalConfig = Field(default_factory=GoalConfig)
    mood_followup: MoodFollowupConfig = Field(default_factory=MoodFollowupConfig)
    festival: FestivalConfig = Field(default_factory=FestivalConfig)


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    model: ModelConfig = Field(default_factory=ModelConfig)
    prompt: PromptConfig = Field(default_factory=PromptConfig)
    conversation: ConversationConfig = Field(default_factory=ConversationConfig)
    knowledge: KnowledgeConfig = Field(default_factory=KnowledgeConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    memory_v2: MemoryV2Config = Field(default_factory=MemoryV2Config)
    planner: PlannerConfig = Field(default_factory=PlannerConfig)
    style: StyleConfig = Field(default_factory=StyleConfig)
    listen: ListenConfig = Field(default_factory=ListenConfig)
    proactive: ProactiveConfig = Field(default_factory=ProactiveConfig)
    stance: StanceConfig = Field(default_factory=StanceConfig)
    life: LifeConfig = Field(default_factory=LifeConfig)
    interact: InteractConfig = Field(default_factory=InteractConfig)
    computer_use: ComputerUseConfig = Field(default_factory=ComputerUseConfig)
    napcat: NapcatConfig = Field(default_factory=NapcatConfig)
    token_budget: TokenBudgetConfig = Field(default_factory=TokenBudgetConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    def resolve_path(self, relative: str) -> Path:
        path = Path(relative)
        if path.is_absolute():
            return path
        return (BACKEND_DIR / path).resolve()

    @property
    def gguf_abs_path(self) -> Path:
        return self.resolve_path(self.model.gguf_path)

    @property
    def memory_db_abs_path(self) -> Path:
        return self.resolve_path(self.memory.db_path)

    @property
    def memory_chroma_abs_path(self) -> Path:
        return self.resolve_path(self.memory.chroma_path)

    @property
    def rerank_model_abs_path(self) -> Path:
        return self.resolve_path(self.memory.rerank_model_path)

    @property
    def knowledge_corpus_abs_path(self) -> Path:
        return self.resolve_path(self.knowledge.corpus_dir)

    @property
    def knowledge_chroma_abs_path(self) -> Path:
        return self.resolve_path(self.knowledge.chroma_path)

    @property
    def knowledge_embedding_abs_path(self) -> Path:
        return self.resolve_path(self.knowledge.embedding_model_path)

    @property
    def relationship_abs_path(self) -> Path:
        return self.resolve_path(self.proactive.relationship.persist_path)

    @property
    def stance_abs_path(self) -> Path:
        return self.resolve_path(self.stance.persist_path)

    @property
    def style_abs_path(self) -> Path:
        return self.resolve_path("data/memory/style.db")

    @property
    def dialogue_abs_path(self) -> Path:
        return self.dialogue_paths()[1]

    def dialogue_paths(self, source=None, target=None) -> tuple[Path, Path]:
        path = self.resolve_path(self.conversation.persist_path)
        if path.suffix.lower() not in (".json", ".db"):
            raise ValueError("conversation.persist_path 应为 .db 或旧版 .json 路径")
        src = (self.resolve_path(source) if source else path if path.suffix.lower() == ".json" else path.with_suffix(".json")).resolve()
        dst = (self.resolve_path(target) if target else path if path.suffix.lower() == ".db" else path.with_suffix(".db")).resolve()
        if src.suffix.lower() != ".json" or dst.suffix.lower() != ".db":
            raise ValueError("旧记录应为 .json，目标应为独立的 .db")
        style = self.style_abs_path
        owner = style.with_name("style-owner.json")
        memory_paths = (self.memory_db_abs_path, self.resolve_path(self.memory_v2.storage.db_path))
        for reserved in (style, owner, Path(str(style) + "-wal"), Path(str(style) + "-shm")):
            for other in (src, dst, *memory_paths):
                if reserved == other.resolve() or (reserved.exists() and other.exists() and reserved.samefile(other)):
                    raise ValueError("Style 资料不能与对话库或记忆库共用路径")
        for other in (src, *memory_paths):
            if dst == other.resolve() or (dst.exists() and other.exists() and dst.samefile(other)):
                raise ValueError("对话库不能与旧文件或记忆库共用路径")
        return src, dst

    @property
    def welcome_abs_path(self) -> Path:
        return self.resolve_path(self.proactive.welcome.persist_path)

    @property
    def proactive_abs_path(self) -> Path:
        return self.resolve_path(self.proactive.care.persist_path)

    @property
    def life_abs_path(self) -> Path:
        return self.resolve_path(self.life.persist_path)

    @property
    def journal_abs_path(self) -> Path:
        return self.resolve_path(self.life.journal_path)

    @property
    def arona_memory_abs_path(self) -> Path:
        return self.resolve_path(self.life.arona_memory_path)

    @property
    def thought_abs_path(self) -> Path:
        return self.resolve_path(self.life.thought.persist_path)

    @property
    def logging_dir_abs_path(self) -> Path:
        return self.resolve_path(self.logging.dir)

    @property
    def logging_file_abs_path(self) -> Path:
        return self.logging_dir_abs_path / self.logging.filename


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(config_path: Path | None = None) -> AppConfig:
    example_path = BACKEND_DIR / "config.example.yaml"
    user_path = config_path or (BACKEND_DIR / "config.yaml")

    data: dict[str, Any] = {}
    if example_path.is_file():
        with example_path.open(encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

    if user_path.is_file():
        with user_path.open(encoding="utf-8") as f:
            user_data = yaml.safe_load(f) or {}
        data = _deep_merge(data, user_data)

    return AppConfig.model_validate(data)


@lru_cache(maxsize=1)
def get_config() -> AppConfig:
    return load_config()
