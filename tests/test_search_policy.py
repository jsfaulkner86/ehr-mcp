"""
Tests for ehr_mcp/search_policy.py and ResourceSearchParams: a search stays one
resource type for one patient, whatever the agent puts in additional_params.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from ehr_mcp.fhir_client import FHIRClient
from ehr_mcp.schemas import FHIRResourceType, ResourceSearchParams
from ehr_mcp.search_policy import SearchPolicyError, check_additional_params


class TestCheckAdditionalParams:

    def test_none_is_empty(self):
        assert check_additional_params(None) == {}

    def test_ordinary_params_pass_as_text(self):
        assert check_additional_params(
            {"category": "laboratory", "code:text": "hemoglobin", "_sort": "-date",
             "clinical-status": "active", "value-quantity": 7.5, "verified": True}
        ) == {
            "category": "laboratory", "code:text": "hemoglobin", "_sort": "-date",
            "clinical-status": "active", "value-quantity": "7.5", "verified": "true",
        }

    def test_repeated_param_as_list(self):
        assert check_additional_params({"date": ["ge2026-01-01", "le2026-06-30"]}) == {
            "date": ["ge2026-01-01", "le2026-06-30"]
        }

    @pytest.mark.parametrize("name", ["patient", "subject", "encounter", "_count",
                                      "patient:Patient", "subject:missing"])
    def test_tool_owned_params_refused(self, name):
        with pytest.raises(SearchPolicyError, match="set by the tool"):
            check_additional_params({name: "x"})

    @pytest.mark.parametrize("name", ["_include", "_include:iterate", "_revinclude", "_has",
                                      "_has:Observation:patient:code", "_contained",
                                      "_containedType", "_type", "_list", "_query", "_filter"])
    def test_cross_resource_params_refused(self, name):
        with pytest.raises(SearchPolicyError, match="not allowed"):
            check_additional_params({name: "x"})

    def test_chained_params_refused(self):
        with pytest.raises(SearchPolicyError, match="Chained"):
            check_additional_params({"performer.name": "Smith"})

    @pytest.mark.parametrize("value", [{"a": 1}, None, [], ["ok", {"a": 1}], [str(i) for i in range(11)],
                                       "", "x" * 513])
    def test_bad_values_refused(self, value):
        with pytest.raises(SearchPolicyError):
            check_additional_params({"code": value})

    def test_not_a_dict_refused(self):
        with pytest.raises(SearchPolicyError):
            check_additional_params([("code", "x")])

    def test_too_many_params_refused(self):
        with pytest.raises(SearchPolicyError, match="at most"):
            check_additional_params({f"p{i}": "x" for i in range(21)})

    def test_messages_never_hold_values(self):
        for bad in ({"code": {"v": "Jane Doe"}}, {"code": "Jane Doe" * 100}, {"code": ["Jane Doe"] * 11}):
            with pytest.raises(SearchPolicyError) as info:
                check_additional_params(bad)
            assert "Jane Doe" not in str(info.value)


class TestResourceSearchParams:

    def test_patient_required(self):
        with pytest.raises(ValidationError):
            ResourceSearchParams(resource_type=FHIRResourceType.CONDITION)
        with pytest.raises(ValidationError):
            ResourceSearchParams(resource_type=FHIRResourceType.CONDITION, patient_id="")

    @pytest.mark.parametrize("count", [0, -1, 101])
    def test_count_bounds(self, count):
        with pytest.raises(ValidationError):
            ResourceSearchParams(resource_type="Condition", patient_id="p", count=count)

    def test_policy_applied(self):
        with pytest.raises(ValidationError, match="_include"):
            ResourceSearchParams(
                resource_type="Condition", patient_id="p",
                additional_params={"_include": "Condition:patient"},
            )

    def test_patient_id_cannot_be_overridden_on_patient_search(self):
        with pytest.raises(ValidationError, match="_id"):
            ResourceSearchParams(
                resource_type="Patient", patient_id="p", additional_params={"_id": "other"}
            )

    def test_id_allowed_on_other_types(self):
        params = ResourceSearchParams(
            resource_type="Condition", patient_id="p", additional_params={"_id": "c1"}
        )
        assert params.additional_params == {"_id": "c1"}


async def query_sent(params: ResourceSearchParams) -> dict:
    client = FHIRClient.__new__(FHIRClient)
    client.fhir_base_url = "https://fhir.example.org"
    client._get_headers = AsyncMock(return_value={})
    response = MagicMock(json=lambda: {"entry": []})
    http = AsyncMock()
    http.__aenter__.return_value.get = AsyncMock(return_value=response)
    with patch("ehr_mcp.fhir_client.httpx.AsyncClient", return_value=http):
        await client.search_resources(params)
    call = http.__aenter__.return_value.get.call_args
    return {"url": call.args[0], **call.kwargs["params"]}


class TestQueryBuilt:

    async def test_patient_search_uses_id(self):
        sent = await query_sent(ResourceSearchParams(resource_type="Patient", patient_id="pt-1"))
        assert sent == {"url": "https://fhir.example.org/Patient", "_count": "10", "_id": "pt-1"}

    async def test_compartment_search_uses_patient(self):
        sent = await query_sent(ResourceSearchParams(
            resource_type="Observation", patient_id="pt-1", count=5,
            additional_params={"category": "vital-signs"},
        ))
        assert sent == {
            "url": "https://fhir.example.org/Observation",
            "category": "vital-signs", "_count": "5", "patient": "pt-1",
        }

    async def test_tool_owned_params_win_even_if_policy_bypassed(self):
        # model_construct skips validation; the client must still pin patient and _count.
        params = ResourceSearchParams.model_construct(
            resource_type=FHIRResourceType.CONDITION, patient_id="pt-1", encounter_id=None,
            count=10, additional_params={"patient": "pt-OTHER", "_count": "1000"},
        )
        sent = await query_sent(params)
        assert sent["patient"] == "pt-1" and sent["_count"] == "10"
