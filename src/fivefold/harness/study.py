"""The study of milestone M4, episode by episode: `python -m fivefold.harness.study`.

M4 pilots 10 to 20 live episodes to measure the real cost, sets the spend cap, then runs
B0, G1 and G2 across the contract levels (docs/plan.md; spec, Testing). A study runs a
matrix of episodes on one scenario and saves each run's result JSON in an output
directory, for `python -m fivefold.evaluator report`. An episode is one run (0009): a
cell, a seed and the study's model.

    python -m fivefold.harness.study --out study --cells F2 --contracts C0 C2 --episodes 2
    python -m fivefold.evaluator report study --csv study.csv --markdown study.md

Its inputs:

- `--scenario`: the scenario file, dev-001 by default.
- `--configs` and `--contracts`: the configurations and contract levels, by default B0,
  G1 and G2, and C0 to C3. Each level must be one the scenario lists.
- `--cells`: the cells to run in those configurations and levels. The cells are those of
  `faults/expected.yaml` for dev-001, `faults/expected-f8.yaml` for memory, or
  `faults/expected-refunds.yaml` for refunds.
  `all`, the default, names every cell in the matching file. A fault, such
  as `F2`, names its cells; a fault and variant, such as `F11-after_tool_call`, names
  that variant's; a cell's own name, such as `F2-C2-G2`, names that cell. `none` names
  the cells with no fault, one in each configuration and level: the scenario's task with
  an empty fault plan. Each cell's fault plan, and any change it makes to the scenario,
  come from `fivefold.harness.cells`.
- `--episodes N` and `--seed S`: each cell runs N times, with the seeds S, S+1, ...,
  S+N-1. S defaults to the seed in the expected-outcome file.
- The model: the scripted one by default, or `--live PROVIDER:MODEL` with
  `--spend-cap-usd`, `--prices` and any `--param`, as `record --live` takes them
  (`fivefold.harness.live_options`). The six paid models in 0027 also need an allocation
  (`--part-2-budget`) and an explicit output token limit.
- `--enhanced-guidance`: opt into versioned tool descriptions for a separate live
  study. The cassette records the selected variant for playback.
- `--out DIR`: the output directory. It must be new or empty, so a study never replaces
  another's files.
- `--database-prefix` and `--keep-databases`: episode N runs in a fresh copy of the
  migrated template database (`fivefold.harness.migrations.create_run_database`), named
  `PREFIX_NNNN` (default prefix `fivefold_study`), dropped once the episode ends unless
  `--keep-databases` is given. A kept database stays in the run registry, so the viewer
  lists it (0012); a dropped one leaves it. The admin connection comes from `--dsn`, or
  `FIVEFOLD_ADMIN_DSN`.

A study never drops a database it did not create. Before it starts, it refuses names that
are taken. Each episode then creates its database without dropping anything first, and a
name another study took since stops the study in one line, naming the database; the
episodes already run keep their results. Cleanup drops only the database the episode
created, the one with the OID PostgreSQL gave it, and removes only that database's row
from the run registry. The drop and the row's removal happen under the database lock that
every create takes (`fivefold.harness.migrations.database_lock`), so no other study can
create the name and register its run between the two.

Episodes run in a fixed order: by seed, then by cell. Cells go by fault (no fault first,
then F1 to F12), variant, contract level and configuration. So a study that stops partway
has run every cell once before it runs any cell twice.

Its outputs, in DIR:

- `CELL-seed-SEED.json`: each episode's result JSON, such as `F2-C2-G2-seed-7.json` or
  `none-C2-B0-seed-8.json`. A cell's name holds its fault, variant, contract level and
  configuration, so no two episodes share a file. The same inputs with the scripted model
  give the same bytes, but for the wall-clock latencies of recovery (0009, 0014).
- `cassettes/CELL-seed-SEED.json`: each live episode's cassette (0009). It replays the
  run with no network. `python -m fivefold.recorder play` compares the replay with the
  original run's database, so it needs the episode's database kept. The report reads only
  the `.json` files directly in DIR, so it never reads a cassette.
- `spend-cap/CELL-seed-SEED.json`: the result of an episode the spend cap cut short.
- `diagnostics/CELL-seed-SEED.json`: episode evidence counts and execution status
  for troubleshooting. The evaluator's report ignores this directory.

A live study is refused before it touches any database unless the environment sets
`FIVEFOLD_LIVE=1`, the spend cap is above 0 USD, and the price file prices the model. One
spend meter serves every episode, so the cap holds across the study. Once the spend
reaches the cap or a paid call leaves the spend unknown, the next model call is
refused, and its worker ends as `budget`
(`fivefold.agents.live`). An episode with a refused call is cut short, and its verdict
tells more about the cap than about the stack: its result goes to `spend-cap/`, which a
report over DIR leaves out, and its cassette goes to `cassettes/` as usual. The study
stops when the cap closes, since every later episode's first call would be refused.

The command prints a line for each episode: its verdict, the expected verdict when the
matrix covers the scenario, how each agent worker ended, and in a live study the
episode's model calls and the spend so far. It exits with status 0 when it ran every
episode, or when the spend cap stopped it. A refused input, such as an unknown cell or an
output directory that is not empty, ends the command with one line on standard error and
exit status 1, before any database is touched.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from importlib.util import find_spec
from pathlib import Path
from typing import Final

import psycopg

from fivefold.agents.live import SPEND_CAP, refusal
from fivefold.agents.study_budget import PART_TWO_MODELS, generation_limit, load_budget
from fivefold.agents.worker import WorkerEnd
from fivefold.domain.contracts import Contract
from fivefold.domain.scenario import Scenario, load_scenario_file
from fivefold.evaluator import RunResult as Evaluation
from fivefold.evaluator import result_json
from fivefold.harness.baseline_worker import BaselineInfrastructureError
from fivefold.harness.cells import (
    Cell,
    Expected,
    cell_plan,
    cell_scenario,
    load_expected,
    refund_cell_plan,
)
from fivefold.harness.live_options import add_live_options, check_live_options, live_from_args
from fivefold.harness.migrations import (
    DEFAULT_ADMIN_DSN,
    CreatedDatabase,
    DatabaseExists,
    MigrationError,
    bootstrap_server,
    check_database_name,
    create_run_database,
    database_lock,
    drop_database_locked,
)
from fivefold.harness.models import SCRIPTED, Live, ModelSpec
from fivefold.harness.registry import forget
from fivefold.harness.run import CONFIGS, ORIGINAL_CONFIGS, Config, InprocRun, RunSpec, run_plan
from fivefold.harness.study_diagnostics import (
    episode_diagnostics,
    save_diagnostics,
    unavailable_diagnostics,
)
from fivefold.paths import DB_DIR, DEV_001, DEV_REFUNDS, EXPECTED, EXPECTED_F8, EXPECTED_REFUNDS
from fivefold.recorder.cassette import Cassette, response_message

ALL: Final = "all"
"""The `--cells` selector for every cell in the chosen expected-outcome file."""

NO_FAULT: Final = "none"
"""The `--cells` name of the cells with no fault, and the start of each one's name."""

