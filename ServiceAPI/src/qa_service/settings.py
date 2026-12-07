"""Application settings.

Settings describe the *scaffold*: no runtime discovery, no model loading and no
database creation happens while settings are loaded.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator

from qa_contracts.base import ContractModel
from qa_contracts.models import (
    EXTERNAL_RUNTIME_ID,
    ExecutionLocation,
    InferencePolicy,
    RuntimeKind,
    RuntimeTarget,
)
from qa_contracts.retrieval_text import CONTEXTUAL_KEYWORD_PROFILE

ScaffoldMode = Literal["scaffold", "operational"]


class SelectionLimits(ContractModel):
    max_candidate_kbs: int = Field(default=20, ge=1, le=200)
    max_selected_kbs: int = Field(default=3, ge=1, le=20)
    per_kb_candidate_budget: int = Field(default=20, ge=1, le=200)
    probe_concurrency: int = Field(default=4, ge=1, le=64)
    probe_timeout_ms: int = Field(default=1500, ge=1)


class ChunkingSettings(ContractModel):
    """No default size: the values must come from a corpus analysis decision."""

    target_tokens: int | None = Field(default=None, ge=1)
    overlap_tokens: int | None = Field(default=None, ge=0)
    keyword_profile: str = CONTEXTUAL_KEYWORD_PROFILE

    @property
    def configured(self) -> bool:
        return self.target_tokens is not None and self.overlap_tokens is not None


class VectorSettings(ContractModel):
    """Explicit dense-vector configuration; absent means keyword-only snapshots.

    The profile values must come from the embedding model's own documentation
    (dimension, normalization, preprocessing, truncation), never guessed.
    """

    dimension: int | None = Field(default=None, ge=1)
    normalized: bool = True
    preprocessing: str = "none"
    truncation_tokens: int | None = Field(default=None, ge=1)
    # "truncate" without a token limit is rejected by EmbeddingProfile, so the
    # default must be the fail-closed ``reject`` policy.
    truncation_policy: Literal["reject", "truncate"] = "reject"
    profile_key: str = "dense-v1"

    @property
    def configured(self) -> bool:
        if self.dimension is None:
            return False
        if self.truncation_policy == "truncate" and self.truncation_tokens is None:
            raise ValueError("truncation_policy 'truncate' requires truncation_tokens")
        return True


class UploadSettings(ContractModel):
    """Explicit upload size ceiling; the upload route and the parser must agree.

    The parser accepts large PDFs from an authorized local root, so the HTTP
    upload channel must not silently cap the same file at a different bound.
    """

    max_bytes: int = Field(default=200 * 1024 * 1024, ge=1)


class ExternalProviderSettings(ContractModel):
    target_id: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    display_name: str = ""
    endpoint: str
    api_key_env: str = Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$")
    api_prefix: str = Field(default="/v1", pattern=r"^(?:/[a-zA-Z0-9_-]+)*$")
    response_format: Literal["json_schema", "json_object"] = "json_schema"
    thinking: bool | None = None
    stream: bool = True
    embedding_revisions: dict[str, str] = Field(default_factory=dict)

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        url = urlsplit(value.strip())
        if (
            url.scheme not in {"http", "https"} or not url.hostname
            or url.username is not None or url.password is not None
            or url.query or url.fragment or re.search(r"[\s\\]", value.strip())
        ):
            raise ValueError("provider endpoint must be an HTTP URL without credentials")
        _ = url.port
        return value.strip()

    @field_validator("embedding_revisions")
    @classmethod
    def validate_revisions(cls, revisions: dict[str, str]) -> dict[str, str]:
        if any(not tag.strip() or not revision.strip() for tag, revision in revisions.items()):
            raise ValueError("embedding revisions require a model tag and deployment revision")
        return revisions

    def target(self) -> RuntimeTarget:
        return RuntimeTarget(
            target_id=self.target_id,
            kind=RuntimeKind.OPENAI_COMPATIBLE,
            display_name=self.display_name or self.target_id,
            location=ExecutionLocation.CONFIGURED_REMOTE,
        )


class Settings(ContractModel):
    mode: ScaffoldMode = "scaffold"
    serve_webui: bool = False
    dense_disk_cache: bool = False
    enable_query_rewrite: bool | None = None
    answer_style: Literal["strict_evidence", "conversational"] = "strict_evidence"
    vector_profile_id: str | None = None
    openai_profile_id: str | None = None
    external_providers: list[ExternalProviderSettings] = Field(default_factory=list)
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    data_dir: Path = Path("var")
    allowed_origins: list[str] = Field(default_factory=list)
    #: Server-side allow-list. Clients may only reference ``target_id``.
    runtime_targets: list[RuntimeTarget] = Field(default_factory=list)
    #: Private server configuration, keyed by an allow-listed target ID. Never returned by API.
    runtime_endpoints: dict[str, str] = Field(default_factory=dict)
    #: Server-only external (OpenAI-compatible) endpoint for ``configured_remote``
    #: bindings. Never accepted from a request; the credential is read from the
    #: environment named by ``QA_EXTERNAL_MODEL_API_KEY`` at call time.
    external_model_endpoint: str | None = None
    external_model_tag: str | None = None
    external_model_response_format: Literal["json_schema", "json_object"] = "json_schema"
    #: Server-side authorized local roots (``root_id`` → absolute path).
    source_roots: dict[str, Path] = Field(default_factory=dict)
    selection: SelectionLimits = Field(default_factory=SelectionLimits)
    chunking: ChunkingSettings = Field(default_factory=ChunkingSettings)
    vector: VectorSettings = Field(default_factory=VectorSettings)
    upload: UploadSettings = Field(default_factory=UploadSettings)
    ocr_language: str | None = None
    organized_answers: bool = True
    retrieval_fetch_k: int = Field(default=30, ge=1)
    candidate_pool_k: int = Field(default=10, ge=1)
    answer_max_points: int = Field(default=8, ge=1)
    generation_context_tokens: int = Field(default=8192, ge=1)
    max_model_output_chars: int = Field(default=64000, ge=1)
    #: Local payloads are opt-in and never part of an HTTP response.
    debug_trace: Literal["off", "local"] = "off"
    trace_launch_id: str = ""
    trace_max_bytes: int = Field(default=2 * 1024 * 1024, ge=1)
    trace_retention_days: int = Field(default=7, ge=1)
    #: Server-level retrieval arm selection, for controlled ablations.
    #: ``auto`` keeps the existing behaviour byte-for-byte; an explicit mode
    #: forces exactly one arm and fails loudly when the snapshot cannot serve it.
    #: This is a deployment setting, never a request field.
    retrieval_mode: Literal[
        "auto", "keyword", "vector", "fusion", "fusion_rerank"
    ] = "auto"
    default_history_policy: Literal["reset_on_scope_change", "carry_user_questions"] = (
        "reset_on_scope_change"
    )

    @property
    def is_scaffold(self) -> bool:
        return self.mode == "scaffold"

    @property
    def legacy_provider(self) -> ExternalProviderSettings | None:
        endpoint = (self.external_model_endpoint or "").strip()
        if not endpoint:
            return None
        return ExternalProviderSettings(
            target_id=EXTERNAL_RUNTIME_ID,
            display_name="OpenAI-compatible",
            endpoint=endpoint,
            api_key_env="QA_EXTERNAL_MODEL_API_KEY",
            response_format=self.external_model_response_format,
        )

    @property
    def external_target(self) -> RuntimeTarget | None:
        provider = self.legacy_provider
        return provider.target() if provider is not None else None

    @model_validator(mode="after")
    def check_provider_ids(self) -> Settings:
        external = [entry.target_id for entry in self.external_providers]
        local = {entry.target_id for entry in self.runtime_targets}
        if len(external) != len(set(external)) or local.intersection(external):
            raise ValueError("duplicate runtime target_id in QA_EXTERNAL_PROVIDERS")
        if EXTERNAL_RUNTIME_ID in external:
            raise ValueError("openai-compatible is reserved for the legacy provider")
        _ = self.legacy_provider
        return self

    @property
    def inference_policies(self) -> list[InferencePolicy]:
        policies = [InferencePolicy.LOCAL_ONLY]
        if self.external_providers or self.legacy_provider is not None:
            policies.append(InferencePolicy.CONFIGURED)
        return policies


def load_settings(environ: dict[str, str] | None = None) -> Settings:
    """Read ``QA_*`` environment variables without printing or persisting secrets."""
    import json
    import os

    env = os.environ if environ is None else environ
    raw_targets = env.get("QA_RUNTIME_TARGETS", "").strip()
    targets: list[RuntimeTarget] = []
    if raw_targets:
        for entry in json.loads(raw_targets):
            if (
                entry["target_id"] == EXTERNAL_RUNTIME_ID
                or entry.get("kind") == RuntimeKind.OPENAI_COMPATIBLE
            ):
                raise ValueError("configure the external runtime with QA_EXTERNAL_MODEL_ENDPOINT")
            targets.append(
                RuntimeTarget(
                    target_id=entry["target_id"],
                    kind=RuntimeKind(entry.get("kind", "ollama")),
                    display_name=entry.get("display_name", ""),
                )
            )
    raw_endpoints = env.get("QA_RUNTIME_ENDPOINTS", "").strip()
    endpoints = json.loads(raw_endpoints) if raw_endpoints else {}
    if not isinstance(endpoints, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in endpoints.items()
    ):
        raise ValueError("QA_RUNTIME_ENDPOINTS must be a JSON object of target_id to URL")
    if set(endpoints) - {target.target_id for target in targets}:
        raise ValueError("QA_RUNTIME_ENDPOINTS contains a target outside QA_RUNTIME_TARGETS")
    raw_origins = env.get("QA_ALLOWED_ORIGINS", "").strip()
    origins = [item for item in raw_origins.split(",") if item] if raw_origins else []
    raw_root = env.get("QA_SOURCE_ROOTS", "").strip()
    roots = json.loads(raw_root) if raw_root else {}
    target_tokens = env.get("QA_CHUNK_TARGET_TOKENS", "").strip()
    overlap_tokens = env.get("QA_CHUNK_OVERLAP_TOKENS", "").strip()
    providers = json.loads(env.get("QA_EXTERNAL_PROVIDERS", "").strip() or "[]")
    if not isinstance(providers, list):
        raise ValueError("QA_EXTERNAL_PROVIDERS must be a JSON array")
    rewrite = env.get("QA_ENABLE_QUERY_REWRITE")
    return Settings(
        dense_disk_cache=_bool_env(
            env.get("QA_DENSE_NUMPY_DISK_CACHE", "false"), "QA_DENSE_NUMPY_DISK_CACHE"
        ),
        enable_query_rewrite=(
            _bool_env(rewrite, "QA_ENABLE_QUERY_REWRITE") if rewrite is not None else None
        ),
        answer_style=env.get("QA_ANSWER_STYLE", "strict_evidence"),
        serve_webui=_bool_env(env.get("QA_SERVE_WEBUI", "false"), "QA_SERVE_WEBUI"),
        vector_profile_id=env.get("QA_VECTOR_PROFILE_ID", "").strip() or None,
        openai_profile_id=env.get("QA_OPENAI_PROFILE_ID", "").strip() or None,
        external_providers=providers,
        mode=env.get("QA_MODE", "scaffold"),
        host=env.get("QA_HOST", "127.0.0.1"),
        port=int(env.get("QA_PORT", "8000")),
        data_dir=Path(env.get("QA_DATA_DIR", "var")),
        allowed_origins=origins,
        runtime_targets=targets,
        runtime_endpoints=endpoints,
        external_model_endpoint=(
            env.get("QA_EXTERNAL_MODEL_ENDPOINT", "").strip() or None
        ),
        external_model_tag=env.get("QA_EXTERNAL_MODEL_TAG", "").strip() or None,
        external_model_response_format=(
            env.get("QA_EXTERNAL_MODEL_RESPONSE_FORMAT", "").strip() or "json_schema"
        ),
        source_roots={key: Path(value) for key, value in roots.items()},
        selection=SelectionLimits(
            max_candidate_kbs=int(env.get("QA_MAX_CANDIDATE_KBS", "20")),
            max_selected_kbs=int(env.get("QA_MAX_SELECTED_KBS", "3")),
            probe_timeout_ms=int(env.get("QA_PROBE_TIMEOUT_MS", "1500")),
        ),
        chunking=ChunkingSettings(
            target_tokens=int(target_tokens) if target_tokens else None,
            overlap_tokens=int(overlap_tokens) if overlap_tokens else None,
            keyword_profile=env.get("QA_KEYWORD_PROFILE", CONTEXTUAL_KEYWORD_PROFILE),
        ),
        vector=VectorSettings(
            dimension=(
                int(env["QA_VECTOR_DIMENSION"])
                if env.get("QA_VECTOR_DIMENSION", "").strip()
                else None
            ),
            normalized=env.get("QA_VECTOR_NORMALIZED", "true").lower() != "false",
            preprocessing=env.get("QA_VECTOR_PREPROCESSING", "none"),
            truncation_tokens=(
                int(env["QA_VECTOR_TRUNCATION_TOKENS"])
                if env.get("QA_VECTOR_TRUNCATION_TOKENS", "").strip()
                else None
            ),
            truncation_policy=env.get("QA_VECTOR_TRUNCATION_POLICY", "reject"),
            profile_key=env.get("QA_VECTOR_PROFILE_KEY", "dense-v1"),
        ),
        upload=UploadSettings(
            max_bytes=int(env.get("QA_UPLOAD_MAX_BYTES", str(200 * 1024 * 1024)))
        ),
        ocr_language=env.get("QA_OCR_LANGUAGE", "").strip() or None,
        retrieval_mode=_retrieval_mode(env.get("QA_RETRIEVAL_MODE")),
        organized_answers=_bool_env(env.get("QA_ORGANIZED_ANSWERS", "true")),
        retrieval_fetch_k=int(env.get("QA_RETRIEVAL_FETCH_K", "30")),
        candidate_pool_k=int(env.get("QA_CANDIDATE_POOL_K", "10")),
        answer_max_points=int(env.get("QA_ANSWER_MAX_POINTS", "8")),
        generation_context_tokens=int(env.get("QA_GENERATION_CONTEXT_TOKENS", "8192")),
        max_model_output_chars=int(env.get("QA_MAX_MODEL_OUTPUT_CHARS", "64000")),
        debug_trace=env.get("QA_DEBUG_TRACE", "off").strip().lower(),
        trace_launch_id=env.get("QA_TRACE_LAUNCH_ID", "").strip(),
        trace_max_bytes=int(env.get("QA_TRACE_MAX_BYTES", str(2 * 1024 * 1024))),
        trace_retention_days=int(env.get("QA_TRACE_RETENTION_DAYS", "7")),
    )


def _bool_env(raw: str, name: str = "QA_ORGANIZED_ANSWERS") -> bool:
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean")


RETRIEVAL_MODES = ("auto", "keyword", "vector", "fusion", "fusion_rerank")


def _retrieval_mode(raw: str | None) -> str:
    """Validate the deployment's retrieval arm selection at startup."""
    value = (raw or "auto").strip().lower()
    if value not in RETRIEVAL_MODES:
        raise ValueError(
            "QA_RETRIEVAL_MODE must be one of " + ", ".join(RETRIEVAL_MODES)
        )
    return value
