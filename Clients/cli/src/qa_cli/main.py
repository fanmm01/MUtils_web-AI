"""``qa`` CLI: management, Q&A and model commands.

Every command calls the shared SDK over HTTP. The CLI has no local retrieval
logic, no bypass around install confirmation and no implicit confirmation in
non-interactive mode.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Annotated, Any

import typer

from qa_client import Client, QAError
from qa_client.files import upload_directory
from qa_contracts.errors import ErrorCode

app = typer.Typer(add_completion=False, help="Knowledge-base Q&A assistant client.")
kb_app = typer.Typer(help="Knowledge base management.")
content_app = typer.Typer(help="Document and QA-pair management.")
models_app = typer.Typer(help="Model runtimes, profiles and installs.")
jobs_app = typer.Typer(help="Background jobs.")
feedback_app = typer.Typer(help="Answer feedback and issue handling.")
app.add_typer(kb_app, name="kb")
app.add_typer(content_app, name="content")
app.add_typer(models_app, name="models")
app.add_typer(jobs_app, name="jobs")
app.add_typer(feedback_app, name="feedback")

State = dict[str, Any]


def _client(ctx: typer.Context) -> Client:
    state: State = ctx.obj
    return Client(state["base_url"], credential=state.get("token"), timeout=state["timeout"])


@app.callback()
def main_callback(
    ctx: typer.Context,
    base_url: Annotated[str, typer.Option("--base-url", envvar="QA_BASE_URL")] = "http://127.0.0.1:8000",
    token: Annotated[str | None, typer.Option("--token", envvar="QA_TOKEN")] = None,
    timeout: Annotated[float, typer.Option("--timeout")] = 30.0,
    json_output: Annotated[bool, typer.Option("--json", help="machine-readable output")] = False,
) -> None:
    ctx.obj = {"base_url": base_url, "token": token, "timeout": timeout, "json": json_output}


def _emit(ctx: typer.Context, payload: object) -> None:
    if ctx.obj["json"]:
        typer.echo(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return
    if payload is None:
        typer.echo("ok")
        return
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))


def _emit_answer(ctx: typer.Context, payload: dict[str, Any]) -> None:
    """Format only ask; machine output and other commands keep their full DTOs."""
    if ctx.obj["json"]:
        _emit(ctx, payload)
        return
    answer = payload.get("answer")
    if not isinstance(answer, dict) and "answer_id" in payload and "status" in payload:
        answer = payload
    if not isinstance(answer, dict):
        handle = payload.get("handle")
        if isinstance(handle, dict):
            typer.echo(f"回答仍在处理中：{handle.get('answer_id', '')}")
            typer.echo(f"会话：{handle.get('session_id', '')}")
            typer.echo(f"查询：{handle.get('poll_url', '')}")
            typer.echo(f"事件：{handle.get('events_url', '')}")
            typer.echo("已达到本次等待上限，可稍后通过查询地址读取结果。")
            return
        _emit(ctx, payload)
        return

    sources = answer.get("source_evidence") or []
    points = answer.get("answer_points") or []
    mode = answer.get("answer_mode")
    refs = {source["citation"]["chunk_id"]: source["ref"] for source in sources}
    typer.echo("AI 整理")
    if mode == "source_only":
        typer.echo("  仅提供检索原文，未形成通过核验的 AI 整理。")
    else:
        if mode == "partial":
            typer.echo("  部分整理：仅展示已核验的要点。")
        if points:
            for point in {point["point_id"]: point for point in points}.values():
                markers = " ".join(
                    f"[{refs.get(chunk_id, chunk_id)}]"
                    for chunk_id in dict.fromkeys(point["citation_ids"])
                )
                typer.echo(f"  - {point['text']} {markers}")
        elif answer.get("text"):
            typer.echo(f"  {answer['text']}")
        elif answer.get("status") == "refused":
            typer.echo(f"  无法回答：{answer.get('refusal_reason') or '证据不足'}")
        else:
            typer.echo("  暂无整理内容。")
    if answer.get("coverage_note"):
        typer.echo(f"  覆盖说明：{answer['coverage_note']}")
    if answer.get("status") in {"failed", "cancelled"}:
        status = "回答失败" if answer["status"] == "failed" else "回答已取消"
        detail = f"：{answer['error_code']}" if answer.get("error_code") else ""
        typer.echo(f"  {status}{'（输出不完整）' if answer.get('incomplete') else ''}{detail}")

    typer.echo("\n检索原文")
    if not sources:
        sources = [
            {"evidence_id": citation["citation_id"], "ref": index, "citation": citation}
            for index, citation in enumerate(answer.get("citations") or [], 1)
        ]
    if not sources:
        typer.echo("  暂无原文。")
    for source in {source["evidence_id"]: source for source in sources}.values():
        citation = source["citation"]
        title = source.get("document_title") or citation.get("revision_id", "文档")
        kb_name = source.get("kb_name") or citation.get("kb_id", "")
        typer.echo(f"  [{source['ref']}] {title} · {kb_name}")
        typer.echo(f"    定位：{_describe_locator(citation.get('locator'))}")
        typer.echo(
            f"    版本 / 修订：{citation.get('version_id', '')} / "
            f"{citation.get('revision_id', '')}"
        )
        if "selected" in source:
            adopted = mode != "source_only" and any(
                citation.get("chunk_id") in point["citation_ids"] for point in points
            )
            adoption = "检索候选（未采用）"
            if source["selected"]:
                adoption = "已被整理采用" if adopted else "已选资料（尚无通过的整理引用）"
            reason = source.get("selection_reason")
            typer.echo(f"    采纳：{adoption}{f' · {reason}' if reason else ''}")
        else:
            typer.echo("    采纳：回答引用")
        for line in citation.get("quote", "").splitlines():
            typer.echo(f"    {line}")


def _describe_locator(locator: dict[str, Any] | None) -> str:
    if not locator:
        return "未提供"
    labels = {
        "page": "页", "heading": "标题", "paragraph": "段落", "start_line": "起始行",
        "end_line": "结束行", "sheet": "工作表", "cell_range": "单元格",
        "table": "表格", "row": "行", "column": "列", "qa_id": "问答条目",
    }
    return " · ".join(
        f"{label} {locator[field]}"
        for field, label in labels.items() if locator.get(field) is not None
    ) or str(locator.get("kind", "原文位置"))


def _follow_answer(
    client: Client, payload: dict[str, Any], follow_seconds: float
) -> dict[str, Any]:
    """Poll a durable handle within an explicit additional wait budget."""
    handle = payload.get("handle")
    answer = payload.get("answer")
    if (not isinstance(handle, dict) or follow_seconds <= 0
            or (isinstance(answer, dict) and answer.get("status") != "pending")):
        return payload
    answer_id = handle.get("answer_id")
    if not answer_id:
        return payload
    deadline = time.monotonic() + follow_seconds
    interval = min(5.0, max(0.1, float(handle.get("retry_after_ms", 500)) / 1000))
    while time.monotonic() < deadline:
        current = client.get_answer(answer_id)
        if current.get("status") in {"completed", "refused", "failed", "cancelled"}:
            return {**payload, "answer": current, "handle": None}
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(interval, remaining))
    return payload


def _selection(
    kb: list[str] | None, auto: bool, candidate_kb: list[str] | None, max_kbs: int | None
) -> dict[str, object] | None:
    """Translate repeatable ``--kb`` / ``--auto`` flags into one selection DTO."""
    if kb and auto:
        raise typer.BadParameter("--kb and --auto are mutually exclusive")
    if kb:
        targets = []
        for item in kb:
            kb_id, _, version = item.partition("@")
            target: dict[str, object] = {"kb_id": kb_id}
            if version:
                target["version_id"] = version
            targets.append(target)
        return {"mode": "explicit", "targets": targets}
    if auto:
        selection: dict[str, object] = {"mode": "auto"}
        if candidate_kb:
            selection["candidate_kb_ids"] = candidate_kb
        if max_kbs is not None:
            selection["max_kbs"] = max_kbs
        return selection
    return None


# -- knowledge bases ------------------------------------------------------
@kb_app.command("create")
def kb_create(
    ctx: typer.Context,
    name: Annotated[str, typer.Option("--name")],
    description: Annotated[str, typer.Option("--description")] = "",
) -> None:
    _emit(ctx, _client(ctx).create_kb({"name": name, "description": description}))


@kb_app.command("list")
def kb_list(ctx: typer.Context) -> None:
    _emit(ctx, _client(ctx).list_kbs())


@kb_app.command("get")
def kb_get(ctx: typer.Context, kb_id: str) -> None:
    _emit(ctx, _client(ctx).get_kb(kb_id))


@kb_app.command("delete")
def kb_delete(
    ctx: typer.Context,
    kb_id: str,
    expected_etag: Annotated[str | None, typer.Option("--expected-etag")] = None,
) -> None:
    _emit(ctx, _client(ctx).delete_kb(kb_id, expected_etag))


@kb_app.command("catalog")
def kb_catalog(ctx: typer.Context) -> None:
    _emit(ctx, _client(ctx).get_knowledge_catalog())


# -- content --------------------------------------------------------------
@content_app.command("put-document")
def content_put_document(
    ctx: typer.Context,
    kb_id: Annotated[str, typer.Option("--kb")],
    title: Annotated[str, typer.Option("--title")],
    text: Annotated[str, typer.Option("--text")] = "",
) -> None:
    _emit(ctx, _client(ctx).create_document(kb_id, {"kb_id": kb_id, "title": title, "text": text}))


@content_app.command("put-qa")
def content_put_qa(
    ctx: typer.Context,
    kb_id: Annotated[str, typer.Option("--kb")],
    question: Annotated[str, typer.Option("--question")],
    answer: Annotated[str, typer.Option("--answer")],
) -> None:
    _emit(
        ctx,
        _client(ctx).create_qa(
            kb_id, {"kb_id": kb_id, "question": question, "answer": answer}
        ),
    )


@content_app.command("import-resolve")
def content_import_resolve(
    ctx: typer.Context,
    kb_id: Annotated[str, typer.Option("--kb")],
    preview_id: Annotated[str, typer.Option("--preview-id")],
    preview_hash: Annotated[str, typer.Option("--preview-hash")],
    decisions_json: Annotated[str, typer.Option("--decisions-json")],
    source_id: Annotated[str, typer.Option("--source")],
    idempotency_key: Annotated[str, typer.Option("--idempotency-key")],
    expected_active_version_id: Annotated[
        str | None, typer.Option("--expected-active-version")
    ] = None,
) -> None:
    """Resolve import conflicts with explicit per-path decisions (JSON array)."""
    from qa_contracts.knowledge import ResolveImportConflicts

    body = ResolveImportConflicts.model_validate(
        {
            "kb_id": kb_id,
            "source_id": source_id,
            "preview_id": preview_id,
            "expected_preview_hash": preview_hash,
            "expected_active_version_id": expected_active_version_id,
            "decisions": json.loads(decisions_json),
        }
    )
    _emit(
        ctx,
        _client(ctx).resolve_import_conflicts(
            kb_id,
            preview_id,
            body.model_dump(mode="json"),
            idempotency_key,
        ),
    )


@content_app.command("import-preview")
def content_import_preview(
    ctx: typer.Context,
    kb_id: Annotated[str, typer.Option("--kb")],
    source_id: Annotated[str, typer.Option("--source")],
    mirror: Annotated[bool, typer.Option("--mirror")] = False,
) -> None:
    _emit(
        ctx,
        _client(ctx).preview_import(
            kb_id,
            {
                "kb_id": kb_id,
                "source_id": source_id,
                "mode": "mirror" if mirror else "merge",
                "selection": {},
            },
        ),
    )


@content_app.command("import")
def content_import(
    ctx: typer.Context,
    kb_id: Annotated[str, typer.Option("--kb")],
    source_id: Annotated[str, typer.Option("--source")],
    preview_hash: Annotated[str, typer.Option("--preview-hash")],
    mirror: Annotated[bool, typer.Option("--mirror")] = False,
) -> None:
    _emit(
        ctx,
        _client(ctx).import_documents(
            kb_id,
            {
                "kb_id": kb_id,
                "source_id": source_id,
                "mode": "mirror" if mirror else "merge",
                "selection": {},
                "expected_preview_hash": preview_hash,
            },
        ),
    )


@kb_app.command("publish")
def kb_publish(
    ctx: typer.Context,
    version_id: str,
    expected_active: Annotated[str | None, typer.Option("--expected-active")] = None,
) -> None:
    _emit(
        ctx,
        _client(ctx).publish_version(
            version_id, {"expected_active_version_id": expected_active}
        ),
    )


@kb_app.command("versions")
def kb_versions(ctx: typer.Context, kb_id: str) -> None:
    _emit(ctx, _client(ctx).list_versions(kb_id))


@kb_app.command("rollback")
def kb_rollback(
    ctx: typer.Context,
    kb_id: str,
    target: Annotated[str, typer.Option("--target")],
    expected_active: Annotated[str | None, typer.Option("--expected-active")] = None,
) -> None:
    _emit(
        ctx,
        _client(ctx).rollback(
            kb_id,
            {"target_version_id": target, "expected_active_version_id": expected_active},
        ),
    )


@kb_app.command("sources")
def kb_sources(ctx: typer.Context, kb_id: str) -> None:
    _emit(ctx, _client(ctx).list_sources(kb_id))


@kb_app.command("source-roots")
def kb_source_roots(ctx: typer.Context) -> None:
    _emit(ctx, _client(ctx).list_roots())


@kb_app.command("scan-root")
def kb_scan_root(ctx: typer.Context, root_id: str) -> None:
    _emit(ctx, _client(ctx).scan_root(root_id))


@content_app.command("upload-dir")
def content_upload_dir(
    ctx: typer.Context,
    kb_id: Annotated[str, typer.Option("--kb")],
    source_id: Annotated[str, typer.Option("--source")],
    root: Annotated[str, typer.Option("--root", help="local directory to upload")],
    path: Annotated[list[str] | None, typer.Option("--path", help="relative file only")] = None,
) -> None:
    """Upload a client-local directory; the server re-validates every byte."""
    client = _client(ctx)
    selection = {"relative_paths": list(path)} if path else {}
    _emit(
        ctx,
        upload_directory(
            client, Path(root), selection, source_id=source_id, kb_id=kb_id
        ),
    )


# -- Q&A ------------------------------------------------------------------
@app.command("search")
def search(
    ctx: typer.Context,
    question: str,
    kb: Annotated[
        list[str] | None, typer.Option("--kb", help="repeatable; kb_id[@version]")
    ] = None,
    auto: Annotated[bool, typer.Option("--auto")] = False,
    candidate_kb: Annotated[list[str] | None, typer.Option("--candidate-kb")] = None,
    max_kbs: Annotated[int | None, typer.Option("--max-kbs")] = None,
    top_k: Annotated[int, typer.Option("--top-k")] = 10,
) -> None:
    selection = _selection(kb, auto, candidate_kb, max_kbs)
    _emit(ctx, _client(ctx).search(question, selection=selection, top_k=top_k))


@app.command("ask")
def ask(
    ctx: typer.Context,
    question: str,
    kb: Annotated[
        list[str] | None, typer.Option("--kb", help="repeatable; kb_id[@version]")
    ] = None,
    auto: Annotated[bool, typer.Option("--auto")] = False,
    candidate_kb: Annotated[list[str] | None, typer.Option("--candidate-kb")] = None,
    max_kbs: Annotated[int | None, typer.Option("--max-kbs")] = None,
    inference_profile: Annotated[str | None, typer.Option("--inference-profile")] = None,
    inference_policy: Annotated[str, typer.Option("--inference-policy")] = "local_only",
    session_id: Annotated[str | None, typer.Option("--session")] = None,
    key: Annotated[str | None, typer.Option("--idempotency-key")] = None,
    wait_seconds: Annotated[
        float, typer.Option("--wait-seconds", min=0, max=120, help="initial server wait")
    ] = 30.0,
    follow_seconds: Annotated[
        float, typer.Option("--follow-seconds", min=0, max=600,
                            help="additional bounded polling; 0 returns the handle immediately")
    ] = 120.0,
) -> None:
    selection = _selection(kb, auto, candidate_kb, max_kbs)
    inference = {"profile_id": inference_profile, "policy": inference_policy}
    client = _client(ctx)
    payload = client.ask(question, selection, inference, session_id, key, wait_seconds=wait_seconds)
    _emit_answer(ctx, _follow_answer(client, payload, follow_seconds))


@app.command("history")
def history(ctx: typer.Context, session_id: str) -> None:
    _emit(ctx, _client(ctx).get_history(session_id))


# -- session selection / inference ---------------------------------------
@app.command("session-selection")
def session_selection(ctx: typer.Context, session_id: str) -> None:
    _emit(ctx, _client(ctx).get_session_selection(session_id))


@app.command("set-session-selection")
def set_session_selection(
    ctx: typer.Context,
    session_id: str,
    kb: Annotated[list[str], typer.Option("--kb")],
    expected_revision: Annotated[int, typer.Option("--expected-revision")],
) -> None:
    selection = _selection(kb, False, None, None)
    _emit(
        ctx,
        _client(ctx).set_session_selection(
            session_id,
            {"selection": selection, "expected_scope_revision": expected_revision},
        ),
    )


@app.command("session-inference")
def session_inference(ctx: typer.Context, session_id: str) -> None:
    _emit(ctx, _client(ctx).get_session_inference(session_id))


@app.command("set-session-inference")
def set_session_inference(
    ctx: typer.Context,
    session_id: str,
    profile: Annotated[str | None, typer.Option("--profile")],
    policy: Annotated[str, typer.Option("--policy")] = "local_only",
    expected_revision: Annotated[int, typer.Option("--expected-revision")] = 0,
) -> None:
    _emit(
        ctx,
        _client(ctx).set_session_inference(
            session_id,
            {
                "inference": {"profile_id": profile, "policy": policy},
                "expected_inference_revision": expected_revision,
            },
        ),
    )


# -- models ---------------------------------------------------------------
@models_app.command("capabilities")
def models_capabilities(ctx: typer.Context) -> None:
    _emit(ctx, _client(ctx).model_capabilities())


@models_app.command("discover")
def models_discover(
    ctx: typer.Context, target_id: Annotated[list[str] | None, typer.Option("--target")] = None,
) -> None:
    _emit(ctx, _client(ctx).discover_runtimes(list(target_id or [])))


@models_app.command("runtimes")
def models_runtimes(ctx: typer.Context) -> None:
    _emit(ctx, _client(ctx).list_runtimes())


@models_app.command("list")
def models_list(ctx: typer.Context) -> None:
    _emit(ctx, _client(ctx).list_models())


@models_app.command("profiles")
def models_profiles(ctx: typer.Context) -> None:
    _emit(ctx, _client(ctx).list_profiles())


@models_app.command("show-profile")
def models_show_profile(ctx: typer.Context, profile_id: str) -> None:
    _emit(ctx, _client(ctx).get_profile(profile_id))


@models_app.command("put-profile")
def models_put_profile(
    ctx: typer.Context,
    profile_id: Annotated[str | None, typer.Option("--profile")] = None,
    expected_revision: Annotated[str | None, typer.Option("--expected-revision")] = None,
) -> None:
    _emit(
        ctx,
        _client(ctx).put_profile(
            {"expected_revision": expected_revision}, profile_id=profile_id
        ),
    )


@models_app.command("disable-profile")
def models_disable_profile(
    ctx: typer.Context,
    profile_id: str,
    expected_revision: Annotated[str, typer.Option("--expected-revision")],
) -> None:
    _emit(
        ctx,
        _client(ctx).disable_profile(profile_id, {"expected_revision": expected_revision}),
    )


@models_app.command("install-preview")
def models_install_preview(
    ctx: typer.Context,
    target_id: Annotated[str, typer.Option("--target")],
    model_ref: Annotated[str, typer.Option("--model")],
) -> None:
    _emit(ctx, _client(ctx).preview_install({"target_id": target_id, "model_ref": model_ref}))


@models_app.command("install-confirm")
def models_install_confirm(
    ctx: typer.Context,
    preview_id: Annotated[str, typer.Option("--preview-id")],
    preview_hash: Annotated[str, typer.Option("--preview-hash")],
    key: Annotated[str, typer.Option("--idempotency-key")],
    yes: Annotated[bool, typer.Option("--yes", help="explicit confirmation")] = False,
) -> None:
    # Non-interactive callers must pass --yes; nothing is confirmed implicitly.
    if not yes:
        raise typer.BadParameter("confirming an install requires --yes")
    _emit(
        ctx,
        _client(ctx).confirm_install(
            {"preview_id": preview_id, "preview_hash": preview_hash, "confirmed": True},
            idempotency_key=key,
        ),
    )


@models_app.command("verify")
def models_verify(
    ctx: typer.Context,
    model_id: str,
    role: Annotated[list[str], typer.Option("--role")],
    key: Annotated[str, typer.Option("--idempotency-key")],
) -> None:
    _emit(ctx, _client(ctx).verify_model(model_id, {"roles": role}, idempotency_key=key))


# -- jobs -----------------------------------------------------------------
@jobs_app.command("get")
def jobs_get(ctx: typer.Context, job_id: str) -> None:
    _emit(ctx, _client(ctx).get_job(job_id))


@jobs_app.command("events")
def jobs_events(ctx: typer.Context, job_id: str) -> None:
    for event in _client(ctx).job_events(job_id):
        typer.echo(json.dumps(event, ensure_ascii=False))


@jobs_app.command("cancel")
def jobs_cancel(ctx: typer.Context, job_id: str) -> None:
    _emit(ctx, _client(ctx).cancel_job(job_id))


@jobs_app.command("resume")
def jobs_resume(ctx: typer.Context, job_id: str) -> None:
    """Resume an install whose outcome is unknown after a restart or cancel."""
    _emit(ctx, _client(ctx).resume_job(job_id))


# -- feedback / issues ----------------------------------------------------
@feedback_app.command("submit")
def feedback_submit(
    ctx: typer.Context,
    answer_id: str,
    rating: Annotated[str, typer.Option(help="like or dislike")],
    comment: Annotated[str, typer.Option()] = "",
    idempotency_key: Annotated[str, typer.Option("--idempotency-key")] = "",
) -> None:
    body: dict[str, Any] = {"rating": rating, "comment": comment}
    if idempotency_key:
        body["idempotency_key"] = idempotency_key
    _emit(ctx, _client(ctx).submit_feedback(answer_id, body))


@feedback_app.command("issues")
def feedback_issues(
    ctx: typer.Context,
    limit: Annotated[int, typer.Option()] = 50,
    cursor: Annotated[str, typer.Option()] = "",
    status: Annotated[str, typer.Option()] = "",
) -> None:
    query: dict[str, Any] = {"limit": limit}
    if cursor:
        query["cursor"] = cursor
    if status:
        query["status"] = status
    _emit(ctx, _client(ctx).list_issues(**query))


@feedback_app.command("issue")
def feedback_issue(ctx: typer.Context, issue_id: str) -> None:
    _emit(ctx, _client(ctx).get_issue(issue_id))


@feedback_app.command("resolve")
def feedback_resolve(
    ctx: typer.Context,
    issue_id: str,
    note: Annotated[str, typer.Option()] = "",
    expected_revision: Annotated[int, typer.Option("--expected-revision")] = -1,
    linked_version_id: Annotated[str, typer.Option("--linked-version-id")] = "",
    linked_revision_id: Annotated[str, typer.Option("--linked-revision-id")] = "",
) -> None:
    body: dict[str, Any] = {"status": "resolved", "note": note}
    if expected_revision >= 0:
        body["expected_revision"] = expected_revision
    if linked_version_id:
        body["linked_version_id"] = linked_version_id
    if linked_revision_id:
        body["linked_revision_id"] = linked_revision_id
    _emit(ctx, _client(ctx).resolve_issue(issue_id, body))


@feedback_app.command("retest")
def feedback_retest(
    ctx: typer.Context,
    issue_id: str,
    profile_id: Annotated[str, typer.Option("--profile-id")] = "",
    expected_revision: Annotated[int, typer.Option("--expected-revision")] = -1,
) -> None:
    body: dict[str, Any] = {}
    if profile_id:
        body["inference"] = {"profile_id": profile_id, "policy": "local_only"}
    if expected_revision >= 0:
        body["expected_issue_revision"] = expected_revision
    _emit(ctx, _client(ctx).retest_issue(issue_id, body))


def main(argv: list[str] | None = None) -> None:
    """Entry point; maps API errors to a stable non-zero exit code.

    Exit codes: 0 success, 1 general failure, 3 feature not implemented.
    The error line on stderr is JSON so a calling program can parse it.
    """
    try:
        app(prog_name="qa", args=argv)
    except QAError as error:
        typer.echo(
            json.dumps(
                {
                    "code": error.code,
                    "message": error.message,
                    "request_id": error.request_id,
                    "details": [detail.model_dump() for detail in error.details],
                },
                ensure_ascii=False,
            ),
            err=True,
        )
        raise SystemExit(1 if error.code != ErrorCode.FEATURE_NOT_IMPLEMENTED else 3) from error


if __name__ == "__main__":
    main(sys.argv[1:])
