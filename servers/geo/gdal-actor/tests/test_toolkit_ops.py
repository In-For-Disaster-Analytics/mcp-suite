"""Toolkit operations end to end through runner.run (fake transport, no network)."""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

gpd = pytest.importorskip("geopandas")
pytest.importorskip("pyarrow")
pd = pytest.importorskip("pandas")
shapely = pytest.importorskip("shapely")

from toolkit import runner  # noqa: E402
from toolkit.runtime import ToolkitError  # noqa: E402

from tests.toolkit_fixtures import (CKAN, LOCATION, TAPIS, FakeTransport, block_id, grid_blocks,  # noqa: E402
                              make_token, write_geoparquet)

U = f"https://{CKAN}/dataset/x/download/"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("ALLOWED_HOST", CKAN)
    monkeypatch.setenv("TAPIS_BASE_URL", f"https://{TAPIS}")


@pytest.fixture
def blocks(tmp_path):
    path = tmp_path / "blocks.parquet"
    write_geoparquet(grid_blocks(), path)
    return str(path)


def run_op(op, files, params=None, area=None, output=None, tmp_path=None, ranged=True, **extra):
    transport = FakeTransport(files, ranged=ranged)
    msg = {"schema_version": 1, "operation": op, "inputs": {r: u for r, u in extra.pop("inputs").items()},
           "params": params or {}, "read_token": make_token()}
    if area is not None:
        msg["study_area"] = area
    if output is not None:
        msg["output"] = output
    result = runner.run(msg, tmp_path, transport=transport)
    return result, transport


def read_out(result, transport=None):
    import io

    if transport is not None and transport.uploads:
        return gpd.read_parquet(io.BytesIO(transport.uploads[0][3]))
    return gpd.read_parquet(result["output_path"])


def bbox(*b):
    return {"kind": "bbox", "bbox": list(b)}


