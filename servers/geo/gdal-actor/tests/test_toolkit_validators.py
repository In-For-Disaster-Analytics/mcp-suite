"""Validators, filter grammar, catalog consistency and token hygiene for the toolkit."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import validators as v  # noqa: E402

from tests.toolkit_fixtures import CKAN, LOCATION, TAPIS, make_token  # noqa: E402

pd = pytest.importorskip("pandas")
pytest.importorskip("geopandas")
from toolkit import catalog, runner  # noqa: E402
from toolkit.filters import apply_filter, parse_filter  # noqa: E402
from toolkit.runtime import ToolkitError, register_secret, scrub  # noqa: E402

GOOD_BBOX = {"kind": "bbox", "bbox": [-105.17, 39.96, -105.15, 39.98]}


# --------------------------------------------------------------------------- study area
class TestStudyArea:
    def test_good_bbox_and_polygon(self):
        assert v.validate_study_area(GOOD_BBOX)["bbox"] == [-105.17, 39.96, -105.15, 39.98]
        poly = {"kind": "geojson", "geometry": {"type": "Polygon", "coordinates": [
            [[-105, 40], [-104.9, 40], [-104.9, 40.1], [-105, 40]]]}}
        assert v.validate_study_area(poly)["kind"] == "geojson"

    @pytest.mark.parametrize("area", [
        None, "bbox", {"kind": "circle"}, {"kind": "bbox"}, {"kind": "bbox", "bbox": [1, 2, 3]},
        {"kind": "bbox", "bbox": [-105, 40, -106, 41]},            # xmin >= xmax
        {"kind": "bbox", "bbox": [-105, 40, -104, 40]},            # ymin >= ymax
        {"kind": "bbox", "bbox": [-181, 40, -104, 41]},            # outside EPSG:4326
        {"kind": "bbox", "bbox": [-105, 40, -104, 91]},
        {"kind": "bbox", "bbox": [-105, 40, float("nan"), 41]},
        {"kind": "bbox", "bbox": [-105, 40, float("inf"), 41]},
        {"kind": "bbox", "bbox": [True, 40, -104, 41]},
        {"kind": "bbox", "bbox": ["-105", 40, -104, 41]},
        {"kind": "bbox", "bbox": [-110, 35, -100, 45]},            # about 950,000 km2
        {"kind": "geojson", "geometry": {"type": "Point", "coordinates": [0, 0]}},
        {"kind": "geojson", "geometry": {"type": "Polygon", "coordinates": []}},
        {"kind": "geojson", "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1]]]}},
    ])
    def test_bad_areas_refused(self, area):
        with pytest.raises(ValueError):
            v.validate_study_area(area)

    def test_just_under_and_over_the_area_limit(self):
        side = math.degrees(math.sqrt(150_000) / v._EARTH_RADIUS_KM)   # ~150,000 km2 at the equator
        v.validate_study_area({"kind": "bbox", "bbox": [0, 0, side, side]})
        side = math.degrees(math.sqrt(170_000) / v._EARTH_RADIUS_KM)
        with pytest.raises(ValueError, match="km2"):
            v.validate_study_area({"kind": "bbox", "bbox": [0, 0, side, side]})

    def test_polygon_and_vertex_limits(self):
        square = [[0, 0], [0.001, 0], [0.001, 0.001], [0, 0]]
        many = {"kind": "geojson", "geometry": {"type": "MultiPolygon", "coordinates": [[square]] * 501}}
        with pytest.raises(ValueError, match="polygons"):
            v.validate_study_area(many)
        ring = [[0.0001 * (i % 2), 0.0001 * (i % 3)] for i in range(50_001)]
        ring[-1] = ring[0]
        with pytest.raises(ValueError, match="vertices"):
            v.validate_study_area({"kind": "geojson", "geometry": {"type": "Polygon", "coordinates": [ring]}})

    def test_holes_do_not_count_toward_area(self):
        outer = [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]        # ~1.2M km2 on its own
        hole = [[0.1, 0.1], [9.9, 0.1], [9.9, 9.9], [0.1, 9.9], [0.1, 0.1]]
        with pytest.raises(ValueError, match="km2"):
            v.validate_study_area({"kind": "geojson", "geometry": {"type": "Polygon", "coordinates": [outer]}})
        # the frame left after cutting the hole is small enough
        v.validate_study_area({"kind": "geojson", "geometry": {"type": "Polygon", "coordinates": [outer, hole]}})


# --------------------------------------------------------------------------- input URIs
HOSTS = frozenset({CKAN, TAPIS})


class TestInputUris:
    @pytest.mark.parametrize("uri", [
        f"https://{CKAN}/dataset/x/download/blocks.parquet", f"https://{TAPIS}/v3/x.parquet",
        "tapis://ls6/scratch/06659/alice/dynamo-runs/r/s/cut_to_area.parquet"])
    def test_ok(self, uri):
        assert v.validate_toolkit_input(uri, "source", HOSTS, frozenset({"ls6"})) == uri

    @pytest.mark.parametrize("uri", [
        f"http://{CKAN}/a.parquet", "file:///etc/passwd", f"/vsicurl/https://{CKAN}/a.tif", "/vsis3/bucket/a",
        "https://evil.example.org/a.parquet", f"https://{CKAN}.evil.org/a", f"https://evil.org/{CKAN}",
        f"https://user:pw@{CKAN}/a", f"https://{CKAN}:8443/a", f"https://{CKAN}/a/../b", f"https://{CKAN}/a/%2e%2e/b",
        "tapis://other-system/path/a.parquet", "tapis://ls6/", "tapis://ls6/a/../b", "tapis://ls6/a/%2E%2E/b",
        "tapis://ls6/a/%252e%252e/b", "", " https://" + CKAN + "/a", None, 5, "ftp://x/y", "gopher://x"])
    def test_refused(self, uri):
        with pytest.raises(ValueError):
            v.validate_toolkit_input(uri, "source", HOSTS, frozenset({"ls6"}))

    def test_host_allowlist_fails_closed(self, monkeypatch):
        monkeypatch.delenv("ALLOWED_HOST", raising=False)
        monkeypatch.setenv("TAPIS_BASE_URL", f"https://{TAPIS}")
        with pytest.raises(ValueError, match="not configured"):
            v.toolkit_allowed_hosts()
        monkeypatch.setenv("ALLOWED_HOST", CKAN)
        monkeypatch.delenv("TAPIS_BASE_URL")
        with pytest.raises(ValueError):
            v.toolkit_allowed_hosts()
        monkeypatch.setenv("TAPIS_BASE_URL", f"https://{TAPIS}")
        assert v.toolkit_allowed_hosts() == HOSTS

    def test_runner_refuses_without_allowlist(self, monkeypatch, tmp_path):
        monkeypatch.delenv("ALLOWED_HOST", raising=False)
        monkeypatch.delenv("TAPIS_BASE_URL", raising=False)
        msg = {"schema_version": 1, "operation": "reproject_vector", "params": {"target_crs": 4326},
               "inputs": {"source": f"https://{CKAN}/a.parquet"}}
        out = runner.run_safely(msg, tmp_path)
        assert out["status"] == "error" and out["code"] == "allowlist_unset"


# --------------------------------------------------------------------------- output location
class TestOutputLocation:
    def spec(self, location, user="alice", fmt="parquet"):
        return v.validate_output_spec({"location": location, "format": fmt}, user)

    def test_ok(self):
        out = self.spec(LOCATION)
        assert out == {"system": "ls6", "dir": "/scratch/06659/alice/dynamo-runs/run-1/step-1-geo_toolkit/",
                       "format": "parquet"}
        assert self.spec(LOCATION.rstrip("/"))["dir"].endswith("/")
        assert self.spec(LOCATION.replace("/scratch/", "/work/"), fmt="geojson")["format"] == "geojson"

    @pytest.mark.parametrize("location", [
        "tapis://ls6/scratch/06659/bob/dynamo-runs/run-1/step-1/",                       # wrong user
        "tapis://ls6/scratch/06659/alice/dynamo-runs/../../bob/dynamo-runs/r/s/",        # ..
        "tapis://ls6/scratch/06659/alice/dynamo-runs/%2e%2e/%2e%2e/r/s/",                # %2e%2e
        "tapis://ls6/scratch/06659/alice/dynamo-runs/%2E%2E/r/s/",
        "tapis://ls6/scratch/06659/alice/dynamo-runs/%252e%252e/r/s/",                   # double-encoded
        "tapis://ls6/scratch/06659/alice/dynamo-runs/..%2fbob/s/",
        "tapis://ls6/scratch/06659/alice/dynamo-runs/r%5cs/s/",
        "tapis://stampede3/scratch/06659/alice/dynamo-runs/r/s/",                        # other system
        "tapis://other/scratch/06659/alice/dynamo-runs/r/s/",
        "tapis://ls6/home/06659/alice/dynamo-runs/r/s/",                                 # other root
        "tapis://ls6/scratch/abc/alice/dynamo-runs/r/s/",                                # non-digit allocation
        "tapis://ls6/scratch/06659/alice/other/r/s/",
        "tapis://ls6/scratch/06659/alice/dynamo-runs/r/",                                # missing step
        "tapis://ls6/scratch/06659/alice/dynamo-runs/r/s/extra/",                        # too deep
        "tapis://ls6/scratch/06659/alice/dynamo-runs/r/s/?x=1",
        "tapis://ls6/scratch/06659/alice/dynamo-runs/r/s/#frag",
        "https://ls6/scratch/06659/alice/dynamo-runs/r/s/", "/scratch/06659/alice/dynamo-runs/r/s/", "", None, 5,
        "tapis://ls6//scratch/06659/alice/dynamo-runs/r/s/"])
    def test_refused(self, location):
        with pytest.raises(ValueError):
            self.spec(location)

    def test_user_with_regex_characters_cannot_widen_match(self):
        with pytest.raises(ValueError):
            self.spec("tapis://ls6/scratch/06659/bob/dynamo-runs/r/s/", user="a.c")
        with pytest.raises(ValueError):
            self.spec("tapis://ls6/scratch/06659/alice/dynamo-runs/r/s/", user="al.*")

    def test_bad_format(self):
        with pytest.raises(ValueError):
            self.spec(LOCATION, fmt="shapefile")

    def test_jwt_username(self):
        assert v.jwt_username(make_token("alice")) == "alice"
        for bad in ("", "abc", "a.b.c", make_token("../x"), "a." + "e30" + ".c", None):
            with pytest.raises(ValueError):
                v.jwt_username(bad)

    def test_runner_checks_location_against_token_before_reading(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ALLOWED_HOST", CKAN)
        monkeypatch.setenv("TAPIS_BASE_URL", f"https://{TAPIS}")

        class Boom:
            bytes_read = 0

            def __getattr__(self, name):
                raise AssertionError("no network access may happen before validation")

        msg = {"schema_version": 1, "operation": "reproject_vector", "params": {"target_crs": 4326},
               "inputs": {"source": f"https://{CKAN}/a.parquet"}, "read_token": make_token("mallory"),
               "output": {"location": LOCATION, "format": "parquet"}}
        out = runner.run_safely(msg, tmp_path, transport=Boom())
        assert out["status"] == "error" and out["code"] == "bad_output"


# --------------------------------------------------------------------------- filter grammar
@pytest.fixture
def df():
    return pd.DataFrame({"index": [0, 1, 2, 3], "name": ["a", "b", "c", None], "n": [1.5, 2.5, None, 4.0],
                         "flag": [True, False, True, True], "GEOID": ["08001", "08013", "08013", "09001"]})


class TestFilterGrammar:
    @pytest.mark.parametrize("text,expected", [
        ("n > 2", [False, True, False, True]),
        ("n >= 2.5 and flag = true", [False, False, False, True]),
        ("name = 'a' or name = \"b\"", [True, True, False, False]),
        ("name != 'a'", [False, True, True, False]),                       # null never matches
        ("GEOID in ['08013', '09001']", [False, True, True, True]),
        ("(n < 2 or n > 3) and flag = true", [True, False, False, True]),
        ("index = 2", [False, False, True, False]),                         # a column literally named index
        ("index in [0, 3]", [True, False, False, True]),
        ("name = 'it\\'s'", [False] * 4),
        ("GEOID <= '08013'", [True, True, True, False]),
        ("index > 0 or n > 0", [True, True, True, True]),
        ("n <= 1e1", [True, True, False, True]),
        ("flag != false", [True, False, True, True]),
    ])
    def test_known_answers(self, df, text, expected):
        assert apply_filter(df, text).tolist() == expected

    @pytest.mark.parametrize("text", [
        "`n` > 1", "n > @x", "@x", "__import__('os')", "__import__ = 1", "__class__ = 1", "n > 1; drop", "n > 1 --",
        "n.real > 1", "n > (1)", "n > 1 + 2", "abs(n) > 1", "n > 1 and", "and n > 1", "n >", "> 1", "n 1", "",
        "   ", "n == 1", "n = = 1", "n in 1", "n in []", "n in [1,", "n in [1 2]", "n like 'a%'", "not n > 1",
        "n > 'a' + 'b'", "n = None", "n = null", "(n > 1", "n > 1)", "name = 'unterminated", "n > 1e999999999", "n < -1e999",
        "n = 99999999999999999999", "x" * 65 + " = 1", "1abc = 1", "n = $x", "n = {1}", "n = [1]", "n > 1 \x00",
        "n > 1\nor 1", "name = 'a' 'b'", "import os", "exec('x')", "lambda: 1", "n > 1 or (", "[n] > 1",
    ])
    def test_code_like_text_is_refused(self, df, text):
        with pytest.raises(ToolkitError) as e:
            apply_filter(df, text)
        assert e.value.code == "bad_filter"

    def test_fields_must_exist_and_geometry_is_not_filterable(self, df):
        with pytest.raises(ToolkitError):
            apply_filter(df, "missing = 1")
        with pytest.raises(ToolkitError):
            apply_filter(df, "n = 1", geometry_column="n")

    def test_type_mismatch_is_refused_not_coerced(self, df):
        for text in ("n = 'a'", "name = 1", "flag = 1", "GEOID = 8001", "n in ['a']"):
            with pytest.raises(ToolkitError):
                apply_filter(df, text)

    def test_caps(self):
        with pytest.raises(ToolkitError):
            parse_filter("n = 1 " + "and n = 1 " * 60)                     # clauses
        with pytest.raises(ToolkitError):
            parse_filter("(" * 12 + "n = 1" + ")" * 12)                    # depth
        with pytest.raises(ToolkitError):
            parse_filter("n in [" + ",".join(["1"] * 1001) + "]")           # in-list
        with pytest.raises(ToolkitError):
            parse_filter("name = '" + "a" * 300 + "'")                      # string value
        with pytest.raises(ToolkitError):
            parse_filter("n = 1 " + " " * 20_100)                             # length
        assert parse_filter("n in [" + ",".join(["1"] * 1000) + "]")[0] == "cmp"

    def test_parsing_never_touches_eval_or_query(self, df, monkeypatch):
        monkeypatch.setattr(pd.DataFrame, "query", lambda *a, **k: pytest.fail("query used"))
        monkeypatch.setattr(pd.DataFrame, "eval", lambda *a, **k: pytest.fail("eval used"))
        apply_filter(df, "n > 1 and name = 'b'")
        src = open(os.path.join(os.path.dirname(__file__), "..", "toolkit", "filters.py")).read()
        code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith(("#", '"""')))
        assert "eval(" not in code.replace("_eval(", "") and ".query(" not in code and "exec(" not in code


