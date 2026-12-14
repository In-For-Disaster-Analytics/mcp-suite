"""Vector operations. Each takes (inputs, params, area, caps) and returns OpResult.

``inputs`` maps role -> io.Loaded. Params are already schema-validated by the
catalog; operations still check that named columns exist.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .filters import apply_filter
from .io import Loaded, key_category
from .runtime import ToolkitError


@dataclass
class OpResult:
    frame: Any
    key_types: dict[str, str] = field(default_factory=dict)


def _geom_name(frame) -> str:  # noqa: ANN001
    return frame.geometry.name


def _require_columns(frame, names, role: str) -> None:  # noqa: ANN001
    missing = [n for n in names if n not in frame.columns]
    if missing:
        raise ToolkitError("missing_column", f"{role} has no column(s) {missing}")


def key_values(frame, name: str, role: str, key_length: int | None = None):  # noqa: ANN001
    """Keys as strings. Only text and integer columns qualify (floats lose leading zeros)."""
    _require_columns(frame, [name], role)
    series = frame[name]
    cat = key_category(series)
    if cat not in ("string", "integer"):
        raise ToolkitError("bad_key_type", f"{role}.{name} is {cat}; keys must be text or integer columns")
    out = series.where(series.notna(), None)
    out = out.astype(str).where(series.notna(), None) if cat == "integer" else out
    if key_length is not None:
        bad = out.dropna().map(len) != key_length
        if bad.any():
            raise ToolkitError("bad_key", f"{role}.{name} has values that are not {key_length} characters")
    return out


def _apply_where(frame, where: str | None):  # noqa: ANN001
    if not where:
        return frame
    geom = _geom_name(frame) if hasattr(frame, "geometry") else None
    return frame[apply_filter(frame, where, geometry_column=geom)]


# ---------------------------------------------------------------------------


def cut_to_area(inputs: dict[str, Loaded], params: dict, area, caps: dict) -> OpResult:  # noqa: ANN001
    """Whole features that intersect the study area (exact test after any bbox prefilter)."""
    if area is None:
        raise ToolkitError("area_required", "cut_to_area needs a study_area")
    frame = _apply_where(inputs["source"].frame, params.get("where"))
    mask = frame.geometry.intersects(area.in_crs(frame.crs))
    out = frame[mask.to_numpy()].reset_index(drop=True)
    kt = {}
    if params.get("key_field"):
        _require_columns(out, [params["key_field"]], "source")
        kt[params["key_field"]] = key_category(out[params["key_field"]])
    return OpResult(out, kt)


def filter_by_key(inputs: dict[str, Loaded], params: dict, area, caps: dict) -> OpResult:  # noqa: ANN001
    """Keep source rows whose key is in another input's key column or in params.keys."""
    key_field = params["key_field"]
    length = params.get("key_length")
    has_input, has_list = "keys" in inputs, "keys" in params
    if has_input == has_list:
        raise ToolkitError("bad_params", "give exactly one of inputs.keys or params.keys")
    if has_input:
        keys_field = params.get("keys_field", key_field)
        keyset = set(key_values(inputs["keys"].frame, keys_field, "keys", length).dropna())
    else:
        keyset = set()
        for k in params["keys"]:
            if length is not None and len(k) != length:
                raise ToolkitError("bad_key", f"params.keys has a value that is not {length} characters")
            keyset.add(k)
    src = inputs["source"].frame
    src = _apply_where(src, params.get("where"))
    skeys = key_values(src, key_field, "source", length)
    out = src[skeys.isin(keyset).to_numpy()].reset_index(drop=True)
    return OpResult(out, {key_field: key_category(src[key_field])})


def reproject_vector(inputs: dict[str, Loaded], params: dict, area, caps: dict) -> OpResult:  # noqa: ANN001
    import pyproj

    frame = inputs["source"].frame
    try:
        crs = pyproj.CRS.from_epsg(params["target_crs"])
    except pyproj.exceptions.CRSError:
        raise ToolkitError("bad_crs", f"unknown EPSG code {params['target_crs']}") from None
    return OpResult(frame.to_crs(crs).reset_index(drop=True))


def _drop_index_right(joined, how: str):  # noqa: ANN001
    import numpy as np

    order = np.lexsort((joined["index_right"].fillna(-1).to_numpy(), joined.index.to_numpy()))
    return joined.iloc[order].drop(columns=["index_right"]).reset_index(drop=True)


def join_by_location(inputs: dict[str, Loaded], params: dict, area, caps: dict) -> OpResult:  # noqa: ANN001
    import geopandas as gpd

    left = inputs["left"].frame.reset_index(drop=True)
    right = inputs["right"].frame.reset_index(drop=True)
    if left.crs != right.crs:
        right = right.to_crs(left.crs)
    cols = params.get("right_columns")
    if cols is not None:
        _require_columns(right, cols, "right")
        right = right[[*cols, _geom_name(right)]]
    how = params.get("how", "inner")
    joined = gpd.sjoin(left, right, how=how, predicate=params.get("predicate", "intersects"),
                       lsuffix="left", rsuffix="right")
    out = _drop_index_right(joined, how)
    if len(out) > caps["max_output_rows"]:
        raise ToolkitError("cap_exceeded", f"join produced {len(out)} rows; cap is {caps['max_output_rows']}")
    return OpResult(out)


