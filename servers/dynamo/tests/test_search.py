from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest
from conftest import API, EM, SEM, TOKEN

from dso_dynamo_mcp.tools._common import is_retired


def test_search_models_maps_to_semantic_search(tools, rsps):
    rsps.get(f"{SEM}/search", json={"target": "model_configuration", "results": [{"id": "m1"}]})
    out = tools["search_models"]("rainfall", limit=5, variable_id=["v1"], role="input")
    q = parse_qs(urlparse(rsps.calls[0].request.url).query)
    assert q["target"] == ["model_configuration"] and q["q"] == ["rainfall"]
    assert q["limit"] == ["5"] and q["variable_id"] == ["v1"] and q["role"] == ["input"]
    assert out["results"][0]["id"] == "m1"


def test_search_asks_for_retired_configurations_only_when_told_to(tools, rsps):
    for _ in range(3):
        rsps.get(f"{SEM}/search", json={"results": [
            {"id": "old", "retired": True, "valid_until": "2026-12-09", "replaced_by": "new"}]})
    tools["search_models"]("themes")
    assert "include_retired" not in parse_qs(urlparse(rsps.calls[0].request.url).query)
    out = tools["search_models"]("themes", include_retired=True)
    assert parse_qs(urlparse(rsps.calls[1].request.url).query)["include_retired"] == ["true"]
    assert (out["results"][0]["retired"], out["results"][0]["replaced_by"]) == (True, "new")
    tools["search_standard_variables"]("themes", include_retired=True)
    assert parse_qs(urlparse(rsps.calls[2].request.url).query)["include_retired"] == ["true"]


def test_list_models_asks_for_retired_configurations_only_when_told_to(tools, rsps):
    for _ in range(2):
        rsps.get(f"{API}/modelconfigurations", json=[])
    tools["list_models"]()
    assert "include_retired" not in parse_qs(urlparse(rsps.calls[0].request.url).query)
    tools["list_models"](include_retired=True)
    assert parse_qs(urlparse(rsps.calls[1].request.url).query)["include_retired"] == ["true"]


@pytest.mark.parametrize("valid_until, retired", [
    (None, False), ("", False), ("someday", False), (" 2026-12-09", False),
    ("2999-01-01", False), ("2026-12-16", False),
    ("2026-12-15", True), ("2026-12-09T00:00:00Z", True)])
def test_a_configuration_is_retired_from_the_day_after_its_valid_until_date(valid_until, retired):
    assert is_retired(valid_until, today="2026-12-16") is retired


def test_search_standard_variables_uses_svo_target(tools, rsps):
    rsps.get(f"{SEM}/search", json={"results": []})
    tools["search_standard_variables"]("head")
    assert parse_qs(urlparse(rsps.calls[0].request.url).query)["target"] == ["svo"]


def test_get_model_configuration_percent_encodes_the_url_id(tools, rsps):
    cid = "https://w3id.org/okn/i/mint/modflow6_cfg"
    rsps.get(f"{API}/modelconfigurations/https%3A%2F%2Fw3id.org%2Fokn%2Fi%2Fmint%2Fmodflow6_cfg",
             json={"id": cid})
    assert tools["get_model_configuration"](cid)["id"] == cid


def test_401_is_passed_through_verbatim(tools, rsps):
    rsps.get(f"{EM}/adapter/standard-variables", status=401,
             json={"message": "Missing or invalid Authorization header"})
    out = tools["list_standard_variables"](tapis_token=TOKEN)
    assert out["error"] == "backend_error" and out["status"] == 401
    assert out["service"] == "adapter"
    assert out["body"]["message"].startswith("Missing")
    assert TOKEN not in json.dumps(out)


def test_adapter_error_codes_pass_through(tools, rsps):
    rsps.post(f"{EM}/adapter/plans/discover-sources", status=422,
              json={"detail": {"code": "NO_PATH", "message": "none"}})
    out = tools["find_sources_for_target"](standard_variable_uri="u")
    assert out["status"] == 422 and out["body"]["detail"]["code"] == "NO_PATH"