class TestCutToArea:
    def test_known_answer_and_leading_zero_keys(self, blocks, tmp_path):
        res, t = run_op("cut_to_area", {U + "blocks.parquet": blocks}, {"key_field": "GEOID20"},
                        bbox(-104.995, 40.005, -104.985, 40.015), tmp_path=tmp_path,
                        inputs={"source": U + "blocks.parquet"})
        out = read_out(res)
        assert sorted(out.GEOID20) == sorted(block_id(i * 10 + j) for i in (0, 1) for j in (0, 1))
        assert all(len(g) == 15 and g.startswith("08") for g in out.GEOID20)
        assert out.GEOID20.dtype == object
        assert res["key_types"] == {"GEOID20": "string"}
        assert res["counts"]["rows_out"] == 4 and res["counts"]["rows_in"] == 100
        assert res["crs"] == "EPSG:4326" and len(res["bounds"]) == 4

    def test_reads_only_matching_row_groups(self, blocks, tmp_path):
        res, t = run_op("cut_to_area", {U + "b.parquet": blocks}, {}, bbox(-104.995, 40.005, -104.985, 40.015),
                        tmp_path=tmp_path, inputs={"source": U + "b.parquet"})
        assert res["counts"]["rows_read"] < res["counts"]["rows_in"]
        assert res["counts"]["rows_read"] >= 4
        assert res["bytes_read"] > 0

    def test_boundary_touching_features_are_included(self, blocks, tmp_path):
        res, _ = run_op("cut_to_area", {U + "b.parquet": blocks}, {}, bbox(-104.99, 40.0, -104.98, 40.01),
                        tmp_path=tmp_path, inputs={"source": U + "b.parquet"})
        assert res["counts"]["rows_out"] == 6  # i in 0..2, j in 0..1 (edges shared with the area)

    def test_exact_geometry_after_bbox_prefilter(self, blocks, tmp_path):
        tri = {"kind": "geojson", "geometry": {"type": "Polygon", "coordinates": [
            [[-105, 40], [-104.945, 40], [-105, 40.055], [-105, 40]]]}}
        res, _ = run_op("cut_to_area", {U + "b.parquet": blocks}, {}, tri, tmp_path=tmp_path,
                        inputs={"source": U + "b.parquet"})
        assert res["counts"]["rows_out"] == 21  # i + j <= 5; the bounding box alone would give 36

    def test_fallback_download_when_ranges_unsupported(self, blocks, tmp_path):
        res, _ = run_op("cut_to_area", {U + "b.parquet": blocks}, {}, bbox(-104.995, 40.005, -104.985, 40.015),
                        tmp_path=tmp_path, ranged=False, inputs={"source": U + "b.parquet"})
        assert res["counts"]["rows_out"] == 4

    def test_empty_area_is_an_error_unless_allowed(self, blocks, tmp_path):
        far = bbox(-100.0, 30.0, -99.9, 30.1)
        with pytest.raises(ToolkitError) as e:
            run_op("cut_to_area", {U + "b.parquet": blocks}, {}, far, tmp_path=tmp_path,
                   inputs={"source": U + "b.parquet"})
        assert e.value.code == "empty_input"
        res, _ = run_op("cut_to_area", {U + "b.parquet": blocks}, {"allow_empty": True}, far,
                        tmp_path=tmp_path, inputs={"source": U + "b.parquet"})
        assert res["counts"]["rows_out"] == 0 and res["bounds"] is None
        assert len(read_out(res)) == 0

    def test_zero_row_source_fails(self, tmp_path):
        empty = tmp_path / "e.parquet"
        grid_blocks().iloc[0:0].to_parquet(empty, index=False)
        with pytest.raises(ToolkitError) as e:
            run_op("cut_to_area", {U + "e.parquet": str(empty)}, {}, bbox(-105, 40, -104.9, 40.1),
                   tmp_path=tmp_path, inputs={"source": U + "e.parquet"})
        assert e.value.code == "empty_input"

    def test_missing_crs_fails(self, tmp_path):
        g = grid_blocks().set_crs(None, allow_override=True)
        path = tmp_path / "nocrs.parquet"
        g.to_parquet(path, index=False)
        with pytest.raises(ToolkitError) as e:
            run_op("cut_to_area", {U + "n.parquet": str(path)}, {}, bbox(-105, 40, -104.9, 40.1),
                   tmp_path=tmp_path, inputs={"source": U + "n.parquet"})
        assert e.value.code == "crs_missing"

    def test_area_required(self, blocks, tmp_path):
        with pytest.raises(ToolkitError) as e:
            run_op("cut_to_area", {U + "b.parquet": blocks}, {}, None, tmp_path=tmp_path,
                   inputs={"source": U + "b.parquet"})
        assert e.value.code == "area_required"

    def test_where_filter_applies(self, blocks, tmp_path):
        res, _ = run_op("cut_to_area", {U + "b.parquet": blocks}, {"where": "j = 0"},
                        bbox(-104.995, 40.005, -104.985, 40.015), tmp_path=tmp_path,
                        inputs={"source": U + "b.parquet"})
        assert res["counts"]["rows_out"] == 2

    def test_row_cap_is_checked_before_reading(self, blocks, tmp_path, monkeypatch):
        monkeypatch.setenv("TOOLKIT_MAX_READ_ROWS", "5")
        with pytest.raises(ToolkitError) as e:
            run_op("cut_to_area", {U + "b.parquet": blocks}, {}, bbox(-105, 40, -104.9, 40.1),
                   tmp_path=tmp_path, inputs={"source": U + "b.parquet"})
        assert e.value.code == "cap_exceeded"

    def test_output_upload_and_contract_shape(self, blocks, tmp_path):
        res, t = run_op("cut_to_area", {U + "b.parquet": blocks}, {"key_field": "GEOID20"},
                        bbox(-104.995, 40.005, -104.985, 40.015), output={"location": LOCATION, "format": "parquet"},
                        tmp_path=tmp_path, inputs={"source": U + "b.parquet"})
        assert res["output_location"] == LOCATION + "cut_to_area.parquet"
        assert t.uploads[0][:3] == ("ls6", LOCATION.replace("tapis://ls6", ""), "cut_to_area.parquet")
        assert set(res) == {"schema_version", "status", "operation", "output_location", "counts", "bounds", "crs",
                            "key_types", "bytes_read", "provenance"}
        assert set(res["provenance"]) >= {"inputs", "params", "username", "image", "finished"}
        assert res["provenance"]["username"] == "alice"
        import io, pyarrow.parquet as pq

        meta = pq.ParquetFile(io.BytesIO(t.uploads[0][3])).metadata
        assert meta.num_rows == 4 and b"bbox" in t.uploads[0][3]

    def test_geojson_output(self, blocks, tmp_path):
        res, t = run_op("cut_to_area", {U + "b.parquet": blocks}, {}, bbox(-104.995, 40.005, -104.985, 40.015),
                        output={"location": LOCATION, "format": "geojson"}, tmp_path=tmp_path,
                        inputs={"source": U + "b.parquet"})
        assert res["output_location"].endswith("cut_to_area.geojson")
        assert b"FeatureCollection" in t.uploads[0][3]

    def test_geoparquet_uses_1000_row_groups(self, tmp_path):
        import pyarrow.parquet as pq

        big = grid_blocks(40)  # 1,600 rows
        src = tmp_path / "big.parquet"
        write_geoparquet(big, src, row_group_size=400)
        res, _ = run_op("cut_to_area", {U + "big.parquet": str(src)}, {}, bbox(-105, 40, -104.6, 40.4),
                        tmp_path=tmp_path, inputs={"source": U + "big.parquet"})
        meta = pq.ParquetFile(res["output_path"]).metadata
        assert meta.num_rows == 1600 and meta.num_row_groups == 2
        assert meta.row_group(0).num_rows == 1000


