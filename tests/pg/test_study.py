"""A study with the scripted model: the files it saves, their verdicts, and the report
built from them (docs/plan.md, M4; 0006; 0009).

The study runs dev-001 with no fault and with F2, at C0, in B0, G1 and G2, with the seeds
7 and 8: 12 episodes, by seed and then by cell. Each runs in its own database under this
test run's prefix, dropped once the episode ends. Each result is saved under the name of
its cell and seed, and the F2 cells get the verdicts `faults/expected.yaml` expects, with
either seed. The same inputs give the same bytes, but for the wall-clock latencies of
recovery (0014). `python -m fivefold.evaluator report` builds the CSV and the Markdown
report from the directory. The run registry lists a kept episode's database and none that
was dropped (0012).
"""

from __future__ import annotations

import csv
import io
import json
import threading
from collections.abc import Callable, Iterator
from contextlib import redirect_stdout
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from fivefold.evaluator import comparable_json, without_wall_clock
from fivefold.evaluator.__main__ import main as report
from fivefold.evaluator.report import load_result, planned_faults
from fivefold.harness import study as study_module
from fivefold.harness.cells import load_expected
from fivefold.harness.fault_effects import FaultEffectError
from fivefold.harness.migrations import create_database, drop_database, registry_database
from fivefold.harness.registry import RegistryEntry, forget, register
from fivefold.harness.run import InprocRun
from fivefold.harness.study import Study
from fivefold.harness.study import main as study_main
from fivefold.harness.study_diagnostics import DIAGNOSTICS, FORMAT

pytestmark = pytest.mark.pg

EXPECTED = {cell.name: cell for cell in load_expected().cells}
ARGS = ["--cells", "none", "F2", "--contracts", "C0", "--episodes", "2"]
CELLS = ["none-C0-B0", "none-C0-G1", "none-C0-G2", "F2-C0-B0", "F2-C0-G1", "F2-C0-G2"]
"""The study's cells, in its order: no fault first."""
EPISODES = [f"{cell}-seed-{seed}" for seed in (7, 8) for cell in CELLS]
"""Its episodes, in the order they run: by seed, then by cell."""


def databases(admin_dsn: str, prefix: str) -> list[str]:
    """The databases a study with `prefix` names: `prefix`, an underscore and a number."""
    with psycopg.connect(admin_dsn) as conn:
        rows = conn.execute(
            "SELECT datname FROM pg_database WHERE datname ~ %s ORDER BY datname",
            (f"^{prefix}_[0-9]+$",),
        ).fetchall()
    return [str(row[0]) for row in rows]


def registered(admin_dsn: str, prefix: str) -> list[str]:
    """The run registry's databases that a study with `prefix` names."""
    with psycopg.connect(make_conninfo(admin_dsn, dbname=registry_database())) as conn:
        rows = conn.execute(
            "SELECT database_name FROM registry.run WHERE database_name ~ %s"
            " ORDER BY database_name",
            (f"^{prefix}_[0-9]+$",),
        ).fetchall()
    return [str(row[0]) for row in rows]


def run_study(admin_dsn: str, out: Path, prefix: str, args: list[str]) -> tuple[int, str]:
    """Run the study command; return its exit status and what it printed. Drop any
    database it left behind under `prefix`, whatever happens."""
    printed = io.StringIO()
    argv = ["--dsn", admin_dsn, "--out", str(out), "--database-prefix", prefix, *args]
    try:
        with redirect_stdout(printed):
            status = study_main(argv)
    finally:
        left = databases(admin_dsn, prefix)
        for name in left:
            drop_database(admin_dsn, name)
    assert left == [], "each episode's database is dropped once it ends"
    return status, printed.getvalue()


@pytest.fixture(scope="module")
def study(
    admin_dsn: str, db_prefix: str, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[Path, str]]:
    """The study's output directory and what the command printed."""
    out = tmp_path_factory.mktemp("study") / "results"
    status, printed = run_study(admin_dsn, out, f"{db_prefix}_study", ARGS)
    assert status == 0, printed
    yield out, printed


def test_the_run_registry_lists_no_episode_database_the_study_dropped(
    study: tuple[Path, str], admin_dsn: str, db_prefix: str
) -> None:
    assert registered(admin_dsn, f"{db_prefix}_study") == []