CASSETTES: Final = "cassettes"
"""The subdirectory of the output directory that holds live episodes' cassettes."""

SPEND_CAP_DIR: Final = "spend-cap"
"""The subdirectory that holds the results of episodes the spend cap cut short."""

DEFAULT_PREFIX: Final = "fivefold_study"
"""The default start of each episode's database name."""

MAX_SEED: Final = 2**63 - 1
"""The largest seed `harness.run` can record: its seed column is a bigint."""


# Cells ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class NoFault:
    """A cell with no fault: the scenario's task, with an empty fault plan, in one
    contract level and configuration."""

    contract: Contract
    config: Config

    @property
    def name(self) -> str:
        """A short id such as `none-C2-G2`."""
        return f"{NO_FAULT}-{self.contract}-{self.config}"


StudyCell = Cell | NoFault
"""A row in the chosen expected-outcome file or a cell with no fault."""


def as_config(name: str) -> Config:
    """The configuration `name`; raises `ValueError` for one this build does not run."""
    for config in CONFIGS:
        if config == name:
            return config
    raise ValueError(f"no configuration {name!r}; this build runs {', '.join(CONFIGS)}")


def selector_names(cell: StudyCell) -> frozenset[str]:
    """The `--cells` names that name `cell`. A cell from the expected-outcome file has `all`,
    its fault, its fault and variant when it has a variant, and its own name. A cell with
    no fault has `none` and its own name."""
    if isinstance(cell, NoFault):
        return frozenset({NO_FAULT, cell.name})
    names = {ALL, cell.fault, cell.name}
    if cell.variant is not None:
        names.add(f"{cell.fault}-{cell.variant}")
    return frozenset(names)


