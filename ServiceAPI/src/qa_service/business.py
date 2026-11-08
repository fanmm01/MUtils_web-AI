"""Assemble A1 services on demand from the open container.

Routes never construct repositories themselves: this module is the one place
that turns the container into services. If the database has not been migrated,
every business call fails with an actionable 503 instead of silently creating a
schema or returning fake data.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from kb_management.content import ContentService
from kb_management.imports import FileResolver, ImportService
from kb_management.indexing import BuildRequest, IndexBuilder, SnapshotPublisher
from kb_management.parsers import ParserRegistry
from kb_management.service import KBService
from kb_management.sources import LocalSource, SourceRoot, SourceService, UploadSource
from kb_management.versions import VersionService
from qa_assistant.context import ContextBuilder
from qa_assistant.evidence import EvidenceGuard
from qa_assistant.retrieval import FederatedRetriever, HybridRetriever
from qa_assistant.routing import KnowledgeRouter
from qa_assistant.service import QAService
from qa_contracts.errors import ProviderUnavailable, ValidationFailed
from qa_contracts.knowledge import ChunkProfile
from qa_infrastructure.catalog import AuthorizedKnowledgeCatalog
from qa_infrastructure.indexes import BM25Index
from qa_infrastructure.repositories import SQLiteKnowledgeRepository
from qa_infrastructure.snapshots import (
    PublishedRevisionEvidenceReader,
    SnapshotCitationMetadataWriter,
)

from .container import Container, open_container
from .feedback import FeedbackService
from .models import build_model_runtime


class ContentRebuilder:
    """Content edits enqueue a whole-base rebuild so QA pairs are indexed too.

    The manifest-driven import path only covers source files; this path makes
    directly entered documents and QA pairs reach a snapshot.
    """

    def __init__(self, *, builder: IndexBuilder | None, snapshots: object) -> None:
        self._builder = builder
        self._snapshots = snapshots

    async def request_build(self, kb_id: str, *, reason: str) -> str | None:
        del reason
        if self._builder is None:
            return None
        outcome = await self._builder.build(BuildRequest(kb_id=kb_id))
        return outcome.snapshot.version_id if outcome.snapshot else None


@dataclass(slots=True)
class BusinessServices:
    container: Container
    knowledge: KBService
    content: ContentService
    imports: ImportService
    sources: SourceService
    versions: VersionService
    uploads: UploadSource
    resolver: FileResolver
    parser: ParserRegistry
    models: object | None = None
    conversations: object | None = None
    qa: QAService | None = None
    evidence_reader: object | None = None
    feedback: object | None = None


async def services(
    container: Container, *, chunk_profile: ChunkProfile | None = None
) -> BusinessServices:
    if not container.opened:
        await _open(container)
    assert container.knowledge is not None
    assert container.sources is not None
    assert container.content is not None
    assert container.qa_pairs is not None
    assert container.snapshots is not None
    assert container.jobs is not None
    assert container.previews is not None
    assert container.resolutions is not None
    assert container.uploads is not None
    assert container.snapshot_files is not None
    assert container.blobs is not None

    shared_blobs = container.blobs
    resolver = FileResolver(
        FileResolver.default_roots(container.settings.source_roots)
    )
    parser = ParserRegistry()
    profile = chunk_profile or _profile_from_settings(container)
    model_service = build_model_runtime(container)
    provider = _provider_bundle(model_service)
    vector = _vector_wiring(container, model_service, provider)
    builder = (
        IndexBuilder(
            knowledge=container.knowledge,
            sources=container.sources,
            content=container.content,
            snapshots=container.snapshots,
            files=container.snapshot_files,
            parser=parser,
            splitter=_splitter(),
            keyword_writer=BM25Index(container.settings.data_dir / "indexes"),
            chunk_profile=profile,
            keyword_profile=container.settings.chunking.keyword_profile,
            store=container.store,
            qa_pairs=container.qa_pairs,
            resolutions=container.resolutions,
            citation_metadata_writer=SnapshotCitationMetadataWriter(
                knowledge=container.knowledge
            ),
            **vector.builder_kwargs,
        )
        if profile is not None
        else None
    )
    publisher = SnapshotPublisher(
        knowledge=container.knowledge,
        snapshots=container.snapshots,
        files=container.snapshot_files,
        sources=container.sources,
        store=container.store,
    )
    rebuilds = ContentRebuilder(builder=builder, snapshots=container.snapshots)
    # Model runtime wiring is enabled only when the server configured an
    # allow-listed Ollama endpoint; construction performs no network access.
    qa_service, conversations, evidence_reader = _build_qa_services(
        container, model_service=model_service, provider=provider, vector=vector
    )
    assert qa_service is not None and conversations is not None
    feedback_service = FeedbackService(
        repository=container.feedback,
        conversations=conversations,
        snapshots=container.snapshots,
    )
    return BusinessServices(
        container=container,
        knowledge=KBService(
            knowledge=container.knowledge,
            sources=container.sources,
            content=container.content,
            qa_pairs=container.qa_pairs,
            snapshots=container.snapshots,
        ),
        content=ContentService(
            content=container.content,
            qa_pairs=container.qa_pairs,
            builds=rebuilds,
            store=container.store,
            knowledge=container.knowledge,
        ),
        imports=ImportService(
            knowledge=container.knowledge,
            sources=container.sources,
            previews=container.previews,
            jobs=container.jobs,
            builder=builder,
            content=container.content,
            files=resolver,
            local_roots=container.settings.source_roots,
            upload_root=container.settings.data_dir / "uploads",
            resolutions=container.resolutions,
        ),
        sources=SourceService(sources=container.sources, knowledge=container.knowledge),
        versions=VersionService(
            snapshots=container.snapshots,
            knowledge=container.knowledge,
            publisher=publisher,
        ),
        uploads=UploadSource(
            blobs=shared_blobs,
            uploads=container.uploads,
            sources=container.sources,
            upload_root=container.settings.data_dir / "uploads",
            max_bytes=container.settings.upload.max_bytes,
        ),
        resolver=resolver,
        parser=parser,
        models=model_service,
        conversations=conversations,
        qa=qa_service,
        evidence_reader=evidence_reader,
        feedback=feedback_service,
    )


def _provider_bundle(model_service: object | None) -> object | None:
    if model_service is None:
        return None
    from qa_infrastructure.ollama import OllamaRuntime
    from qa_infrastructure.providers import build_provider

    runtime = getattr(model_service, "_runtime", None)
    return build_provider(runtime) if isinstance(runtime, OllamaRuntime) else None


def _build_qa_services(
    container: Container,
    *,
    model_service: object | None = None,
    provider: object | None = None,
    vector: _VectorWiring | None = None,
):
    """Real model-free QA search; answer stays fail-closed without role adapters."""

    from .conversations import ConversationService

    reader = container.snapshot_reader
    assert reader is not None
    evidence = PublishedRevisionEvidenceReader(reader)
    index_root = container.settings.data_dir / "indexes"
    keyword = BM25Index(index_root)
    vector = vector or _VectorWiring()
    retriever = HybridRetriever(
        keyword_reader=keyword,
        vector_reader=vector.reader,
        embedding_cache=vector.cache,
        evidence_reader=evidence,
        embedder=getattr(provider, "embedder", None),
        reranker=getattr(provider, "reranker", None),
    )
    federation = FederatedRetriever(
        retriever=retriever,
        snapshots=reader,
        embedder=getattr(provider, "embedder", None),
    )
    router = KnowledgeRouter(
        catalog=AuthorizedKnowledgeCatalog(
            source=container.knowledge.all if container.knowledge is not None else None
        ),
        snapshots=reader,
        retriever=retriever,
        reranker=getattr(provider, "reranker", None),
    )
    context = ContextBuilder(
        token_counter=(
            getattr(provider, "token_counter", None) or _UnavailableTokenCounter()
        )
    )
    guard = EvidenceGuard(
        snapshots=evidence,
        support_checker=(
            getattr(provider, "support_checker", None) or _UnavailableSupportChecker()
        ),
    )
    generator = getattr(provider, "generator", None) or _UnavailableGenerator()
    qa = QAService(
        router=router,
        retriever=federation,
        context_builder=context,
        evidence_guard=guard,
        generator=generator,
        evidence_reader=evidence,
    )
    conversations = ConversationService(
        repository=container.conversations,
        qa_service=qa,
        evidence_reader=evidence,
        knowledge_repository=container.knowledge,
        model_service=model_service,
        tasks=container.answer_tasks,
        access=container.answer_access,
        snapshot_reader=reader,
        citation_resolver=guard,
    )
    return qa, conversations, evidence


class _UnavailableGenerator:
    async def stream(self, request, binding):
        from qa_contracts.errors import FeatureNotImplemented

        raise FeatureNotImplemented("answer generation")
        if False:
            yield None


class _UnavailableTokenCounter:
    async def count(self, request, binding):
        from qa_contracts.errors import FeatureNotImplemented

        raise FeatureNotImplemented("token counter")


class _UnavailableSupportChecker:
    async def check(self, sentence, chunks, binding):
        from qa_contracts.errors import FeatureNotImplemented

        raise FeatureNotImplemented("support checker")


async def rebuild_services(container: Container, *, chunk_profile: ChunkProfile | None = None):
    """Used by the worker, which must run after shutdown of the request loop."""
    return await services(container, chunk_profile=chunk_profile)


async def require_services(container: Container) -> BusinessServices:
    """Fetch services or refuse honestly: 501 in scaffold, 503 without a database."""
    from qa_contracts.errors import FeatureNotImplemented

    if container.settings.mode == "scaffold":
        raise FeatureNotImplemented(container.settings.mode)
    return await services(container)


async def _open(container: Container) -> None:
    if container.store is None:
        raise ProviderUnavailable("the service container was not built")
    if not container.store.database_path.exists():
        raise ProviderUnavailable(
            "database is not initialized; run 'qa-migrate' before serving business requests"
        )
    await open_container(container)


class _VectorWiring:
    """Dense index/cache plus the IndexBuilder kwargs that enable vector snapshots."""

    def __init__(self) -> None:
        self.reader: object | None = None
        self.cache: object | None = None
        self.builder_kwargs: dict[str, object] = {}


def _vector_wiring(
    container: Container, model_service: object | None, provider: object | None
) -> _VectorWiring:
    """Wire dense index/embedder only when a vector profile is explicitly configured.

    Keyword-only deployments never get a writer, so their snapshots stay honestly
    ``vector_index="absent"`` instead of failing later during retrieval.
    """
    from qa_infrastructure.indexes import DenseIndex, EmbeddingCache

    wiring = _VectorWiring()
    if not container.settings.vector.configured:
        return wiring
    if model_service is None or provider is None:
        return wiring
    runtime = getattr(model_service, "_runtime", None)
    repository = getattr(model_service, "_repository", None)
    embedder = getattr(provider, "embedder", None)
    if runtime is None or repository is None or embedder is None:
        return wiring
    index_root = container.settings.data_dir / "indexes"
    dense = DenseIndex(index_root)

    async def resolve() -> tuple[object, object]:
        from qa_contracts.models import (
            EmbeddingProfile,
            ExecutionLocation,
            InferencePolicy,
            ModelRole,
            RoleBinding,
        )

        profile = await repository.get_profile_by_role(
            ModelRole.EMBEDDER.value, InferencePolicy.LOCAL_ONLY.value
        )
        if profile is None:
            raise ProviderUnavailable("no enabled inference profile binds an embedder")
        identity = profile.roles[ModelRole.EMBEDDER]
        settings = container.settings.vector
        frozen = EmbeddingProfile(
            profile_key=settings.profile_key,
            model_id=identity.model_id,
            digest=identity.digest,
            dimension=settings.dimension,
            normalized=settings.normalized,
            preprocessing=settings.preprocessing,
            truncation_tokens=settings.truncation_tokens,
            truncation_policy=settings.truncation_policy,
            identity=identity,
        )
        binding = RoleBinding(
            role=ModelRole.EMBEDDER,
            policy=profile.policy_default,
            identity=identity,
            location=ExecutionLocation.LOCAL,
            runtime_target_id=identity.runtime_target_id,
        )
        return frozen, binding

    wiring.reader = dense
    wiring.cache = EmbeddingCache(index_root / "embeddings")
    wiring.builder_kwargs = {
        "vector_writer": dense,
        "embedder": embedder,
        "vector_binding_factory": resolve,
    }
    return wiring


def container_access(container: Container) -> object:
    from qa_contracts.models import AccessScope, InferencePolicy

    return AccessScope(
        principal_id="server",
        kb_ids=[],
        can_manage_kb=False,
        can_manage_models=False,
        allowed_policies=[InferencePolicy.LOCAL_ONLY],
        allowed_profile_ids=[],
    )


def _profile_from_settings(container: Container) -> ChunkProfile | None:
    chunking = container.settings.chunking
    if not chunking.configured:
        return None
    assert chunking.target_tokens is not None and chunking.overlap_tokens is not None
    return ChunkProfile(
        target_tokens=chunking.target_tokens, overlap_tokens=chunking.overlap_tokens
    )


def _splitter():  # type: ignore[no-untyped-def]
    """A2 owns the chunker; import lazily so A1 routes stay usable without it."""
    try:
        from kb_management.chunking import Chunker
    except ImportError as exc:  # pragma: no cover - package is a workspace member
        raise ValidationFailed() from exc
    return Chunker()


def source_root(container: Container, root_id: str) -> LocalSource:
    configured = container.settings.source_roots.get(root_id)
    if configured is None:
        raise ValidationFailed()
    return LocalSource(SourceRoot(root_id=root_id, path=Path(configured)))


__all__ = [
    "BusinessServices",
    "SQLiteKnowledgeRepository",
    "rebuild_services",
    "services",
    "source_root",
]
