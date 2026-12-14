"""Send FiveFold's original declarations through CrewAI's native OpenAI client."""

from __future__ import annotations

from typing import Any

from crewai.llms.providers.openai.completion import OpenAICompletion
from crewai.llms.providers.utils.common import extract_tool_info
from crewai.tools import BaseTool
from pydantic import Field


class FiveFoldCompletion(OpenAICompletion):
    """Keep the original JSON Schema, which CrewAI's strict conversion rewrites."""

    tool_specs: dict[str, dict[str, Any]] = Field(exclude=True)

    def _declarations(self, tools: list[dict[str, BaseTool]]) -> list[dict[str, Any]]:
        declarations = []
        for tool in tools:
            name, _, _ = extract_tool_info(tool)
            spec = self.tool_specs[name]
            declarations.append(
                {
                    "name": name,
                    "description": spec["description"],
                    "parameters": spec["input_schema"],
                    "strict": False,
                }
            )
        return declarations

    def _convert_tools_for_interference(
        self, tools: list[dict[str, BaseTool]]
    ) -> list[dict[str, Any]]:
        return [{"type": "function", "function": spec} for spec in self._declarations(tools)]

    def _convert_tools_for_responses(
        self, tools: list[dict[str, BaseTool]]
    ) -> list[dict[str, Any]]:
        return [{"type": "function", **spec} for spec in self._declarations(tools)]
