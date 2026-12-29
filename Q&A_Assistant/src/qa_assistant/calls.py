"""Per-invocation audit and private tracing over provider-neutral model ports."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from uuid import uuid4

from qa_contracts.answers import DraftFragment, GenerationRequest
from qa_contracts.errors import TransientProviderError
from qa_contracts.models import BindingOwner, CallResult, ModelCall, RoleBinding

_RETRY_DELAYS = (0.25, 0.75)
_MAX_RETRY_AFTER = 5.0


def provider_retry_delay(error: TransientProviderError, retries_done: int) -> float | None:
    if retries_done >= len(_RETRY_DELAYS):
        return None
    delay = error.retry_after or 0.0
    if delay > _MAX_RETRY_AFTER:
        return None
    return max(_RETRY_DELAYS[retries_done], delay)


class OutputLimitExceeded(ValueError):
    """A bounded model output may be repaired; an interrupted provider may not."""


class ModelCallRunner:
    _MAX_TRACKED_ANSWERS = 1024

    def __init__(
        self,
        generator: object,
        *,
        repository: object | None = None,
        trace: object | None = None,
        max_output_chars: int = 64000,
    ) -> None:
        self.generator = generator
        self.repository = repository
        self.trace = trace
        self.max_output_chars = max_output_chars
        self._steps: OrderedDict[str, int] = OrderedDict()

    def clear(self, answer_id: str) -> None:
        """Forget per-answer step tracking once an answer completes."""
        self._steps.pop(answer_id, None)

    def _next_step(self, answer_id: str) -> int:
        step = self._steps.get(answer_id, 0)
        self._steps[answer_id] = step + 1
        self._steps.move_to_end(answer_id)
        while len(self._steps) > self._MAX_TRACKED_ANSWERS:
            self._steps.popitem(last=False)
        return step

    async def record(self, answer_id: str, stage: str, **kwargs: object) -> None:
        if self.trace is not None:
            try:
                await self.trace.record(answer_id=answer_id, stage=stage, **kwargs)
            except Exception:
                # Optional diagnostics must not change answer decisions.
                pass

    async def stream(
        self,
        request: GenerationRequest,
        binding: RoleBinding,
        *,
        stream: Callable | None = None,
        buffered: bool = False,
    ) -> AsyncIterator[DraftFragment]:
        """Replay transient failures only while an attempt's output is private."""
        retries = 0
        while True:
            pending: list[DraftFragment] = []
            emitted = False
            try:
                async with aclosing(self._stream_once(request, binding, stream=stream)) as attempt:
                    async for fragment in attempt:
                        if buffered:
                            pending.append(fragment)
                        else:
                            emitted = True
                            yield fragment
            except OutputLimitExceeded:
                for fragment in pending:
                    yield fragment
                raise
            except TransientProviderError as error:
                delay = provider_retry_delay(error, retries)
                if emitted or delay is None:
                    raise
                retries += 1
                await self.record(
                    request.answer_id,
                    "provider.retry",
                    call_id=request.generation_id,
                    attempt=request.attempt,
                    details={
                        "stage": request.stage, "retry": retries, "delay_ms": int(delay * 1000),
                    },
                )
                await asyncio.sleep(delay)
                request = request.model_copy(update={"generation_id": f"generation_{uuid4().hex}"})
            else:
                for fragment in pending:
                    yield fragment
                return

    async def _stream_once(
        self,
        request: GenerationRequest,
        binding: RoleBinding,
        *,
        stream: Callable | None = None,
    ) -> AsyncIterator[DraftFragment]:
        started = time.monotonic()
        step = self._next_step(request.answer_id)
        call_id = request.generation_id
        if self.repository is not None:
            await self.repository.begin(
                ModelCall(
                    call_id=call_id,
                    owner=BindingOwner(owner_kind="answer", owner_id=request.answer_id),
                    role=binding.role,
                    step=step,
                )
            )
        await self.record(
            request.answer_id,
            "model.call.started",
            call_id=call_id,
            attempt=request.attempt,
            message=f"开始{request.stage}调用（第{request.attempt + 1}次尝试）",
            details={
                "stage": request.stage,
                "role": binding.role.value,
                "binding_id": request.binding_id,
                "model_digest": binding.identity.digest,
                "max_tokens": request.max_tokens,
                "temperature": request.temperature,
            },
            payload={
                "question": request.question,
                "prompt": request.prompt,
                "response_schema": request.response_schema,
            },
        )
        raw: list[str] = []
        length = 0
        outcome = "ok"
        reason = "provider_completed"
        cancelled = False
        source = None
        try:
            source = (stream or self.generator.stream)(request, binding)
            async for fragment in source:
                if not isinstance(fragment, DraftFragment):
                    raise TypeError("provider must return DraftFragment")
                remaining = self.max_output_chars - length
                if len(fragment.text) > remaining:
                    if remaining > 0:
                        raw.append(fragment.text[:remaining])
                        length += remaining
                        yield DraftFragment(text=fragment.text[:remaining])
                    raise OutputLimitExceeded("model_output_limit")
                raw.append(fragment.text)
                length += len(fragment.text)
                yield fragment
        except asyncio.CancelledError:
            cancelled = True
            outcome, reason = "unknown", "cancelled"
            raise
        except GeneratorExit:
            outcome, reason = "unknown", "consumer_closed"
            raise
        except Exception as error:
            outcome = "failed"
            reason = getattr(error, "reason", None) or type(error).__name__
            await self.record(
                request.answer_id,
                "model.call.failed",
                call_id=call_id,
                outcome="failed",
                attempt=request.attempt,
                details={
                    "reason_code": error.code.value if isinstance(error, TransientProviderError)
                    else reason,
                },
                payload={
                    "exception_class": type(error).__name__,
                    "error_message": str(error)[:600],
                },
            )
            raise
        finally:
            close = getattr(source, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    pass
            if self.repository is not None:
                if outcome == "unknown":
                    await self.repository.mark_unknown(call_id, reason)
                else:
                    # Provider token usage is unavailable on the frozen fragment port.
                    # Do not label emitted characters as model tokens.
                    await self.repository.finish(
                        call_id, CallResult(call_id=call_id, outcome=outcome), "started"
                    )
            await self.record(
                request.answer_id,
                "model.call.finished",
                call_id=call_id,
                attempt=request.attempt,
                outcome=outcome,
                message=f"{request.stage}调用结束：{reason}",
                details={
                    "stage": request.stage,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "output_chars": length,
                    "usage_known": False,
                    "cancelled": cancelled,
                    "reason_code": reason,
                },
                payload={"raw_output": "".join(raw)},
            )

    async def collect(
        self, request: GenerationRequest, binding: RoleBinding, *, stream: Callable | None = None
    ) -> str:
        parts = []
        async for fragment in self.stream(request, binding, stream=stream, buffered=True):
            parts.append(fragment.text)
        return "".join(parts)
