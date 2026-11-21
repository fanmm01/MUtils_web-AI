"""Compare a configured external generator without modifying application source."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
from live_probe import ANSWER_CASES, FIXTURES, ROOT, api, ask, cli, import_version, request, write

TARGET = "course-external"


def serve_comparison():
    """Use the normal pipeline with a test-only, explicit server-side remote grant."""
    import uvicorn
    from fastapi import Request

    from qa_assistant.model_binding import InferenceBindingValidator
    from qa_contracts.models import ExecutionLocation, InferencePolicy, ModelRole
    from qa_service.app import create_app
    from qa_service.deps import scaffold_scope
    from qa_service.models import ModelRuntimeService
    from qa_service.settings import load_settings

    settings = load_settings()
    app = create_app(settings)
    original_build = ModelRuntimeService.build_binding
    original_validate = InferenceBindingValidator.validate_role

    async def scope(request: Request):
        access = await scaffold_scope(request)
        return access.model_copy(
            update={
                "allowed_policies": [InferencePolicy.LOCAL_ONLY, InferencePolicy.CONFIGURED],
            }
        )

    async def build_binding(service, profile_id, active_scopes=None):
        binding = await original_build(service, profile_id, active_scopes)
        if binding.policy != InferencePolicy.CONFIGURED:
            return binding
        guard = service._guard
        guard._access = guard._access.model_copy(
            update={
                "allowed_policies": [InferencePolicy.LOCAL_ONLY, InferencePolicy.CONFIGURED],
            }
        )
        roles = [
            role.model_copy(update={"location": ExecutionLocation.CONFIGURED_REMOTE})
            if role.role == ModelRole.GENERATOR and role.runtime_target_id == TARGET
            else role
            for role in binding.roles
        ]
        return binding.model_copy(update={"roles": roles})

    def verify_role(validator, role):
        if (
            role.role == ModelRole.GENERATOR
            and role.policy == InferencePolicy.CONFIGURED
            and role.location == ExecutionLocation.CONFIGURED_REMOTE
            and role.runtime_target_id == TARGET
            and role.identity.exact_tag == os.environ["QA_COURSE_REMOTE_TAG"]
        ):
            # The provider advertises a tag, with no verifiable weights digest.
            return
        return original_validate(validator, role)

    app.dependency_overrides[scaffold_scope] = scope
    ModelRuntimeService.build_binding = build_binding
    InferenceBindingValidator.validate_role = verify_role
    uvicorn.run(app, host="127.0.0.1", port=settings.port)


def load_endpoint(path):
    contents = path.read_text(encoding="utf-8-sig")
    endpoint = re.search(r"https://api\.ginka\.cloud(?=\s|$|[\"'])", contents)
    key = re.findall(r"\bsk-[A-Za-z0-9_-]{12,}\b", contents)
    model = re.search(r"(?im)^\s*model\s*[:=]\s*([\w.-]+)\s*$", contents)
    if endpoint is None or len(key) != 1 or model is None:
        raise SystemExit("Expected the Ginka HTTPS endpoint, one credential and one model label")
    return endpoint.group(), key[0], model.group(1)


def prepare(output, key_file):
    endpoint, key, model = load_endpoint(key_file)
    evidence = {
        "endpoint": endpoint,
        "model_tag": model,
        "tuning": {"chunk_target": 120, "chunk_overlap": 20, "dimension": 1024, "context": 4096},
        "fixtures_sha256": {},
    }
    with httpx.Client(base_url=endpoint, timeout=20, trust_env=False) as provider:
        catalog = provider.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
        evidence["gateway_models_status"] = catalog.status_code
        evidence["model_advertised"] = catalog.is_success and any(
            row.get("id") == model for row in catalog.json().get("data", [])
        )
    write(output, evidence)
    if not evidence["model_advertised"]:
        raise SystemExit("The credential did not list the requested model")

    with tempfile.TemporaryDirectory(prefix="qa-course-external-") as temporary:
        directory = Path(temporary)
        corpus = directory / "music"
        corpus.mkdir()
        for name in FIXTURES:
            destination = corpus / name
            shutil.copyfile(ROOT / "初始语料库" / "music" / name, destination)
            evidence["fixtures_sha256"][name] = hashlib.sha256(destination.read_bytes()).hexdigest()
        env = {k: v for k, v in os.environ.items() if not k.startswith("QA_")}
        env.update(
            PYTHONUTF8="1",
            QA_MODE="operational",
            QA_HOST="127.0.0.1",
            QA_DATA_DIR=str(directory / "data"),
            QA_CHUNK_TARGET_TOKENS="120",
            QA_CHUNK_OVERLAP_TOKENS="20",
            QA_SOURCE_ROOTS=json.dumps({"course": str(corpus)}),
            QA_RUNTIME_TARGETS=json.dumps(
                [
                    {"target_id": "ollama", "kind": "ollama"},
                    {"target_id": TARGET, "kind": "ollama", "location": "configured_remote"},
                ]
            ),
            QA_RUNTIME_ENDPOINTS='{"ollama":"http://127.0.0.1:11434"}',
            QA_VECTOR_DIMENSION="1024",
            QA_GENERATION_CONTEXT_TOKENS="4096",
            QA_RETRIEVAL_MODE="fusion",
        )
        subprocess.run([sys.executable, "-m", "qa_service.migrate"], cwd=ROOT, env=env, check=True)
        secret_env = {
            **env,
            "QA_EXTERNAL_MODEL_ENDPOINT": endpoint,
            "QA_EXTERNAL_MODEL_API_KEY": key,
            "QA_COURSE_REMOTE_TAG": model,
        }
        with api(secret_env, "fusion", directory) as client:
            request(client, "POST", "/v1/models/discovery", json={"target_ids": ["ollama"]})
            local_catalog = request(client, "GET", "/v1/models")["items"]
            local = {}
            for role, tag in (("generator", "qwen3:8b"), ("embedder", "bge-m3:latest")):
                row = next(row for row in local_catalog if row["exact_tag"] == tag)
                local[role] = {
                    k: row[k]
                    for k in (
                        "model_id",
                        "exact_tag",
                        "digest",
                        "identity_status",
                        "runtime_target_id",
                    )
                }
            local_profile = request(
                client,
                "POST",
                "/v1/inference-profiles",
                json={
                    "roles": local,
                    "policy_default": "local_only",
                },
            )
            remote_profile = request(
                client,
                "POST",
                "/v1/inference-profiles",
                json={
                    "roles": {
                        "generator": {
                            "model_id": model,
                            "exact_tag": model,
                            "runtime_target_id": TARGET,
                        },
                        "embedder": local["embedder"],
                        "support_checker": local["generator"],
                        "token_counter": local["generator"],
                    },
                    "policy_default": "configured",
                },
            )
            kb = cli(client, "kb", "create", "--name", "课程模型对照")["kb_id"]
            source = request(
                client,
                "POST",
                f"/v1/kbs/{kb}/sources",
                json={
                    "kind": "local_root",
                    "root_id": "course",
                    "display_name": "课程语料",
                    "source_id": "course_music",
                    "kb_id": kb,
                    "revision": "initial",
                },
            )
            snapshot = import_version(client, env, kb, source["source_id"], directory)
            assert snapshot["vector"] == "present"
            selection = {
                "mode": "explicit",
                "targets": [{"kb_id": kb, "version_id": snapshot["version"]}],
            }
            profiles = {
                "ollama": {"profile_id": local_profile["profile_id"], "policy": "local_only"},
                "ginka": {"profile_id": remote_profile["profile_id"], "policy": "configured"},
            }
            remote_session = request(
                client,
                "POST",
                "/v1/sessions",
                json={
                    "selection": selection,
                    "inference": profiles["ginka"],
                },
            )
            blocked = client.post(
                f"/v1/sessions/{remote_session['session_id']}/answers",
                json={"question": ANSWER_CASES[0][1]},
            )
            evidence["stock_http"] = blocked.status_code
            evidence["stock_error"] = blocked.json().get("error", {}).get("code")
            evidence["snapshot"] = snapshot["version"]
            evidence["local_models"] = local
            evidence["remote_identity_status"] = "unresolved"
            write(output, evidence)

        command = [sys.executable, str(Path(__file__).resolve()), "--serve-comparison"]
        with api(secret_env, "fusion", directory, command=command) as client:
            evidence["arms"] = {}
            for arm, profile in profiles.items():
                evidence["arms"][arm] = []

                def new_session(profile):
                    return request(
                        client,
                        "POST",
                        "/v1/sessions",
                        json={
                            "selection": selection,
                            "inference": profile,
                        },
                    )["session_id"]

                conversation = new_session(profile)
                for case_id, question, expected in ANSWER_CASES:
                    session_id = (
                        conversation if case_id in {"A1", "A2", "A3"} else new_session(profile)
                    )
                    result = ask(client, session_id, case_id, question, expected)
                    evidence["arms"][arm].append(result)
                    write(output, evidence)
                    print(arm, case_id, result["status"], result["mode"], flush=True)
            evidence["issue_summary"] = request(client, "GET", "/v1/issues")
            write(output, evidence)


def main():
    if sys.argv[1:] == ["--serve-comparison"]:
        serve_comparison()
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-file", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    prepare(args.output, args.key_file)


if __name__ == "__main__":
    main()