class TestFilterByKey:
    @pytest.fixture
    def housing(self, tmp_path):
        df = pd.DataFrame({"blockid": [block_id(0), block_id(1), block_id(55), block_id(0)],
                           "units": [1, 2, 3, 4]})
        path = tmp_path / "h.parquet"
        df.to_parquet(path, index=False)
        return str(path)

    def test_keys_from_input_column(self, blocks, housing, tmp_path):
        res, _ = run_op("filter_by_key", {U + "h.parquet": housing, U + "b.parquet": blocks},
                        {"key_field": "blockid", "keys_field": "GEOID20", "key_length": 15},
                        inputs={"source": U + "h.parquet", "keys": U + "b.parquet"}, tmp_path=tmp_path)
        assert res["counts"]["rows_out"] == 4 and res["key_types"] == {"blockid": "string"}

    def test_keys_from_param_list(self, housing, tmp_path):
        res, _ = run_op("filter_by_key", {U + "h.parquet": housing},
                        {"key_field": "blockid", "keys": [block_id(0), block_id(55)], "key_length": 15},
                        inputs={"source": U + "h.parquet"}, tmp_path=tmp_path)
        out = pd.read_parquet(res["output_path"])
        assert list(out.units) == [1, 3, 4]
        assert not hasattr(out, "geometry")

    def test_dropped_leading_zero_is_rejected_not_matched(self, housing, tmp_path):
        with pytest.raises(ToolkitError) as e:
            run_op("filter_by_key", {U + "h.parquet": housing},
                   {"key_field": "blockid", "keys": ["8013000000000"], "key_length": 15},
                   inputs={"source": U + "h.parquet"}, tmp_path=tmp_path)
        assert e.value.code == "bad_key"

    def test_float_key_column_rejected(self, tmp_path):
        p = tmp_path / "f.parquet"
        pd.DataFrame({"k": [1.0, 2.0]}).to_parquet(p, index=False)
        with pytest.raises(ToolkitError) as e:
            run_op("filter_by_key", {U + "f.parquet": str(p)}, {"key_field": "k", "keys": ["1"]},
                   inputs={"source": U + "f.parquet"}, tmp_path=tmp_path)
        assert e.value.code == "bad_key_type"

    def test_needs_exactly_one_key_source(self, housing, tmp_path):
        with pytest.raises(ToolkitError):
            run_op("filter_by_key", {U + "h.parquet": housing}, {"key_field": "blockid"},
                   inputs={"source": U + "h.parquet"}, tmp_path=tmp_path)

    def test_no_match_gives_empty_result(self, housing, tmp_path):
        res, _ = run_op("filter_by_key", {U + "h.parquet": housing},
                        {"key_field": "blockid", "keys": [block_id(99)]},
                        inputs={"source": U + "h.parquet"}, tmp_path=tmp_path)
        assert res["counts"]["rows_out"] == 0 and res["counts"]["rows_in"] == 4


class TestReprojectVector:
    def test_utm_known_coordinate(self, tmp_path):
        pts = gpd.GeoDataFrame({"id": [1]}, geometry=[shapely.Point(-105, 40)], crs=4326)
        p = tmp_path / "p.parquet"
        write_geoparquet(pts, p)
        res, _ = run_op("reproject_vector", {U + "p.parquet": str(p)}, {"target_crs": 26913},
                        inputs={"source": U + "p.parquet"}, tmp_path=tmp_path)
        out = read_out(res)
        assert res["crs"] == "EPSG:26913"
        assert abs(out.geometry.x[0] - 500000) < 0.01  # -105 is UTM 13N's central meridian

    def test_unknown_epsg(self, tmp_path):
        p = tmp_path / "p.parquet"
        write_geoparquet(grid_blocks(2), p)
        with pytest.raises(ToolkitError) as e:
            run_op("reproject_vector", {U + "p.parquet": str(p)}, {"target_crs": 999998},
                   inputs={"source": U + "p.parquet"}, tmp_path=tmp_path)
        assert e.value.code == "bad_crs"


