"""Validate licensed corpus identities and leakage-free evaluation splits."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qa_contracts.knowledge import Locator

Split = Literal["tuning", "holdout", "smoke"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Document(StrictModel):
    document_key: str = Field(min_length=1)
    kb_id: str = Field(min_length=1)
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    format: str = Field(min_length=1)
    version_id: str = Field(min_length=1)
    license: str = Field(min_length=1)
    group: str = Field(min_length=1)

    @model_validator(mode="after")
    def safe_path(self) -> Document:
        if not self.license.strip():
            raise ValueError("document license must be explicit")
        if self.format.lower() not in {"md", "txt", "doc", "docx", "xls", "xlsx", "pdf"}:
            raise ValueError("unsupported document format")
        p = Path(self.path)
        if p.is_absolute() or ".." in p.parts or ":" in self.path or "\\" in self.path:
            raise ValueError("document path must be a relative POSIX path without traversal")
        if p.suffix.lower().lstrip(".") != self.format.lower():
            raise ValueError("document format must match its path extension")
        return self


class Manifest(StrictModel):
    corpus_id: str = Field(min_length=1)
    license_approved: bool = False
    documents: list[Document] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_documents(self) -> Manifest:
        if not self.license_approved:
            raise ValueError("manifest must explicitly record approved corpus license")
        keys = [d.document_key for d in self.documents]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate document_key")
        paths = [d.path for d in self.documents]
        if len(paths) != len(set(paths)):
            raise ValueError("duplicate document path")
        return self


class Case(StrictModel):
    case_id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    answerable: bool
    required_kbs: list[str] = Field(default_factory=list)
    candidate_kbs: list[str] = Field(min_length=1)
    conversation_group: str = Field(min_length=1)
    source_documents: list[str] = Field(default_factory=list)
    split: Split
    language: str = Field(min_length=1)
    difficulty: str = Field(min_length=1)
    expected_selection: Literal["resolved", "no_match", "needs_clarification"]

    @model_validator(mode="after")
    def valid_label(self) -> Case:
        if len(self.required_kbs) != len(set(self.required_kbs)):
            raise ValueError("duplicate required_kbs")
        if len(self.candidate_kbs) != len(set(self.candidate_kbs)):
            raise ValueError("duplicate candidate_kbs")
        if self.answerable and (not self.source_documents or not self.required_kbs):
            raise ValueError("answerable case requires sources and required_kbs")
        if not self.answerable and self.required_kbs:
            raise ValueError("unanswerable case cannot require a KB")
        if self.answerable and self.expected_selection != "resolved":
            raise ValueError("answerable case must have resolved selection")
        return self


class Qrel(StrictModel):
    case_id: str = Field(min_length=1)
    kb_id: str = Field(min_length=1)
    version_id: str = Field(min_length=1)
    revision_id: str = Field(min_length=1)
    chunk_id: str = Field(min_length=1)
    locator: Locator
    document_key: str = Field(min_length=1)

    @property
    def identity(self) -> tuple[str, str, str, str]:
        return (self.kb_id, self.version_id, self.revision_id, self.chunk_id)


def _json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def load_manifest(path: Path) -> Manifest:
    return Manifest.model_validate(_json(path))


def load_cases(path: Path) -> list[Case]:
    return [
        Case.model_validate_json(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def load_qrels(path: Path) -> list[Qrel]:
    data = _json(path)
    if not isinstance(data, list):
        raise ValueError("qrels must be an array")
    return [Qrel.model_validate(item) for item in data]


def validate_labels(cases: list[Case], manifest: Manifest, qrels: list[Qrel]) -> None:
    if not cases:
        raise ValueError("empty evaluation dataset")
    if not manifest.license_approved:
        raise ValueError("corpus license is not approved")
    ids = [case.case_id for case in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate case_id")
    cases_by_id = {case.case_id: case for case in cases}
    docs = {d.document_key: d for d in manifest.documents}
    versions = {(d.kb_id, d.version_id) for d in manifest.documents}
    qrel_by_case: dict[str, list[Qrel]] = defaultdict(list)
    identities: set[tuple[str, tuple[str, str, str, str]]] = set()
    for rel in qrels:
        if rel.case_id not in cases_by_id or rel.document_key not in docs:
            raise ValueError("qrel references an unknown case or document")
        doc = docs[rel.document_key]
        if (rel.kb_id, rel.version_id) != (doc.kb_id, doc.version_id):
            raise ValueError("qrel version differs from its source document")
        key = (rel.case_id, rel.identity)
        if key in identities:
            raise ValueError("duplicate qrel evidence identity")
        identities.add(key)
        qrel_by_case[rel.case_id].append(rel)
    for case in cases:
        if not set(case.required_kbs) <= set(case.candidate_kbs):
            raise ValueError(f"{case.case_id}: required KB outside candidate list")
        if len(case.source_documents) != len(set(case.source_documents)):
            raise ValueError(f"{case.case_id}: duplicate source document")
        if not set(case.source_documents) <= docs.keys():
            raise ValueError(f"{case.case_id}: unknown source document")
        sources = [docs[key] for key in case.source_documents]
        if case.answerable:
            if {d.kb_id for d in sources} != set(case.required_kbs):
                raise ValueError(f"{case.case_id}: source/required KB mismatch")
            if not qrel_by_case[case.case_id] or {
                r.kb_id for r in qrel_by_case[case.case_id]
            } != set(case.required_kbs):
                raise ValueError(f"{case.case_id}: missing qrel for required KB")
        elif qrel_by_case[case.case_id]:
            raise ValueError(f"{case.case_id}: unanswerable case has qrels")
        for rel in qrel_by_case[case.case_id]:
            if (
                rel.document_key not in case.source_documents
                or (rel.kb_id, rel.version_id) not in versions
            ):
                raise ValueError(f"{case.case_id}: qrel source or version is outside case")
    split_by_group(cases, manifest)


def split_by_group(cases: list[Case], manifest: Manifest) -> dict[Split, list[Case]]:
    """Validate a registered split; shared documents and sessions may not cross sets."""
    docs = {d.document_key: d for d in manifest.documents}
    ownership: dict[str, Split] = {}
    output: dict[Split, list[Case]] = {"tuning": [], "holdout": [], "smoke": []}
    for case in cases:
        keys = {"session:" + case.conversation_group}
        for doc_key in case.source_documents:
            if doc_key not in docs:
                raise ValueError(f"{case.case_id}: unknown source document")
            keys.add("source:" + docs[doc_key].group)
        for key in keys:
            if key in ownership and ownership[key] != case.split:
                raise ValueError(f"split leakage: {key}")
            ownership[key] = case.split
        output[case.split].append(case)
    return output
