"""FastAPI dependencies shared by every A1 route module."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request, Response

from qa_contracts.operations import AccessScope, Principal

from .business import BusinessServices, require_services
from .container import Container


def get_container(request: Request) -> Container:
    return request.app.state.container  # type: ignore[no-any-return]


ContainerDep = Annotated[Container, Depends(get_container)]


def get_principal(request: Request) -> Principal:
    """Identity for the single-user deployment.

    P2-A1 still has no credential validation; every business call is restricted
    to the server operator and no request can widen its scope. Authentication is
    a later-phase concern and must not be assumed from this placeholder.
    """
    return Principal(principal_id="local-operator", display_name="local operator", is_admin=True)


PrincipalDep = Annotated[Principal, Depends(get_principal)]


async def scaffold_scope(request: Request) -> AccessScope:
    """Server-derived permissions for the single-user local deployment.

    The local operator may manage every knowledge base on this server; this is
    the same trust model as ``get_principal``, not a client-supplied grant. The
    list comes from the database, so a request body can never widen it.
    """
    container: Container = request.app.state.container
    kb_ids, _from_explicit_list = await _granted_kb_ids(container)
    profile_ids: list[str] = []
    if container.store is not None and container.store.opened:
        try:
            rows = await container.store.fetchall(
                "SELECT DISTINCT profile_id FROM inference_profiles WHERE disabled = 0"
            )
            profile_ids = [str(row["profile_id"]) for row in rows]
        except Exception:
            profile_ids = []
    return AccessScope(
        principal_id="local-operator",
        kb_ids=kb_ids,
        can_manage_kb=True,
        can_manage_models=True,
        allowed_policies=container.settings.inference_policies,
        allowed_profile_ids=profile_ids,
    )


async def _granted_kb_ids(container: Container) -> tuple[list[str], bool]:
    """The granted ids plus whether they came from the explicit allow-list.

    An explicit list is already complete (no catalog hydration); only the
    "every known base" default needs a paged read of the KB table.
    """
    if container.settings.mode != "operational":
        return [], False
    explicit = list(container.authorized_kb_ids)
    if explicit:
        return explicit, True
    return await _known_kb_ids(container), False


async def authorized_kb_ids(container: Container) -> list[str]:
    """The KB ids this server grants the local operator.

    ``container.authorized_kb_ids`` is the explicit server-side allow-list; when
    it is empty the operational deployment defaults to every known base. A
    scaffold build never opens the database, so it grants nothing and lets the
    feature gate answer 501.
    """
    return (await _granted_kb_ids(container))[0]


async def _known_kb_ids(container: Container) -> list[str]:
    """Read the local operator's bases without failing an unopened database.

    Every page is followed: a single ``limit=200`` read silently dropped the
    201st base from the operator's own scope, making it unsearchable forever.
    """
    from .business import services

    try:
        services_bundle = await services(container)
    except Exception:
        return []
    kb_ids: list[str] = []
    cursor: str | None = None
    while True:
        page = await services_bundle.knowledge.list(limit=200, cursor=cursor)
        kb_ids.extend(kb.kb_id for kb in page.items)
        cursor = page.next_cursor
        if not cursor:
            return kb_ids


ScopeDep = Annotated[AccessScope, Depends(scaffold_scope)]


def require_kb_read(access: AccessScope, kb_id: str) -> None:
    """Reject a read operation on a KB outside the server grant.

    The caller runs this after the scaffold/DB gate (so scaffold answers 501)
    and after the existence check (so a ghost id is 404). Only then does an
    unlisted-but-existing KB become 403.
    """
    from qa_contracts.errors import PermissionDenied

    if not isinstance(access, AccessScope) or kb_id not in access.kb_ids:
        raise PermissionDenied("read knowledge base")


def require_kb_admin(access: AccessScope) -> None:
    """Reject a KB-level management action when the scope lacks ``can_manage_kb``."""
    from qa_contracts.errors import PermissionDenied

    if not isinstance(access, AccessScope) or not access.can_manage_kb:
        raise PermissionDenied("manage knowledge base")


def require_kb_manage(access: AccessScope, kb_id: str) -> None:
    """Reject a write/management operation unless the scope can manage this KB."""
    from qa_contracts.errors import PermissionDenied

    if (
        not isinstance(access, AccessScope)
        or not access.can_manage_kb
        or kb_id not in access.kb_ids
    ):
        raise PermissionDenied("manage knowledge base")


def require_kb_access(access: AccessScope, kb_id: str) -> None:
    """Backwards-compatible alias for read access to a granted KB."""
    require_kb_read(access, kb_id)


async def ensure_kb(container: Container, kb_id: str) -> object:
    """Load a KB so a ghost id is ``NotFound`` before any authorization check.

    Scaffold mode still answers 501 here: the feature gate must win over the
    existence probe, exactly as it does for the rest of the route.
    """
    from qa_contracts.errors import FeatureNotImplemented

    from .business import services

    if container.settings.mode == "scaffold":
        raise FeatureNotImplemented(container.settings.mode)
    bundle = await services(container)
    return await bundle.knowledge.get(kb_id)


async def services_for(container: Container) -> BusinessServices:
    """A1 services, resolved *inside* a handler.

    It must not run as a FastAPI dependency: a dependency failure would mask
    request-body validation, and an invalid body must be a 422, never a 501.
    501 (scaffold mode) and 503 (no database) are raised after validation.
    """
    return await require_services(container)


def echo_request_id(request: Request, response: Response) -> None:
    """Attach the correlation ID to every response, success or failure."""
    request_id = getattr(request.state, "request_id", "")
    if request_id:
        response.headers["X-Request-ID"] = request_id


class IdempotencyKey(str):
    """Marker type documented for handlers; validation lives in the service."""


def read_idempotency_key(request: Request) -> str | None:
    return request.headers.get("Idempotency-Key")