class TestJoins:
    @pytest.fixture
    def files(self, tmp_path):
        pts = gpd.GeoDataFrame({"pid": ["a", "b", "c"], "v": [1.0, 2.0, 4.0]}, crs=4326, geometry=[
            shapely.Point(-104.995, 40.005), shapely.Point(-104.985, 40.005), shapely.Point(-99, 30)])
        (tmp_path / "pts.parquet").parent.mkdir(exist_ok=True)
        write_geoparquet(pts, tmp_path / "pts.parquet")
        write_geoparquet(grid_blocks(), tmp_path / "blocks.parquet")
        return {U + "pts.parquet": str(tmp_path / "pts.parquet"), U + "blocks.parquet": str(tmp_path / "blocks.parquet")}

    def test_join_by_location_inner_and_left(self, files, tmp_path):
        ins = {"left": U + "pts.parquet", "right": U + "blocks.parquet"}
        res, _ = run_op("join_by_location", files, {"predicate": "within", "right_columns": ["GEOID20"]},
                        inputs=ins, tmp_path=tmp_path)
        out = read_out(res)
        assert list(out.pid) == ["a", "b"] and "index_right" not in out.columns
        assert list(out.GEOID20) == [block_id(0), block_id(10)]
        res, _ = run_op("join_by_location", files, {"predicate": "within", "how": "left",
                                                    "right_columns": ["GEOID20"]}, inputs=ins, tmp_path=tmp_path)
        out = read_out(res)
        assert list(out.pid) == ["a", "b", "c"] and out.GEOID20.isna().tolist() == [False, False, True]

    def test_predicate_allowlist(self, files, tmp_path):
        with pytest.raises(ToolkitError) as e:
            run_op("join_by_location", files, {"predicate": "dwithin; drop"},
                   inputs={"left": U + "pts.parquet", "right": U + "blocks.parquet"}, tmp_path=tmp_path)
        assert e.value.code == "bad_params"

    def test_join_by_attribute_keeps_leading_zero_keys(self, tmp_path):
        left = pd.DataFrame({"blockid": [block_id(1), block_id(2), block_id(3)], "n": [1, 2, 3]})
        right = pd.DataFrame({"GEOID": [block_id(1), block_id(3)], "share": [0.5, 0.25]})
        left.to_parquet(tmp_path / "l.parquet", index=False)
        right.to_parquet(tmp_path / "r.parquet", index=False)
        files = {U + "l.parquet": str(tmp_path / "l.parquet"), U + "r.parquet": str(tmp_path / "r.parquet")}
        ins = {"left": U + "l.parquet", "right": U + "r.parquet"}
        res, _ = run_op("join_by_attribute", files, {"left_key": "blockid", "right_key": "GEOID", "key_length": 15},
                        inputs=ins, tmp_path=tmp_path)
        out = pd.read_parquet(res["output_path"])
        assert list(out.blockid) == [block_id(1), block_id(3)] and list(out.share) == [0.5, 0.25]
        assert res["key_types"] == {"blockid": "string", "GEOID": "string"}
        res, _ = run_op("join_by_attribute", files, {"left_key": "blockid", "right_key": "GEOID", "how": "left"},
                        inputs=ins, tmp_path=tmp_path)
        assert pd.read_parquet(res["output_path"]).share.isna().tolist() == [False, True, False]

    def test_duplicate_right_keys_refused(self, tmp_path):
        pd.DataFrame({"k": ["a", "b"]}).to_parquet(tmp_path / "l.parquet", index=False)
        pd.DataFrame({"k": ["a", "a"], "x": [1, 2]}).to_parquet(tmp_path / "r.parquet", index=False)
        files = {U + "l.parquet": str(tmp_path / "l.parquet"), U + "r.parquet": str(tmp_path / "r.parquet")}
        with pytest.raises(Exception):
            run_op("join_by_attribute", files, {"left_key": "k"},
                   inputs={"left": U + "l.parquet", "right": U + "r.parquet"}, tmp_path=tmp_path)

    def test_join_keeps_left_geometry(self, tmp_path):
        write_geoparquet(grid_blocks(2), tmp_path / "l.parquet")
        pd.DataFrame({"GEOID20": [block_id(0), block_id(1)], "pop": [10, 20]}).to_parquet(tmp_path / "r.parquet",
                                                                                         index=False)
        files = {U + "l.parquet": str(tmp_path / "l.parquet"), U + "r.parquet": str(tmp_path / "r.parquet")}
        res, _ = run_op("join_by_attribute", files, {"left_key": "GEOID20"},
                        inputs={"left": U + "l.parquet", "right": U + "r.parquet"}, tmp_path=tmp_path)
        out = read_out(res)
        assert len(out) == 2 and out.crs.to_epsg() == 4326 and set(out["pop"]) == {10, 20}