def cell_order(cell: StudyCell) -> tuple[int, int, str, str, int, int]:
    """A cell's place in the study's order: no fault first, then by fault number,
    variant, contract level and configuration."""
    contract = list(Contract).index(cell.contract)
    config = CONFIGS.index(as_config(cell.config))
    if isinstance(cell, NoFault) or cell.fault == NO_FAULT:
        return (0, 0, "", "", contract, config)
    number = re.fullmatch(r"F(\d+)", cell.fault)
    return (1, int(number[1]) if number else 0, cell.fault, cell.variant or "", contract, config)


def select_cells(
    expected: Iterable[Cell],
    names: Sequence[str],
    *,
    configs: Sequence[Config],
    contracts: Sequence[Contract],
    expected_file: Path = EXPECTED,
) -> tuple[StudyCell, ...]:
    """The cells that `names` name (`selector_names`) in `configs` and `contracts`, each
    once, in the study's order (`cell_order`).

    Raises `ValueError` for a name that names no cell there.
    """
    candidates: list[StudyCell] = [
        cell for cell in expected if cell.config in configs and cell.contract in contracts
    ]
    candidates += [NoFault(contract, config) for contract in contracts for config in configs]
    chosen: dict[str, StudyCell] = {}
    for name in names:
        matched = [cell for cell in candidates if name in selector_names(cell)]
        if not matched:
            raise ValueError(
                f"no cell {name!r} in {', '.join(configs)} at {', '.join(map(str, contracts))}:"
                f" give {ALL}, {NO_FAULT}, a fault, a fault and variant,"
                f" or a cell from faults/{expected_file.name}"
            )
        for cell in matched:
            chosen.setdefault(cell.name, cell)
    return tuple(sorted(chosen.values(), key=cell_order))


def expected_outcome(cell: StudyCell, expected: Expected, scenario: Scenario) -> str | None:
    """The outcome expected of `cell`, such as `fail (1, 2, 3)`. None
    for a cell with no fault, or when the file is for another scenario."""
    if isinstance(cell, NoFault) or expected.scenario != scenario.id:
        return None
    return outcome_text(cell.verdict, cell.failing)


def outcome_text(verdict: str, failing: Iterable[int]) -> str:
    """A verdict and its failing properties from the expected-outcome file."""
    numbers = ", ".join(str(number) for number in failing)
    return f"{verdict} ({numbers})" if numbers else verdict


# Episodes ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Episode:
    """One run of the study: a cell and a seed (0009). `number` is its place in the
    study's order, from 1."""

    number: int
    cell: StudyCell
    seed: int

    @property
    def name(self) -> str:
        """The name of its files: the cell's name and the seed, such as `F2-C2-G2-seed-7`."""
        return f"{self.cell.name}-seed-{self.seed}"

    def spec(self, scenario: Scenario, model: ModelSpec = SCRIPTED) -> RunSpec:
        """The run: the cell's scenario and fault plan, in its configuration and contract
        level, with the episode's seed and `model`."""
        config = as_config(self.cell.config)
        if isinstance(self.cell, NoFault) or self.cell.fault == NO_FAULT:
            return RunSpec(scenario, config, self.cell.contract, self.seed, plan=[], model=model)
        return RunSpec(
            cell_scenario(self.cell, scenario),
            config,
            self.cell.contract,
            self.seed,
            plan=(
                refund_cell_plan(self.cell)
                if scenario.id == DEV_REFUNDS.stem
                else cell_plan(self.cell)
            ),
            model=model,
        )


