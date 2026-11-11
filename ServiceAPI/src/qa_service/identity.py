"""Shared model-identity checks for install completion and recovery (A1).

Both the worker's normal install path and the resume/``outcome_unknown``
reconciliation path must apply the *same* rule: a model that merely has the
right tag in the runtime catalog is not proof that the bytes match the preview
the operator confirmed. Keeping one implementation here prevents the two
entry points from drifting apart.
"""

from __future__ import annotations

from qa_contracts.errors import NotFound


async def install_identity_drift(
    models: object, payload: dict, observed: object
) -> str | None:
    """Compare the observed identity with the preview the operator confirmed.

    Returns a human-readable drift diagnostic, or ``None`` when the identity is
    acceptable. A missing/expired preview row is not drift: ``inspect_model``
    has already compared the observed catalog identity.
    """
    preview_id = payload.get("preview_id")
    if not preview_id or not str(preview_id).strip():
        # No confirmed preview exists, so there is nothing to compare against;
        # the catalog identity from ``inspect_model`` is the only evidence.
        return None
    try:
        preview = await models.get_preview(str(preview_id))
    except NotFound:
        # This id names no persisted preview at all (e.g. a test fixture or a
        # request that never confirmed one), so there is no identity promise to
        # compare. Catalog identity from ``inspect_model`` remains the evidence.
        return None
    except Exception as error:
        # The row exists but cannot be read; the confirmed identity cannot be
        # re-checked, so a recovery path must not silently claim success.
        return f"the confirmed install preview could not be re-read: {error}"
    expected = preview.expected_identity
    if expected is None:
        # The operator confirmed an *unknown* identity. Success is only honest
        # if the runtime can now resolve one; otherwise the model is still not
        # verifiable.
        if getattr(observed, "digest", None) is None:
            return "the runtime still cannot resolve the model digest after transfer"
        return None
    observed_digest = getattr(observed, "digest", None)
    if observed_digest != expected.digest:
        return (
            "the pulled model digest does not match the confirmed preview"
            f" ({expected.digest} expected)"
        )
    if getattr(observed, "identity_status", None) == "unresolved":
        return "the runtime did not resolve the observed model identity"
    return None


__all__ = ["install_identity_drift"]
