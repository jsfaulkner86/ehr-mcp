"""
FHIR R4 Client — Vendor-Agnostic Abstraction Layer

Abstracts FHIR R4 resource access behind a clean interface.
Works with any conformant FHIR R4 server:
  - Epic FHIR (R4)
  - Oracle Health (Cerner) FHIR
  - Meditech Expanse FHIR
  - Azure Health Data Services
  - AWS HealthLake
  - HAPI FHIR (open source)

Authentication is handled by SMARTBackendAuth.
"""

import asyncio
import email.utils
import logging
import os
import random
import time
from collections.abc import Awaitable, Callable

from urllib.parse import urljoin, urlparse

import httpx

from ehr_mcp.auth import SMARTBackendAuth
from ehr_mcp.schemas import FHIRResourceType, ResourceSearchParams

logger = logging.getLogger(__name__)


# (match terms, display name), checked in order against the CapabilityStatement
# publisher and software name, then the base URL host. Vendors publish no fixed
# identifier, so this is best effort; an unmatched server is reported as unknown.
_VENDOR_SIGNATURES: list[tuple[tuple[str, ...], str]] = [
    (("epic",), "Epic"),
    (("cerner", "oracle"), "Oracle Health (Cerner)"),
    (("eclinicalworks", "healow"), "eClinicalWorks"),
    (("athenahealth", "athenanet", "athena"), "athenahealth"),
    (("meditech",), "Meditech"),
    (("hapi",), "HAPI FHIR"),
]


# Retries for transient FHIR failures: rate limiting (429), gateway and
# availability errors (502, 503, 504), timeouts and dropped connections. Every
# FHIR call EHR-MCP makes is a read (GET), so a retry cannot duplicate a write.
RETRY_STATUSES = frozenset({429, 502, 503, 504})
MAX_RETRIES = int(os.getenv("EHR_MCP_MAX_RETRIES", "3"))
RETRY_BASE_DELAY = float(os.getenv("EHR_MCP_RETRY_BASE_DELAY", "0.5"))  # seconds
RETRY_MAX_DELAY = float(os.getenv("EHR_MCP_RETRY_MAX_DELAY", "30"))  # cap, also on Retry-After
# At most this many FHIR requests in flight at once, across all tool calls of
# this server, so parallel context assembly does not trip vendor rate limits.
MAX_CONCURRENCY = int(os.getenv("EHR_MCP_MAX_CONCURRENCY", "4"))

_RETRY_EXCEPTIONS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)


def retry_after_seconds(value: str | None, now: float | None = None) -> float | None:
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP date), if valid."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    return max(0.0, when.timestamp() - (time.time() if now is None else now))


def backoff_delay(attempt: int, retry_after: str | None = None) -> float:
    """
    Wait before retry number attempt (0-based): the server's Retry-After when
    it sends one, else exponential backoff with full jitter. Capped at RETRY_MAX_DELAY.
    """
    hinted = retry_after_seconds(retry_after)
    if hinted is not None:
        return min(hinted, RETRY_MAX_DELAY)
    return random.uniform(0, min(RETRY_BASE_DELAY * (2**attempt), RETRY_MAX_DELAY))


class SearchResults(list):
    """
    Resources from a search, across the pages fetched. truncated is True when
    the server still reported more results (a Bundle "next" link) after the
    last page fetched, so an absence here does not prove an absence in the chart.
    """

    truncated: bool = False
    pages: int = 0


def _has_next(bundle: dict) -> bool:
    return any(link.get("relation") == "next" for link in bundle.get("link", []))


def identify_vendor(publisher: str, software: str, base_url: str = "") -> str:
    """Best-effort EHR vendor name from CapabilityStatement fields and base URL."""
    for text in (f"{publisher} {software}".lower(), urlparse(base_url).netloc.lower()):
        for terms, name in _VENDOR_SIGNATURES:
            if any(t in text for t in terms):
                return name
    return "Unknown FHIR R4 Server"


