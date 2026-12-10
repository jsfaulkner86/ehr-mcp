"""
Tests for retries, the shared connection pool, the concurrency cap, token
refresh under concurrency, and parallel context assembly.
"""

import asyncio
import logging
from email.utils import format_datetime
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from ehr_mcp import fhir_client as fc
from ehr_mcp.auth import SMARTBackendAuth
from ehr_mcp.context_packager import ClinicalContextPackager, parse_context_resources
from ehr_mcp.fhir_client import FHIRClient
from ehr_mcp.schemas import PatientContextRequest

BASE = "https://fhir.example.org/r4"
URL = f"{BASE}/Patient/pt-SECRET"


def response(status: int, body: dict | None = None, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(
        status, json=body or {}, headers=headers, request=httpx.Request("GET", URL)
    )


class ScriptedHTTP:
    """Answers GETs from a script: each item a response or an exception to raise."""

    def __init__(self, script: list):
        self.script = list(script)
        self.calls = 0

    async def get(self, url, headers=None, params=None, timeout=None):
        self.calls += 1
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def client_with(http, **kwargs) -> tuple[FHIRClient, list[float]]:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    auth = MagicMock(get_token=AsyncMock(return_value="t"))
    return FHIRClient(BASE, auth=auth, http_client=http, sleep=sleep, **kwargs), waits


class TestRetries:

    @pytest.mark.parametrize("status", [429, 502, 503, 504])
    async def test_transient_status_retried(self, status):
        http = ScriptedHTTP([response(status), response(200, {"id": "pt-SECRET"})])
        client, waits = client_with(http)
        assert await client.get_patient("pt-SECRET") == {"id": "pt-SECRET"}
        assert http.calls == 2 and len(waits) == 1

    async def test_retry_after_seconds_honoured(self):
        http = ScriptedHTTP([response(429, headers={"Retry-After": "7"}), response(200)])
        client, waits = client_with(http)
        await client.get_patient("pt-SECRET")
        assert waits == [7.0]

    async def test_retry_after_capped(self, monkeypatch):
        monkeypatch.setattr(fc, "RETRY_MAX_DELAY", 5.0)
        http = ScriptedHTTP([response(429, headers={"Retry-After": "3600"}), response(200)])
        client, waits = client_with(http)
        await client.get_patient("pt-SECRET")
        assert waits == [5.0]

    @pytest.mark.parametrize("exc", [
        httpx.ReadTimeout("t"), httpx.ConnectError("c"), httpx.RemoteProtocolError("r"),
    ])
    async def test_network_errors_retried(self, exc):
        http = ScriptedHTTP([exc, response(200, {"id": "x"})])
        client, waits = client_with(http)
        assert await client.get_patient("pt-SECRET") == {"id": "x"}
        assert len(waits) == 1

    async def test_gives_up_after_max_retries(self):
        http = ScriptedHTTP([response(503)] * 4)
        client, waits = client_with(http, max_retries=3)
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_patient("pt-SECRET")
        assert http.calls == 4 and len(waits) == 3

    async def test_backoff_grows(self, monkeypatch):
        monkeypatch.setattr(fc.random, "uniform", lambda lo, hi: hi)  # top of the jitter range
        monkeypatch.setattr(fc, "RETRY_BASE_DELAY", 0.5)
        http = ScriptedHTTP([response(503)] * 3 + [response(200)])
        client, waits = client_with(http)
        await client.get_patient("pt-SECRET")
        assert waits == [0.5, 1.0, 2.0]

    @pytest.mark.parametrize("status", [400, 403, 404, 500])
    async def test_other_errors_not_retried(self, status):
        http = ScriptedHTTP([response(status)])
        client, waits = client_with(http)
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_patient("pt-SECRET")
        assert http.calls == 1 and waits == []

    async def test_401_renews_token_once(self):
        http = ScriptedHTTP([response(401), response(200, {"id": "x"})])
        client, _ = client_with(http)
        client.auth.invalidate = MagicMock()
        assert await client.get_patient("pt-SECRET") == {"id": "x"}
        client.auth.invalidate.assert_called_once()

    async def test_second_401_is_returned(self):
        http = ScriptedHTTP([response(401), response(401)])
        client, _ = client_with(http)
        client.auth.invalidate = MagicMock()
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_patient("pt-SECRET")
        assert http.calls == 2

    async def test_retry_logs_hold_no_url_or_patient(self, caplog):
        caplog.set_level(logging.DEBUG)
        http = ScriptedHTTP([response(429), httpx.ReadTimeout(f"timed out {URL}"), response(200)])
        client, _ = client_with(http)
        await client.get_patient("pt-SECRET")
        assert "HTTP 429" in caplog.text and "ReadTimeout" in caplog.text
        assert "pt-SECRET" not in caplog.text and "fhir.example.org" not in caplog.text


class TestRetryAfterParsing:

    def test_seconds(self):
        assert fc.retry_after_seconds("120") == 120.0

    def test_http_date(self):
        now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        later = format_datetime(now + timedelta(seconds=30), usegmt=True)
        assert fc.retry_after_seconds(later, now=now.timestamp()) == pytest.approx(30)

    def test_past_date_is_zero(self):
        now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        earlier = format_datetime(now - timedelta(seconds=30), usegmt=True)
        assert fc.retry_after_seconds(earlier, now=now.timestamp()) == 0.0

    @pytest.mark.parametrize("value", [None, "", "soon", "-5", "1.5"])
    def test_invalid_ignored(self, value):
        assert fc.retry_after_seconds(value) is None


class TestConnectionPool:

    async def test_one_pool_reused(self):
        with patch("ehr_mcp.fhir_client.httpx.AsyncClient") as pool_cls:
            pool = pool_cls.return_value
            pool.get = AsyncMock(return_value=response(200))
            pool.aclose = AsyncMock()
            client = FHIRClient(BASE, auth=MagicMock(get_token=AsyncMock(return_value="t")))
            await client.get_patient("a")
            await client.get_patient("b")
            await client.detect_vendor()
            assert pool_cls.call_count == 1 and pool.get.call_count == 3
            await client.aclose()
            pool.aclose.assert_awaited_once()

    async def test_injected_pool_not_closed(self):
        pool = MagicMock(aclose=AsyncMock())
        client = FHIRClient(BASE, auth=MagicMock(), http_client=pool)
        await client.aclose()
        pool.aclose.assert_not_called()


class TestConcurrencyCap:

    async def test_requests_in_flight_capped(self):
        in_flight, peak = 0, 0

        class SlowHTTP:
            async def get(self, url, headers=None, params=None, timeout=None):
                nonlocal in_flight, peak
                in_flight += 1
                peak = max(peak, in_flight)
                await asyncio.sleep(0.01)
                in_flight -= 1
                return response(200, {"id": "x"})

        client, _ = client_with(SlowHTTP(), max_concurrency=2)
        await asyncio.gather(*(client.get_patient(str(i)) for i in range(8)))
        assert peak == 2


class TestTokenRefreshUnderConcurrency:

    async def test_one_token_request_for_parallel_callers(self):
        auth = SMARTBackendAuth(
            token_url="https://auth.example.org/token", client_id="cid",
            private_key_path="/nonexistent.pem", scope="system/Patient.read",
        )
        auth._private_key = "key"
        posts = 0

        async def post(*args, **kwargs):
            nonlocal posts
            posts += 1
            await asyncio.sleep(0.01)
            return MagicMock(
                json=lambda: {"access_token": "tok", "expires_in": 3600},
                raise_for_status=lambda: None,
            )

        session = MagicMock(post=post)
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=None)
        with patch("ehr_mcp.auth.jwt.encode", return_value="jwt"), \
             patch("ehr_mcp.auth.httpx.AsyncClient", return_value=session):
            tokens = await asyncio.gather(*(auth.get_token() for _ in range(5)))
        assert tokens == ["tok"] * 5 and posts == 1

    def test_invalidate_drops_token(self):
        auth = SMARTBackendAuth(token_url="https://t", client_id="c", private_key_path="/x.pem")
        auth._token, auth._token_expires_at = "tok", 9e12
        auth.invalidate()
        assert auth._cached_token() is None