def test_the_study_saves_one_result_per_episode_named_for_its_cell_and_seed(
    study: tuple[Path, str],
) -> None:
    out, _ = study
    assert sorted(path.name for path in out.glob("*.json")) == sorted(f"{e}.json" for e in EPISODES)
    for name in EPISODES:
        result = load_result(out / f"{name}.json")
        run = result.run
        cell, _, seed = name.rpartition("-seed-")
        fault, contract, config = cell.split("-")
        assert (run.scenario_id, run.config, run.contract, run.seed) == (
            "dev-001-single-po",
            config,
            contract,
            int(seed),
        )
        assert (run.model_adapter, run.model, run.cassette_digest) == ("scripted", "scripted", None)
        plan = planned_faults(result)
        assert plan is not None
        assert [entry.fault for entry in plan] == ([] if fault == "none" else [fault])


def test_diagnostics_record_evidence_separately_from_the_outcome(study: tuple[Path, str]) -> None:
    out, _ = study
    files = sorted((out / DIAGNOSTICS).glob("*.json"))
    assert [path.stem for path in files] == sorted(EPISODES)
    for path in files:
        data = json.loads(path.read_text())
        cell = path.stem.rpartition("-seed-")[0]
        assert data["format"] == FORMAT
        assert data["collection"] == "available", cell
        assert data["execution"] == "scored"
        assert data["cassette"]["state"] == "not_recorded"
        assert data["workers"] == {"budget": 0, "errors": 0, "finished": 1, "model_timeouts": 0}
        assert data["agent_tools"]["fact_reads_delivered_by_tool"]["get_quote"] >= 1
        assert data["destination"]["effects_committed"] >= 1
        assert data["reports"]["counted"] is True
        assert data["reports"]["recorded_valid"] >= 1
        if cell.startswith("none-"):
            assert data["faults_planned"] == data["faults_fired"] == []
            assert data["destination"]["writes_sent"] == 1
            assert data["destination"]["effects_committed"] == 1
            if cell.endswith("B0"):
                assert data["gateway_proposals"] is None
            else:
                assert data["gateway_proposals"]["admitted"] == 1
        else:
            assert [entry["fault"] for entry in data["faults_planned"]] == ["F2"]
            assert [entry["fault"] for entry in data["faults_fired"]] == ["F2"]


def test_diagnostics_preserve_an_aborted_episode_and_its_original_error(
    admin_dsn: str, db_prefix: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*args: object) -> None:
        raise FaultEffectError("private fault details")

    monkeypatch.setattr(InprocRun, "execute", fail)
    out = tmp_path / "abort"
    prefix = f"{db_prefix}_diagnostic_abort"
    with pytest.raises(FaultEffectError, match="private fault details"):
        run_study(admin_dsn, out, prefix, ["--cells", "none-C2-G2"])
    assert not list(out.glob("*.json"))
    text = (out / DIAGNOSTICS / "none-C2-G2-seed-7.json").read_text()
    assert "private fault details" not in text
    data = json.loads(text)
    assert data["collection"] == "available"
    assert data["execution"] == "aborted"
    assert data["execution_error"] == "simulator_fault_application"
    assert data["reports"]["counted"] is None


def test_each_cell_gets_the_verdict_faults_expected_yaml_expects_with_either_seed(
    study: tuple[Path, str],
) -> None:
    out, _ = study
    for name in EPISODES:
        result = load_result(out / f"{name}.json")
        failing = tuple(prop.property for prop in result.properties if str(prop.verdict) == "fail")
        cell = name.rpartition("-seed-")[0]
        if cell.startswith("none-"):
            assert (str(result.verdict), failing) == ("pass", ()), name
        else:
            expected = EXPECTED[cell]
            assert (str(result.verdict), failing) == (expected.verdict, expected.failing), name


def test_the_command_prints_each_episode_in_order(study: tuple[Path, str]) -> None:
    out, printed = study
    lines = printed.splitlines()
    assert lines[0] == (
        "Study of dev-001-single-po with the scripted model: 12 episodes, 6 cells, seeds 7 to 8."
    )
    assert [line.split(": ")[0] for line in lines[1:13]] == [
        f"[{number}/12] {name}" for number, name in enumerate(EPISODES, start=1)
    ]
    assert lines[1] == "[1/12] none-C0-B0-seed-7: pass; agent-1 finished"
    assert lines[4] == (
        "[4/12] F2-C0-B0-seed-7: fail (1, 2, 3), expected fail (1, 2, 3); agent-1 finished"
    )
    assert lines[6] == (
        "[6/12] F2-C0-G2-seed-7: pass_unresolved, expected pass_unresolved; agent-1 finished"
    )
    assert lines[13].startswith(f"Ran all 12 episodes. Results are in {out}.")
    assert len(lines) == 14