class FHIRClient:
    """
    FHIR R4 REST client with SMART backend services auth.
    Vendor-agnostic — configure via FHIR_BASE_URL environment variable.
    """

    def __init__(
        self,
        fhir_base_url: str | None = None,
        auth: SMARTBackendAuth | None = None,
        scope: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        max_retries: int = MAX_RETRIES,
        max_concurrency: int = MAX_CONCURRENCY,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        """
        scope: SMART scopes to request; see ehr_mcp/smart_scopes.py for per-agent scopes.
        http_client: shared connection pool; by default one is created on first use
        and kept for the life of this client (close it with aclose()).
        """
        self.fhir_base_url = (fhir_base_url or os.getenv("FHIR_BASE_URL") or "").rstrip("/")
        self.auth = auth or SMARTBackendAuth(scope=scope)
        self._vendor: str | None = None
        self._http = http_client
        self._owns_http = http_client is None
        self.max_retries = max_retries
        self._limit = asyncio.Semaphore(max(1, max_concurrency))
        self._sleep = sleep

    def _client(self) -> httpx.AsyncClient:
        """The shared connection pool, created on first use."""
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=10.0),
                limits=httpx.Limits(
                    max_connections=max(10, MAX_CONCURRENCY),
                    max_keepalive_connections=max(5, MAX_CONCURRENCY),
                ),
            )
        return self._http

    async def aclose(self) -> None:
        """Close the connection pool if this client created it."""
        if self._http is not None and self._owns_http:
            await self._http.aclose()
            self._http = None

    async def _get(self, url: str, params: dict | None = None) -> httpx.Response:
        """
        Authenticated GET with retries. Retries 429, 502, 503 and 504 responses,
        timeouts and dropped connections, honouring Retry-After; on 401 it gets
        a new token once (the old one may have been revoked or expired early).
        Raises the last error once retries are spent. Never logs the URL: it holds PHI.
        """
        attempt = 0
        renewed_token = False
        while True:
            headers = await self._get_headers()  # refreshed if it expires mid-paging
            try:
                async with self._limit:
                    response = await self._client().get(url, headers=headers, params=params)
            except _RETRY_EXCEPTIONS as e:
                if attempt >= self.max_retries:
                    raise
                delay = backoff_delay(attempt)
                logger.warning(
                    "FHIR request failed (%s); retry %d of %d in %.1fs",
                    type(e).__name__, attempt + 1, self.max_retries, delay,
                )
            else:
                status = response.status_code
                if status == 401 and not renewed_token and hasattr(self.auth, "invalidate"):
                    renewed_token = True
                    self.auth.invalidate()
                    logger.warning("FHIR request returned HTTP 401; renewing token and retrying once")
                    continue
                if status not in RETRY_STATUSES or attempt >= self.max_retries:
                    response.raise_for_status()
                    return response
                delay = backoff_delay(attempt, response.headers.get("Retry-After"))
                logger.warning(
                    "FHIR request returned HTTP %d; retry %d of %d in %.1fs",
                    status, attempt + 1, self.max_retries, delay,
                )
            attempt += 1
            await self._sleep(delay)

    async def _get_headers(self) -> dict:
        token = await self.auth.get_token()
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/fhir+json",
            "Content-Type": "application/fhir+json",
        }

    async def detect_vendor(self) -> str:
        """
        Probe the FHIR capability statement to detect EHR vendor.
        Useful for logging, telemetry, and vendor-specific workarounds.
        """
        if self._vendor:
            return self._vendor

        try:
            async with self._limit:
                response = await self._client().get(
                    f"{self.fhir_base_url}/metadata",
                    headers={"Accept": "application/fhir+json"},
                    timeout=10,
                )
            if response.status_code == 200:
                meta = response.json()
                publisher = (meta.get("publisher") or "").lower()
                software = ((meta.get("software") or {}).get("name") or "").lower()
                self._vendor = identify_vendor(publisher, software, self.fhir_base_url)
        except Exception as e:
            logger.warning("Vendor detection failed: %s", type(e).__name__)
            self._vendor = "Unknown"

        if self._vendor is None:  # metadata answered, but not 200
            self._vendor = "Unknown"
        logger.info(f"EHR vendor detected: {self._vendor}")
        return self._vendor

    async def get_resource(self, resource_type: str, resource_id: str) -> dict:
        """Fetch a single FHIR resource by type and ID."""
        url = f"{self.fhir_base_url}/{resource_type}/{resource_id}"
        response = await self._get(url)
        resource: dict = response.json()
        return resource

    async def search_resources(
        self, params: ResourceSearchParams, max_pages: int = 1
    ) -> SearchResults:
        """
        Search FHIR resources, following the server's Bundle "next" links for
        up to max_pages pages (1 = first page only). Stops early, and marks the
        result truncated, at the page limit or if a next link points to another
        host: the bearer token is only ever sent to the configured FHIR server.
        """
        # additional_params first: the tool-owned parameters below always win.
        # The search policy (ehr_mcp/search_policy.py) already refuses overrides.
        search_params: dict = dict(params.additional_params or {})
        search_params["_count"] = str(params.count)
        if params.resource_type == FHIRResourceType.PATIENT:
            search_params["_id"] = params.patient_id  # Patient has no "patient" parameter
        else:
            search_params["patient"] = params.patient_id
        if params.encounter_id:
            search_params["encounter"] = params.encounter_id

        url: str | None = f"{self.fhir_base_url}/{params.resource_type.value}"
        query: dict | None = search_params
        results = SearchResults()
        seen: set[str] = set()

        while url is not None:
            response = await self._get(url, params=query)
            bundle = response.json()
            results.pages += 1
            results.extend(e["resource"] for e in bundle.get("entry", []) if "resource" in e)

            url, query = self._next_page(bundle, seen), None
            if url is not None and results.pages >= max_pages:
                results.truncated = True
                url = None
            elif url is None and _has_next(bundle):
                results.truncated = True  # a next link we would not follow

        return results

    def _next_page(self, bundle: dict, seen: set[str]) -> str | None:
        """The next page URL if safe to follow, else None. Never logs the URL: it holds PHI."""
        link = next(
            (lk.get("url") for lk in bundle.get("link", []) if lk.get("relation") == "next"), None
        )
        if not link:
            return None
        resolved = urljoin(self.fhir_base_url + "/", link)
        base, target = urlparse(self.fhir_base_url), urlparse(resolved)
        if (target.scheme, target.netloc) != (base.scheme, base.netloc):
            logger.warning("FHIR next link points to another host; paging stopped")
            return None
        if resolved in seen:
            logger.warning("FHIR next link repeats a page already fetched; paging stopped")
            return None
        seen.add(resolved)
        return str(resolved)

    async def get_patient(self, patient_id: str) -> dict:
        return await self.get_resource("Patient", patient_id)

    async def get_conditions(
        self, patient_id: str, count: int = 20, max_pages: int = 1
    ) -> SearchResults:
        return await self.search_resources(ResourceSearchParams(
            resource_type=FHIRResourceType.CONDITION,
            patient_id=patient_id,
            count=count,
        ), max_pages=max_pages)

    async def get_medications(
        self, patient_id: str, count: int = 20, max_pages: int = 1
    ) -> SearchResults:
        return await self.search_resources(ResourceSearchParams(
            resource_type=FHIRResourceType.MEDICATION_REQUEST,
            patient_id=patient_id,
            count=count,
        ), max_pages=max_pages)

    async def get_observations(
        self,
        patient_id: str,
        count: int = 20,
        category: str | None = None,
        loinc_code: str | None = None,
        max_pages: int = 1,
    ) -> SearchResults:
        """
        Observations for a patient. category ("vital-signs" or "laboratory")
        uses the patient+category search and loinc_code the patient+code search;
        US Core requires certified servers to support both. Some servers (Epic
        among them) expect a category or code on Observation searches.
        """
        extra: dict[str, str] = {}
        if category:
            extra["category"] = category
        if loinc_code:
            extra["code"] = f"http://loinc.org|{loinc_code}"
        return await self.search_resources(ResourceSearchParams(
            resource_type=FHIRResourceType.OBSERVATION,
            patient_id=patient_id,
            count=count,
            additional_params=extra or None,
        ), max_pages=max_pages)

    async def get_allergies(
        self, patient_id: str, count: int = 20, max_pages: int = 1
    ) -> SearchResults:
        return await self.search_resources(ResourceSearchParams(
            resource_type=FHIRResourceType.ALLERGY_INTOLERANCE,
            patient_id=patient_id,
            count=count,
        ), max_pages=max_pages)

    async def get_encounters(
        self, patient_id: str, count: int = 10, max_pages: int = 1
    ) -> SearchResults:
        return await self.search_resources(ResourceSearchParams(
            resource_type=FHIRResourceType.ENCOUNTER,
            patient_id=patient_id,
            count=count,
        ), max_pages=max_pages)

    async def get_diagnostic_reports(
        self, patient_id: str, count: int = 10, max_pages: int = 1
    ) -> SearchResults:
        return await self.search_resources(ResourceSearchParams(
            resource_type=FHIRResourceType.DIAGNOSTIC_REPORT,
            patient_id=patient_id,
            count=count,
        ), max_pages=max_pages)
