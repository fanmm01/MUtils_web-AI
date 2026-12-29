"""Engineering scripts must be read-only and honest about what they inspect."""

from __future__ import annotations

import json
import os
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


@pytest.mark.parametrize("command", ["up", "api", "worker"])
@pytest.mark.parametrize("position", ["before", "after", "both", "absent"])
def test_launcher_debug_is_supported_on_either_side(command: str, position: str) -> None:
    from scripts.run import build_parser

    argv = [command]
    if position in {"before", "both"}:
        argv.insert(0, "--debug")
    if position in {"after", "both"}:
        argv.append("--debug")
    args = build_parser().parse_args(argv)
    assert args.command == command
    assert args.debug is (position != "absent")


@pytest.mark.parametrize("command", ["setup", "web", "migrate", "status", "doctor", "qa", "test"])
def test_launcher_rejects_global_debug_for_non_backend(command: str, capsys) -> None:
    from scripts.run import build_parser

    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(["--debug", command])
    assert caught.value.code == 2
    assert "--debug only applies to backend launches" in capsys.readouterr().err


@pytest.mark.parametrize("enabled", [False, True])
def test_launcher_trace_env_is_launch_scoped(monkeypatch, tmp_path, enabled, capsys) -> None:
    from scripts import run as launcher

    dotenv = tmp_path / ".env"
    dotenv.write_text("QA_DEBUG_TRACE=local\nQA_TRACE_LAUNCH_ID=stale\n", encoding="utf-8")
    original = dotenv.read_bytes()
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setenv("QA_DEBUG_TRACE", "local")
    monkeypatch.setenv("QA_TRACE_LAUNCH_ID", "inherited")
    monkeypatch.setenv("QA_TRACE_MAX_BYTES", "2345")
    monkeypatch.setenv("QA_DATA_DIR", "relative-data")
    args = launcher.build_parser().parse_args(
        ["api", "--scaffold", *(["--debug"] if enabled else [])]
    )
    first = launcher.service_env(args)
    second = launcher.service_env(args)
    assert first["QA_DEBUG_TRACE"] == ("local" if enabled else "off")
    assert first["QA_TRACE_LAUNCH_ID"] != second["QA_TRACE_LAUNCH_ID"]
    assert first["QA_TRACE_LAUNCH_ID"] not in {"inherited", "stale"}
    assert first["QA_TRACE_MAX_BYTES"] == "2345"
    assert launcher.service_log_dir(first) == (
        tmp_path / "relative-data" / "logs" / "launches" / first["QA_TRACE_LAUNCH_ID"]
    )
    assert dotenv.read_bytes() == original
    assert os.environ["QA_TRACE_LAUNCH_ID"] == "inherited"
    printed = capsys.readouterr().out
    assert f"mode={first['QA_DEBUG_TRACE']}" in printed
    assert first["QA_TRACE_LAUNCH_ID"] in printed
    if enabled:
        assert str(tmp_path / "relative-data" / "logs" / "traces") in printed
        assert "saves redacted prompts and raw model output" in printed


def test_launcher_does_not_pass_trace_configuration_to_web(monkeypatch) -> None:
    from scripts import run as launcher

    monkeypatch.setattr(launcher, "base_environ", lambda: {
        "QA_DEBUG_TRACE": "local", "QA_TRACE_LAUNCH_ID": "launch",
        "QA_TRACE_MAX_BYTES": "1234", "QA_TRACE_RETENTION_DAYS": "7", "PATH": "bin",
    })
    assert launcher.web_env(8765) == {"PATH": "bin", "QA_API_TARGET": "http://127.0.0.1:8765"}


@pytest.mark.parametrize("command", ["up", "api", "worker"])
def test_launcher_passes_trace_env_to_started_backends(monkeypatch, tmp_path, command) -> None:
    from types import SimpleNamespace

    from scripts import run as launcher

    spawns: list[tuple[str, dict[str, str]]] = []
    log_directories: list[Path] = []

    class FakeSupervisor:
        def __init__(self, log_dir: Path) -> None:
            self.log_dir = log_dir
            log_directories.append(log_dir)

        def spawn(self, name, cmd, cwd, env):
            spawns.append((name, dict(env)))
            return SimpleNamespace(process=SimpleNamespace(poll=lambda: None))

        def watch(self, deadline=None) -> int:
            return 0

        def terminate_all(self) -> None:
            pass

    monkeypatch.setattr(launcher, "base_environ", lambda: {})
    monkeypatch.setattr(launcher, "Supervisor", FakeSupervisor)
    monkeypatch.setattr(launcher, "require_venv", lambda: "python")
    monkeypatch.setattr(launcher, "_free_port", lambda *args: True)
    monkeypatch.setattr(launcher, "_wait_for_api", lambda *args: True)
    monkeypatch.setattr(launcher, "http_get", lambda *args: (200, {"mode": "scaffold"}))
    args = launcher.build_parser().parse_args([
        command, "--debug", "--scaffold", "--data-dir", str(tmp_path),
        *(["--no-web"] if command == "up" else []),
    ])
    assert args.func(args) == 0
    assert {name for name, _ in spawns} == ({"api", "worker"} if command == "up" else {command})
    assert len({env["QA_TRACE_LAUNCH_ID"] for _, env in spawns}) == 1
    for _, env in spawns:
        assert env["QA_DEBUG_TRACE"] == "local"
        assert log_directories == [launcher.service_log_dir(env)]


def test_ensure_submodules_skips_git_when_docloc_present(monkeypatch, tmp_path) -> None:
    from scripts import run as launcher

    manifest = tmp_path / "packages" / "docloc" / "pyproject.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("[project]\nname = 'docloc'\n", encoding="utf-8")
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(
        launcher,
        "run_command",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not run git")),
    )
    assert launcher._ensure_submodules() == 0


def test_ensure_submodules_initializes_missing_docloc_after_plain_clone(
    monkeypatch, tmp_path
) -> None:
    from scripts import run as launcher

    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(
        launcher.shutil, "which", lambda name: "/usr/bin/git" if name == "git" else None
    )
    calls: list[list[str]] = []

    def fake_run(label: str, cmd: list[str], cwd: Path = tmp_path, env=None) -> int:
        del label, cwd, env
        calls.append(cmd)
        manifest = tmp_path / "packages" / "docloc" / "pyproject.toml"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("[project]\nname = 'docloc'\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(launcher, "run_command", fake_run)
    assert launcher._ensure_submodules() == 0
    assert calls == [["/usr/bin/git", "submodule", "update", "--init", "--recursive"]]


def test_ensure_submodules_fails_cleanly_without_git_metadata(
    monkeypatch, tmp_path, capsys
) -> None:
    from scripts import run as launcher

    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    assert launcher._ensure_submodules() == 1
    assert "--recurse-submodules" in capsys.readouterr().err


def test_cmd_setup_runs_submodule_init_before_uv_sync(monkeypatch, tmp_path) -> None:
    import argparse

    from scripts import run as launcher

    order: list[str] = []
    (tmp_path / "node_modules").mkdir()
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(launcher, "_ensure_submodules", lambda: (order.append("submodule"), 0)[1])
    monkeypatch.setattr(
        launcher.shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None
    )
    monkeypatch.setattr(launcher, "require_npm", lambda: "/usr/bin/npm")
    monkeypatch.setattr(
        launcher,
        "run_command",
        lambda label, cmd, cwd=tmp_path, env=None: (order.append(label), 0)[1],
    )
    args = argparse.Namespace(force=False)
    assert launcher.cmd_setup(args) == 0
    assert order == ["submodule", "uv sync --all-packages --group dev"]
