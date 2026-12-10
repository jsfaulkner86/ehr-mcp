"""
Tests for FHIR search paging (Bundle "next" links).

Verifies:
- Pages are followed up to the limit and combined; truncated only if more remain
- Relative next links resolve against the configured server
- The bearer token is never sent to another host: a foreign next link stops paging
- A repeating next link stops paging (no infinite loop)
- Single-resource tools stay first-page; context assembly pages
- No patient ID or page URL reaches the logs
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ehr_mcp import context_packager
from ehr_mcp.context_packager import ClinicalContextPackager, parse_context_resources
from ehr_mcp.fhir_client import FHIRClient
from ehr_mcp.schemas import FHIRResourceType, PatientContextRequest, ResourceSearchParams

BASE = "https://fhir.example.org/r4"


def page(ids, next_url=None):
    bundle = {"resourceType": "Bundle", "entry": [{"resource": {"id": i}} for i in ids]}
    if next_url:
        bundle["link"] = [{"relation": "self", "url": "x"}, {"relation": "next", "url": next_url}]
    return bundle


class FakeHTTP:
    """Serves bundles by URL and records every request (url, headers, params)."""

    def __init__(self, pages: dict):
        self.pages = pages
        self.requests: list[tuple[str, dict, dict | None]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None, params=None, timeout=None):
        self.requests.append((url, headers, params))
        return MagicMock(json=lambda: self.pages[url], raise_for_status=lambda: None)


def client_with(http: FakeHTTP):
    client = FHIRClient.__new__(FHIRClient)
    client.fhir_base_url = BASE
    client._vendor = None
    client._get_headers = AsyncMock(return_value={"Authorization": "Bearer t"})
    return client


async def search(pages: dict, max_pages: int):
    http = FakeHTTP(pages)
    client = client_with(http)
    with patch("ehr_mcp.fhir_client.httpx.AsyncClient", return_value=http):
        result = await client.search_resources(
            ResourceSearchParams(resource_type=FHIRResourceType.CONDITION, patient_id="pt-SECRET"),
            max_pages=max_pages,
        )
    return result, http, client


class TestPaging:
    async def test_follows_all_pages(self):
        result, http, client = await search(
            {
                f"{BASE}/Condition": page(["a", "b"], f"{BASE}/Condition?page=2"),
                f"{BASE}/Condition?page=2": page(["c"], f"{BASE}/Condition?page=3"),
                f"{BASE}/Condition?page=3": page(["d"]),
            },
            max_pages=10,
        )
        assert [r["id"] for r in result] == ["a", "b", "c", "d"]
        assert result.pages == 3 and result.truncated is False
        # Next links carry their own query; the original params are not re-sent.
        assert [params for _, _, params in http.requests][1:] == [None, None]
        assert client._get_headers.await_count == 3  # token refreshed if needed per page

    async def test_page_limit_marks_truncated(self):
        result, http, _ = await search(
            {
                f"{BASE}/Condition": page(["a"], f"{BASE}/Condition?page=2"),
                f"{BASE}/Condition?page=2": page(["b"], f"{BASE}/Condition?page=3"),
            },
            max_pages=2,
        )
        assert [r["id"] for r in result] == ["a", "b"]
        assert result.truncated is True and len(http.requests) == 2

    async def test_default_is_first_page_only(self):
        result, http, _ = await search(
            {f"{BASE}/Condition": page(["a"], f"{BASE}/Condition?page=2")}, max_pages=1
        )
        assert len(http.requests) == 1 and result.truncated is True

    async def test_relative_next_link(self):
        result, _, _ = await search(
            {
                f"{BASE}/Condition": page(["a"], "Condition?page=2"),
                f"{BASE}/Condition?page=2": page(["b"]),
            },
            max_pages=5,
        )
        assert [r["id"] for r in result] == ["a", "b"]

    @pytest.mark.parametrize(
        "foreign",
        [
            "https://evil.example.com/r4/Condition?page=2",
            "http://fhir.example.org/r4/Condition?page=2",  # downgrade to plain HTTP
            "https://fhir.example.org:8443/r4/Condition?page=2",  # another port
        ],
    )
    async def test_token_never_sent_to_another_host(self, foreign, caplog):
        with caplog.at_level(logging.DEBUG):
            result, http, _ = await search({f"{BASE}/Condition": page(["a"], foreign)}, 10)
        assert [url for url, _, _ in http.requests] == [f"{BASE}/Condition"]
        assert result.truncated is True  # the rest is unknown, and the bundle says so
        assert "evil" not in caplog.text and "page=2" not in caplog.text

    async def test_repeating_link_stops(self):
        result, http, _ = await search(
            {
                f"{BASE}/Condition": page(["a"], f"{BASE}/Condition?page=2"),
                f"{BASE}/Condition?page=2": page(["b"], f"{BASE}/Condition?page=2"),
            },
            max_pages=50,
        )
        assert len(http.requests) == 2 and result.truncated is True

    async def test_no_patient_id_or_url_in_logs(self, caplog):
        with caplog.at_level(logging.DEBUG):
            await search(
                {
                    f"{BASE}/Condition": page(
                        ["a"], "https://other.example.com/x?patient=pt-SECRET"
                    ),
                },
                max_pages=5,
            )
        assert "pt-SECRET" not in caplog.text


class TestContextUsesPaging:
    async def test_context_sections_request_pages(self, monkeypatch):
        monkeypatch.setattr(context_packager, "CONTEXT_MAX_PAGES", 7)
        client = AsyncMock()
        client.detect_vendor = AsyncMock(return_value="Epic")
        client.get_patient = AsyncMock(return_value={"resourceType": "Patient", "id": "p"})
        client.get_conditions = AsyncMock(return_value=[])
        client.get_observations = AsyncMock(return_value=[])
        await ClinicalContextPackager(client).build_context(
            PatientContextRequest(
                patient_id="p",
                include_resources=parse_context_resources(["Condition", "Observation"]),
            )
        )
        assert client.get_conditions.call_args.kwargs["max_pages"] == 7
        assert {c.kwargs["max_pages"] for c in client.get_observations.call_args_list} == {7}

    def test_default_limit(self):
        assert context_packager.CONTEXT_MAX_PAGES >= 1
