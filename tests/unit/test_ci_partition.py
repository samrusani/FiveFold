"""Both isolated test jobs must pass for the existing required check to pass."""

import shlex
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _pytest_args(target: str) -> list[str]:
    command = subprocess.check_output(
        ["make", "--no-print-directory", "-n", "UV=uv", target], cwd=ROOT, text=True
    )
    args = shlex.split(command)
    assert args[:3] == ["uv", "run", "pytest"]
    return args[3:]


def test_partitions_are_complements_and_local_test_is_complete() -> None:
    assert _pytest_args("test") == []
    replays = _pytest_args("test-replays")
    assert replays and len(replays) == len(set(replays))
    for path in replays:
        assert path.startswith("tests/pg/test_") and (ROOT / path).is_file()
    assert _pytest_args("test-remaining") == [f"--ignore={path}" for path in replays]


def test_ci_requires_both_groups_and_keeps_all_static_checks() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    tests = jobs["tests"]
    assert tests["strategy"]["fail-fast"] is False
    assert tests["strategy"]["matrix"]["group"] == ["replays", "remaining"]
    assert tests["services"]["postgres"]["image"] == "postgres:16.15"
    assert tests["env"]["HYPOTHESIS_PROFILE"] == "ci"
    steps = {step.get("run"): step for step in tests["steps"]}
    assert "if" not in steps["make test-${{ matrix.group }}"]
    for command in ("make lint", "make typecheck", "make tla-ci"):
        assert steps[command]["if"] == "matrix.group == 'remaining'"

    gate = jobs["check"]
    assert gate["name"] == "Lint, type check and test"
    assert gate["needs"] == "tests"
    assert gate["if"] == "always()"
    assert gate["steps"][0]["run"] == 'test "${{ needs.tests.result }}" = success'
