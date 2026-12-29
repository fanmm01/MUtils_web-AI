"""Model runtime orchestration for A1: discovery, catalog, inference profiles.

The service composes the frozen ports over the SQLite model repositories and the
Ollama adapter. Construction never touches the network: only an explicit
``discover`` call probes allow-listed endpoints, and ordinary listing reads
persisted observations. Installation is preview → explicit confirmation →
worker pull; nothing is downloaded by an ordinary request.
"""

from __future__ import annotations

import uuid

from qa_contracts.errors import (
    InferencePolicyViolation,
    ModelCapabilityMissing,
    ModelChanged,
    ModelUnavailable,
    NotFound,
    PermissionDenied,
    ProviderUnavailable,
)
from qa_contracts.model_ports import authorize_discovery
from qa_contracts.models import (
    EXTERNAL_RUNTIME_ID,
    AccessScope,
    DiscoveryReport,
    DiscoveryRequest,
    ExecutionLocation,
    InferencePolicy,
    InferenceProfile,
    ModelIdentity,
    ModelQuery,
    ModelRef,
    ModelRole,
    Presence,
    ProfileSummary,
    PutInferenceProfile,
    RuntimeKind,
    RuntimeStatus,
)
from qa_infrastructure.ollama import (
    InferenceGuard,
    OllamaDiscovery,
    OllamaInstaller,
    OllamaRuntime,
)
from qa_infrastructure.openai_compatible import OpenAICompatibleRuntime

from .container import Container

#: Roles whose adapter actually calls the runtime, so a probe proves something.
MODEL_BACKED_ROLES: frozenset[str] = frozenset({"embedder", "generator", "rewriter"})
#: Roles served by a deterministic local adapter (lexical rerank, whitespace
#: support check, character-count estimate). They never call the model, so a
#: runtime probe cannot fail them either. Reporting them as ``failed`` made the
#: UI unable to build any profile at all: the QA core requires
#: ``support_checker`` and ``token_counter``, yet they could never be verified
#: (review N4). They are reported as *locally adapted* instead: neither a
#: model-backed verification nor a failure.
LOCALLY_ADAPTED_ROLES: frozenset[str] = frozenset(
    {"support_checker", "token_counter", "reranker"}
)


