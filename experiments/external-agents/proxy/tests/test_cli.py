"""The command line's configuration checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from fivefold.agents.policy import Mode
from metering_proxy.__main__ import build_config, build_parser, main
from metering_proxy.app import ConfigError, ScriptedConfig, Upstream
from tests.conftest import SCENARIO_PATH, write_budget


def config(*argv: str, environ: dict[str, str] | None = None) -> object:
    args = build_parser().parse_args(["--run-id", "r", "--record-dir", "rec", *argv])
    return build_config(args, environ or {})


def test_a_scripted_backend_takes_its_mode_from_the_configuration() -> None:
    for name, mode in (("B0", Mode.BASELINE), ("G1", Mode.GATEWAY), ("G2", Mode.GATEWAY)):
        built = config(
            "--backend", "scripted", "--scenario", str(SCENARIO_PATH), "--configuration", name
        )
        assert isinstance(built.backend, ScriptedConfig)  # type: ignore[attr-defined]
        assert built.backend.backend.mode is mode  # type: ignore[attr-defined]


def test_a_provider_needs_a_budget_when_the_app_is_built(tmp_path: Path) -> None:
    built = config(
        "--backend",
        "provider",
        "--upstream-url",
        "https://x/v1",
        "--api-key-env",
        "K",
        environ={"K": "sk-1"},
    )
    assert isinstance(built.backend, Upstream)  # type: ignore[attr-defined]
    assert built.backend.api_key == "sk-1"  # type: ignore[attr-defined]
    assert built.budget is None  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "argv",
    [
        ["--backend", "provider", "--upstream-url", "https://x/v1"],
        ["--backend", "provider", "--upstream-url", "https://x/v1", "--api-key-env", "MISSING"],
        ["--backend", "local"],
        ["--backend", "scripted"],
        [
            "--backend",
            "scripted",
            "--scenario",
            str(SCENARIO_PATH),
            "--configuration",
            "G2",
            "--upstream-url",
            "http://x",
        ],
        ["--backend", "local", "--upstream-url", "http://x", "--configuration", "G2"],
    ],
)
def test_incomplete_or_mixed_configuration_is_refused(argv: list[str]) -> None:
    with pytest.raises(ConfigError):
        config(*argv)


def test_main_refuses_a_paid_provider_without_a_budget_before_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("K", "sk-1")
    code = main(
        [
            "--run-id",
            "r",
            "--record-dir",
            str(tmp_path),
            "--backend",
            "provider",
            "--upstream-url",
            "https://x/v1",
            "--api-key-env",
            "K",
        ]
    )
    assert code == 2
    assert "budget file" in capsys.readouterr().err


def test_a_budget_file_is_loaded(tmp_path: Path) -> None:
    built = config(
        "--backend",
        "local",
        "--upstream-url",
        "http://localhost:11434/v1",
        "--budget",
        str(write_budget(tmp_path)),
    )
    assert built.budget is not None  # type: ignore[attr-defined]
