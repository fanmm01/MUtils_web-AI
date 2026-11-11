"""Engineering scripts must be read-only and honest about what they inspect."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from scripts.check_distribution import (
    DistributionReport,
    assert_no_model_weights,
    scan_artifacts,
)
from scripts.check_environment import (
    inspect_model_runtime_candidates,
    inspect_optional_tools,
    inspect_runtime,
)


def test_environment_report_is_read_only(forbid_network: None) -> None:
    """``forbid_network`` turns any socket connect into a failure."""
    report = inspect_runtime()
    assert report.python.startswith("3.")
    assert report.root
    assert report.capabilities.tools
    assert inspect_optional_tools().note.startswith("PATH check only")


def test_runtime_hint_never_probes() -> None:
    hint = inspect_model_runtime_candidates({"runtime_targets": "ollama,lmstudio"})
    assert hint.configured_targets == ["ollama", "lmstudio"]
    assert hint.probed is False
    assert "authorized API action" in hint.note


def test_distribution_flags_weight_files(tmp_path: Path) -> None:
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "model.gguf").write_bytes(b"weights")
    report = scan_artifacts([tmp_path])
    assert any("model.gguf" in problem for problem in report.problems)


def test_distribution_ignores_dependency_directories(tmp_path: Path) -> None:
    node_modules = tmp_path / "node_modules" / "pkg"
    node_modules.mkdir(parents=True)
    (node_modules / "blob.bin").write_bytes(b"x")
    report = scan_artifacts([tmp_path])
    assert report.problems == []


def test_assert_no_model_weights_exits_on_findings(tmp_path: Path) -> None:
    try:
        assert_no_model_weights(DistributionReport(problems=["weight file: x.gguf"]))
    except SystemExit as exc:
        assert "x.gguf" in str(exc)
    else:  # pragma: no cover - the assertion above is the point
        raise AssertionError("expected SystemExit")


def test_events_artifact_is_truthful_about_terminal_states() -> None:
    from scripts.export_contracts import build_event_schema

    schema = build_event_schema()
    assert schema["answer_events"]["terminal"] == [
        "answer.completed",
        "answer.refused",
        "answer.failed",
        "answer.cancelled",
    ]
    assert json.dumps(schema)  # serialisable without a live app


# -- launcher model-runtime detection (scripts/run.py) ---------------------


@pytest.mark.parametrize(
    ("targets", "endpoints"),
    [
        ("[]", "{}"),
        ("", ""),
        ("   ", "  "),
        ("[]", None),
        (None, "{}"),
    ],
)
def test_empty_runtime_config_means_probe(targets, endpoints) -> None:
    from scripts.run import _parse_runtime_config

    parsed_targets, parsed_endpoints = _parse_runtime_config(targets, endpoints)
    assert parsed_targets == []
    assert parsed_endpoints == {}


def test_targets_without_usable_endpoints_are_kept_and_reported() -> None:
    """Explicit targets must never be silently discarded in favour of a probe."""
    from scripts.run import _missing_runtime_endpoints, _parse_runtime_config

    parsed_targets, parsed_endpoints = _parse_runtime_config(
        '[{"target_id": "remote", "kind": "ollama"}]', "{}"
    )
    assert parsed_targets == [{"target_id": "remote", "kind": "ollama"}]
    assert parsed_endpoints == {}
    assert _missing_runtime_endpoints(parsed_targets, parsed_endpoints) == ["remote"]


def test_a_target_whose_endpoint_is_blank_is_reported() -> None:
    from scripts.run import _missing_runtime_endpoints, _parse_runtime_config

    targets, endpoints = _parse_runtime_config(
        '[{"target_id": "remote", "kind": "ollama"}]',
        '{"remote": "   "}',
    )
    assert targets
    assert endpoints == {}
    assert _missing_runtime_endpoints(targets, endpoints) == ["remote"]


def test_an_explicit_runtime_config_is_not_probed() -> None:
    from scripts.run import _parse_runtime_config

    targets = '[{"target_id": "remote", "kind": "ollama"}]'
    endpoints = '{"remote": "http://127.0.0.1:11434"}'
    parsed_targets, parsed_endpoints = _parse_runtime_config(targets, endpoints)
    assert len(parsed_targets) == 1
    assert parsed_endpoints == {"remote": "http://127.0.0.1:11434"}


def test_the_launcher_writes_the_probed_target_and_endpoint(monkeypatch, tmp_path) -> None:
    """With ``[]``/``{}`` from .env.example, a running Ollama must be wired."""
    import argparse

    from scripts import run as launcher

    monkeypatch.delenv("QA_RUNTIME_TARGETS", raising=False)
    monkeypatch.delenv("QA_RUNTIME_ENDPOINTS", raising=False)
    monkeypatch.setattr(launcher, "probe_ollama", lambda url: "0.17.5")
    monkeypatch.setattr(launcher, "base_environ", lambda: {
        "QA_MODE": "operational",
        "QA_DATA_DIR": str(tmp_path),
        "QA_RUNTIME_TARGETS": "[]",
        "QA_RUNTIME_ENDPOINTS": "{}",
    })
    args = argparse.Namespace(
        scaffold=False, data_dir=str(tmp_path), api_port=8000,
        chunk_target=None, chunk_overlap=None, no_ollama=False, ollama_url=None,
    )
    env = launcher.service_env(args)
    assert json.loads(env["QA_RUNTIME_TARGETS"])[0]["target_id"] == "ollama"
    assert json.loads(env["QA_RUNTIME_ENDPOINTS"]) == {"ollama": "http://127.0.0.1:11434"}


def test_a_failed_probe_names_the_url_and_the_next_step(monkeypatch, tmp_path, capsys) -> None:
    import argparse

    from scripts import run as launcher

    printed: list[str] = []
    monkeypatch.setattr(launcher, "probe_ollama", lambda url: None)
    monkeypatch.setattr(launcher, "say", lambda message="": printed.append(str(message)))
    monkeypatch.setattr(launcher, "base_environ", lambda: {
        "QA_MODE": "operational",
        "QA_DATA_DIR": str(tmp_path),
        "QA_RUNTIME_TARGETS": "[]",
        "QA_RUNTIME_ENDPOINTS": "{}",
    })
    args = argparse.Namespace(
        scaffold=False, data_dir=str(tmp_path), api_port=8000,
        chunk_target=None, chunk_overlap=None, no_ollama=False, ollama_url=None,
    )
    env = launcher.service_env(args)
    expected = "http://127.0.0.1:11434"
    assert expected in "".join(printed)
    assert "Next:" in "".join(printed)
    assert "QA_RUNTIME_TARGETS" not in env or env["QA_RUNTIME_TARGETS"] == "[]"


def test_an_explicit_config_skips_the_probe(monkeypatch, tmp_path) -> None:
    import argparse

    from scripts import run as launcher

    def must_not_probe(url):  # noqa: ANN001, ANN202
        raise AssertionError("an explicit runtime config must not be probed")

    monkeypatch.setattr(launcher, "probe_ollama", must_not_probe)
    monkeypatch.setattr(launcher, "base_environ", lambda: {
        "QA_MODE": "operational",
        "QA_DATA_DIR": str(tmp_path),
        "QA_RUNTIME_TARGETS": '[{"target_id": "remote", "kind": "ollama"}]',
        "QA_RUNTIME_ENDPOINTS": '{"remote": "http://127.0.0.1:11434"}',
    })
    args = argparse.Namespace(
        scaffold=False, data_dir=str(tmp_path), api_port=8000,
        chunk_target=None, chunk_overlap=None, no_ollama=False, ollama_url=None,
    )
    env = launcher.service_env(args)
    assert json.loads(env["QA_RUNTIME_TARGETS"])[0]["target_id"] == "remote"
