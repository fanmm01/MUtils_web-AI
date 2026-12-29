"""Loopback Chat Completions adapter over the existing answer service."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from qa_contracts.answers import Answer, AnswerTerminal, SubmitAnswer
from qa_contracts.errors import APIError, NotFound, ProviderUnavailable
from qa_contracts.models import InferenceSelection
from qa_contracts.selection import AutoSelection, ExplicitSelection, KBTarget

from ..deps import ContainerDep, PrincipalDep, ScopeDep, services_for

router = APIRouter(prefix="/v1/openai", tags=["openai-compatible"])
ANSWER_TIMEOUT_SECONDS = 120
HEARTBEAT_SECONDS = 10


class ChatMessage(BaseModel):
    role: str
    content: str | list[dict] | None = None
    tool_calls: list[dict] | None = None


class ChatRequest(BaseModel):
    model: str
    messages: list[ChatMessage] = Field(min_length=1, max_length=256)
    stream: bool = False
    n: Literal[1] | None = None
    tools: list[dict] | None = None
    functions: list[dict] | None = None
    modalities: list[str] | None = None


def _model(name: str) -> dict:
    return {"id": name, "object": "model", "created": 0, "owned_by": "mutils"}


def _error(message: str, code: str, status: int) -> JSONResponse:
    return JSONResponse(status_code=status, content=_error_body(message, code, status))


def _error_body(message: str, code: str, status: int) -> dict:
    return {"error": {
        "message": message, "type": "invalid_request_error" if status < 500 else "server_error",
        "param": None, "code": code,
    }}


def _data(value: dict) -> str:
    return f"data: {json.dumps(value, ensure_ascii=False)}\n\n"


def _render(answer: Answer, base_url: str) -> str:
    text = answer.text.strip()
    if answer.status == AnswerTerminal.REFUSED:
        text = f"无法基于当前知识库回答（{answer.refusal_reason or '证据不足'}）。"
    elif not text:
        text = answer.coverage_note or "以下是检索到的来源。"
    entries = {
        evidence.citation.citation_id: (
            evidence.citation, evidence.document_title or evidence.kb_name
        )
        for evidence in answer.source_evidence
        if evidence.selected or answer.answer_mode == "source_only"
    }
    for citation in answer.citations:
        entries.setdefault(citation.citation_id, (citation, citation.kb_id))
    if entries:
        lines = []
        for index, (citation, title) in enumerate(entries.values(), 1):
            link = base_url.rstrip("/") + citation.detail_path + "/document"
            label = (title or citation.kb_id).replace("[", "(").replace("]", ")")
            lines.append(f"{index}. [{label}]({link})")
        text += "\n\n来源\n" + "\n".join(lines)
    return text


@router.get("/models")
async def list_compatible_models(container: ContainerDep, scope: ScopeDep) -> dict:
    services = await services_for(container)
    models = [_model("kb:auto")]
    cursor = None
    while True:
        page = await services.knowledge.list_authorized(scope.kb_ids, 200, cursor)
        models.extend(_model(f"kb:{kb.kb_id}") for kb in page.items if kb.active_version_id)
        cursor = page.next_cursor
        if cursor is None:
            return {"object": "list", "data": models}


@router.post("/chat/completions", responses={200: {"content": {"text/event-stream": {}}}})
async def chat_completions(
    body: ChatRequest, request: Request, container: ContainerDep,
    scope: ScopeDep, principal: PrincipalDep,
):
    if body.tools or body.functions or body.modalities not in (None, ["text"]) or any(
        msg.tool_calls or msg.role not in {"user", "assistant", "system", "developer"}
        or not isinstance(msg.content, str) for msg in body.messages
    ):
        return _error("Only plain text messages are supported", "unsupported_message", 400)
    questions = [msg.content.strip() for msg in body.messages if msg.role == "user"]
    if not questions or not questions[-1] or len(questions[-1]) > 12000:
        return _error(
            "A user question of 1 to 12000 characters is required", "invalid_messages", 400,
        )

    try:
        services = await services_for(container)
        if body.model == "kb:auto":
            selection = AutoSelection(mode="auto")
        elif body.model.startswith("kb:") and body.model[3:] in scope.kb_ids:
            selection = ExplicitSelection(mode="explicit", targets=[KBTarget(kb_id=body.model[3:])])
        else:
            return _error(
                "The requested knowledge base model was not found", "model_not_found", 404
            )
        if isinstance(selection, ExplicitSelection):
            kb = await services.knowledge.get(selection.targets[0].kb_id)
            if kb.active_version_id is None:
                raise NotFound("published knowledge base")
        profile_id = container.settings.openai_profile_id
        if not profile_id or services.models is None:
            raise ProviderUnavailable("set QA_OPENAI_PROFILE_ID to an enabled inference profile")
        try:
            profile = await services.models.get_profile(profile_id, None)
        except NotFound as exc:
            raise ProviderUnavailable("QA_OPENAI_PROFILE_ID is missing or disabled") from exc
        inference = InferenceSelection(profile_id=profile_id, policy=profile.policy_default)
        conversations = services.conversations
        accepted = await conversations.accept_compat(
            SubmitAnswer(question=questions[-1], selection=selection, inference=inference),
            principal, scope,
            client_questions=tuple(question[:360] for question in questions[:-1][-6:] if question),
        )
    except APIError as error:
        return _error(error.message, error.code.value.lower(), error.status_code)

    base = {
        "id": f"chatcmpl-{accepted.answer_id}", "created": int(time.time()), "model": body.model,
    }

    async def wait_terminal() -> Answer:
        async with asyncio.timeout(ANSWER_TIMEOUT_SECONDS):
            while True:
                answer = await conversations.get_answer(accepted.answer_id, principal, scope)
                if answer.status != AnswerTerminal.PENDING:
                    return answer
                await asyncio.sleep(0.15)

    def failed(answer: Answer) -> bool:
        return answer.status in {AnswerTerminal.FAILED, AnswerTerminal.CANCELLED}

    if not body.stream:
        try:
            answer = await wait_terminal()
        except TimeoutError:
            return _error("The answer is still pending", "answer_timeout", 504)
        except APIError as error:
            return _error(error.message, error.code.value.lower(), error.status_code)
        if failed(answer):
            return _error("The answer could not be completed", answer.error_code or "failed", 502)
        return {
            **base, "object": "chat.completion",
            "choices": [{"index": 0, "message": {
                "role": "assistant", "content": _render(answer, str(request.base_url)),
            }, "finish_reason": "stop"}],
        }

    def chunk(delta: dict, reason: str | None = None) -> str:
        return _data({**base, "object": "chat.completion.chunk", "choices": [
            {"index": 0, "delta": delta, "finish_reason": reason},
        ]})

    async def stream():
        task = asyncio.create_task(wait_terminal())
        try:
            yield chunk({"role": "assistant"})
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=HEARTBEAT_SECONDS)
                if not done:
                    yield ": waiting\n\n"
            answer = await task
            if failed(answer):
                yield _data(_error_body(
                    "The answer could not be completed", answer.error_code or "failed", 502,
                ))
            else:
                yield chunk({"content": _render(answer, str(request.base_url))})
                yield chunk({}, "stop")
        except TimeoutError:
            yield _data(_error_body("The answer is still pending", "answer_timeout", 504))
        except APIError as error:
            yield _data(_error_body(error.message, error.code.value.lower(), error.status_code))
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
    })