def test_find_datasets_body_shape(tools, rsps):
    rsps.post(f"{EM}/adapter/datasets/find", json={"datasets": []})
    tools["find_datasets"](["precipitation"], start_time_gte="2020-01-01", limit=10)
    body = json.loads(rsps.calls[0].request.body)
    assert body == {"standard_variable_names__in": ["precipitation"], "limit": 10,
                    "start_time__gte": "2020-01-01"}


def test_find_datasets_reduces_a_variable_address_to_its_short_name(tools, rsps):
    # The other tools give and take addresses; the catalog matches short names only, so an
    # address used to find nothing.
    rsps.post(f"{EM}/adapter/datasets/find", json={"datasets": []})
    tools["find_datasets"](["https://w3id.org/okn/i/mint/census_block__boundary", "housing_unit__inventory",
                            "http://example.org/svo#rainfall"])
    body = json.loads(rsps.calls[0].request.body)
    assert body["standard_variable_names__in"] == ["census_block__boundary", "housing_unit__inventory", "rainfall"]


def test_large_results_are_bounded(rsps):
    from conftest import build_tools, make_settings
    t = build_tools(make_settings(max_response_chars=100))
    rsps.get(f"{EM}/adapter/data-objects", json=[{"label": "x" * 50}] * 20)
    out = t["list_data_objects"]()
    assert out["truncated"] is True and out["total_chars"] > 100


def test_search_answers_drop_repeated_evidence_and_show_five_linked_entries(tools, rsps):
    models = [{"id": f"m{i}", "label": f"Model {i}", "role": "input"} for i in range(8)]
    rsps.get(f"{SEM}/search", json={"target": "svo", "results": [
        {"id": "v1", "label": "v1", "ranking_source": "embedding", "models": models,
         "evidence": [{"source": "model_configuration", "id": m["id"], "label": m["label"], "relation": "input"}
                      for m in models] + [{"source": "category", "id": f"c{i}", "label": f"C{i}", "relation": "category"}
                                          for i in range(7)]},
        {"id": "v2", "label": "v2", "ranking_source": "embedding", "models": models[:1],
         "evidence": [{"source": "model_configuration", "id": "m0", "label": "Model 0", "relation": "input"}]},
    ]})
    out = tools["search_standard_variables"]("loss")
    first, second = out["results"]
    assert out["ranking_source"] == "embedding" and "ranking_source" not in first
    assert [m["id"] for m in first["models"]] == ["m0", "m1", "m2", "m3", "m4"] and first["models_total"] == 8
    # Evidence repeating a linked model goes; other evidence keeps five, with its count.
    assert [e["id"] for e in first["evidence"]] == ["c0", "c1", "c2", "c3", "c4"] and first["evidence_total"] == 7
    assert "evidence" not in second and "models_total" not in second


def test_model_search_drops_evidence_repeating_categories_and_regions(tools, rsps):
    rsps.get(f"{SEM}/search", json={"results": [
        {"id": "m1", "ranking_source": "a", "categories": ["Hydrology"], "regions": [{"id": "Texas"}],
         "standard_variables": [{"id": "s1", "role": "output"}],
         "evidence": [{"id": "Hydrology", "source": "category"}, {"id": "Texas", "source": "region"},
                      {"id": "s1", "source": "standard_variable"}, {"id": "other", "source": "region"}]},
        {"id": "m2", "ranking_source": "b"},
    ]})
    out = tools["search_models"]("drawdown")
    first, second = out["results"]
    assert first["evidence"] == [{"id": "other", "source": "region"}]
    assert "ranking_source" not in out and first["ranking_source"] == "a" and second["ranking_source"] == "b"


def test_search_errors_and_unexpected_answers_pass_through(tools, rsps):
    rsps.get(f"{SEM}/search", json={"results": "not a list"})
    assert tools["search_models"]("x") == {"results": "not a list"}