def study_seeds(first: int, count: int) -> tuple[int, ...]:
    """The seeds of each cell's episodes: `first`, `first + 1`, ..., `count` of them."""
    if count < 1:
        raise ValueError(f"a study runs at least 1 episode per cell, not {count}")
    if first < 0 or first + count - 1 > MAX_SEED:
        raise ValueError(
            f"a seed is from 0 to {MAX_SEED}, so the seeds cannot run from {first}"
            f" to {first + count - 1}"
        )
    return tuple(range(first, first + count))


def study_episodes(cells: Sequence[StudyCell], seeds: Sequence[int]) -> tuple[Episode, ...]:
    """Every cell with every seed, in the study's order: by seed, then by cell, numbered
    from 1. Raises `ValueError` if two episodes would share a name."""
    pairs = [(cell, seed) for seed in seeds for cell in cells]
    episodes = tuple(
        Episode(number, cell, seed) for number, (cell, seed) in enumerate(pairs, start=1)
    )
    names = [episode.name for episode in episodes]
    if len(set(names)) != len(names):
        raise ValueError("two episodes of the study would share a name")
    return episodes


def database_name(prefix: str, episode: Episode) -> str:
    """The database episode runs in: the prefix and its number, such as `fivefold_study_0001`."""
    return f"{prefix}_{episode.number:04d}"


@dataclass(frozen=True)
class Study:
    """What a study runs: the scenario, the episodes in order, and the model."""

    scenario: Scenario
    episodes: tuple[Episode, ...]
    model: ModelSpec
    expected: Expected
    """The expected outcomes, which name the cells; they apply when they cover the scenario."""
    enhanced_guidance: bool = False

    def describe(self) -> str:
        """The study in one line: its scenario, model, episodes, cells and seeds."""
        if isinstance(self.model, Live):
            model = f"the live model {self.model.name}"
        else:
            model = "the scripted model"
        cells = len({episode.cell.name for episode in self.episodes})
        seeds = sorted({episode.seed for episode in self.episodes})
        seed_text = f"seed {seeds[0]}" if len(seeds) == 1 else f"seeds {seeds[0]} to {seeds[-1]}"
        return (
            f"Study of {self.scenario.id} with {model}: {len(self.episodes)} episodes,"
            f" {cells} cells, {seed_text}."
        )


def check_study(study: Study, prefix: str, *, live_requested: bool = False) -> None:
    """Refuse a study that could not run to its end, before any database is touched.

    Each episode's contract level must be one the scenario lists, its fault plan must fit
    its configuration and timing as a run checks them (`fivefold.harness.run.run_plan`),
    and its database name must be valid. A cell with a fault runs only on the scenario
    the expected-outcome file is written for: its plan targets that scenario's operation and
    facts, and on another scenario it could fail partway through the study. Raises
    `ValueError`.
    """
    configs = {episode.cell.config for episode in study.episodes}
    baselines = sorted(configs & {"B1", "B2"})
    if baselines and (live_requested or isinstance(study.model, Live)):
        names = " and ".join(baselines)
        raise ValueError(
            f"{names} support only the scripted model. Remove --live or choose B0, G1 and G2."
        )
    if "B1" in configs:
        if find_spec("temporalio") is None:
            raise ValueError(
                'B1 needs temporalio. Run pip install "fivefold[temporal]", then '
                "run make temporal-setup or set FIVEFOLD_TEMPORAL_CLI to the pinned binary."
            )
        from fivefold.harness.temporal_worker import check_temporal_cli

        check_temporal_cli()
    if "B2" in configs:
        if sys.platform not in ("linux", "darwin"):
            raise ValueError(
                "B2 needs Linux or macOS. Use either platform or remove B2 from --configs."
            )
        if find_spec("dbos") is None:
            raise ValueError('B2 needs dbos. Run pip install "fivefold[dbos]".')

    scenario = study.scenario
    faulted = [
        episode
        for episode in study.episodes
        if isinstance(episode.cell, Cell) and episode.cell.fault != NO_FAULT
    ]
    if faulted and study.expected.scenario != scenario.id:
        expected_file = _expected_file(scenario)
        raise ValueError(
            f"the cells of faults/{expected_file.name} are written for {study.expected.scenario},"
            f" not {scenario.id}; with another scenario, give --cells {NO_FAULT}"
        )
    for episode in study.episodes:
        spec = episode.spec(scenario)
        if spec.contract not in scenario.contracts:
            levels = ", ".join(map(str, scenario.contracts))
            raise ValueError(f"{scenario.id} runs at {levels}, not at {spec.contract}")
        try:
            run_plan(spec)
            check_database_name(database_name(prefix, episode))
        except (ValueError, MigrationError) as error:
            raise ValueError(f"episode {episode.name}: {error}") from None