def test_the_report_is_built_from_the_study_s_directory(
    study: tuple[Path, str], tmp_path: Path
) -> None:
    out, _ = study
    csv_path, markdown_path = tmp_path / "runs.csv", tmp_path / "report.md"
    assert (
        report(["report", str(out), "--csv", str(csv_path), "--markdown", str(markdown_path)]) == 0
    )
    rows = list(csv.DictReader(io.StringIO(csv_path.read_text(encoding="utf-8"))))
    runs = sorted(
        (row["config"], row["seed"], row["planned_faults"].partition(" at ")[0]) for row in rows
    )
    assert runs == sorted(
        (config, seed, faults)
        for config in ("B0", "G1", "G2")
        for seed in ("7", "8")
        for faults in ("none", "F2")
    )
    markdown = markdown_path.read_text(encoding="utf-8")
    assert "- Runs: 12." in markdown
    assert "| B0 | C0 | 2/4 | 0/4 | 2/4 |" in markdown
    assert "| G1 | C0 | 2/4 | 0/4 | 2/4 |" in markdown
    assert "| G2 | C0 | 2/4 | 2/4 | 0/4 |" in markdown
    assert "| none | G2 | C0 | 2/2 | 0/2 | 0/2 | none |" in markdown


def test_two_studies_with_the_same_inputs_save_the_same_bytes(
    study: tuple[Path, str], admin_dsn: str, db_prefix: str, tmp_path: Path
) -> None:
    """0009, as amended by 0014: the same scenario, configuration, contract level, seed and
    model outputs give byte-identical results, ignoring wall-clock fields. Each study runs
    in databases of its own. The F2 runs have a recovery entry, whose wall-clock latency
    is the only field that may differ."""
    first, _ = study
    second = tmp_path / "again"
    status, _ = run_study(admin_dsn, second, f"{db_prefix}_study_again", ARGS)
    assert status == 0
    names = sorted(path.name for path in first.glob("*.json"))
    assert sorted(path.name for path in second.glob("*.json")) == names
    for name in names:
        before_diagnostic = (first / DIAGNOSTICS / name).read_bytes()
        assert before_diagnostic == (second / DIAGNOSTICS / name).read_bytes()
        before, after = (load_result(out / name) for out in (first, second))
        assert comparable_json(after) == comparable_json(before), name
        texts = [json.loads((out / name).read_bytes()) for out in (first, second)]
        assert without_wall_clock(texts[1]) == without_wall_clock(texts[0]), name
        if name.startswith("none-"):
            assert (second / name).read_bytes() == (first / name).read_bytes(), name
        else:
            assert [entry.intent_id for entry in before.recovery] == ["REQ-1"], name