class TestSumByArea:
    def test_vector_totals_per_zone(self, tmp_path):
        zones = gpd.GeoDataFrame({"zid": ["z1", "z2", "z3"]}, crs=4326, geometry=[
            shapely.box(0, 0, 1, 1), shapely.box(1, 0, 2, 1), shapely.box(5, 5, 6, 6)])
        pts = gpd.GeoDataFrame({"pop": [1, 2, 3, 10]}, crs=4326, geometry=[
            shapely.Point(0.5, 0.5), shapely.Point(0.2, 0.2), shapely.Point(1.5, 0.5), shapely.Point(9, 9)])
        write_geoparquet(zones, tmp_path / "z.parquet")
        write_geoparquet(pts, tmp_path / "p.parquet")
        files = {U + "z.parquet": str(tmp_path / "z.parquet"), U + "p.parquet": str(tmp_path / "p.parquet")}
        res, _ = run_op("sum_by_area", files, {"values_kind": "vector", "value_fields": ["pop"]},
                        inputs={"zones": U + "z.parquet", "values": U + "p.parquet"}, tmp_path=tmp_path)
        out = read_out(res).sort_values("zid")
        assert list(out.pop_sum) == [3, 3, 0] and list(out.n_features) == [2, 1, 0]

    def test_polygon_values_count_once(self, tmp_path):
        zones = gpd.GeoDataFrame({"zid": ["a", "b"]}, crs=4326,
                                 geometry=[shapely.box(0, 0, 1, 1), shapely.box(1, 0, 2, 1)])
        straddler = gpd.GeoDataFrame({"n": [5]}, crs=4326, geometry=[shapely.box(0.8, 0.2, 1.4, 0.6)])
        write_geoparquet(zones, tmp_path / "z.parquet")
        write_geoparquet(straddler, tmp_path / "s.parquet")
        files = {U + "z.parquet": str(tmp_path / "z.parquet"), U + "s.parquet": str(tmp_path / "s.parquet")}
        res, _ = run_op("sum_by_area", files, {"values_kind": "vector", "value_fields": ["n"]},
                        inputs={"zones": U + "z.parquet", "values": U + "s.parquet"}, tmp_path=tmp_path)
        assert read_out(res).n_sum.sum() == 5  # representative point lands in exactly one zone

    def test_raster_values_per_polygon(self, tmp_path):
        import numpy as np
        import rasterio
        from rasterio.transform import from_origin

        data = np.arange(1, 17, dtype="float32").reshape(4, 4)
        tif = tmp_path / "v.tif"
        with rasterio.open(tif, "w", driver="GTiff", height=4, width=4, count=1, dtype="float32", crs="EPSG:4326",
                           transform=from_origin(0, 4, 1, 1), nodata=-9999) as dst:
            dst.write(data, 1)
        zones = gpd.GeoDataFrame({"zid": ["top_left", "outside"]}, crs=4326,
                                 geometry=[shapely.box(0.1, 2.1, 1.9, 3.9), shapely.box(10, 10, 11, 11)])
        write_geoparquet(zones, tmp_path / "z.parquet")
        files = {U + "z.parquet": str(tmp_path / "z.parquet"), U + "v.tif": str(tif)}
        res, _ = run_op("sum_by_area", files, {"values_kind": "raster", "stats": ["sum", "count", "mean"]},
                        inputs={"zones": U + "z.parquet", "values": U + "v.tif"}, tmp_path=tmp_path)
        out = read_out(res).set_index("zid")
        assert out.loc["top_left", "raster_sum"] == 1 + 2 + 5 + 6 and out.loc["top_left", "raster_count"] == 4
        assert out.loc["outside", "raster_sum"] == 0 and out.loc["outside", "raster_count"] == 0
        assert np.isnan(out.loc["outside", "raster_mean"])


