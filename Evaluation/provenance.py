"""Reproducible run provenance: what produced a report, independent of labels.

An ablation is only meaningful if each arm is a *separate run* executed against
the same pinned snapshot and inputs. A caller-controlled ``scope.mode`` string
cannot prove that, so every live run records a provenance block derived from
server-observable facts:

* a client-generated ``run_id`` (one per process invocation, never reused);
* the service build identity the server reported (version + schema);
* a hash over the retrieval configuration the server actually serves (queried
  from the server, not from the local config file);
* the pinned dataset/version identity;
* the start/finish timestamps of this invocation.

Comparing ablations requires distinct ``run_id`` values and identical input
identity. It deliberately does **not** require different *results*: a mode that
changes nothing is a legitimate zero-gain arm.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class RunProvenance(BaseModel):
    """Server-observable identity of one evaluation invocation."""

    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1)
    source: str = Field(pattern="^(live_http|recorded_fixture)$")
    #: What the server said about itself (not what the config file claims).
    service_build: dict[str, Any] = Field(default_factory=dict)
    #: Hash of the retrieval/serving configuration the server reports.
    retrieval_config_hash: str | None = None
    #: Only the server's effective mode, never the requested report label.
    retrieval_mode: str | None = None
    #: Legacy single-request identity; omitted for a multi-request run.
    retrieval_receipt_id: str | None = None
    #: All distinct request receipts observed in this run, in canonical order.
    receipt_ids: list[str] = Field(default_factory=list)
    retrieval_config: dict[str, Any] = Field(default_factory=dict)
    #: SHA-256 of the immutable report.json payload. Set when the report is written.
    report_digest: str | None = None
    #: Why the mode could not be verified, when it could not be.
    mode_verification: str = Field(
        default="unverified",
        pattern="^(server_reported|unverified|not_applicable)$",
    )
    mode_verification_note: str = ""
    pinned_versions: dict[str, str] = Field(default_factory=dict)
    dataset_manifest_hash: str = Field(min_length=1)
    dataset_cases_hash: str = Field(min_length=1)
    dataset_qrels_hash: str | None = None
    started_at: str = Field(min_length=1)
    finished_at: str | None = None

    def observed_receipt_ids(self) -> list[str]:
        """Canonical identities, including legacy sidecars with only one id."""
        identities = [*self.receipt_ids]
        if self.retrieval_receipt_id is not None:
            identities.append(self.retrieval_receipt_id)
        if any(not isinstance(item, str) or not item.strip() for item in identities):
            raise ValueError("receipt identities must be nonempty strings")
        return sorted(set(identities))

    def fingerprint(self) -> str:
        """Stable hash of the run's *inputs and origin*, not its results."""
        identities = self.observed_receipt_ids()
        payload = {
            "source": self.source,
            "service_build": self.service_build,
            "retrieval_config_hash": self.retrieval_config_hash,
            "retrieval_mode": self.retrieval_mode,
            "retrieval_receipt_id": identities[0] if len(identities) == 1 else None,
            "retrieval_config": self.retrieval_config,
            "mode_verification": self.mode_verification,
            "pinned_versions": self.pinned_versions,
            "dataset_manifest_hash": self.dataset_manifest_hash,
            "dataset_cases_hash": self.dataset_cases_hash,
            "dataset_qrels_hash": self.dataset_qrels_hash,
        }
        if len(identities) > 1:
            payload["receipt_ids"] = identities
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return "sha256:" + hashlib.sha256(encoded).hexdigest()


def new_run_id() -> str:
    return f"run_{uuid.uuid4().hex}"


def build_provenance(
    *,
    run_id: str,
    source: str,
    service_build: dict[str, Any],
    retrieval_config: dict[str, Any] | None,
    pinned_versions: dict[str, str],
    manifest_hash: str,
    cases_hash: str,
    qrels_hash: str | None,
    started_at: str,
    finished_at: str | None = None,
    receipts: list[Any] | None = None,
) -> RunProvenance:
    """Assemble provenance from a server-issued ``RetrievalReceipt``.

    A receipt is stronger evidence than a caller-supplied dict: it must
    round-trip through the frozen contract validator (so ``config_hash`` matches
    its own config and the mode agrees with the declared vectors/reranking).
    Requests may have different receipt ids, but every receipt must declare the
    same effective mode and pinned retrieval configuration. All observed ids
    are retained so a second run cannot reuse any of those server calls.

    Without receipts the run stays ``unverified``: the config dict alone is not
    accepted any more, because it was never server-authenticated.
    """
    if receipts:
        validated = [_validated_receipt(item) for item in receipts]
        receipt = validated[0]
        config_payload: dict[str, Any] = receipt.config.model_dump(mode="json")
        if any(
            item.config_hash != receipt.config_hash
            or item.effective_mode != receipt.effective_mode
            or item.config.model_dump(mode="json") != config_payload
            for item in validated[1:]
        ):
            raise ValueError(
                "one evaluation run must observe identical retrieval configs and modes"
            )
        receipt_ids = sorted({item.receipt_id for item in validated})
        mode_status = "server_reported"
        note = ""
        config_hash = receipt.config_hash
        mode = receipt.effective_mode
        receipt_id = receipt_ids[0] if len(receipt_ids) == 1 else None
    else:
        mode_status = "unverified"
        note = "no server-issued retrieval receipt was observed for this run"
        config_hash = None
        mode = None
        receipt_id = None
        receipt_ids = []
        config_payload = dict(retrieval_config or {})
    return RunProvenance(
        run_id=run_id,
        source=source,
        service_build=service_build,
        retrieval_config_hash=config_hash,
        retrieval_mode=mode,
        retrieval_receipt_id=receipt_id,
        receipt_ids=receipt_ids,
        retrieval_config=config_payload,
        mode_verification=mode_status,
        mode_verification_note=note,
        pinned_versions=pinned_versions,
        dataset_manifest_hash=manifest_hash,
        dataset_cases_hash=cases_hash,
        dataset_qrels_hash=qrels_hash,
        started_at=started_at,
        finished_at=finished_at,
    )


def _validated_receipt(value: Any) -> Any:
    """Re-validate a receipt through the frozen contract, never trusting a dict."""
    from qa_contracts.answers import RetrievalReceipt

    if isinstance(value, RetrievalReceipt):
        return RetrievalReceipt.model_validate(value.model_dump(mode="json"))
    if isinstance(value, dict):
        return RetrievalReceipt.model_validate(value)
    raise ValueError("retrieval receipt must be a contract model or its JSON")