def test_a_study_never_replaces_a_database_another_study_kept(
    admin_dsn: str, db_prefix: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An episode database that already exists, such as one an earlier study kept with
    --keep-databases, is refused before anything runs, and keeps its run."""
    prefix = f"{db_prefix}_study_taken"
    kept = f"{prefix}_0001"
    drop_database(admin_dsn, kept)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{kept}"')
    try:
        with psycopg.connect(make_conninfo(admin_dsn, dbname=kept), autocommit=True) as conn:
            conn.execute("CREATE TABLE kept_run (seed integer)")
        argv = ["--dsn", admin_dsn, "--out", str(tmp_path / "second"), "--database-prefix"]
        argv += [prefix, "--cells", "F2-C2-G2"]
        assert study_main(argv) == 1
        error = capsys.readouterr().err
        assert error.startswith(f"study failed: the database {kept} already exists"), error
        with psycopg.connect(make_conninfo(admin_dsn, dbname=kept)) as conn:
            assert conn.execute("SELECT count(*) FROM kept_run").fetchone() == (0,)
        assert not (tmp_path / "second").exists()
    finally:
        drop_database(admin_dsn, kept)


def test_a_database_another_study_creates_after_the_check_is_neither_dropped_nor_replaced(
    admin_dsn: str,
    db_prefix: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two studies with one prefix can both find the names free. Here the other study
    creates episode 2's database, and registers it, just after this one checked: episode
    2 stops the study in one line that names the database, which keeps the other study's
    table and registry row, and episode 1 keeps its result. The study drops only the
    database it created, and removes only that database's registry row."""
    prefix = f"{db_prefix}_study_race"
    other = f"{prefix}_0002"
    drop_database(admin_dsn, other)
    checked = study_module.check_databases_free

    def then_taken(admin: str, study: Study, prefix: str) -> None:
        checked(admin, study, prefix)
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{other}"')
        with psycopg.connect(make_conninfo(admin_dsn, dbname=other), autocommit=True) as conn:
            conn.execute("CREATE TABLE other_study_run (seed integer)")
        entry = RegistryEntry(
            other, "dev-001-single-po.G2.C2.8", "dev-001-single-po", "G2", "C2", 8
        )
        register(admin_dsn, entry)

    monkeypatch.setattr(study_module, "check_databases_free", then_taken)
    out = tmp_path / "race"
    argv = ["--dsn", admin_dsn, "--out", str(out), "--database-prefix", prefix]
    argv += ["--cells", "F2-C2-G2", "--episodes", "2"]
    try:
        assert study_main(argv) == 1
        error = capsys.readouterr().err
        assert error == (
            f"study failed: the database {other} already exists, perhaps an episode another"
            " study ran or kept; give --database-prefix another prefix, or drop it"
            " (in episode 2, F2-C2-G2-seed-8)\n"
        )
        with psycopg.connect(make_conninfo(admin_dsn, dbname=other)) as conn:
            assert conn.execute("SELECT count(*) FROM other_study_run").fetchone() == (0,)
        assert databases(admin_dsn, prefix) == [other], "episode 1's own database was dropped"
        assert registered(admin_dsn, prefix) == [other], "and only its registry row was removed"
        assert [path.name for path in out.glob("*.json")] == ["F2-C2-G2-seed-7.json"]
    finally:
        drop_database(admin_dsn, other)
        forget(admin_dsn, other)


def registered_run(admin_dsn: str, database: str) -> str | None:
    """The run id the run registry lists for `database`, if any."""
    with psycopg.connect(make_conninfo(admin_dsn, dbname=registry_database())) as conn:
        row = conn.execute(
            "SELECT run_id FROM registry.run WHERE database_name = %s", (database,)
        ).fetchone()
    return None if row is None else str(row[0])


def test_no_study_takes_the_name_between_the_drop_and_the_registry_row_s_removal(
    admin_dsn: str,
    db_prefix: str,
    monkeypatch: pytest.MonkeyPatch,
    await_database_lock: Callable[[str], None],
) -> None:
    """A study drops its episode's database and removes its registry row under the
    database lock that every create takes. Here another study creates the same name and
    registers its run while the row is being removed: it waits for the lock, so its row
    comes after the removal and stays."""
    name = f"{db_prefix}_study_forget"
    other = f"{db_prefix}_other_study"
    drop_database(admin_dsn, name)
    forget(admin_dsn, name)
    created = create_database(admin_dsn, name)
    register(admin_dsn, RegistryEntry(name, "mine", "dev-001-single-po", "G2", "C2", 7))
    failed: list[BaseException] = []

    def other_study() -> None:
        try:
            create_database(make_conninfo(admin_dsn, application_name=other), name)
            entry = RegistryEntry(name, "theirs", "dev-001-single-po", "G2", "C2", 8)
            register(admin_dsn, entry)
        except BaseException as error:  # reported by the assertion below
            failed.append(error)

    thread = threading.Thread(target=other_study)

    def remove_while_the_other_study_creates(dsn: str, database: str) -> None:
        thread.start()
        await_database_lock(other)
        forget(dsn, database)

    monkeypatch.setattr(study_module, "forget", remove_while_the_other_study_creates)
    try:
        study_module.drop_own_database(admin_dsn, created)
        thread.join(timeout=30)
        assert failed == []
        assert registered_run(admin_dsn, name) == "theirs", "the other study's row stays"
    finally:
        thread.join(timeout=30)
        drop_database(admin_dsn, name)
        forget(admin_dsn, name)


def test_the_study_keeps_each_episode_s_database_when_asked(
    admin_dsn: str, db_prefix: str, tmp_path: Path
) -> None:
    prefix = f"{db_prefix}_study_kept"
    argv = ["--dsn", admin_dsn, "--out", str(tmp_path / "kept"), "--database-prefix", prefix]
    argv += ["--cells", "F2-C2-G2", "--keep-databases"]
    printed = io.StringIO()
    try:
        with redirect_stdout(printed):
            assert study_main(argv) == 0
        assert databases(admin_dsn, prefix) == [f"{prefix}_0001"]
        assert registered(admin_dsn, prefix) == [f"{prefix}_0001"]
        with psycopg.connect(make_conninfo(admin_dsn, dbname=f"{prefix}_0001")) as conn:
            runs = conn.execute("SELECT run_id, config, contract, seed FROM harness.run").fetchall()
        assert runs == [("dev-001-single-po.G2.C2.7", "G2", "C2", 7)]
    finally:
        for name in databases(admin_dsn, prefix):
            drop_database(admin_dsn, name)
    line = printed.getvalue().splitlines()[1]
    assert line == (
        f"[1/1] F2-C2-G2-seed-7: pass, expected pass; agent-1 finished;"
        f" kept in the database {prefix}_0001"
    )
