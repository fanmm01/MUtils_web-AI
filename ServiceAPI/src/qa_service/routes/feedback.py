"""Feedback and issue routes (A2 semantics, A1 route wiring)."""

from __future__ import annotations

import json
from typing import Annotated

from fastapi import APIRouter, Header, Query, Response

from qa_contracts.answers import AskResponse
from qa_contracts.operations import (
    Feedback,
    FeedbackInput,
    Issue,
    IssueQuery,
    IssueResolution,
    RetestRequest,
)

from ..deps import ContainerDep, PrincipalDep, ScopeDep, services_for

router = APIRouter(tags=["feedback"])


@router.post("/v1/answers/{answer_id}/feedback", response_model=Feedback, status_code=201)
async def submit_feedback(
    answer_id: str,
    body: FeedbackInput,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> Feedback:
    services = await services_for(container)
    assert services.feedback is not None
    return await services.feedback.submit(answer_id, body, principal, scope)


@router.get("/v1/issues", response_model=list[Issue])
async def list_issues(
    query: Annotated[IssueQuery, Query()],
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
    response: Response,
) -> list[Issue]:
    services = await services_for(container)
    assert services.feedback is not None
    page = await services.feedback.list(query, principal, scope)
    # The response model is frozen as a bare list, so the cursor travels in a
    # header instead of changing the schema. Without it the operator could only
    # ever see the first page and would silently miss later issues.
    if page.next_cursor:
        response.headers["X-Next-Cursor"] = page.next_cursor
    if query.include_stats:
        stats = await services.feedback.issue_stats(query, principal, scope)
        response.headers["X-Issue-Stats"] = json.dumps(stats, separators=(",", ":"))
    return page.items


@router.get("/v1/issues/{issue_id}", response_model=Issue)
async def get_issue(
    issue_id: str,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> Issue:
    services = await services_for(container)
    assert services.feedback is not None
    return await services.feedback.get(issue_id, principal, scope)


@router.patch("/v1/issues/{issue_id}", response_model=Issue)
async def resolve_issue(
    issue_id: str,
    body: IssueResolution,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> Issue:
    services = await services_for(container)
    assert services.feedback is not None
    return await services.feedback.resolve(issue_id, body, principal, scope)


@router.post("/v1/issues/{issue_id}/retest", response_model=AskResponse, status_code=202)
async def retest_issue(
    issue_id: str,
    body: RetestRequest,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> AskResponse:
    services = await services_for(container)
    assert services.feedback is not None
    answer = await services.feedback.retest(
        issue_id, body, principal, scope, idempotency_key=idempotency_key
    )
    return AskResponse(answer=answer)