class ModelRuntimeService:
    """Application-layer wiring between routes and the model ports."""

    def __init__(
        self,
        *,
        repository: object,
        call_repository: object,
        runtime: OllamaRuntime,
        discovery: OllamaDiscovery,
        installer: OllamaInstaller,
        guard: InferenceGuard,
        targets: list,
        jobs: object | None = None,
        enable_query_rewrite: bool | None = None,
        external: dict[str, OpenAICompatibleRuntime] | None = None,
    ) -> None:
        self._repository = repository
        self._calls = call_repository
        self._runtime = runtime
        self._discovery = discovery
        self._installer = installer
        self._guard = guard
        self._targets = list(targets)
        self._jobs = jobs
        self._enable_query_rewrite = enable_query_rewrite
        self.external_runtimes = external or {}

    @classmethod
    def from_container(cls, container: Container) -> ModelRuntimeService | None:
        settings = container.settings
        providers = list(settings.external_providers)
        if settings.legacy_provider is not None:
            providers.append(settings.legacy_provider)
        if container.model_repository is None or (not settings.runtime_endpoints and not providers):
            return None
        targets = [target for target in settings.runtime_targets if target.configured]
        external = {
            provider.target_id: OpenAICompatibleRuntime(
                endpoint=provider.endpoint,
                target_id=provider.target_id,
                api_key_env=provider.api_key_env,
                api_prefix=provider.api_prefix,
                response_format=provider.response_format,
                thinking=provider.thinking,
                streaming=provider.stream,
                embedding_revisions=provider.embedding_revisions,
                model_tag=(
                    settings.external_model_tag if provider.target_id == EXTERNAL_RUNTIME_ID
                    else None
                ),
            )
            for provider in providers
        }
        runtime = OllamaRuntime(
            targets=targets,
            endpoints=settings.runtime_endpoints,
        )
        # The guard enforces the server's own policy allow-list. Building it
        # without an AccessScope left the allow-list branch unreachable, so a
        # direct runtime caller could pass a policy the server never granted.
        guard = InferenceGuard(
            targets=targets,
            runtime=runtime,
            access=AccessScope(
                principal_id="server",
                kb_ids=[],
                can_manage_kb=False,
                can_manage_models=False,
                allowed_policies=settings.inference_policies,
                allowed_profile_ids=[],
            ),
        )
        runtime.set_guard(guard)
        discovery = OllamaDiscovery(
            targets=targets,
            endpoints=settings.runtime_endpoints,
            runtime=runtime,
        )
        installer = OllamaInstaller(
            targets=targets,
            endpoints=settings.runtime_endpoints,
            # Reconcile needs catalog access; without the runtime it can only
            # ever answer "unknown" and resumed installs would never resolve.
            runtime=runtime,
        )
        return cls(
            repository=container.model_repository,
            call_repository=container.model_call_repository,
            runtime=runtime,
            discovery=discovery,
            installer=installer,
            guard=guard,
            targets=[*targets, *(provider.target() for provider in providers)],
            jobs=container.jobs,
            enable_query_rewrite=settings.enable_query_rewrite,
            external=external,
        )

    @property
    def external(self) -> OpenAICompatibleRuntime | None:
        return self.external_runtimes.get(EXTERNAL_RUNTIME_ID)

    async def close(self) -> None:
        for runtime in self.external_runtimes.values():
            await runtime.close()

    def _is_external(self, target_id: str | None) -> bool:
        return target_id == EXTERNAL_RUNTIME_ID or target_id in self.external_runtimes

    async def discover(
        self, request: DiscoveryRequest, access: AccessScope
    ) -> DiscoveryReport:
        selected = authorize_discovery(request, self._targets, access)
        local_ids = [
            target.target_id for target in selected if not self._is_external(target.target_id)
        ]
        if local_ids:
            report = await self._discovery.discover(
                DiscoveryRequest(target_ids=local_ids), self._targets, access
            )
        else:
            report = DiscoveryReport(
                report_id=f"discovery_{uuid.uuid4().hex}", host_id="service-host"
            )
        for target in selected:
            target_id = target.target_id
            runtime = self.external_runtimes.get(target_id)
            if runtime is None:
                continue
            try:
                tags = await runtime.list_models()
            except ProviderUnavailable as error:
                external_status = RuntimeStatus(
                    target_id=target_id,
                    kind=RuntimeKind.OPENAI_COMPATIBLE,
                    diagnostic=error.message,
                )
            else:
                models = [runtime.model_ref(tag) for tag in sorted(set(tags))]
                await self._repository.replace_model_catalog(target_id, models)
                external_status = RuntimeStatus(
                    target_id=target_id,
                    kind=RuntimeKind.OPENAI_COMPATIBLE,
                    running=Presence.PRESENT,
                    diagnostic=None if tags else "No configured model was found at the endpoint.",
                )
            report.runtimes.append(external_status)
        await self._repository.save_discovery(report)
        # Enumerate and persist the observed catalog for each probed target so
        # ordinary listing stays offline; the report itself keeps only statuses.
        for status in report.runtimes:
            target = next(
                (item for item in self._targets if item.target_id == status.target_id),
                None,
            )
            if (
                target is None
                or self._is_external(target.target_id)
                or status.running != Presence.PRESENT
            ):
                continue
            observed = await self._all_models(target)
            for model in observed:
                await self._repository.save_model(model)
        return report

    async def _all_models(self, target: object) -> list:
        """Follow the catalog's local cursor so a large catalog is not truncated."""
        from qa_contracts.models import ModelQuery

        collected: list = []
        seen: set[str] = set()
        cursor: str | None = None
        while True:
            page = await self._runtime.list_models(
                target, ModelQuery(limit=200, cursor=cursor)
            )
            fresh = [item for item in page if item.model_id not in seen]
            if not fresh:
                return collected
            collected.extend(fresh)
            seen.update(item.model_id for item in fresh)
            if len(page) < 200:
                return collected
            cursor = page[-1].model_id

    async def list_runtimes(self) -> list[RuntimeStatus]:
        configured = {target.target_id for target in self._targets}
        return [
            status for status in await self._repository.list_runtimes()
            if status.target_id in configured
        ]

    async def list_models(self, query: ModelQuery):
        return await self._repository.list_models(query)

    async def get_model(self, model_id: str) -> ModelRef:
        return await self._repository.get_model(model_id)

    async def _require_external_identity(
        self, identity: ModelIdentity, role: ModelRole, policy: InferencePolicy
    ) -> OpenAICompatibleRuntime:
        runtime = self.external_runtimes.get(identity.runtime_target_id)
        if runtime is None:
            raise ProviderUnavailable("the external model endpoint is not configured")
        if policy != InferencePolicy.CONFIGURED:
            raise InferencePolicyViolation(role.value)
        if role not in (ModelRole.GENERATOR, ModelRole.REWRITER, ModelRole.EMBEDDER):
            raise ModelCapabilityMissing(role.value)
        current = runtime.model_ref(identity.exact_tag)
        if (
            identity.model_id != current.model_id
            or identity.digest is not None
            or identity.identity_status != "unresolved"
            or identity.deployment_revision != current.deployment_revision
        ):
            raise ModelChanged("configured deployment", "changed deployment")
        if role == ModelRole.EMBEDDER and not current.deployment_revision:
            raise ModelCapabilityMissing("embedder deployment_revision")
        await self._repository.get_model(current.model_id)
        return runtime

    async def resolve_role(
        self, identity: ModelIdentity, role: ModelRole, policy: InferencePolicy
    ):
        from qa_contracts.models import RoleBinding

        runtime_target_id = identity.runtime_target_id
        if runtime_target_id is None:
            raise ProviderUnavailable("profile role has no configured runtime target")
        if self._is_external(runtime_target_id):
            await self._require_external_identity(identity, role, policy)
        target = next(
            (item for item in self._targets if item.target_id == runtime_target_id), None
        )
        if target is None or not target.configured:
            raise ProviderUnavailable("profile role target is not configured")
        return RoleBinding(
            role=role, policy=policy, identity=identity,
            location=target.location, runtime_target_id=runtime_target_id,
        )

    def follow(self, handle: object):
        return self._installer.follow(handle)

    async def cancel_install(self, handle: object):
        """Ask the installer to stop a transfer; never invent a clean stop."""
        return await self._installer.cancel(handle)

    async def reconcile_install(self, handle: object):
        """Re-read transfer state after a restart; unknown is a valid answer."""
        from qa_contracts.models import InstallPlan

        plan = InstallPlan(
            preview_id="reconcile",
            target_id=getattr(handle, "target_id", ""),
            model_ref=getattr(handle, "model_ref", ""),
        )
        return await self._installer.reconcile(plan, handle)

    async def resume_install(self, plan: object, state: object):
        """Restart an interrupted pull after reconciliation.

        Ollama's pull is content-addressed and skips blobs already present, so
        re-issuing it continues the transfer; this is the runtime's own
        continuation semantics, not a fabricated "resume" flag.
        """
        return await self._installer.resume(plan, state)

    async def inspect_model(self, model_ref: str, target_id: str | None = None) -> object:
        """Re-read the runtime and persist the observed model identity.

        ``target_id`` must be the runtime that performed the transfer. Probing
        ``_targets[0]`` blindly mixed catalogs of different runtimes and could
        record a same-named model from the wrong endpoint.
        """
        resolved_target = target_id
        if resolved_target is None:
            # Only unambiguous when exactly one runtime is configured.
            if len(self._targets) != 1:
                raise ProviderUnavailable(
                    "model inspection requires the runtime target that owns the model"
                )
            resolved_target = self._targets[0].target_id
        target = next(
            (item for item in self._targets if item.target_id == resolved_target), None
        )
        if target is None:
            raise ProviderUnavailable("model target is not configured")
        observed = await self._all_models(target)
        match = next((item for item in observed if item.exact_tag == model_ref), None)
        if match is None:
            raise ProviderUnavailable("model is not present after transfer")
        await self._repository.save_model(match)
        return match

    async def preview_install(self, request, access: AccessScope):
        if not access.can_manage_models:
            raise PermissionDenied("model installation")
        preview = await self._installer.preview(request, self._targets, access)
        await self._repository.save_preview(preview)
        return preview

    async def list_profiles(self, access: AccessScope) -> list[ProfileSummary]:
        if not access.can_manage_models and not access.allowed_profile_ids:
            raise PermissionDenied("list inference profiles")
        return (await self._repository.list_profiles(access)).items

    async def get_profile(
        self, profile_id: str, revision: str | None
    ) -> InferenceProfile:
        return await self._repository.get_profile(profile_id, revision)

    async def confirm_install(
        self, request, access: AccessScope, *, principal_id: str, idempotency_key: str = ""
    ):
        """Validate a persisted preview, mint a transfer handle and enqueue the job."""
        from qa_contracts.models import (
            InstallConfirmation,
            InstallPlan,
        )
        from qa_contracts.operations import JobCommand, JobKind

        if not access.can_manage_models:
            raise PermissionDenied("model installation")
        jobs = getattr(self, "_jobs", None)
        if jobs is None:
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("job repository is not wired")
        if idempotency_key:
            existing = await jobs.find_by_idempotency(
                JobKind.MODEL_INSTALL.value, idempotency_key
            )
            if existing is not None:
                payload = await jobs.payload(existing.job_id)
                if (
                    payload.get("preview_id") != request.preview_id
                    or payload.get("preview_hash") != request.preview_hash
                ):
                    from qa_contracts.errors import Conflict

                    raise Conflict(
                        "idempotency key", "reused with a different install confirmation"
                    )
                return existing
        preview = await self._repository.get_preview(request.preview_id)
        if preview.principal_id != principal_id:
            raise PermissionDenied("model installation")
        from qa_contracts.base import utc_now
        from qa_contracts.models import ModelIdentity, ModelRef

        observed = None
        if preview.expected_identity is not None:
            ref = ModelRef(
                model_id=preview.expected_identity.model_id,
                runtime_target_id=preview.target_id,
                exact_tag=preview.expected_identity.exact_tag,
                identity_status=preview.expected_identity.identity_status,
                digest=preview.expected_identity.digest,
            )
            observed = await self._runtime.inspect(ref)
        try:
            preview.assert_confirmable(
                principal_id,
                utc_now(),
                InstallConfirmation(
                    preview_id=request.preview_id,
                    preview_hash=request.preview_hash,
                    confirmed=True,
                ),
                observed_identity=(
                    ModelIdentity(
                        model_id=observed.model_id,
                        exact_tag=observed.exact_tag,
                        digest=observed.digest,
                        identity_status=observed.identity_status,
                        runtime_target_id=observed.runtime_target_id,
                    )
                    if observed is not None
                    else None
                ),
            )
        except ModelChanged:
            raise
        except ValueError as error:
            from qa_contracts.errors import Conflict

            raise Conflict("install preview", str(error)) from error
        plan = InstallPlan(
            preview_id=preview.preview_id,
            target_id=preview.target_id,
            model_ref=preview.model_ref,
        )
        handle = await self._installer.start(
            plan,
            preview,
            InstallConfirmation(
                preview_id=request.preview_id,
                preview_hash=request.preview_hash,
                confirmed=True,
            ),
            access,
            "",
            "",
        )
        jobs = getattr(self, "_jobs", None)
        if jobs is None:
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("job repository is not wired")
        # Two confirmations for the same target/model while a transfer is still
        # active must not start a second pull. The database enforces this with a
        # partial unique index over active states (``dedupe_key``), so the race
        # between two simultaneous confirmations resolves before either pulls.
        return await jobs.enqueue(
            JobCommand(
                kind=JobKind.MODEL_INSTALL,
                payload={
                    "preview_id": preview.preview_id,
                    "preview_hash": request.preview_hash,
                    "target_id": preview.target_id,
                    "model_ref": preview.model_ref,
                    "handle_id": handle.handle_id,
                },
                idempotency_key=idempotency_key or None,
                dedupe_key=f"{preview.target_id}\x1f{preview.model_ref}",
            ),
            f"install-{preview.preview_id}-{uuid.uuid4().hex[:8]}",
        )

    async def get_preview(self, preview_id: str):
        """Read one persisted install preview; the worker compares identities to it."""
        return await self._repository.get_preview(preview_id)

    async def authorize_verify(self, model_id: str, access: AccessScope) -> ModelRef:
        """Check verification permissions before any idempotency lookup or job enqueue."""
        if not isinstance(access, AccessScope) or not access.can_manage_models:
            raise PermissionDenied("verify model")
        model = await self._repository.get_model(model_id)
        if self._is_external(model.runtime_target_id):
            if InferencePolicy.CONFIGURED not in access.allowed_policies:
                raise PermissionDenied("verify external model")
        return model

    async def verify_model(
        self, model_id: str, roles: list, access: AccessScope
    ) -> object:
        """Verify each requested role against the current runtime identity."""
        from qa_contracts.models import (
            ExecutionLocation,
            InferencePolicy,
            ModelRole,
            ModelVerification,
            RoleBinding,
        )

        model = await self.authorize_verify(model_id, access)

        identity = ModelIdentity(
            model_id=model.model_id,
            exact_tag=model.exact_tag,
            digest=model.digest,
            identity_status=model.identity_status,
            runtime_target_id=model.runtime_target_id,
            deployment_revision=model.deployment_revision,
        )
        if self._is_external(model.runtime_target_id):
            return await self._verify_external(identity, roles)
        verified: list = []
        failed: list = []
        locally_adapted: list = []
        for role in roles:
            binding = RoleBinding(
                role=role,
                policy=InferencePolicy.LOCAL_ONLY,
                identity=identity,
                location=ExecutionLocation.LOCAL,
                runtime_target_id=model.runtime_target_id,
            )
            if role.value in LOCALLY_ADAPTED_ROLES:
                # Deterministic local adapter: the runtime cannot be asked to
                # prove or disprove it. It is neither verified against the model
                # nor a failure (review N4).
                locally_adapted.append(role)
                continue
            if role.value not in MODEL_BACKED_ROLES:
                failed.append(role)
                continue
            try:
                await self._guard.check(binding)
                if role == ModelRole.EMBEDDER:
                    await self._runtime.embed(model.exact_tag, ["verify"], binding, dimensions=1)
                elif role in {ModelRole.GENERATOR, ModelRole.REWRITER}:
                    from qa_contracts.answers import GenerationRequest

                    async for _fragment in self._runtime.stream_for_role(
                        GenerationRequest(
                            generation_id="call_verify_generator",
                            answer_id="answer_verify",
                            session_id="session_verify",
                            scope_revision=0,
                            inference_revision=0,
                            binding_id="verify",
                            question="verify",
                            prompt="Reply with OK.",
                            max_tokens=1,
                        ),
                        binding, role,
                    ):
                        break
                verified.append(role)
            except Exception:
                failed.append(role)
        result = ModelVerification(
            model_id=model_id,
            target_id=model.runtime_target_id,
            runtime_version=None,
            verified_roles=verified,
            failed_roles=failed,
            locally_adapted_roles=locally_adapted,
        )
        # The tested identity is storage metadata, not part of the frozen DTO.
        await self._repository.save_verification(result, model_digest=model.digest)
        return result

    async def _verify_external(self, identity: ModelIdentity, roles: list[ModelRole]):
        from qa_contracts.answers import GenerationRequest
        from qa_contracts.models import ModelVerification

        verified = []
        for role in roles:
            try:
                binding = await self.resolve_role(identity, role, InferencePolicy.CONFIGURED)
                runtime = self.external_runtimes[binding.runtime_target_id]
                if role == ModelRole.EMBEDDER:
                    await runtime.embed(identity.exact_tag, ["verify"], binding)
                else:
                    request = GenerationRequest(
                        generation_id="call_verify_generator", answer_id="answer_verify",
                        session_id="session_verify", scope_revision=0, inference_revision=0,
                        binding_id="verify", question="verify", prompt="Reply only with OK.",
                        max_tokens=128,
                    )
                    text = "".join([
                        fragment.text async for fragment in
                        runtime.stream_for_role(request, binding, role)
                    ])
                    if not text.strip():
                        continue
            except (ProviderUnavailable, ModelUnavailable, ModelCapabilityMissing):
                continue
            verified.append(role)
        result = ModelVerification(
            model_id=identity.model_id, target_id=identity.runtime_target_id,
            verified_roles=verified, failed_roles=[role for role in roles if role not in verified],
        )
        await self._repository.save_verification(
            result, deployment_revision=identity.deployment_revision, remote=True,
        )
        return result

    async def build_binding(self, profile_id: str, active_scopes: list | None = None) -> object:
        """Materialize one immutable binding from a persisted profile revision.

        When the caller knows which published snapshots may be searched,
        ``active_scopes`` supplies their pinned embedding profiles; every scope
        with a vector index gets a ``CandidateEmbedder`` so a real HTTP search or
        answer can embed its query. Without it the binding contains no embedder
        and any vector-backed scope fails closed with MODEL_CAPABILITY_MISSING.
        """
        from qa_contracts.models import (
            CandidateEmbedder,
            InferenceBinding,
            RoleBinding,
        )

        profile = await self._repository.get_profile(profile_id, None)
        roles = [
            await self.resolve_role(identity, role, profile.policy_default)
            for role, identity in profile.roles.items()
            if role != ModelRole.REWRITER or self._enable_query_rewrite is not False
        ]
        if self._enable_query_rewrite is True and not any(
            binding.role == ModelRole.REWRITER for binding in roles
        ):
            generator_role = next(
                (binding for binding in roles if binding.role == ModelRole.GENERATOR), None
            )
            if generator_role is not None:
                roles.append(generator_role.model_copy(update={"role": ModelRole.REWRITER}))
        # Supplement auxiliary roles from the generator identity when absent.
        # Token counting stays local. Legacy support uses deterministic checking;
        # organized paraphrases may call this same pinned support identity, which
        # is a consistency check rather than independent fact verification.
        from qa_contracts.models import ModelRole as _Role

        present = {bound.role for bound in roles}
        generator = profile.roles.get(_Role.GENERATOR)
        if generator is not None:
            for optional in (_Role.SUPPORT_CHECKER, _Role.TOKEN_COUNTER):
                if optional in present:
                    continue
                roles.append(
                    RoleBinding(
                        role=optional,
                        policy=profile.policy_default,
                        identity=generator,
                        location=ExecutionLocation.LOCAL,
                        runtime_target_id=generator.runtime_target_id,
                    )
                )
        candidates: list[CandidateEmbedder] = []
        if active_scopes is not None:
            embedder = profile.roles.get(ModelRole.EMBEDDER)
            if embedder is not None:
                seen: set[tuple[str, str]] = set()
                for scope in active_scopes:
                    fingerprint = getattr(scope, "embedding_fingerprint", None)
                    if getattr(scope, "vector_index_ref", None) is None or fingerprint is None:
                        continue
                    key = (scope.kb_id, scope.version_id)
                    if key in seen:
                        continue
                    # The persisted snapshot pins its own identity; a profile
                    # embedding a different model/digest cannot query it. Skip
                    # with an explicit diagnostic instead of disappearing into
                    # a later MODEL_CAPABILITY_MISSING with no explanation.
                    if embedder != fingerprint.identity:
                        import logging

                        logging.getLogger("qa_service.models").warning(
                            "skipping embedder candidate for %s/%s: snapshot identity"
                            " %r does not match profile identity %r",
                            scope.kb_id,
                            scope.version_id,
                            fingerprint.identity,
                            embedder,
                        )
                        continue
                    seen.add(key)
                    candidates.append(
                        CandidateEmbedder(
                            kb_id=scope.kb_id,
                            version_id=scope.version_id,
                            fingerprint=fingerprint.fingerprint(),
                            binding=await self.resolve_role(
                                embedder, ModelRole.EMBEDDER, profile.policy_default
                            ),
                        )
                    )
        return InferenceBinding(
            binding_id=f"binding_{uuid.uuid4().hex}",
            profile_revision=profile.revision,
            policy=profile.policy_default,
            roles=roles,
            candidate_embedders=candidates,
        )

    async def put_profile(
        self,
        req: PutInferenceProfile,
        access: AccessScope,
        profile_id: str | None = None,
    ) -> InferenceProfile:
        if not access.can_manage_models:
            raise PermissionDenied("create inference profile")
        for role, identity in req.roles.items():
            if self._is_external(identity.runtime_target_id):
                if InferencePolicy.CONFIGURED not in access.allowed_policies:
                    raise PermissionDenied("configure external model")
                await self._require_external_identity(identity, role, req.policy_default)
        resolved = profile_id or req.profile_id or f"profile_{uuid.uuid4().hex}"
        existing: InferenceProfile | None = None
        try:
            existing = await self._repository.get_profile(resolved, None)
        except NotFound:
            existing = None
        if existing is None:
            if req.expected_revision is not None:
                raise NotFound("inference profile")
            profile = InferenceProfile(
                profile_id=resolved,
                revision=f"rev_{uuid.uuid4().hex}",
                roles=dict(req.roles),
                rewriter_enabled=req.rewriter_enabled,
                policy_default=req.policy_default,
            )
            return await self._repository.put_profile(profile, None)
        return await self._update_profile(resolved, req)

    async def _update_profile(
        self, profile_id: str, req: PutInferenceProfile
    ) -> InferenceProfile:
        expected = req.expected_revision
        if expected is None:
            from qa_contracts.errors import ValidationFailed

            raise ValidationFailed(
                [{"field": "expected_revision", "reason": "is required to update"}]
            )
        profile = InferenceProfile(
            profile_id=profile_id,
            revision=f"rev_{uuid.uuid4().hex}",
            roles=dict(req.roles),
            rewriter_enabled=req.rewriter_enabled,
            policy_default=req.policy_default,
        )
        return await self._repository.put_profile(profile, expected)

    async def disable_profile(
        self, profile_id: str, expected_revision: str, access: AccessScope
    ) -> InferenceProfile:
        if not access.can_manage_models:
            raise PermissionDenied("disable inference profile")
        return await self._repository.disable_profile(profile_id, expected_revision)

    def swap_transport(self, transport: object) -> None:
        """Test seam: replace the HTTP transport without recreating the guard."""
        self._runtime.swap_transport(transport)
        if hasattr(self._installer, "_transport"):
            self._installer._transport = transport


def build_model_runtime(container: Container) -> ModelRuntimeService | None:
    """Build (or return the cached) runtime service; no DB open, no network.

    A single instance is cached on the container so a swapped test transport
    and every later request share the same guard and repositories.
    """
    existing = container.model_runtime
    if existing is not None:
        return existing  # type: ignore[return-value]
    service = ModelRuntimeService.from_container(container)
    container.model_runtime = service
    return service