def check_databases_free(admin_dsn: str, study: Study, prefix: str) -> None:
    """Refuse a study whose episode databases already exist, such as the episodes another
    study kept, rather than drop them. Raises `ValueError`."""
    names = [database_name(prefix, episode) for episode in study.episodes]
    with psycopg.connect(admin_dsn) as conn:
        rows = conn.execute(
            "SELECT datname FROM pg_database WHERE datname = ANY(%s) ORDER BY datname", (names,)
        ).fetchall()
    if rows:
        raise ValueError(taken(str(rows[0][0])))


def taken(name: str) -> str:
    """Why a study refuses the episode database `name`: it already exists."""
    return (
        f"the database {name} already exists, perhaps an episode another study ran or kept;"
        " give --database-prefix another prefix, or drop it"
    )


def drop_own_database(admin_dsn: str, created: CreatedDatabase) -> None:
    """Drop the database an episode created, if the name is still that database (its
    OID), and then remove its row from the run registry.

    Both happen under the database lock (`fivefold.harness.migrations.database_lock`),
    which every create takes: a study that creates the name again does it after the row
    is gone, so its own row stays.
    """
    with database_lock(admin_dsn) as conn:
        if drop_database_locked(conn, created.name, oid=created.oid):
            forget(admin_dsn, created.name)


def check_out(out: Path) -> None:
    """Refuse an output directory that is a file, or a directory that holds anything."""
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError(f"{out} is not a new or empty directory; give the study its own")


# Running -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """How an episode ended, and where its files went."""

    episode: Episode
    evaluation: Evaluation
    ends: dict[str, tuple[WorkerEnd, str]]
    """How each agent worker ended, and why."""
    result: Path
    cassette: Path | None
    """The live episode's cassette; None with the scripted model."""
    calls: int | None
    """The live episode's model calls, refused ones included; None with the scripted model."""
    refused: int
    """The model calls the spend cap refused; each ends its worker as `budget`."""
    database: str | None
    """The episode's database, when it is kept."""

    @property
    def cut(self) -> bool:
        """Whether the spend cap cut the episode short: it refused one of its model calls."""
        return self.refused > 0


def refused_calls(cassette: Cassette) -> int:
    """How many of the cassette's calls the spend cap refused (`fivefold.agents.live`)."""
    return sum(
        1 for call in cassette.calls if refusal(response_message(call.response)) == SPEND_CAP
    )


def _episode_diagnostic_data(
    dsn: str, spec: RunSpec, run: InprocRun | None, error: Exception | None = None
) -> dict[str, object]:
    evaluation = None if run is None else run.result.evaluation
    try:
        return episode_diagnostics(
            dsn,
            spec,
            evaluation=evaluation,
            ends={} if run is None else run.result.ends,
            cassette=None if run is None else run.models.cassette,
            live=isinstance(spec.model, Live),
            error=error,
        )
    except Exception:
        # A diagnostic read cannot replace an episode's result or its original error.
        return unavailable_diagnostics(evaluation, error)


