"""Unknown tool parameters are refused, not dropped (tool_arguments.py)."""

from __future__ import annotations

import dataclasses

import httpx2
import pytest
from mcp.client import Client

from gregory_mcp.server import build_server
from gregory_mcp.tenants import init_tenant_resolution
from tests.conftest import TEST_SETTINGS, route_by_path, tenants_payload


@pytest.fixture
def gregory(mock_gregory):
	mock_gregory.set_handler(
		route_by_path(
			{
				"/tenants/": lambda request: httpx2.Response(200, json=tenants_payload({"site_id": 3, "domain": "br.test"})),
				"/articles/": lambda request: httpx2.Response(200, json={"count": 57829, "next": None, "results": []}),
			}
		)
	)
	init_tenant_resolution(dataclasses.replace(TEST_SETTINGS, site_id_override=3))
	return mock_gregory


@pytest.mark.parametrize("editor", [False, True])
async def test_every_tool_publishes_that_it_takes_no_other_parameters(editor):
	tools = await build_server(editor=editor).list_tools()
	assert tools
	for tool in tools:
		assert tool.input_schema.get("additionalProperties") is False, tool.name
		assert tool.input_schema["title"] == f"{tool.name}Arguments"


async def test_an_unknown_parameter_is_refused_and_nothing_is_fetched(gregory):
	async with Client(build_server()) as client:
		result = await client.call_tool("search_articles", {"query": "clemastine {x}", "limit": 5})

	assert result.is_error
	text = result.content[0].text
	assert "search_articles has no parameter named limit, query." in text
	# The names that would have worked, so the model can correct the call.
	assert "search," in text and "page_size" in text
	assert not [r for r in gregory.requests if r.url.path == "/articles/"]


async def test_a_parameter_name_with_braces_does_not_break_the_message(gregory):
	async with Client(build_server()) as client:
		result = await client.call_tool("search_articles", {"{accepted}": 1})
	assert result.is_error
	assert "no parameter named {accepted}." in result.content[0].text


async def test_known_parameters_still_work(gregory):
	async with Client(build_server()) as client:
		result = await client.call_tool("search_articles", {"search": "clemastine", "page_size": 5})
		no_arguments = await client.call_tool("search_articles", {})

	assert not result.is_error
	assert not no_arguments.is_error
	searches = [r.url.params.get("search") for r in gregory.requests if r.url.path == "/articles/"]
	assert searches == ["clemastine", None]


async def test_a_bad_value_still_gets_its_own_error(gregory):
	async with Client(build_server()) as client:
		result = await client.call_tool("search_articles", {"page_size": "many"})
	assert result.is_error
	assert "page_size" in result.content[0].text
	assert "no parameter named" not in result.content[0].text