class TestNetworkPaths:
    @pytest.fixture
    def files(self, tmp_path):
        from shapely.geometry import LineString

        a, b, c, d, e = (500000, 4400000), (500100, 4400000), (500300, 4400000), (500000, 4400500), (501000, 4401000)
        net = gpd.GeoDataFrame({"speed": [1.0, 1.0, 5.0, 1.0]}, crs=26913, geometry=[
            LineString([a, b]), LineString([b, c]), LineString([a, c]), LineString([d, (500050, 4400500)])])
        pts = gpd.GeoDataFrame({"name": ["A", "C", "D"]}, crs=26913,
                               geometry=[shapely.Point(500001, 4400001), shapely.Point(500299, 4400000),
                                         shapely.Point(500001, 4400500)])
        write_geoparquet(net, tmp_path / "n.parquet")
        write_geoparquet(pts, tmp_path / "p.parquet")
        return {U + "n.parquet": str(tmp_path / "n.parquet"), U + "p.parquet": str(tmp_path / "p.parquet")}

    def test_shortest_path_distances(self, files, tmp_path):
        res, _ = run_op("network_paths", files, {"mode": "distances", "id_field": "name"},
                        inputs={"network": U + "n.parquet", "points": U + "p.parquet"}, tmp_path=tmp_path)
        d = pd.read_parquet(res["output_path"]).set_index(["origin_id", "target_id"]).distance
        assert d[("A", "C")] == pytest.approx(300.0)  # via B (100 + 200), not the 500 m direct line
        assert d[("A", "A")] == 0
        assert pd.isna(d[("A", "D")])  # D sits on a separate, unconnected piece of network
        assert res["key_types"] == {"name": "string"}

    def test_cost_field_changes_route(self, files, tmp_path):
        res, _ = run_op("network_paths", files, {"mode": "distances", "cost_field": "speed", "id_field": "name"},
                        inputs={"network": U + "n.parquet", "points": U + "p.parquet"}, tmp_path=tmp_path)
        d = pd.read_parquet(res["output_path"]).set_index(["origin_id", "target_id"]).distance
        assert d[("A", "C")] == 2.0  # A-B-C costs 1 + 1; the direct A-C line costs 5

    def test_service_area(self, files, tmp_path):
        res, _ = run_op("network_paths", files, {"mode": "service_area", "radius": 150, "buffer": 10,
                                                 "id_field": "name"},
                        inputs={"network": U + "n.parquet", "points": U + "p.parquet"}, tmp_path=tmp_path)
        out = read_out(res).set_index("origin_id")
        assert res["crs"] == "EPSG:26913"
        assert out.loc["A", "n_nodes"] == 2  # A and B are within 150 m; C is 300 m away
        bounds = out.loc["A"].geometry.bounds
        assert bounds[2] == pytest.approx(500110, abs=0.01)  # edge A-B plus 10 m buffer

    def test_unsnapped_point(self, files, tmp_path):
        with pytest.raises(ToolkitError) as e:
            run_op("network_paths", files, {"mode": "distances", "max_snap_distance": 0.5},
                   inputs={"network": U + "n.parquet", "points": U + "p.parquet"}, tmp_path=tmp_path)
        assert e.value.code == "unsnapped_point"

    @pytest.mark.parametrize("cap_var,value", [("TOOLKIT_MAX_EDGES", "2"), ("TOOLKIT_MAX_SOURCES", "1"),
                                           ("TOOLKIT_MAX_PAIRS", "3"), ("TOOLKIT_MAX_NODES", "2")])
    def test_caps(self, files, tmp_path, monkeypatch, cap_var, value):
        monkeypatch.setenv(cap_var, value)
        with pytest.raises(ToolkitError) as e:
            run_op("network_paths", files, {"mode": "distances"},
                   inputs={"network": U + "n.parquet", "points": U + "p.parquet"}, tmp_path=tmp_path)
        assert e.value.code == "cap_exceeded"

    def test_radius_cap(self, files, tmp_path, monkeypatch):
        monkeypatch.setenv("TOOLKIT_MAX_RADIUS", "100")
        with pytest.raises(ToolkitError) as e:
            run_op("network_paths", files, {"mode": "service_area", "radius": 150},
                   inputs={"network": U + "n.parquet", "points": U + "p.parquet"}, tmp_path=tmp_path)
        assert e.value.code == "cap_exceeded"