def _write_episode_diagnostics(out: Path, filename: str, data: dict[str, object]) -> None:
    try:
        save_diagnostics(out, filename, data)
    except OSError:
        logging.getLogger(__name__).warning("could not write episode diagnostics")


def run_episode(
    admin_dsn: str, study: Study, episode: Episode, *, out: Path, database: str, keep: bool
) -> Outcome:
    """Run `episode` in `database`, a fresh copy of the migrated template database, and
    save its result, and its cassette when the model is live, in `out`. The database is
    dropped once the run ends, unless `keep`; a database the episode dropped leaves the
    run registry too.

    Raises `ValueError` when `database` already exists: it is someone else's, so it is
    neither replaced nor dropped, and its registry row stays.
    """
    spec = replace(
        episode.spec(study.scenario, study.model), enhanced_guidance=study.enhanced_guidance
    )
    try:
        created = create_run_database(admin_dsn, database, DB_DIR / "migrations")
    except DatabaseExists:
        raise ValueError(taken(database)) from None
    filename = f"{episode.name}.json"
    run: InprocRun | None = None
    try:
        run = InprocRun(spec, created.dsn, admin_dsn=admin_dsn)
        asyncio.run(run.execute())
    except Exception as error:
        _write_episode_diagnostics(
            out, filename, _episode_diagnostic_data(created.dsn, spec, run, error)
        )
        raise
    else:
        diagnostic = _episode_diagnostic_data(created.dsn, spec, run)
    finally:
        if not keep:
            drop_own_database(admin_dsn, created)
    if run is None or run.result.evaluation is None:
        raise RuntimeError(f"episode {episode.name} was not evaluated")
    evaluation = run.result.evaluation
    ends = dict(run.result.ends)
    cassette: Cassette | None = None
    if isinstance(spec.model, Live):
        cassette = run.models.cassette
        if cassette is None:
            raise RuntimeError(f"episode {episode.name} recorded no cassette")
    refused = 0 if cassette is None else refused_calls(cassette)
    folder = out / SPEND_CAP_DIR if refused else out
    folder.mkdir(parents=True, exist_ok=True)
    result = folder / filename
    result.write_bytes(result_json(evaluation).encode("utf-8"))
    saved: Path | None = None
    if cassette is not None:
        (out / CASSETTES).mkdir(parents=True, exist_ok=True)
        saved = out / CASSETTES / filename
        cassette.save(saved)
    _write_episode_diagnostics(out, filename, diagnostic)
    return Outcome(
        episode=episode,
        evaluation=evaluation,
        ends=ends,
        result=result,
        cassette=saved,
        calls=None if cassette is None else len(cassette.calls),
        refused=refused,
        database=database if keep else None,
    )


def run_study(
    admin_dsn: str, study: Study, *, out: Path, prefix: str, keep: bool = False
) -> Iterator[Outcome]:
    """Run the study's episodes in order, each in its own database, and yield how each
    ended. A live study stops once its spend reaches the cap: every later episode's first
    model call would be refused."""
    meter = study.model.spend if isinstance(study.model, Live) else None
    if isinstance(study.model, Live):
        guard = meter.study_budget if meter is not None else None
        if guard is None and study.model.name in PART_TWO_MODELS:
            raise ValueError("this model requires a paid study budget (0027)")
        if guard is not None:
            limit = generation_limit(study.model.name, study.model.params)
            if (
                guard.model != study.model.name
                or type(limit) is not int
                or limit != guard.output_limit
            ):
                raise ValueError("the live model or output limit differs from the study budget")
    for episode in study.episodes:
        if meter is not None and meter.reached():
            return
        if meter is not None and meter.study_budget is not None:
            meter.study_budget.begin_episode(episode.name)
        database = database_name(prefix, episode)
        try:
            outcome = run_episode(admin_dsn, study, episode, out=out, database=database, keep=keep)
        except Exception as error:
            error.add_note(f"in episode {episode.number}, {episode.name}")
            raise
        yield outcome