class TestParallelContextAssembly:

    async def test_sections_fetched_concurrently(self):
        """Each section waits until every other has started: only parallel fetching finishes."""
        started = 0
        all_started = asyncio.Event()
        n = 6  # Patient + 3 list sections + 2 Observation category searches

        async def fetch(*args, **kwargs):
            nonlocal started
            started += 1
            if started == n:
                all_started.set()
            await asyncio.wait_for(all_started.wait(), timeout=1)
            return []

        async def patient(*args, **kwargs):
            await fetch()
            return {"resourceType": "Patient", "id": "pt-1"}

        client = MagicMock()
        client.detect_vendor = AsyncMock(return_value="Epic")
        client.get_patient = patient
        for name in ("get_conditions", "get_medications", "get_allergies", "get_observations"):
            setattr(client, name, fetch)
        request = PatientContextRequest(
            patient_id="pt-1",
            include_resources=parse_context_resources(
                ["Patient", "Condition", "MedicationRequest", "AllergyIntolerance", "Observation"]
            ),
        )
        bundle = await ClinicalContextPackager(client).build_context(request)
        statuses = {k: v.status.value for k, v in bundle.sections.items()}
        assert statuses["Patient"] == "retrieved"
        assert statuses["Condition"] == statuses["Observation"] == "none_returned"

    async def test_one_failure_does_not_stop_the_others(self):
        client = MagicMock()
        client.detect_vendor = AsyncMock(return_value="Epic")
        client.get_patient = AsyncMock(return_value={"resourceType": "Patient", "id": "pt-1"})
        client.get_conditions = AsyncMock(side_effect=httpx.ReadTimeout("t"))
        client.get_medications = AsyncMock(return_value=[{"resourceType": "MedicationRequest", "id": "m"}])
        client.get_allergies = AsyncMock(return_value=[])
        bundle = await ClinicalContextPackager(client).build_context(
            PatientContextRequest(patient_id="pt-1")
        )
        assert bundle.sections["Condition"].status.value == "retrieval_failed"
        assert bundle.sections["MedicationRequest"].count == 1
        assert list(bundle.sections) == [
            "Patient", "Condition", "MedicationRequest", "AllergyIntolerance",
            "Observation", "Encounter", "DiagnosticReport",
        ]
