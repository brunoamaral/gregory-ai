from __future__ import annotations

import httpx2
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from gregory_mcp.client import GregoryAPIError
from gregory_mcp.tools.authors import get_author, search_authors
from gregory_mcp.tools.catalog import list_categories, list_sponsors, list_subjects
from gregory_mcp.tools.stats import get_stats


async def test_search_authors(mock_gregory):
	mock_gregory.set_handler(
		lambda request: httpx2.Response(
			200,
			json={
				"count": 1,
				"results": [
					{
						"author_id": 5,
						"full_name": "Jane Doe",
						"ORCID": "0000-0000-0000-0001",
						"country": "PT",
						"articles_count": 10,
						"relevant_articles_count": 3,
						"articles_list": [{"title": "should not appear"}],
					}
				],
			},
		)
	)

	result = await search_authors(search="Jane")

	author = result["authors"][0]
	assert author["orcid"] == "0000-0000-0000-0001"
	assert "articles_list" not in author


@pytest.mark.parametrize("source", ["manual", "orcid", "openalex", None])
async def test_search_authors_results_carry_the_country_source(mock_gregory, source):
	mock_gregory.set_handler(
		lambda request: httpx2.Response(
			200,
			json={"count": 1, "results": [{"author_id": 5, "country": "PT", "country_source": source}]},
		)
	)

	result = await search_authors()

	assert result["authors"][0]["country"] == "PT"
	assert result["authors"][0]["country_source"] == source


async def test_search_authors_country_source_is_none_on_an_older_api(mock_gregory):
	"""An API that predates the field sends no key: the compact form says None."""
	mock_gregory.set_handler(
		lambda request: httpx2.Response(200, json={"count": 1, "results": [{"author_id": 5, "country": "PT"}]})
	)

	result = await search_authors()

	assert result["authors"][0]["country_source"] is None


async def test_get_author_passes_the_country_source_through(mock_gregory):
	mock_gregory.set_handler(
		lambda request: httpx2.Response(
			200, json={"author_id": 5, "country": "DE", "country_source": "openalex"}
		)
	)

	result = await get_author(5)

	assert result["country_source"] == "openalex"


def test_author_tool_descriptions_explain_country_source():
	for tool in (search_authors, get_author):
		doc = " ".join(tool.__doc__.split())
		assert "country_source" in doc
		for value in ("manual", "orcid", "openalex"):
			assert value in doc, (tool.__name__, value)
		assert "likely country" in doc


@pytest.mark.parametrize("given", ["PT", "pt", " PT ", "Pt"])
async def test_search_authors_sends_the_country_in_upper_case(mock_gregory, given):
	mock_gregory.set_handler(lambda request: httpx2.Response(200, json={"count": 0, "results": []}))

	await search_authors(country=given)

	assert mock_gregory.requests[0].url.params["country"] == "PT"


@pytest.mark.parametrize("given", [None, "", "   "])
async def test_search_authors_blank_country_sends_no_filter(mock_gregory, given):
	mock_gregory.set_handler(lambda request: httpx2.Response(200, json={"count": 0, "results": []}))

	await search_authors(country=given)

	assert "country" not in mock_gregory.requests[0].url.params


async def test_search_authors_subject_scope(mock_gregory):
	mock_gregory.set_handler(lambda request: httpx2.Response(200, json={"count": 0, "results": []}))

	await search_authors(subject_id=5, sort_by="article_count", order="desc")

	params = mock_gregory.requests[0].url.params
	assert params["subject_id"] == "5"
	assert params["sort_by"] == "article_count"
	assert params["order"] == "desc"
	assert "team_id" not in params


async def test_search_authors_subject_id_alone_is_allowed(mock_gregory):
	"""Regression: subject_id filtering used to require team_id (a stale
	guard predating site-scoped API visibility). Django's AuthorsViewSet
	(django/api/views.py) deliberately excludes subject_id/subjects_any from
	that requirement -- only category filters still need a team -- so this
	must not raise.
	"""
	mock_gregory.set_handler(lambda request: httpx2.Response(200, json={"count": 0, "results": []}))

	result = await search_authors(subject_id=5)

	assert mock_gregory.requests[0].url.params["subject_id"] == "5"
	assert result["count"] == 0


async def test_search_authors_drops_none_scope_params(mock_gregory):
	mock_gregory.set_handler(lambda request: httpx2.Response(200, json={"count": 0, "results": []}))

	await search_authors(search="Jane")

	params = mock_gregory.requests[0].url.params
	assert "subject_id" not in params
	assert "sort_by" not in params
	assert "order" not in params


async def test_search_authors_next_page_reflects_clamped_page(mock_gregory):
	mock_gregory.set_handler(
		lambda request: httpx2.Response(
			200, json={"count": 100, "next": "http://gregory:8000/authors/?page=3", "results": []}
		)
	)

	result = await search_authors(page=2)

	assert result["next_page"] == 3
	assert "next" not in result


async def test_get_author_with_coauthors(mock_gregory):
	calls = []

	def handler(request):
		calls.append(request.url.path)
		if request.url.path.endswith("/coauthors/"):
			return httpx2.Response(
				200,
				json={"count": 23, "next": "http://gregory:8000/authors/5/coauthors/?page=2", "results": [{"author_id": 6}]},
			)
		return httpx2.Response(200, json={"author_id": 5, "full_name": "Jane Doe"})

	mock_gregory.set_handler(handler)

	result = await get_author(5, include_coauthors=True)

	assert result["coauthors"] == [{"author_id": 6}]
	# The list is only the first page; the total says how many there are in all.
	assert result["coauthors_total"] == 23
	assert calls == ["/authors/5/", "/authors/5/coauthors/"]


