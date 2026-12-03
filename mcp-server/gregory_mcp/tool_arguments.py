"""Refuses a tool call that passes a parameter the tool doesn't have.

The SDK builds each tool's argument model with pydantic's default, which drops
unknown keys. For a search tool that is the worst outcome available: a model
that guesses `query` for `search`, or `limit` for `page_size`, gets the whole
unfiltered database back as a success (57,829 articles, in one logged case) and
has no way to tell its filter was never applied. The error lists the real
names, so the model can correct the call in one step.
"""

from __future__ import annotations

import types
from typing import Any

from mcp.server.mcpserver import MCPServer
from pydantic import model_validator
from pydantic_core import PydanticCustomError


def _strict_model(tool_name: str, base: type) -> type:
	"""`base` with unknown keys refused, under the same name (it is the schema's
	title). `extra="forbid"` is what publishes `additionalProperties: false`;
	the validator runs first, for a message that says what would have worked."""
	accepted = [field.alias or name for name, field in base.model_fields.items()]

	def refuse_unknown(cls: type, data: Any) -> Any:
		if isinstance(data, dict):
			unknown = sorted(str(key) for key in data if key not in accepted)
			if unknown:
				# No context argument: pydantic then uses the text as it is,
				# so braces in a caller's parameter name are left alone.
				raise PydanticCustomError(
					"unknown_parameter",
					f"{tool_name} has no parameter named {', '.join(unknown)}. Nothing was run. "
					f"Its parameters are: {', '.join(accepted) or 'none'}.",
				)
		return data

	return types.new_class(
		base.__name__,
		(base,),
		{"extra": "forbid"},
		lambda namespace: namespace.update(
			__module__=base.__module__,
			refuse_unknown=model_validator(mode="before")(classmethod(refuse_unknown)),
		),
	)


def refuse_unknown_arguments(server: MCPServer) -> None:
	"""Applies `_strict_model` to every tool registered on `server`.

	`_tool_manager` is private SDK API (`mcp` pinned to `==2.3.0`), as is
	replacing a registered tool's argument model: the SDK has no setting for
	this. test_tool_arguments.py fails if an upgrade makes it a no-op.
	"""
	for tool in server._tool_manager.list_tools():
		strict = _strict_model(tool.name, tool.fn_metadata.arg_model)
		tool.fn_metadata.arg_model = strict
		tool.parameters = strict.model_json_schema(by_alias=True)
