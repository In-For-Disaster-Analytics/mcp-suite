from __future__ import annotations

import json

import pytest

from conftest import API, GRAPHQL, TOKEN, build_tools, make_settings

SV_A = "https://w3id.org/okn/i/mint/sv-a"
SV_B = "https://w3id.org/okn/i/mint/sv-b"
ENC = "https%3A%2F%2Fw3id.org%2Fokn%2Fi%2Fmint%2F"
INPUTS = [{"standard_variable_uri": SV_A, "format": "tif", "app_input": "surface", "target_path": "data/s.tif"}]
OUTPUTS = [{"standard_variable_uri": SV_B, "format": "geojson", "archived_file": "buildings.geojson"}]
PARAMETERS = {"properties": {"seed": {"type": "integer", "default": 1}}}
NOT_FOUND = {"data": {"modelcatalog_etl_process_by_pk": None}}


@pytest.fixture
def wt():
    return build_tools(make_settings(enable_catalog_writes=True, tapis_token=TOKEN))


def known_variables(rsps, *slugs):
    for slug in slugs:
        rsps.get(f"{API}/standardvariables/{ENC}{slug}", json={"id": slug})


def mutations(rsps):
    return [c for c in rsps.calls if c.request.method == "POST" and c.request.url == GRAPHQL
            and "mutation" in json.loads(c.request.body)["query"]]


def create(tools, **over):
    args = dict(label="Debris volume", description="d", tapis_app_id="dso-debris-volume",
                tapis_app_version="0.1.0", inputs=INPUTS, outputs=OUTPUTS,
                app_args={"seed": "seed"}, parameters=PARAMETERS)
    args.update(over)
    return tools["create_etl_app_piece"](**args)


def test_dry_run_builds_the_row_the_adapter_sync_reads_and_sends_nothing(wt, rsps):
    known_variables(rsps, "sv-a", "sv-b")
    rsps.post(GRAPHQL, json=NOT_FOUND)
    out = create(wt, container_image="ghcr.io/x/y:sha-1")
    assert out["dry_run"] is True and out["valid"] is True
    obj = out["variables"]["object"]
    assert obj["id"] == "https://w3id.org/okn/i/mint/etl/debris-volume"
    assert obj["runtime_kind"] == "tapis_app" and obj["visibility"] == "private"
    assert "owner_username" not in obj
    assert obj["runtime_json"] == {
        "tapis_app_id": "dso-debris-volume", "tapis_app_version": "0.1.0", "adapter_method": "tapis_job",
        "stage": "Debris volume",
        "file_inputs": [{"name": "surface", "from_input": 0, "target_path": "data/s.tif"}],
        "parameters_schema_json": {"type": "object", "properties": PARAMETERS["properties"], "required": [],
                                   "tapis": {"app_args": {"seed": "seed"}}},
        "container_image": "ghcr.io/x/y:sha-1",
    }
    assert obj["contracts"]["data"] == [
        {"role": "input", "position": 0, "standard_variable_uri": SV_A, "format": "tif"},
        {"role": "output", "position": 0, "standard_variable_uri": SV_B, "format": "geojson",
         "schema_requirement_json": {"archived_file": "buildings.geojson"}},
    ]
    assert mutations(rsps) == []


@pytest.mark.parametrize("over,fragment", [
    ({"tapis_app_version": ""}, "tapis_app_version are required"),
    ({"inputs": [{"standard_variable_uri": SV_A}]}, "app_input"),
    ({"outputs": [{"standard_variable_uri": SV_B}]}, "exactly one of archived_file"),
    ({"outputs": [{"standard_variable_uri": SV_B, "archived_file": "a.json", "archived_directory": "d"}]},
     "exactly one of archived_file"),
    ({"app_args": {"seed": "undeclared"}}, "does not declare in parameters: undeclared"),
    ({"app_args": {"seed": "signal_token"}}, "may not be filled from signal_token"),
    ({"app_args": {"bad name": "seed"}}, "not a valid app argument name"),
    ({"visibility": "everyone"}, "visibility must be one of"),
    ({"inputs": INPUTS + [{**INPUTS[0]}]}, "same app fileInput"),
])
def test_validation_errors_stop_before_any_request(wt, rsps, over, fragment):
    out = create(wt, **over)
    assert out["error"] == "validation_failed"
    assert any(fragment in e for e in out["errors"]), out["errors"]
    assert len(rsps.calls) == 0


def test_unknown_standard_variable_is_a_validation_error(wt, rsps):
    known_variables(rsps, "sv-a")
    rsps.get(f"{API}/standardvariables/{ENC}sv-b", status=404, json={"error": "Not found"})
    out = create(wt)
    assert out["error"] == "validation_failed"
    assert out["errors"] == [f"standard variable not found in the catalog: {SV_B}"]


def test_existing_piece_is_reported_and_nothing_is_written(wt, rsps):
    known_variables(rsps, "sv-a", "sv-b")
    rsps.post(GRAPHQL, json={"data": {"modelcatalog_etl_process_by_pk": {"id": "x"}}})
    out = create(wt, dry_run=False, confirm=True)
    assert out["status"] == "exists"
    assert mutations(rsps) == []


def test_live_create_posts_one_mutation_as_the_caller(wt, rsps):
    known_variables(rsps, "sv-a", "sv-b")
    rsps.post(GRAPHQL, json=NOT_FOUND)
    rsps.post(GRAPHQL, json={"data": {"insert_modelcatalog_etl_process_one": {
        "id": "https://w3id.org/okn/i/mint/etl/debris-volume", "label": "Debris volume",
        "owner_username": "testuser", "visibility": "private"}}})
    out = create(wt, dry_run=False, confirm=True)
    assert out["ok"] is True and out["status"] == "created" and out["owner_username"] == "testuser"
    (call,) = mutations(rsps)
    assert call.request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert json.loads(call.request.body)["variables"]["object"]["runtime_kind"] == "tapis_app"


def test_live_create_needs_confirm(wt, rsps):
    known_variables(rsps, "sv-a", "sv-b")
    rsps.post(GRAPHQL, json=NOT_FOUND)
    out = create(wt, dry_run=False)
    assert out["error"] == "confirm_required"
    assert mutations(rsps) == []


def test_live_create_needs_the_catalog_write_flag(rsps):
    tools = build_tools(make_settings(enable_catalog_writes=False, tapis_token=TOKEN))
    known_variables(rsps, "sv-a", "sv-b")
    rsps.post(GRAPHQL, json=NOT_FOUND)
    out = create(tools, dry_run=False, confirm=True)
    assert "error" in out and out["error"] != "validation_failed"
    assert mutations(rsps) == []
