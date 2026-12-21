"""Type-safe application configuration loaded from environment variables."""

from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

if TYPE_CHECKING:
    from app.models.model_profile import ModelProfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    """Application settings isolated from generic host environment names."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "SuperBizAgent"
    app_version: str = "1.0.0"
    app_debug: bool = False
    host: str = "0.0.0.0"
    port: int = 9900

    dashscope_api_key: str = ""
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    dashscope_model: str = "qwen-max"
    dashscope_embedding_model: str = "text-embedding-v4"
    embedding_dimensions: int = Field(default=1024, gt=0)
    embedding_batch_size: int = Field(default=10, gt=0)
    embedding_timeout_seconds: float = Field(default=30.0, gt=0)
    embedding_max_retries: int = Field(default=3, ge=0)

    milvus_host: str = "localhost"
    milvus_port: int = 19530
    milvus_timeout: int = 10000
    milvus_allow_drop_on_dimension_mismatch: bool = False

    rag_top_k: int = Field(default=3, gt=0)
    rag_retrieval_mode: Literal["dense", "bm25", "hybrid"] = "hybrid"
    rag_bm25_top_k: int = Field(default=20, gt=0)
    rag_hybrid_candidate_k: int = Field(default=20, gt=0)
    rag_rrf_k: int = Field(default=60, gt=0)
    rag_model: str = "qwen-max"
    # Optional separate endpoint for the agent's chat model only (D-050). Empty
    # means the DashScope endpoint and RAG_MODEL; embeddings, knowledge and
    # long-term memory always stay on DashScope.
    agent_model_base_url: str = ""
    agent_model_api_key: str = ""
    agent_model: str = ""
    # Response model names accepted without warning, and action on an unaccepted name (D-107).
    agent_accepted_models: str = ""
    agent_on_model_mismatch: Literal["warn", "stop"] = "warn"
    # Format repairs of final answers wrapped in JSON or given as a tool's arguments (D-107, D-115).
    # Off by default since D-128: the loops no longer ask for the provider's JSON mode.
    agent_answer_repairs: bool = False
    rag_json_mode: bool = True
    rag_enable_thinking: bool | None = None
    rag_model_timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    # The single loop's task deadline, enforced once by LoopRun (stage 5b). It replaced
    # AGENT_STEP_TIMEOUT_SECONDS, which the loop and the team always widened away; that name is no longer read.
    agent_task_timeout_seconds: float = Field(default=480.0, gt=0, allow_inf_nan=False)
    # How long a blocked task (waiting on ask_user) stays resumable in memory (D-101).
    blocked_task_ttl_seconds: float = Field(default=86400.0, gt=0, le=30 * 86400, allow_inf_nan=False)
    # With the sandbox, the single loop is reminded once to run the tests when it answers after
    # changing files without a passing run; the answer is then marked unverified (D-087).
    agent_remind_to_run: bool = True
    # Optional prices for the usage report; unset means no cost estimate (D-034).
    model_input_price_per_million_tokens: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    model_output_price_per_million_tokens: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    rag_query_rewrite_model: str = "qwen3.8-flash"
    rag_enable_rerank: bool = True
    rag_rerank_top_k: int = Field(default=12, ge=2, le=15)
    rag_rerank_model: str = "BAAI/bge-reranker-v2-m3"
    rag_rerank_cache_dir: str = "data/models/huggingface"
    rag_rerank_timeout_seconds: float = Field(default=10.0, gt=0)
    rag_context_token_budget: int = Field(default=1800, gt=0)
    # Archived by default; an explicit empty value keeps the in-memory mode.
    # Relative paths are anchored at the project root, not the working directory.
    conversation_storage_dir: str = Field(default="data/conversations", validate_default=True)
    # Background history compression (D-100): local Ollama by default; loopback only.
    summary_model_base_url: str = "http://127.0.0.1:11434/v1"
    summary_model: str = "qwen3:4b-instruct"
    summary_model_context_tokens: int = 4096
    # Personas (docs/persona_plan.md): one directory per user of named instructions and run
    # defaults. Empty turns the feature off; relative paths are anchored like the archive.
    personas_dir: str = Field(default="data/personas", validate_default=True)
    # Long-term memory (D-042): empty DSN keeps it off. PostgreSQL holds the records,
    # Milvus the vectors in a collection separate from the knowledge base.
    longterm_memory_dsn: str = ""
    longterm_memory_collection: str = "agent_memories"
    longterm_context_tokens: int = Field(default=600, gt=0)
    longterm_recall_limit: int = Field(default=5, ge=1, le=100)
    context_window_tokens: int = Field(default=32768, gt=0)
    # Per-call output cap; 2048 cut off whole modules and pages in the bench (D-036).
    context_output_tokens: int = Field(default=8192, gt=0)
    context_safety_tokens: int = Field(default=1024, ge=0)
    # Context window of the agent's chat model when it differs from CONTEXT_WINDOW_TOKENS,
    # e.g. a large GPT model behind AGENT_MODEL_BASE_URL. Tool-result budgets scale with it (D-052).
    agent_model_context_tokens: int | None = Field(default=None, gt=0)
    # Send prompt_cache_key (one per conversation) to the separate endpoint so its requests
    # are routed together and hit the prompt cache more often (D-057); turn off if refused.
    agent_model_prompt_cache_key: bool = True
    # Optional TOML file of model profiles and roles (stage 4d-2, docs/stage4d_plan.md section 10).
    # Empty: no file. The default name may be absent; a path set explicitly must exist.
    model_profiles_file: str = "models.toml"
    # Optional TOML file of tool permission rules (D-094, docs/permission_rules_plan.md).
    # Empty: no rules. The default name may be absent; a path set explicitly must exist.
    permissions_file: str = "permissions.toml"
    # Optional TOML file of user MCP servers (D-095, docs/user_mcp_plan.md).
    # Empty: no user servers. The default name may be absent; a path set explicitly must exist.
    mcp_servers_file: str = "mcp.toml"
    # Optional TOML file of scheduled tasks (D-102, docs/scheduled_tasks_plan.md).
    # Empty: no schedules. The default name may be absent; a path set explicitly must exist.
    schedules_file: str = "schedules.toml"

    # Hooks (D-060): one audit file per run in the conversation's archive directory, and an
    # optional token allowance per conversation (empty means no limit).
    hooks_audit: bool = True
    conversation_max_tokens: int | None = Field(default=None, gt=0)
    # After a task reads outside content (web search, knowledge base, attachments, user MCP tools),
    # calls that send data out are asked first, or denied with no one to ask (D-118). Writes and
    # runs are asked too only with AGENT_TAINT_ASK_WRITES.
    agent_taint_gate: bool = True
    agent_taint_ask_writes: bool = False

    # Web backend (D-046): local only by default; a token is required unless explicitly waived.
    web_host: str = "127.0.0.1"
    web_port: int = Field(default=8000, gt=0, lt=65536)
    web_access_token: str = ""
    web_allow_no_token: bool = False
    # Tools the web page asks the user to approve before each call (D-061); empty asks for none.
    # While the list is not empty, tools whose effect is unknown are asked about too (D-087).
    web_approval_tools: str = "write_file,edit_file,run_python,run_tests"
    web_approval_timeout_seconds: float = Field(default=300.0, gt=0, le=3600, allow_inf_nan=False)

    @property
    def web_approval_tool_names(self) -> frozenset[str]:
        return frozenset(name.strip() for name in self.web_approval_tools.split(",") if name.strip())
    web_user_id: str = Field(default="local", min_length=1, max_length=256)
    web_max_concurrent_runs: int = Field(default=2, ge=1, le=32)
    web_run_max_tokens: int | None = Field(default=None, ge=1)
    web_run_max_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    web_event_retention_seconds: float = Field(default=1800.0, gt=0, allow_inf_nan=False)
    web_shutdown_timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)

    chunk_max_size: int = Field(default=800, gt=0)
    chunk_overlap: int = Field(default=100, ge=0)
    rag_supported_extensions: tuple[str, ...] = (".md", ".txt", ".py", ".json", ".pdf", ".docx", ".html", ".htm")

    mcp_cls_transport: str = "streamable-http"
    mcp_cls_url: str = "http://localhost:8003/mcp"
    mcp_monitor_transport: str = "streamable-http"
    mcp_monitor_url: str = "http://localhost:8004/mcp"
    mcp_filesystem_root: str = ""
    mcp_filesystem_write_root: str = ""
    # Choosing the working directory (workspace-001, D-074): folders the agent may never read or
    # write, and optionally the only folders a working directory may be in (both ';'-separated).
    # The web page offers the choice on a loopback host, elsewhere only with allowed roots.
    workspace_choice: bool = True
    workspace_deny_dirs: str = ""
    workspace_allowed_roots: str = ""
    tavily_api_key: str = ""

    prometheus_base_url: str = "http://127.0.0.1:9090"
    prometheus_request_timeout: float = 10.0

    @field_validator("conversation_storage_dir", "personas_dir", mode="after")
    @classmethod
    def anchor_conversation_storage_dir(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        path = Path(value).expanduser()
        return str(path if path.is_absolute() else PROJECT_ROOT / path)

    @model_validator(mode="after")
    def validate_chunk_config(self) -> "Settings":
        if self.chunk_overlap >= self.chunk_max_size:
            raise ValueError("chunk_overlap must be smaller than chunk_max_size")
        return self

    @model_validator(mode="after")
    def validate_agent_model_endpoint(self) -> "Settings":
        # A separate endpoint never falls back to the DashScope key, so that key
        # is not sent to a third-party host; a separate key alone is meaningless.
        self.agent_model_base_url = self.agent_model_base_url.strip()
        self.agent_model_api_key = self.agent_model_api_key.strip()
        self.agent_model = self.agent_model.strip()
        if bool(self.agent_model_base_url) != bool(self.agent_model_api_key):
            raise ValueError("AGENT_MODEL_BASE_URL and AGENT_MODEL_API_KEY must be set together")
        return self

    @field_validator("agent_accepted_models", mode="after")
    @classmethod
    def validate_agent_accepted_models(cls, value: str) -> str:
        from app.models.model_profile import MAX_ACCEPTED_MODEL_CHARS, MAX_ACCEPTED_MODELS
        names = [item.strip() for item in value.split(",") if item.strip()]
        if len(names) > MAX_ACCEPTED_MODELS:
            raise ValueError(f"AGENT_ACCEPTED_MODELS must have at most {MAX_ACCEPTED_MODELS} items")
        if any(len(item) > MAX_ACCEPTED_MODEL_CHARS for item in names):
            raise ValueError(f"AGENT_ACCEPTED_MODELS entries must be at most {MAX_ACCEPTED_MODEL_CHARS} characters")
        return value

    @property
    def agent_accepted_model_names(self) -> tuple[str, ...]:
        return tuple(name.strip() for name in self.agent_accepted_models.split(",") if name.strip())

    @property
    def agent_model_profile(self) -> "ModelProfile":
        """The agent's chat model as one profile, built from the settings above (stage 4d-1).

        A separate endpoint (D-050) uses its own key, gets no enable_thinking (a DashScope
        parameter it may reject) and gets prompt_cache_key when enabled (D-057); DashScope gets
        enable_thinking as configured and no cache key. Rebuilt on each read, so it always
        follows the current settings."""
        from app.models.model_profile import ModelProfile
        separate = bool(self.agent_model_base_url)
        return ModelProfile(
            name='default',
            base_url=self.agent_model_base_url if separate else self.dashscope_base_url,
            api_key_env='AGENT_MODEL_API_KEY' if separate else 'DASHSCOPE_API_KEY',
            model=self.agent_model or self.rag_model,
            context_tokens=self.agent_model_context_tokens or self.context_window_tokens,
            max_output_tokens=self.context_output_tokens,
            timeout_seconds=self.rag_model_timeout_seconds,
            temperature=0,
            json_mode=self.rag_json_mode,
            enable_thinking=None if separate else self.rag_enable_thinking,
            prompt_cache_key=separate and self.agent_model_prompt_cache_key,
            input_price_per_million=self.model_input_price_per_million_tokens,
            output_price_per_million=self.model_output_price_per_million_tokens,
            accepted_models=self.agent_accepted_model_names,
            on_model_mismatch=self.agent_on_model_mismatch,
            answer_repairs=self.agent_answer_repairs,
        )

    def model_profiles(self) -> "ModelProfiles":
        """The profiles and roles of this run (stage 4d-2): from MODEL_PROFILES_FILE when it exists,
        else every role on the default profile. Read on each call, like agent_model_profile; a bad
        file raises ModelProfileError."""
        from pathlib import Path
        from app.models.model_profile import ModelProfileError, ModelProfiles, load_profiles
        default = self.agent_model_profile
        name = (self.model_profiles_file or '').strip()
        if not name:
            return ModelProfiles.single(default)
        path = Path(name)
        if not path.is_file():
            if 'model_profiles_file' not in self.model_fields_set and not path.exists():
                return ModelProfiles.single(default)
            raise ModelProfileError(f'找不到模型档案文件 {path}（MODEL_PROFILES_FILE）')
        return load_profiles(path, default, self)

    def permission_rules(self):
        """Tool permission rules from PERMISSIONS_FILE (D-094), or None when absent/empty.
        A bad or explicitly missing file raises PermissionRulesError."""
        from app.agent.permission_rules import PermissionRulesError, load_permission_rules
        name = (self.permissions_file or '').strip()
        if not name:
            return None
        path = Path(name)
        if not path.is_file():
            if 'permissions_file' not in self.model_fields_set and not path.exists():
                return None
            raise PermissionRulesError(f'找不到权限规则文件 {path}（PERMISSIONS_FILE）')
        return load_permission_rules(path)

    def user_mcp_config(self):
        """User MCP server configuration from MCP_SERVERS_FILE (D-095), or None when absent/empty.
        A bad or explicitly missing file raises UserMcpError."""
        from app.tools.user_mcp import UserMcpError, load_user_mcp
        name = (self.mcp_servers_file or '').strip()
        if not name:
            return None
        path = Path(name)
        if not path.is_file():
            if 'mcp_servers_file' not in self.model_fields_set and not path.exists():
                return None
            raise UserMcpError(f'找不到用户 MCP 配置文件 {path}（MCP_SERVERS_FILE）')
        return load_user_mcp(path)

    def schedules(self):
        """Scheduled tasks from SCHEDULES_FILE (D-102), or () when absent/empty.
        A bad or explicitly missing file raises ScheduleError."""
        from app.api.schedules import ScheduleError, load_schedules
        name = (self.schedules_file or '').strip()
        if not name:
            return ()
        path = Path(name)
        if not path.is_file():
            if 'schedules_file' not in self.model_fields_set and not path.exists():
                return ()
            raise ScheduleError(f'找不到定时任务配置文件 {path}（SCHEDULES_FILE）')
        return load_schedules(path)

    @property
    def agent_model_window_tokens(self) -> int:
        """Context window of the agent's chat model (D-052)."""
        return self.agent_model_profile.context_tokens

    @property
    def agent_model_endpoint(self) -> tuple[str, str, str]:
        """(base_url, api_key, model) for the agent's chat model."""
        profile = self.agent_model_profile
        return profile.base_url, profile.api_key(self), profile.model

    @property
    def debug(self) -> bool:
        """Backward-compatible alias for existing ``config.debug`` callers."""
        return self.app_debug

    def summary_model_problem(self) -> str | None:
        """Validate local summary model settings when --compress-history is enabled (D-100)."""
        from urllib.parse import urlparse

        if not (self.summary_model or "").strip():
            return "SUMMARY_MODEL 不能为空"
        base_url = (self.summary_model_base_url or "").strip()
        if not base_url:
            return "SUMMARY_MODEL_BASE_URL 不能为空"
        parsed = urlparse(base_url)
        if parsed.scheme not in ("http", "https"):
            return "SUMMARY_MODEL_BASE_URL 只支持 http 或 https 本机地址"
        try:
            _ = parsed.port
        except ValueError:
            return "SUMMARY_MODEL_BASE_URL 端口不合法"
        if parsed.hostname not in ("127.0.0.1", "::1", "localhost"):
            return (
                "SUMMARY_MODEL_BASE_URL 必须是本机回环地址（127.0.0.1、::1 或 localhost）；"
                "摘要会把会话原文发出去，远端模型要等 summarizer 档案角色"
            )
        if self.summary_model_context_tokens < 2048:
            return "SUMMARY_MODEL_CONTEXT_TOKENS 不能小于 2048"
        return None

    @property
    def mcp_servers(self) -> dict[str, dict[str, Any]]:
        return {
            "cls": {
                "transport": self.mcp_cls_transport,
                "url": self.mcp_cls_url,
            },
            "monitor": {
                "transport": self.mcp_monitor_transport,
                "url": self.mcp_monitor_url,
            },
        }


config = Settings()
