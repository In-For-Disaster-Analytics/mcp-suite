"""expand_counts and CSV output, end to end through runner.run (fake transport, no network).

Counts are synthetic; the cell layout mirrors the Census H12 / H5 design in
docs/design/2026-12-12-geospatial-toolkit.md section 11, trimmed to a few cells.
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

gpd = pytest.importorskip("geopandas")
pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from toolkit import catalog, runner  # noqa: E402
from toolkit.runtime import ToolkitError  # noqa: E402

from tests.toolkit_fixtures import (CKAN, LOCATION, TAPIS, FakeTransport, block_id, grid_blocks,  # noqa: E402
                                    make_token, write_geoparquet)

U = f"https://{CKAN}/dataset/x/download/"

# owner 1 person, owner 7+, renter 2 people, vacant for rent
FIELDS = ["ownershp", "vacancy", "numprec"]
CELLS = [
    {"column": "own1", "values": [1, 0, 1]},
    {"column": "own7", "values": [1, 0, 7]},
    {"column": "rent2", "values": [2, 0, 2]},
    {"column": "vac_rent", "values": [None, 1, 0]},
]
PARAMS = {"key_field": "GEOID20", "key_length": 15, "fields": FIELDS, "cells": CELLS,
          "id_field": "huid", "id_separator": "H", "key_prefixes": [{"name": "bgid", "length": 12}]}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("ALLOWED_HOST", CKAN)
    monkeypatch.setenv("TAPIS_BASE_URL", f"https://{TAPIS}")


def counts_frame(rows):
    """rows: list of (block number, own1, own7, rent2, vac_rent)."""
    return pd.DataFrame(rows, columns=["n", "own1", "own7", "rent2", "vac_rent"]).assign(
        GEOID20=lambda d: d.n.map(block_id)).drop(columns="n")


@pytest.fixture
def table(tmp_path):
    # given out of key order on purpose; block 3 has no homes
    path = tmp_path / "c.parquet"
    counts_frame([(2, 0, 1, 1, 0), (1, 2, 0, 1, 1), (3, 0, 0, 0, 0)]).to_parquet(path, index=False)
    return str(path)


def run_op(files, params, tmp_path, output=None, output_format=None):
    transport = FakeTransport(files)
    msg = {"schema_version": 1, "operation": "expand_counts", "inputs": {"source": next(iter(files))},
           "params": params, "read_token": make_token()}
    if output is not None:
        msg["output"] = output
    if output_format is not None:
        msg["output_format"] = output_format
    return runner.run(msg, tmp_path, transport=transport), transport


class TestExpandCounts:
    def test_known_rows_per_cell(self, table, tmp_path):
        res, _ = run_op({U + "c.parquet": table}, PARAMS, tmp_path)
        out = pd.read_parquet(res["output_path"])
        b1, b2 = block_id(1), block_id(2)
        assert list(out.huid) == [f"{b1}H0001", f"{b1}H0002", f"{b1}H0003", f"{b1}H0004",
                                  f"{b2}H0001", f"{b2}H0002"]
        assert list(out.GEOID20) == [b1] * 4 + [b2] * 2
        assert list(out.bgid) == [b1[:12]] * 4 + [b2[:12]] * 2
        assert list(out.ownershp.astype(object).where(out.ownershp.notna(), None)) == [1, 1, 2, None, 1, 2]
        assert list(out.vacancy) == [0, 0, 0, 1, 0, 0]
        assert list(out.numprec) == [1, 1, 2, 0, 7, 2]

    def test_total_rows_equal_sum_of_counts(self, table, tmp_path):
        res, _ = run_op({U + "c.parquet": table}, PARAMS, tmp_path)
        assert res["counts"]["rows_out"] == 6 and res["counts"]["rows_in"] == 3
        assert res["key_types"] == {"huid": "string", "GEOID20": "string", "bgid": "string"}
        assert res["crs"] is None and res["bounds"] is None

    def test_same_output_every_run(self, table, tmp_path):
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        a, _ = run_op({U + "c.parquet": table}, PARAMS, tmp_path / "a")
        b, _ = run_op({U + "c.parquet": table}, PARAMS, tmp_path / "b")
        assert pd.read_parquet(a["output_path"]).equals(pd.read_parquet(b["output_path"]))

    def test_leading_zero_keys_stay_text(self, table, tmp_path):
        res, _ = run_op({U + "c.parquet": table}, PARAMS, tmp_path)
        out = pd.read_parquet(res["output_path"])
        assert out.GEOID20.str.startswith("08").all() and out.GEOID20.str.len().eq(15).all()

    def test_carry_fields_and_vector_source(self, tmp_path):
        blocks = grid_blocks(2).assign(own1=[1, 0, 2, 0], own7=0, rent2=0, vac_rent=0)
        path = tmp_path / "b.parquet"
        write_geoparquet(blocks, path)
        res, _ = run_op({U + "b.parquet": str(path)}, {**PARAMS, "carry_fields": ["i"]}, tmp_path)
        out = pd.read_parquet(res["output_path"])
        assert len(out) == 3 and "geometry" not in out.columns
        assert list(out.i) == [0, 1, 1]

    def test_key_renamed_for_the_model(self, table, tmp_path):
        res, _ = run_op({U + "c.parquet": table}, {**PARAMS, "key_output": "blockid"}, tmp_path)
        out = pd.read_parquet(res["output_path"])
        assert "blockid" in out.columns and "GEOID20" not in out.columns
        assert res["key_types"]["blockid"] == "string" and out.blockid.iloc[0] == block_id(1)

    def test_text_field_values(self, table, tmp_path):
        params = {**PARAMS, "fields": ["tenure"], "cells": [
            {"column": "own1", "values": ["owner"]}, {"column": "rent2", "values": ["renter"]}]}
        res, _ = run_op({U + "c.parquet": table}, params, tmp_path)
        assert list(pd.read_parquet(res["output_path"]).tenure) == ["owner", "owner", "renter", "renter"]

    @pytest.mark.parametrize("column, values, code", [
        ("own1", [1.0, 0.0, 0.0], "bad_count"),          # float counts
        ("own1", [1, -1, 0], "bad_count"),              # negative
        ("own1", [1, None, 0], "bad_count"),            # blank (becomes float/object)
    ])
    def test_bad_counts_refused(self, tmp_path, column, values, code):
        df = counts_frame([(1, 0, 0, 0, 0), (2, 0, 0, 0, 0), (3, 0, 0, 0, 0)])
        df[column] = values
        path = tmp_path / "c.parquet"
        df.to_parquet(path, index=False)
        with pytest.raises(ToolkitError) as e:
            run_op({U + "c.parquet": str(path)}, PARAMS, tmp_path)
        assert e.value.code == code

    def test_duplicate_key_refused(self, tmp_path):
        path = tmp_path / "c.parquet"
        counts_frame([(1, 1, 0, 0, 0), (1, 1, 0, 0, 0)]).to_parquet(path, index=False)
        with pytest.raises(ToolkitError) as e:
            run_op({U + "c.parquet": str(path)}, PARAMS, tmp_path)
        assert e.value.code == "duplicate_key"

    def test_lost_leading_zero_refused(self, tmp_path):
        df = counts_frame([(1, 1, 0, 0, 0)])
        df["GEOID20"] = df.GEOID20.str.lstrip("0")
        path = tmp_path / "c.parquet"
        df.to_parquet(path, index=False)
        with pytest.raises(ToolkitError) as e:
            run_op({U + "c.parquet": str(path)}, PARAMS, tmp_path)
        assert e.value.code == "bad_key"

    def test_cap_checked_before_expanding(self, table, tmp_path, monkeypatch):
        monkeypatch.setenv("TOOLKIT_MAX_OUTPUT_ROWS", "5")
        with pytest.raises(ToolkitError) as e:
            run_op({U + "c.parquet": table}, PARAMS, tmp_path)
        assert e.value.code == "cap_exceeded" and "expansion gives 6 rows" in e.value.message

    def test_id_width_too_small_refused(self, tmp_path):
        path = tmp_path / "big.parquet"
        counts_frame([(1, 10, 0, 0, 0)]).to_parquet(path, index=False)
        with pytest.raises(ToolkitError) as e:
            run_op({U + "big.parquet": str(path)}, {**PARAMS, "id_width": 1}, tmp_path)
        assert e.value.code == "bad_params" and "id_width" in e.value.message

    @pytest.mark.parametrize("change, text", [
        ({"cells": [{"column": "own1", "values": [1, 0]}]}, "has 2 values"),
        ({"cells": [{"column": "own1", "values": [1, 0, 1]}, {"column": "own1", "values": [2, 0, 1]}]},
         "more than one cell"),
        ({"fields": ["ownershp", "vacancy", "GEOID20"]}, "used twice"),
        ({"cells": [{"column": "own1", "values": [1, 0, 1]}, {"column": "rent2", "values": ["r", 0, 2]}]},
         "mixes text and integer"),
        ({"cells": [{"column": "nope", "values": [1, 0, 1]}]}, "no column"),
    ])
    def test_bad_params_refused(self, table, tmp_path, change, text):
        with pytest.raises(ToolkitError) as e:
            run_op({U + "c.parquet": table}, {**PARAMS, **change}, tmp_path)
        assert text in e.value.message


class TestParamsSchema:
    def test_value_types(self):
        schema = catalog.CATALOG["expand_counts"].params
        catalog.validate_params(schema, PARAMS)
        for bad in (1.5, True, [1], {"a": 1}, "x" * 65):
            with pytest.raises(ToolkitError):
                catalog.validate_params(schema, {**PARAMS, "cells": [{"column": "own1", "values": [bad, 0, 1]}]})

    def test_unknown_cell_key_refused(self):
        schema = catalog.CATALOG["expand_counts"].params
        with pytest.raises(ToolkitError):
            catalog.validate_params(schema, {**PARAMS, "cells": [{"column": "own1", "values": [1, 0, 1], "x": 1}]})


class TestCsvOutput:
    def test_table_to_csv_by_hand(self, table, tmp_path):
        res, _ = run_op({U + "c.parquet": table}, PARAMS, tmp_path, output_format="csv")
        assert res["output_path"].endswith("expand_counts.csv")
        out = pd.read_csv(res["output_path"], dtype={"GEOID20": str, "bgid": str, "huid": str})
        assert list(out.columns) == ["huid", "GEOID20", "bgid", "ownershp", "vacancy", "numprec"]
        assert out.GEOID20.iloc[0] == block_id(1) and len(out) == 6

    def test_csv_upload_inside_a_run(self, table, tmp_path):
        res, transport = run_op({U + "c.parquet": table}, PARAMS, tmp_path,
                                output={"location": LOCATION, "format": "csv"})
        assert res["output_location"] == LOCATION + "expand_counts.csv"
        system, _, name, body = transport.uploads[0]
        assert system == "ls6" and name == "expand_counts.csv"
        assert body.decode().splitlines()[0] == "huid,GEOID20,bgid,ownershp,vacancy,numprec"

    def test_vector_to_csv_drops_geometry(self, tmp_path):
        path = tmp_path / "b.parquet"
        write_geoparquet(grid_blocks(2), path)
        msg = {"schema_version": 1, "operation": "cut_to_area", "inputs": {"source": U + "b.parquet"},
               "params": {}, "read_token": make_token(), "output_format": "csv",
               "study_area": {"kind": "bbox", "bbox": [-105.0, 40.0, -104.99, 40.02]}}
        res = runner.run(msg, tmp_path, transport=FakeTransport({U + "b.parquet": str(path)}))
        out = pd.read_csv(res["output_path"], dtype={"GEOID20": str})
        assert "geometry" not in out.columns and "bbox" not in out.columns
        assert out.GEOID20.str.startswith("08").all()

    def test_unknown_format_refused(self, table, tmp_path):
        with pytest.raises(ToolkitError) as e:
            run_op({U + "c.parquet": table}, PARAMS, tmp_path, output_format="xlsx")
        assert e.value.code == "bad_output"