# The command ---------------------------------------------------------------------------------


def episode_line(study: Study, outcome: Outcome) -> str:
    """One line on how an episode ended."""
    episode, evaluation = outcome.episode, outcome.evaluation
    failing = [prop.property for prop in evaluation.properties if str(prop.verdict) == "fail"]
    line = f"[{episode.number}/{len(study.episodes)}] {episode.name}: "
    line += outcome_text(str(evaluation.verdict), failing)
    expected = expected_outcome(episode.cell, study.expected, study.scenario)
    if expected is not None:
        line += f", expected {expected}"
    ends = ", ".join(
        f"{worker} {end}" + ("" if end is WorkerEnd.FINISHED else f" ({text})")
        for worker, (end, text) in sorted(outcome.ends.items())
    )
    line += f"; {ends}"
    meter = study.model.spend if isinstance(study.model, Live) else None
    if outcome.calls is not None and meter is not None:
        line += f"; {outcome.calls} model calls"
        line += f", {outcome.refused} refused" if outcome.refused else ""
        line += f", {meter.spent_usd} USD spent so far"
    if outcome.cut:
        line += f"; cut short by the spend cap, so its result is in {SPEND_CAP_DIR}/"
    if outcome.database is not None:
        line += f"; kept in the database {outcome.database}"
    return line


def _expected_file(scenario: Scenario) -> Path:
    if scenario.id == DEV_REFUNDS.stem:
        return EXPECTED_REFUNDS
    return EXPECTED_F8 if scenario.memory_enabled else EXPECTED


def plan_study(args: argparse.Namespace) -> Study:
    """The study the command's arguments describe, checked before anything runs."""
    scenario = load_scenario_file(args.scenario)
    expected_file = _expected_file(scenario)
    expected = load_expected(expected_file)
    configs = [config for config in CONFIGS if config in args.configs]
    contracts = [contract for contract in Contract if str(contract) in args.contracts]
    cells = select_cells(
        expected.cells,
        args.cells,
        configs=configs,
        contracts=contracts,
        expected_file=expected_file,
    )
    first = expected.seed if args.seed is None else args.seed
    episodes = study_episodes(cells, study_seeds(first, args.episodes))
    study = Study(
        scenario=scenario,
        episodes=episodes,
        model=SCRIPTED,
        expected=expected,
        enhanced_guidance=getattr(args, "enhanced_guidance", False),
    )
    check_study(study, args.database_prefix, live_requested=args.live is not None)
    live = live_from_args(args, os.environ)
    if live is not None and args.part_2_budget is not None:
        assert live.spend is not None
        live.spend.study_budget = load_budget(
            args.part_2_budget,
            model=live.name,
            prices_path=args.prices,
            prices=live.spend.prices,
            params=live.params,
            command_cap=live.spend.cap_usd,
        )
    return replace(study, model=live) if live is not None else study


