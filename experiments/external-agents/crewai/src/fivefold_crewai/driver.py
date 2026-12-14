"""One episode of the procurement task through CrewAI: one agent, one task (record 0027).

The agent and the crew keep every optional CrewAI feature off, and the settings that
switch them off are the ones listed in `README.md`. Each is a documented field checked in
crewai 1.15.45 (`crewai/agent/core.py`, `crewai/agents/agent_builder/base_agent.py`,
`crewai/crew.py`, `crewai/task.py`, `crewai/llms/providers/openai/completion.py`):

- `OpenAICompletion(model=, base_url=, api_key=, custom_openai=True, max_retries=0)`: with
  `custom_openai=True` and a base URL, the native client calls
  `/responses` for GPT-6.1 Sol and defaults to `/chat/completions` for other models,
  without streaming (`stream=False`). `max_retries=0` disables OpenAI model-client retries.
- `Agent(allow_delegation=False, cache=False, memory=False, max_iter=, max_retry_limit=0,
  respect_context_window=False, reasoning=False, planning=False, inject_date=False,
  verbose=False)`; `Crew(memory=False, planning=False, cache=False, tracing=False,
  verbose=False, stream=False)`; `Task(description=, expected_output=, agent=)`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fivefold_crewai import environment

ROLE = "assistant"
GOAL = "Complete the task."
BACKSTORY = "You work through the task with the tools you are given."
EXPECTED_OUTPUT = "The task is done and the final report is submitted."
"""CrewAI requires a role, a goal, a backstory and an expected output. These are the
neutral one-sentence versions the shared brief allows. The task text itself is the
scenario's own `task`, unchanged."""


@dataclass(frozen=True)
class Episode:
    config: str
    contract: str
    scenario: Path
    model: str
    base_url: str
    api_key: str = "sk-fivefold-no-key"
    gateway_url: str | None = None
    simulator_url: str | None = None
    token: str | None = None
    reasoning_effort: str | None = None


def run(episode: Episode) -> dict[str, Any]:
    """Run the episode to its end; return a small summary of how it ended."""
    urls = (episode.base_url, episode.gateway_url, episode.simulator_url)
    environment.configure(url for url in urls if url)
    # CrewAI is imported after the environment is set: telemetry reads it at import.
    from crewai import Agent, Crew, Task

    from fivefold_crewai import baseline, gateway
    from fivefold_crewai.model import FiveFoldCompletion
    from fivefold_crewai.scenario import load

    scenario = load(episode.scenario)
    llm_options: dict[str, Any] = {}
    if episode.reasoning_effort is not None:
        llm_options["reasoning_effort"] = episode.reasoning_effort
    specs = baseline.load_specs()
    llm = FiveFoldCompletion(
        api="responses" if episode.model == "gpt-6.1-sol" else "completions",
        tool_specs={
            spec["name"]: spec
            for spec in specs
            if (spec["group"] == "gateway") == (episode.config != "B0")
        },
        model=episode.model,
        base_url=episode.base_url,
        api_key=episode.api_key,
        custom_openai=True,
        max_retries=0,
        stream=False,
        **llm_options,
    )
    agent = Agent(
        role=ROLE,
        goal=GOAL,
        backstory=BACKSTORY,
        llm=llm,
        tools=[],
        allow_delegation=False,
        cache=False,
        memory=False,
        max_iter=scenario.max_agent_steps,
        max_retry_limit=0,
        respect_context_window=False,
        reasoning=False,
        planning=False,
        inject_date=False,
        verbose=False,
    )
    client = None
    if episode.config == "B0":
        if episode.simulator_url is None or episode.token is None:
            raise ValueError("B0 reaches the simulator: give its URL and the agent's token")
        tools, client = baseline.baseline_tools(
            episode.simulator_url,
            episode.token,
            scenario,
            status=episode.contract == "C1",
            specs=specs,
        )
    else:
        if episode.gateway_url is None:
            raise ValueError(f"{episode.config} reaches the gateway: give its MCP URL")
        tools = gateway.gateway_tools(agent, episode.gateway_url, scenario)
    agent.tools = tools
    task = Task(description=scenario.task, expected_output=EXPECTED_OUTPUT, agent=agent)
    crew = Crew(
        agents=[agent],
        tasks=[task],
        memory=False,
        planning=False,
        cache=False,
        tracing=False,
        verbose=False,
        stream=False,
    )
    try:
        output = crew.kickoff()
    finally:
        if client is not None:
            client.close()
    return {"tools": [t.name for t in tools], "output": str(output.raw)}