# --------------------------------------------------------------------------- catalog
class TestCatalog:
    def test_catalog_matches_allowlist(self):
        assert set(catalog.CATALOG) == set(v.TOOLKIT_OPERATIONS)
        assert set(catalog.CATALOG) <= set(v.ALLOWED_OPERATIONS)

    def test_existing_operations_unchanged(self):
        legacy = {"gdalinfo", "reproject", "cog", "clip", "overviews", "extract_point", "aggregate_gma",
                  "extract_budget_gma", "extract_satthk_gma", "hds_to_geotiff", "hds_aggregate_gma",
                  "rasterize_points", "dis_top_to_geotiff"}
        assert legacy <= set(v.ALLOWED_OPERATIONS) and len(v.ALLOWED_OPERATIONS) == 13 + 8
        assert not legacy & set(catalog.CATALOG)

    def test_entries_are_complete_and_json_serialisable(self):
        listing = catalog.describe()
        json.dumps(listing)
        assert len(listing) == 8
        for op in catalog.CATALOG.values():
            assert callable(op.func) and op.roles and op.output_kind in ("vector", "table", "vector_or_table")
            assert op.params["additionalProperties"] is False and "allow_empty" in op.params["properties"]
            assert all(r["kind"] in ("vector", "table", "vector_or_table", "vector_or_raster", "raster")
                       for r in op.roles.values())

    @pytest.mark.parametrize("op,params", [
        ("reproject_vector", {}), ("reproject_vector", {"target_crs": "4326"}), ("reproject_vector", {"target_crs": 0}),
        ("reproject_vector", {"target_crs": 4326, "extra": 1}), ("reproject_vector", {"target_crs": True}),
        ("join_by_location", {"predicate": "within; drop"}), ("join_by_location", {"how": "outer"}),
        ("join_by_location", {"right_columns": ["a b"]}), ("join_by_location", {"right_columns": ["__x"] * 101}),
        ("filter_by_key", {}), ("filter_by_key", {"key_field": "a-b"}), ("filter_by_key", {"key_field": "k", "key_length": 0}),
        ("sum_by_area", {"values_kind": "mesh"}), ("network_paths", {"mode": "distances", "radius": -1}),
        ("network_paths", {"mode": "x"}), ("cut_to_area", {"where": "a" * 2001}),
    ])
    def test_bad_params_refused(self, op, params):
        with pytest.raises(ToolkitError) as e:
            catalog.validate_params(catalog.CATALOG[op].params, params)
        assert e.value.code == "bad_params"

    def test_unknown_and_missing_roles(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ALLOWED_HOST", CKAN)
        monkeypatch.setenv("TAPIS_BASE_URL", f"https://{TAPIS}")
        base = {"schema_version": 1, "operation": "reproject_vector", "params": {"target_crs": 4326}}
        for inputs in ({}, {"source": f"https://{CKAN}/a.parquet", "extra": f"https://{CKAN}/b.parquet"}):
            out = runner.run_safely({**base, "inputs": inputs}, tmp_path)
            assert out["code"] == "bad_input"

    def test_schema_version_and_operation_checks(self, tmp_path):
        assert runner.run_safely({"operation": "cut_to_area"}, tmp_path)["code"] == "bad_message"
        assert runner.run_safely({"schema_version": 2, "operation": "cut_to_area"}, tmp_path)["code"] == "bad_message"
        assert runner.run_safely({"schema_version": 1, "operation": "gdalinfo"}, tmp_path)["code"] == "bad_operation"


# --------------------------------------------------------------------------- tokens
class TestTokenHygiene:
    def test_scrub_covers_headers_pairs_urls_and_literals(self):
        token = make_token()
        opaque = "opaque-secret-token-value-123"
        register_secret(opaque)
        text = (f"GET failed X-Tapis-Token: {token}; headers={{'X-Tapis-Token': '{opaque}'}} "
                f"url=https://h/x?token={opaque}&a=1 Bearer {token} read_token={token} {opaque}")
        out = scrub(text)
        assert token not in out and opaque not in out and "eyJ" not in out
        for part in token.split("."):
            assert part not in out

    def test_actor_scrub_delegates(self):
        import actor

        token = make_token()
        assert token not in actor._scrub(f"x-tapis-token: {token} token={token}")

    def test_exception_text_with_token_is_scrubbed_in_result(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ALLOWED_HOST", CKAN)
        monkeypatch.setenv("TAPIS_BASE_URL", f"https://{TAPIS}")
        token = make_token()

        class Leaky:
            bytes_read = 0

            def open_ranged(self, uri):
                raise RuntimeError(f"pyarrow failed for header X-Tapis-Token: {token} and {token}")

        msg = {"schema_version": 1, "operation": "reproject_vector", "params": {"target_crs": 4326},
               "inputs": {"source": f"https://{CKAN}/a.parquet"}, "read_token": token}
        out = runner.run_safely(msg, tmp_path, transport=Leaky())
        assert out["status"] == "error" and out["code"] in ("internal", "bad_file")
        assert token not in json.dumps(out) and token.split(".")[1] not in json.dumps(out)

    def test_logging_filter_scrubs_records(self):
        import logging

        from toolkit.runtime import ScrubFilter

        token = make_token()
        rec = logging.LogRecord("x", logging.INFO, "f", 1, "sending %s", (f"Bearer {token}",), None)
        ScrubFilter().filter(rec)
        assert token not in rec.getMessage()

    def test_cli_error_path_leaks_no_token(self, tmp_path):
        token = make_token()
        msg = {"schema_version": 1, "operation": "cut_to_area", "read_token": token,
               "inputs": {"source": f"https://{CKAN}/a.parquet?token={token}"},
               "study_area": GOOD_BBOX, "output": {"location": LOCATION, "format": "parquet"}}
        env = {k: val for k, val in os.environ.items() if k not in ("ALLOWED_HOST", "TAPIS_BASE_URL")}
        env.update({"MSG": json.dumps(msg), "OUTPUT_DIR": str(tmp_path), "TOOLKIT_MEMORY_LIMIT_MB": "0"})
        proc = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "..", "actor.py")],
                              capture_output=True, text=True, env=env, timeout=120)
        assert proc.returncode == 1
        last = json.loads(proc.stdout.strip().splitlines()[-1])
        assert last["status"] == "error" and last["code"] == "allowlist_unset" and last["schema_version"] == 1
        assert token not in proc.stdout + proc.stderr

    def test_toolkit_operation_requires_schema_version(self, tmp_path):
        env = {**os.environ, "MSG": json.dumps({"operation": "cut_to_area", "input_url": "https://x/y"}),
               "OUTPUT_DIR": str(tmp_path), "TOOLKIT_MEMORY_LIMIT_MB": "0"}
        proc = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "..", "actor.py")],
                              capture_output=True, text=True, env=env, timeout=120)
        assert proc.returncode == 1 and json.loads(proc.stdout.strip().splitlines()[-1])["code"] == "bad_message"

    def test_legacy_path_untouched(self, tmp_path):
        env = {**os.environ, "MSG": json.dumps({"operation": "rm -rf", "input_url": "https://x/y"})}
        proc = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "..", "actor.py")],
                              capture_output=True, text=True, env=env, timeout=120)
        assert proc.returncode == 1 and "not allowed" in json.loads(proc.stdout.strip().splitlines()[-1])["message"]


class TestLimits:
    def test_time_limit_raises_timeout(self):
        import time

        from toolkit.runtime import time_limit

        with pytest.raises(ToolkitError) as e:
            with time_limit(1):
                time.sleep(3)
        assert e.value.code == "timeout"

    def test_memory_limit_can_be_disabled_and_is_validated(self, monkeypatch):
        from toolkit.runtime import apply_memory_limit

        monkeypatch.setenv("TOOLKIT_MEMORY_LIMIT_MB", "0")
        assert apply_memory_limit() is False
        monkeypatch.setenv("TOOLKIT_MEMORY_LIMIT_MB", "lots")
        with pytest.raises(ToolkitError):
            apply_memory_limit()

    def test_env_overrides_caps(self, monkeypatch):
        from toolkit.runtime import caps_for

        monkeypatch.setenv("TOOLKIT_MAX_OUTPUT_ROWS", "7")
        assert caps_for({"max_nodes": 5})["max_output_rows"] == 7
        assert caps_for({"max_nodes": 5})["max_nodes"] == 5