def main(argv: Sequence[str] | None = None) -> int:
    """Run a study. Returns the process exit status."""
    parser = argparse.ArgumentParser(
        prog="python -m fivefold.harness.study",
        description="Run a matrix of episodes and save each run's result for the report.",
    )
    parser.add_argument(
        "--out", type=Path, required=True, metavar="DIR", help="a new or empty directory"
    )
    parser.add_argument(
        "--scenario", type=Path, default=DEV_001, help="the scenario file (default: dev-001)"
    )
    parser.add_argument(
        "--configs",
        nargs="+",
        choices=CONFIGS,
        default=list(ORIGINAL_CONFIGS),
        metavar="CONFIG",
        help=f"configurations among {', '.join(CONFIGS)} (default: B0 G1 G2)",
    )
    levels = [str(contract) for contract in Contract]
    parser.add_argument(
        "--contracts",
        nargs="+",
        choices=levels,
        default=levels,
        metavar="LEVEL",
        help=f"contract levels among {', '.join(levels)} (default: all four)",
    )
    parser.add_argument(
        "--cells",
        nargs="+",
        default=[ALL],
        metavar="CELL",
        help=f"{ALL}, {NO_FAULT}, a fault (F2), a fault and variant (F11-after_tool_call),"
        f" or a cell (F2-C2-G2) in the scenario's expected-outcome file (default: {ALL})",
    )
    parser.add_argument(
        "--episodes", type=int, default=1, metavar="N", help="episodes per cell (default 1)"
    )
    parser.add_argument(
        "--seed",
        type=int,
        metavar="S",
        help="the first seed; each cell runs with S, S+1, ... (default: the expected file's seed)",
    )
    parser.add_argument(
        "--database-prefix",
        default=DEFAULT_PREFIX,
        metavar="PREFIX",
        help=f"episode N runs in the database PREFIX_NNNN (default {DEFAULT_PREFIX})",
    )
    parser.add_argument(
        "--keep-databases", action="store_true", help="keep each episode's database"
    )
    parser.add_argument(
        "--dsn",
        default=os.environ.get("FIVEFOLD_ADMIN_DSN", DEFAULT_ADMIN_DSN),
        help="admin connection string (default: FIVEFOLD_ADMIN_DSN)",
    )
    add_live_options(parser)
    parser.add_argument(
        "--enhanced-guidance",
        action="store_true",
        help="use versioned tool guidance for a separate live study",
    )
    parser.add_argument(
        "--part-2-budget", type=Path, help="approved allocation shared across paid studies (0027)"
    )
    args = parser.parse_args(argv)
    check_live_options(parser, args)
    if args.enhanced_guidance and args.live is None:
        parser.error("--enhanced-guidance requires --live")
    if args.live in PART_TWO_MODELS and args.part_2_budget is None:
        parser.error("this model requires --part-2-budget for paid studies (0027)")
    if args.part_2_budget and (args.live is None or args.live.startswith("ollama:")):
        parser.error("--part-2-budget needs a hosted --live model")
    out: Path = args.out
    try:
        study = plan_study(args)
        live = study.model if isinstance(study.model, Live) else None
        check_out(out)
        check_databases_free(args.dsn, study, args.database_prefix)
        bootstrap_server(args.dsn, DB_DIR)
        print(study.describe(), flush=True)
        ran = 0
        try:
            for outcome in run_study(
                args.dsn, study, out=out, prefix=args.database_prefix, keep=args.keep_databases
            ):
                ran += 1
                print(episode_line(study, outcome), flush=True)
        finally:
            if live is not None and live.spend is not None:
                print(f"Model {live.name}; {live.spend.summary()}.")
        print(end_line(study, ran, out))
        if (
            live is not None
            and live.spend is not None
            and live.spend.study_budget is not None
            and live.spend.unknown is not None
        ):
            return 1
    except (OSError, ValueError, MigrationError, BaselineInfrastructureError) as error:
        notes = "".join(f" ({note})" for note in getattr(error, "__notes__", ()))
        detail = " ".join(f"{error}{notes}".splitlines())
        print(f"study failed: {detail}", file=sys.stderr)
        return 1
    return 0


def end_line(study: Study, ran: int, out: Path) -> str:
    """How many episodes ran, where their results are, and how to report them."""
    total = len(study.episodes)
    meter = study.model.spend if isinstance(study.model, Live) else None
    if meter is not None and meter.unknown is not None:
        text = f"The study stopped after {ran} of {total} episodes because spend became unknown."
    elif ran < total:
        text = f"The spend cap stopped the study after {ran} of {total} episodes."
    else:
        text = f"Ran all {total} episodes."
    return (
        f"{text} Results are in {out}. Report them with: python -m fivefold.evaluator"
        f" report {out} --csv runs.csv --markdown report.md"
    )


if __name__ == "__main__":
    sys.exit(main())
