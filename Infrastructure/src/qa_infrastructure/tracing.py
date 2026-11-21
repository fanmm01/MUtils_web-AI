"""Content-free answer diagnostics with explicitly enabled local payload files.

A payload limit applies to each record, including its JSON envelope. Recording
never creates/migrates a database and never changes an answer's outcome.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from qa_infrastructure.sqlite import SQLiteStore

_LOG = logging.getLogger(__name__)
_LOGGING_LOCK = threading.Lock()
_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_RECORD_FILE = re.compile(r"[0-9]+_[0-9a-f]{32}\.json\Z")
_REASONING = re.compile(
    r"<(?P<tag>think|thinking|analysis|reasoning)\b[^>]*>.*?(?:</(?P=tag)\s*>|$)",
    re.IGNORECASE | re.DOTALL,
)
_REDACTED = "[REDACTED]"
_INLINE_CREDENTIAL = re.compile(
    r"(?i)\b(api[_-]?key|password|passwd|client[_-]?secret|access[_-]?token|auth[_-]?token|token)"
    r"([\s\"']*[:=][\s\"']*)([^\s\"'&,;<>}]+)"
)
_AUTH_HEADER = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_URL_CREDENTIAL = re.compile(r"(?i)(https?://)[^/\s@]+@")
_OMITTED = "[OMITTED_REASONING]"
_NUMERIC_FIELDS = frozenset({
    "attempt", "count", "candidate_count", "selected_count", "point_count",
    "valid_points", "invalid_points", "source_count", "input_chars", "output_chars",
    "prompt_chars", "elapsed_ms", "duration_ms", "budget_tokens", "context_tokens",
    "input_tokens", "output_tokens", "total_tokens", "omitted_count", "rank", "score",
    "truncated", "fallback", "retry", "succeeded", "failed", "hit_count", "safe_count",
    "quarantined_count", "target_count", "pending_count", "accepted_count", "unresolved_count",
    "max_tokens", "temperature", "usage_known", "cancelled", "changed", "delay_ms",
})
_DIGEST_FIELDS = frozenset({"digest", "prompt_digest", "output_digest", "input_digest"})
_HIDDEN_FIELDS = frozenset({
    "analysis", "reasoning", "reasoningcontent", "reasoningtext", "thinking", "thought",
    "thoughts", "chainofthought", "hiddenthought", "hiddenthoughts", "internalreasoning",
})

# Only these application-owned codes/templates may appear in ordinary messages.
# Do not interpolate model text, exception messages or caller-supplied templates.
REASON_MESSAGES = {
    "request_accepted": "开始执行已接收问题。",
    "query_rewrite_completed": "问题改写步骤已完成。",
    "retrieval_candidates_ready": "已完成候选原文检索与权限校验。",
    "no_evidence": "当前固定范围没有可信候选原文。",
    "context_budget_exceeded": "问题与资料超过上下文预算。",
    "repair_context_budget_exceeded": "纠错提示词超过预算，不增加额外调用。",
    "selector_fallback": "选择纠错后仍不合格，采用有界候选继续校验。",
    "selection_validated": "候选选择已通过校验。",
    "selector_format_invalid": "候选选择输出不符合约定格式。",
    "generator_format_invalid": "整理输出不符合约定格式。",
    "claim_validated": "整理要点已通过证据校验。",
    "claim_needs_repair": "存在未通过校验的要点，将汇总后修正一次。",
    "repair_requested": "已汇总失败要点及具体诊断，统一修正一次。",
    "repair_target_rejected": "修正返回未知、已完成或重复目标，不追加输出。",
    "repair_validated": "失败目标修正后通过完整校验。",
    "repair_invalid": "修正后仍不受支持或重复已通过内容，不再重试。",
    "repair_exhausted": "本轮纠错额度已耗尽，不增加额外调用。",
    "output_truncated": "模型输出达到长度限制。",
    "model_call_started": "开始本轮模型调用。",
    "provider_completed": "本轮模型调用正常结束。",
    "provider_retry": "模型服务暂时不可用，正在重试。",
    "model_call_failed": "本轮模型调用失败。",
    "cancelled": "执行已取消。",
    "consumer_closed": "调用方已结束读取模型输出。",
    "model_output_limit": "模型输出超过本轮长度上限。",
    "provider_unavailable": "所需模型服务当前不可用。",
    "model_memory_insufficient": (
        "运行时内存不足，无法加载本轮模型；可关闭占用程序或减小模型上下文。"
    ),
    "model_unavailable": "本轮绑定的模型当前不可用。",
    "model_changed": "本轮模型身份与固定配置不一致。",
    "model_capability_missing": "本轮缺少所需模型角色或能力。",
    "inference_policy_violation": "推理配置未通过服务端策略校验。",
    "permission_denied": "本轮访问权限校验未通过。",
    "unauthenticated": "本轮身份校验未通过。",
    "validation_failed": "本轮输入或协议校验未通过。",
    "feature_not_implemented": "本轮依赖的执行能力尚未实现。",
    "evidence_insufficient": "本轮可信证据不足。",
    "rate_limited": "模型服务限流。",
    "not_found": "本轮所需资源不存在。",
    "gone": "本轮固定的资源已不可用。",
    "conflict": "本轮固定状态与当前资源状态冲突。",
    "internal_error": "本轮执行出现内部错误。",
    "answer_execution_failed": "问答执行异常，未进入额外模型纠错。",
    "timeout": "模型调用超过允许等待时间。",
    "numeric_mismatch": "整理要点中的数值与原文不一致。",
    "date_mismatch": "整理要点中的日期与原文不一致。",
    "unit_mismatch": "整理要点中的单位与原文不一致。",
    "negation_mismatch": "整理要点改变了原文的否定或禁止含义。",
    "condition_mismatch": "整理要点遗漏或改变了原文条件。",
    "claim_not_supported": "所引证据不能确认支持该要点。",
    "missing_citation_ids": "整理要点缺少有效来源引用。",
    "citation_not_in_selected_evidence": "引用不属于本轮已选择的可信资料。",
    "point_limit_exceeded": "整理要点超过本轮数量上限。",
    "answer_organized": "已根据原文完成整理，全部要点通过本轮校验。",
    "answer_partial": "仅保留已验证要点，部分内容未通过校验或上下文受限。",
    "answer_source_only": "已找到可信来源，本轮只提供原文资料。",
    "selector_empty": "模型未采纳候选资料，保留原文供参考。",
    "stage_completed": "本轮阶段执行完成。",
    "stage_failed": "本轮阶段执行失败。",
    "stage_limited": "本轮阶段因资源或额度限制结束。",
    "stage_invalid": "本轮阶段校验未通过。",
    "stage_recorded": "已记录本轮阶段摘要。",
}
_REASON_ALIASES = {
    "ProviderUnavailable": "provider_unavailable", "ModelUnavailable": "model_unavailable",
    "TransientProviderError": "provider_unavailable",
    "ModelChanged": "model_changed", "ModelCapabilityMissing": "model_capability_missing",
    "InferencePolicyViolation": "inference_policy_violation",
    "PermissionDenied": "permission_denied", "FeatureNotImplemented": "feature_not_implemented",
    "EvidenceInsufficient": "evidence_insufficient",
    "OutputLimitExceeded": "model_output_limit", "TimeoutError": "timeout",
    "CancelledError": "cancelled", "ValidationFailed": "validation_failed",
    "ValueError": "validation_failed", "TypeError": "validation_failed",
    "RuntimeError": "internal_error",
}
# Exact equality to known static program messages is safe; never classify unknown
# free-form messages by substring, which could retain or mislabel user content.
_MESSAGE_CODES = {message: code for code, message in REASON_MESSAGES.items()}
_MESSAGE_CODES.update({
    "问题与单条资料超过上下文预算。": "context_budget_exceeded",
    "选择纠错提示词超出预算，不增加额外调用。": "repair_context_budget_exceeded",
    "选中资料与整理提示词超过预算，保留原文。": "context_budget_exceeded",
    "修正输出达到长度限制，不增加第三次调用。": "model_output_limit",
    "纠错提示词超过预算，保留有效结果，不拆成多次调用。": "repair_context_budget_exceeded",
    "已根据选中原文整理，每个要点均通过本轮支持检查。": "answer_organized",
    "仅保留已验证要点；部分输出经一次纠错仍未通过，或上下文受限。": "answer_partial",
    "已找到可信来源；本轮未形成通过校验的AI整理，以下仅供原文参考。": "answer_source_only",
    "模型未采纳候选资料；以下为检索原文，不作为已回答问题的证明。": "selector_empty",
})
_STAGE_CODES = {
    "request.accepted": "request_accepted", "query.rewrite": "query_rewrite_completed",
    "retrieval.candidates": "retrieval_candidates_ready",
    "prompt.budget": "context_budget_exceeded",
    "model.call.started": "model_call_started", "repair.requested": "repair_requested",
    "provider.retry": "provider_retry",
    "repair.exhausted": "repair_exhausted",
}
_STAGE_OUTCOME_CODES = {
    ("evidence.selection", "ok"): "selection_validated",
    ("evidence.selection", "invalid"): "selector_format_invalid",
    ("claim.validation", "ok"): "claim_validated",
    ("claim.validation", "needs_repair"): "claim_needs_repair",
    ("repair.validated", "ok"): "repair_validated",
    ("repair.validated", "invalid"): "repair_invalid",
    ("repair.validated", "rejected"): "repair_target_rejected",
    ("repair.exhausted", "fallback"): "selector_fallback",
    ("model.call.finished", "ok"): "provider_completed",
    ("model.call.finished", "failed"): "model_call_failed",
    ("terminal", "organized"): "answer_organized",
    ("terminal", "partial"): "answer_partial",
    ("terminal", "source_only"): "answer_source_only",
    ("terminal", "refused"): "no_evidence",
    ("terminal", "failed"): "answer_execution_failed",
    ("terminal", "cancelled"): "cancelled",
}
_OUTCOME_CODES = {
    "ok": "stage_completed", "failed": "stage_failed", "invalid": "stage_invalid",
    "limited": "stage_limited", "cancelled": "cancelled",
}


def _known_reason(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if value in REASON_MESSAGES:
        return value
    if value in _REASON_ALIASES:
        return _REASON_ALIASES[value]
    # Domain ErrorCode values use upper-case spelling for the same fixed codes.
    lowered = value.lower()
    return lowered if lowered in REASON_MESSAGES else None


def _diagnostic_reason(stage: str, outcome: str, message: str, details: dict) -> str:
    for key in ("reason_code", "message_code"):
        known = _known_reason(details.get(key))
        if known:
            return known
    known = _known_reason(message) or _MESSAGE_CODES.get(message)
    if known:
        return known
    return _STAGE_OUTCOME_CODES.get((stage, outcome)) or _STAGE_CODES.get(stage) or (
        _OUTCOME_CODES.get(outcome, "stage_recorded")
    )


def _configure_logging() -> None:
    """Make summaries visible in API/worker stdout without changing root policy."""
    with _LOGGING_LOCK:
        if not _LOG.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
            _LOG.addHandler(handler)
        if _LOG.level == logging.NOTSET:
            _LOG.setLevel(logging.INFO)


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _json_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8", errors="replace")


def _key_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _credential_key(key: str) -> bool:
    name = _key_name(key)
    return name in {"key", "auth", "token", "cookie", "setcookie", "bearer"} or any(
        part in name for part in (
            "apikey", "password", "passwd", "secret", "credential", "authorization",
            "authentication", "privatekey", "accesskey", "accesstoken", "refreshtoken",
            "authtoken", "bearertoken", "sessiontoken",
        )
    ) or name.endswith(("token", "key", "auth"))


def _secret_values() -> tuple[str, ...]:
    return tuple(sorted(
        {value for key, value in os.environ.items() if value and _credential_key(key)},
        key=len,
        reverse=True,
    ))


def _mask_text(value: str, secrets: tuple[str, ...]) -> str:
    value = _REASONING.sub(_OMITTED, value)
    for secret in secrets:
        value = value.replace(secret, _REDACTED)
    value = _AUTH_HEADER.sub(lambda match: f"{match[1]} {_REDACTED}", value)
    value = _URL_CREDENTIAL.sub(lambda match: f"{match[1]}{_REDACTED}@", value)
    return _INLINE_CREDENTIAL.sub(lambda match: f"{match[1]}{match[2]}{_REDACTED}", value)


def _redact(value: Any, secrets: tuple[str, ...], depth: int = 0) -> Any:
    if depth > 32:
        return "[MAX_DEPTH]"
    if isinstance(value, str):
        return _mask_text(value, secrets)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return _REDACTED if str(value) in secrets else value
    if isinstance(value, float):
        if str(value) in secrets:
            return _REDACTED
        return value if math.isfinite(value) else "[NON_FINITE]"
    if isinstance(value, dict):
        for field in ("type", "channel"):
            kind = value.get(field)
            if isinstance(kind, str) and _key_name(kind) in (
                _HIDDEN_FIELDS | {"reasoningtext", "redactedthinking"}
            ):
                return _OMITTED
        result: dict[str, Any] = {}
        for key, child in value.items():
            key = key if isinstance(key, str) else "[NON_STRING_KEY]"
            safe_key = _mask_text(key, secrets)
            if _key_name(key) in _HIDDEN_FIELDS:
                result[safe_key] = _OMITTED
            elif _credential_key(key):
                result[safe_key] = _REDACTED
            else:
                result[safe_key] = _redact(child, secrets, depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_redact(child, secrets, depth + 1) for child in value]
    # Do not call arbitrary __str__/__repr__, which can contain credentials.
    return "[UNSUPPORTED_VALUE]"


def _safe_component(value: str, secrets: tuple[str, ...] = ()) -> str:
    masked = _mask_text(value, secrets)
    reserved = masked.split(".", 1)[0].upper() in {
        "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)),
        *(f"LPT{i}" for i in range(10)),
    }
    if masked == value and _COMPONENT.fullmatch(value) and not value.endswith(".") and not reserved:
        return value
    return "id_" + _sha256(value.encode("utf-8", errors="replace"))


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _check_ancestry(path: Path) -> None:
    for parent in (*reversed(path.parents), path):
        if _linked(parent):
            raise OSError("trace directories cannot be links")


def _mkdir_private(path: Path) -> None:
    # Check each component before using it, including configured data_dir/logs.
    for parent in (*reversed(path.parents), path):
        if _linked(parent):
            raise OSError("trace directories cannot be links")
        parent.mkdir(mode=0o700, exist_ok=True)
        if _linked(parent) or not parent.is_dir():
            raise OSError("trace path is not a private directory")


def _bounded_document(document: dict, max_bytes: int) -> tuple[bytes | None, bool]:
    encoded = _json_bytes(document)
    if len(encoded) <= max_bytes:
        return encoded, False
    envelope = {
        "truncated": True,
        "original_bytes": len(encoded),
        "sha256": _sha256(encoded),
        "preview": "",
    }
    if len(_json_bytes(envelope)) > max_bytes:
        minimum = b'{"truncated":true}'
        return (minimum if len(minimum) <= max_bytes else None), True
    text = encoded.decode("utf-8")
    low, high = 0, min(len(text), max_bytes)
    while low < high:
        middle = (low + high + 1) // 2
        envelope["preview"] = text[:middle]
        if len(_json_bytes(envelope)) <= max_bytes:
            low = middle
        else:
            high = middle - 1
    envelope["preview"] = text[:low]
    return _json_bytes(envelope), True


class AnswerTraceRecorder:
    """Best-effort metadata index; raw text only under ``logs/traces`` in local mode."""

    def __init__(
        self,
        data_dir: Path,
        mode: str = "off",
        launch_id: str = "",
        max_bytes: int = 2 * 1024 * 1024,
        retention_days: int = 7,
        store: SQLiteStore | None = None,
    ) -> None:
        _configure_logging()
        self.data_dir = Path(data_dir).absolute()
        self.mode = mode if mode in {"off", "local"} else "off"
        self.launch_id = _safe_component(launch_id or uuid4().hex, _secret_values())
        self.max_bytes = max(1, int(max_bytes))
        self.retention_days = max(1, int(retention_days))
        self.store = store
        self.trace_root = self.data_dir / "logs" / "traces"
        self.trace_dir = self.trace_root / self.launch_id
        self._cleanup_lock = threading.Lock()
        self._next_cleanup = 0.0

    def trace_id(self, answer_id: str) -> str:
        return answer_id

    async def record(
        self,
        *,
        answer_id: str,
        stage: str,
        outcome: str = "ok",
        message: str = "",
        attempt: int = 0,
        call_id: str | None = None,
        details: dict | None = None,
        payload: dict | None = None,
    ) -> None:
        try:
            metadata = await asyncio.to_thread(
                self._prepare,
                answer_id, stage, outcome, message, attempt, call_id, details, payload,
            )
            try:
                _LOG.info("answer_trace %s", _json_bytes(metadata).decode("utf-8"))
            except Exception as error:
                self._warning("logging", error)
            if self.store is not None:
                try:
                    await self.store.execute(
                        "INSERT INTO answer_traces ("
                        "record_id, trace_id, answer_id, launch_id, call_id, stage, attempt, "
                        "outcome, reason_code, message, details_json, payload_path, "
                        "payload_digest, payload_bytes, truncated, mode, process_id, created_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",

                        (
                            metadata["record_id"], metadata["trace_id"], metadata["answer_id"],
                            metadata["launch_id"], metadata["call_id"], metadata["stage"],
                            metadata["attempt"], metadata["outcome"], metadata["reason_code"],
                            metadata["message"],
                            _json_bytes(metadata["details"]).decode("utf-8"),
                            metadata["payload_path"], metadata["payload_digest"],
                            metadata["payload_bytes"], int(metadata["truncated"]), self.mode,
                            metadata["process_id"], metadata["created_at"],
                        ),
                    )
                except Exception as error:
                    self._warning("index", error)
        except Exception as error:
            self._warning("record", error)

    def _prepare(
        self, answer_id: str, stage: str, outcome: str, message: str, attempt: int,
        call_id: str | None, details: dict | None, payload: dict | None,
    ) -> dict[str, Any]:
        secrets = _secret_values()
        redacted_details = _redact(details or {}, secrets)
        if not isinstance(redacted_details, dict):
            redacted_details = {"omitted": redacted_details}
        detail_summary: dict[str, Any] = {
            "sha256": _sha256(_json_bytes(redacted_details)),
            "field_count": len(redacted_details),
        }
        for key, value in redacted_details.items():
            if key in _NUMERIC_FIELDS and isinstance(value, (bool, int, float)):
                detail_summary[key] = value
            elif key in _DIGEST_FIELDS and isinstance(value, str) and re.fullmatch(
                r"[0-9a-f]{64}", value
            ):
                detail_summary[key] = value
        redacted_message = _mask_text(message, secrets)
        detail_summary["message_chars"] = len(message)
        detail_summary["message_digest"] = _sha256(redacted_message.encode("utf-8"))
        reason_code = _diagnostic_reason(stage, outcome, message, redacted_details)
        safe_answer_id = _mask_text(answer_id, secrets)
        redacted_payload = _redact(payload or {}, secrets)
        metadata: dict[str, Any] = {
            "record_id": uuid4().hex,
            "trace_id": safe_answer_id,
            "answer_id": safe_answer_id,
            "launch_id": self.launch_id,
            "call_id": _mask_text(call_id, secrets) if call_id else None,
            "stage": _safe_component(stage, secrets),
            "attempt": attempt,
            "outcome": _safe_component(outcome, secrets),
            "reason_code": reason_code,
            "message": REASON_MESSAGES[reason_code],
            "details": detail_summary,
            "payload_path": None,
            "payload_digest": _sha256(_json_bytes(redacted_payload)),
            "payload_bytes": 0,
            "truncated": False,
            "mode": self.mode,
            "process_id": os.getpid(),
            "created_at": datetime.now(UTC).isoformat(),
        }
        if self.mode == "local":
            try:
                self._save(metadata, {
                    "metadata": dict(metadata),
                    "message": redacted_message,
                    "details": redacted_details,
                    "payload": redacted_payload,
                })
            except Exception as error:
                self._warning("payload", error)
        return metadata

    def _save(self, metadata: dict[str, Any], document: dict) -> None:
        data, truncated = _bounded_document(document, self.max_bytes)
        metadata["truncated"] = truncated
        if data is None:
            return
        _mkdir_private(self.trace_root)
        with self._cleanup_lock:
            now = time.time()
            if now >= self._next_cleanup:
                try:
                    self._cleanup(self.trace_root, now - self.retention_days * 86400, 0)
                except Exception as error:
                    self._warning("retention", error)
                self._next_cleanup = now + 3600
        directory = self.trace_dir / _safe_component(metadata["answer_id"])
        _mkdir_private(directory)
        path = directory / f"{os.getpid()}_{metadata['record_id']}.json"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        metadata["payload_path"] = path.relative_to(self.data_dir).as_posix()
        metadata["payload_bytes"] = len(data)

    def _cleanup(self, directory: Path, cutoff: float, depth: int) -> None:
        """Visit only our three-level tree; never follow or delete a link/junction."""
        _check_ancestry(directory)
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if _linked(path):
                    continue
                if depth < 2 and entry.is_dir(follow_symlinks=False):
                    if not _COMPONENT.fullmatch(entry.name):
                        continue
                    self._cleanup(path, cutoff, depth + 1)
                    try:
                        if path.stat().st_mtime < cutoff:
                            path.rmdir()
                    except OSError:
                        pass
                elif depth == 2 and _RECORD_FILE.fullmatch(entry.name):
                    if entry.is_file(follow_symlinks=False) and (
                        entry.stat(follow_symlinks=False).st_mtime < cutoff
                    ):
                        path.unlink()

    @staticmethod
    def _warning(operation: str, error: Exception) -> None:
        # Exception messages/tracebacks can contain raw model text or credentials.
        try:
            _LOG.warning(
                "answer_trace degraded operation=%s error_type=%s", operation, type(error).__name__
            )
        except Exception:
            # A broken application-supplied handler is also a recording failure.
            pass