def join_by_attribute(inputs: dict[str, Loaded], params: dict, area, caps: dict) -> OpResult:  # noqa: ANN001
    import pandas as pd

    lk, rk = params["left_key"], params.get("right_key", params["left_key"])
    length = params.get("key_length")
    left = inputs["left"].frame.reset_index(drop=True)
    right = inputs["right"].frame
    if hasattr(right, "geometry") and getattr(right, "_geometry_column_name", None):
        right = pd.DataFrame(right.drop(columns=[_geom_name(right)]))
    right = right.reset_index(drop=True)
    cols = params.get("right_columns")
    if cols is not None:
        _require_columns(right, cols, "right")
    left_keys = key_values(left, lk, "left", length)
    right_keys = key_values(right, rk, "right", length)
    keep = [c for c in (cols if cols is not None else right.columns) if c != rk]
    r = right[keep].copy()
    r["__join_key__"] = right_keys.to_numpy()
    r = r[r["__join_key__"].notna()]
    merged = left.assign(__join_key__=left_keys.to_numpy()).merge(
        r, on="__join_key__", how=params.get("how", "inner"),
        validate=params.get("validate", "many_to_one"), suffixes=("", "_right"))
    merged = merged.drop(columns=["__join_key__"])
    if hasattr(left, "geometry"):
        import geopandas as gpd

        merged = gpd.GeoDataFrame(merged, geometry=_geom_name(left), crs=left.crs)
    if len(merged) > caps["max_output_rows"]:
        raise ToolkitError("cap_exceeded", f"join produced {len(merged)} rows; cap is {caps['max_output_rows']}")
    return OpResult(merged.reset_index(drop=True),
                    {lk: key_category(left[lk]), **({rk: key_category(right[rk])} if rk != lk else {})})


def _sum_vector(zones, values, params: dict):  # noqa: ANN001
    import geopandas as gpd

    fields = params.get("value_fields")
    if not fields:
        raise ToolkitError("bad_params", "value_fields is required when values_kind is vector")
    _require_columns(values, fields, "values")
    for f in fields:
        if key_category(values[f]) not in ("integer", "float"):
            raise ToolkitError("bad_value_type", f"values.{f} is not numeric")
    values = _apply_where(values, params.get("where")).reset_index(drop=True)
    if values.crs != zones.crs:
        values = values.to_crs(zones.crs)
    assign = params.get("assign", "representative_point_within")
    pts = values[[*fields]].copy()
    if assign == "representative_point_within":
        pts = gpd.GeoDataFrame(pts, geometry=values.geometry.representative_point(), crs=values.crs)
        predicate = "within"
    else:
        pts = gpd.GeoDataFrame(pts, geometry=values.geometry, crs=values.crs)
        predicate = assign
    z = gpd.GeoDataFrame({"_zone": range(len(zones))}, geometry=zones.geometry.values, crs=zones.crs)
    joined = gpd.sjoin(pts, z, how="inner", predicate=predicate)
    grouped = joined.groupby("_zone")[fields].sum().reindex(range(len(zones))).fillna(0)
    counts = joined.groupby("_zone").size().reindex(range(len(zones))).fillna(0).astype("int64")
    new = {f"{f}_sum": grouped[f].to_numpy() for f in fields}
    new["n_features"] = counts.to_numpy()
    return new


def _sum_raster(zones, raster_path: str, params: dict, caps: dict):  # noqa: ANN001
    import numpy as np
    import rasterio
    import rasterio.mask
    from rasterio.errors import WindowError
    from rasterio.features import geometry_window

    stats = params.get("stats", ["sum"])
    band = params.get("band", 1)
    out = {f"raster_{s}": [] for s in stats}
    with rasterio.open(raster_path) as src:
        if src.crs is None:
            raise ToolkitError("crs_missing", "raster has no coordinate system")
        if src.width * src.height > caps["max_raster_pixels"]:
            raise ToolkitError("cap_exceeded", "raster is larger than the pixel cap")
        if not 1 <= band <= src.count:
            raise ToolkitError("bad_params", f"raster has no band {band}")
        zg = zones.to_crs(src.crs)
        for geom in zg.geometry:
            arr = None
            if geom is not None and not geom.is_empty:
                try:
                    win = geometry_window(src, [geom])
                    if win.width * win.height > caps["max_raster_pixels"]:
                        raise ToolkitError("cap_exceeded", "a zone covers more raster pixels than the cap")
                    arr, _ = rasterio.mask.mask(src, [geom], crop=True, filled=False, indexes=band,
                                                all_touched=params.get("all_touched", False))
                except (ValueError, WindowError):
                    arr = None  # zone does not overlap the raster
            n = int(arr.count()) if arr is not None else 0
            for s in stats:
                if s == "count":
                    v = n
                elif s == "sum":
                    v = float(arr.astype("float64").sum()) if n else 0.0
                elif n == 0:
                    v = float("nan")
                else:
                    v = float(getattr(arr.astype("float64"), s)())
                out[f"raster_{s}"].append(v)
    return {k: np.asarray(v) for k, v in out.items()}


def sum_by_area(inputs: dict[str, Loaded], params: dict, area, caps: dict) -> OpResult:  # noqa: ANN001
    """Per-zone totals of a vector attribute, or of raster values inside each polygon."""
    zones = inputs["zones"].frame.reset_index(drop=True)
    if not zones.geom_type.isin(["Polygon", "MultiPolygon"]).all():
        raise ToolkitError("bad_geometry", "zones must contain only polygons")
    kind = params["values_kind"]
    if kind == "vector":
        new = _sum_vector(zones, inputs["values"].frame, params)
    else:
        new = _sum_raster(zones, inputs["values"].path, params, caps)
    clash = [c for c in new if c in zones.columns]
    if clash:
        raise ToolkitError("column_clash", f"zones already has column(s) {clash}")
    out = zones.copy()
    for name, vals in new.items():
        out[name] = vals
    return OpResult(out)