async def test_get_author_with_unpaginated_coauthors_has_no_total(mock_gregory):
	def handler(request):
		if request.url.path.endswith("/coauthors/"):
			return httpx2.Response(200, json=[{"author_id": 6}])
		return httpx2.Response(200, json={"author_id": 5, "full_name": "Jane Doe"})

	mock_gregory.set_handler(handler)

	result = await get_author(5, include_coauthors=True)

	assert result["coauthors"] == [{"author_id": 6}]
	assert "coauthors_total" not in result


async def test_get_author_without_coauthors_makes_one_call(mock_gregory):
	mock_gregory.set_handler(lambda request: httpx2.Response(200, json={"author_id": 5}))

	await get_author(5)

	assert len(mock_gregory.requests) == 1


async def test_get_author_404_says_not_found(mock_gregory):
	mock_gregory.set_handler(lambda request: httpx2.Response(404, json={"detail": "Not found."}))

	with pytest.raises(ToolError) as exc_info:
		await get_author(123)

	message = str(exc_info.value)
	assert message == "Author 123 was not found."
	# Django returns 404 both for a missing author and one outside this
	# site's scope, deliberately identical so existence isn't leaked -- the
	# message must never suggest the record exists somewhere else.
	assert "elsewhere" not in message.lower()
	assert "scope" not in message.lower()
	assert "site" not in message.lower()
	assert "belongs" not in message.lower()
	assert "instance" not in message.lower()  # decision F: no platform vocabulary


async def test_get_author_non_404_error_propagates(mock_gregory):
	mock_gregory.set_handler(lambda request: httpx2.Response(500, text="boom"))

	with pytest.raises(GregoryAPIError) as exc_info:
		await get_author(123)

	assert exc_info.value.status_code == 500


async def test_list_subjects_follows_pagination(mock_gregory):
	def handler(request):
		page = request.url.params.get("page", "1")
		if page == "1":
			return httpx2.Response(
				200,
				json={"next": "https://gregory.test/subjects/?page=2", "results": [{"id": 1, "subject_name": "A"}]},
			)
		return httpx2.Response(200, json={"next": None, "results": [{"id": 2, "subject_name": "B"}]})

	mock_gregory.set_handler(handler)

	result = await list_subjects()

	assert result["count"] == 2
	assert [s["id"] for s in result["subjects"]] == [1, 2]
	assert len(mock_gregory.requests) == 2


async def test_list_categories_excludes_expensive_ordering(mock_gregory):
	mock_gregory.set_handler(lambda request: httpx2.Response(200, json={"next": None, "results": []}))

	await list_categories(subject_id=1)

	params = mock_gregory.requests[0].url.params
	assert "ordering" not in params


async def test_list_categories_includes_description(mock_gregory):
	mock_gregory.set_handler(
		lambda request: httpx2.Response(
			200,
			json={
				"next": None,
				"results": [
					{
						"id": 1,
						"category_name": "Apotransferrin",
						"category_slug": "apotransferrin",
						"category_description": "The iron-free form of transferrin.",
						"category_terms": ["apotransferrin"],
					},
					{"id": 2, "category_name": "Cladribine", "category_slug": "cladribine", "category_description": None},
				],
			},
		)
	)

	result = await list_categories()

	descriptions = [c["category_description"] for c in result["categories"]]
	assert descriptions == ["The iron-free form of transferrin.", None]
	assert "category_terms" not in result["categories"][0]


async def test_list_sponsors_is_paginated_not_exhaustive(mock_gregory):
	mock_gregory.set_handler(lambda request: httpx2.Response(200, json={"count": 500, "next": "x", "results": []}))

	result = await list_sponsors()

	assert len(mock_gregory.requests) == 1
	assert mock_gregory.requests[0].url.params["page_size"] == "25"
	assert result["count"] == 500
	assert result["next_page"] == 2


async def test_list_sponsors_next_page_is_none_on_last_page(mock_gregory):
	mock_gregory.set_handler(lambda request: httpx2.Response(200, json={"count": 1, "next": None, "results": []}))

	result = await list_sponsors(page=3)

	assert result["next_page"] is None


async def test_get_stats_global_maps_subject(mock_gregory):
	mock_gregory.set_handler(lambda request: httpx2.Response(200, json={"articles": 1}))

	await get_stats(scope="global", subject_id=2)

	request = mock_gregory.requests[0]
	assert request.url.path == "/stats/"
	assert request.url.params["subject"] == "2"
	assert "team" not in request.url.params


async def test_get_stats_articles_scope(mock_gregory):
	mock_gregory.set_handler(lambda request: httpx2.Response(200, json={"total": 1}))

	await get_stats(scope="articles", subject_id=4, relevant=True)

	request = mock_gregory.requests[0]
	assert request.url.path == "/articles/stats/"
	assert request.url.params["subject_id"] == "4"
	assert request.url.params["relevant"] == "true"
	assert "team_id" not in request.url.params


async def test_get_stats_trials_scope(mock_gregory):
	mock_gregory.set_handler(lambda request: httpx2.Response(200, json={"total": 1}))

	await get_stats(scope="trials", subject_id=3)

	request = mock_gregory.requests[0]
	assert request.url.path == "/trials/stats/"
	assert request.url.params["subject_id"] == "3"


async def test_get_stats_rejects_unknown_scope(mock_gregory):
	with pytest.raises(ToolError, match="unknown scope"):
		await get_stats(scope="bogus")

	assert mock_gregory.requests == []
