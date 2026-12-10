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

import os
import logging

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
    ):
        """scope: SMART scopes to request; see ehr_mcp/smart_scopes.py for per-agent scopes."""
        self.fhir_base_url = (fhir_base_url or os.getenv("FHIR_BASE_URL") or "").rstrip("/")
        self.auth = auth or SMARTBackendAuth(scope=scope)
        self._vendor: str | None = None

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
            async with httpx.AsyncClient() as client:
                response = await client.get(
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
            logger.warning(f"Vendor detection failed: {e}")
            self._vendor = "Unknown"

        if self._vendor is None:  # metadata answered, but not 200
            self._vendor = "Unknown"
        logger.info(f"EHR vendor detected: {self._vendor}")
        return self._vendor

    async def get_resource(self, resource_type: str, resource_id: str) -> dict:
        """Fetch a single FHIR resource by type and ID."""
        url = f"{self.fhir_base_url}/{resource_type}/{resource_id}"
        headers = await self._get_headers()

        async with httpx.AsyncClient() as client:
            response = await client.get(url, headers=headers, timeout=30)
            response.raise_for_status()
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

        async with httpx.AsyncClient() as client:
            while url is not None:
                headers = await self._get_headers()  # refreshed if it expires mid-paging
                response = await client.get(url, headers=headers, params=query, timeout=30)
                response.raise_for_status()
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
