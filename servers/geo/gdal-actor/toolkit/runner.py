"""Run one schema_version 1 toolkit message and build the contract result.

Order: validate everything (operation, params, inputs, area, output location)
BEFORE any network read; then load inputs, run, apply correctness guards
(R6), write and (optionally) upload. Failures become token-scrubbed error JSON.
"""

from __future__ import annotations

import datetime
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import validators as v

from .catalog import CATALOG, validate_params
from .io import (Context, HttpTransport, Loaded, StudyArea, display_uri, fetch_raster, frame_bounds,
                 read_input, write_output)
from .runtime import ToolkitError, caps_for, error_payload, register_secret, scrub, time_limit

_EXT = {"parquet": "parquet", "geojson": "geojson", "csv": "csv"}


def _crs_string(frame) -> str | None:  # noqa: ANN001
    crs = getattr(frame, "crs", None)
    if crs is None:
        return None
    epsg = crs.to_epsg()
    return f"EPSG:{epsg}" if epsg else crs.to_string()


def _validated_inputs(op, raw: Any, params: dict) -> dict[str, str]:  # noqa: ANN001
    if not isinstance(raw, dict):
        raise ToolkitError("bad_input", "inputs must be an object of role -> location")
    unknown = sorted(set(raw) - set(op.roles))
    if unknown:
        raise ToolkitError("bad_input", f"unknown input role(s) {unknown}; roles are {sorted(op.roles)}")
    missing = [r for r, spec in op.roles.items() if spec["required"] and r not in raw]
    if missing:
        raise ToolkitError("bad_input", f"missing input role(s) {missing}")
    try:
        hosts = v.toolkit_allowed_hosts()
    except ValueError as exc:
        raise ToolkitError("allowlist_unset", str(exc)) from None
    systems = v.toolkit_input_systems()
    try:
        return {role: v.validate_toolkit_input(uri, role, hosts, systems) for role, uri in raw.items()}
    except ValueError as exc:
        raise ToolkitError("bad_input", str(exc)) from None


def _load(ctx: Context, op, uris: dict[str, str], params: dict, area) -> dict[str, Loaded]:  # noqa: ANN001
    loaded: dict[str, Loaded] = {}
    for role, uri in uris.items():
        spec = op.roles[role]
        kind = spec["kind"]
        if kind == "vector_or_raster":
            kind = "raster" if params.get("values_kind") == "raster" else "vector"
        if kind == "raster":
            before = ctx.transport.bytes_read
            path = fetch_raster(ctx, uri)
            loaded[role] = Loaded(None, 0, 0, ctx.transport.bytes_read - before, uri, None, path)
        else:
            loaded[role] = read_input(ctx, uri, kind, area if spec["area_read"] else None)
        ctx.input_stats[role] = {"source_rows": loaded[role].source_rows,
                                 "rows_read": loaded[role].rows_read, "bytes_read": loaded[role].bytes_read}
    return loaded


def _guard_inputs(loaded: dict[str, Loaded], allow_empty: bool) -> None:
    if allow_empty:
        return
    for role, item in loaded.items():
        if item.path is not None:
            continue
        if item.source_rows == 0:
            raise ToolkitError("empty_input", f"input {role!r} has no rows")
        if item.rows_read == 0:
            raise ToolkitError("empty_input", f"no rows of input {role!r} were found in the study area")


def run(msg: dict[str, Any], output_dir: Path, transport: Any = None, now=None) -> dict[str, Any]:
    """Execute a toolkit message; returns the success result or raises ToolkitError."""
    if msg.get("schema_version") != 1:
        raise ToolkitError("bad_message", "schema_version must be 1 for toolkit operations")
    op = CATALOG.get(msg.get("operation"))
    if op is None:
        raise ToolkitError("bad_operation", "operation is not a toolkit operation")
    token = msg.get("read_token") or ""
    if not isinstance(token, str):
        raise ToolkitError("bad_message", "read_token must be a string")
    register_secret(token)

    params = msg.get("params") or {}
    validate_params(op.params, params)
    uris = _validated_inputs(op, msg.get("inputs"), params)

    area = None
    if msg.get("study_area") is not None:
        try:
            area = StudyArea(v.validate_study_area(msg["study_area"]))
        except ValueError as exc:
            raise ToolkitError("bad_area", str(exc)) from None
    if op.uses_area and area is None:
        raise ToolkitError("area_required", f"{op.name} needs a study_area")

    out_spec, username = None, None
    if msg.get("output") is not None:
        if msg.get("ckan"):
            raise ToolkitError("bad_message", "output and ckan cannot both be given")
        try:
            username = v.jwt_username(token)
            out_spec = v.validate_output_spec(msg["output"], username)
        except ValueError as exc:
            raise ToolkitError("bad_output", str(exc)) from None
    elif token:
        try:
            username = v.jwt_username(token)
        except ValueError:
            username = None
    fmt = out_spec["format"] if out_spec else (msg.get("output_format") or "parquet")
    if fmt not in _EXT:
        raise ToolkitError("bad_output", "format must be parquet, geojson or csv")

    caps = caps_for(op.caps)
    if transport is None:
        transport = HttpTransport(v.toolkit_allowed_hosts(), os.environ["TAPIS_BASE_URL"], token, caps)
    tmpdir = tempfile.mkdtemp(prefix="toolkit_")
    ctx = Context(token, caps, transport, tmpdir)
    try:
        with time_limit(caps["time_limit_s"]):
            loaded = _load(ctx, op, uris, params, area)
            _guard_inputs(loaded, bool(params.get("allow_empty")))
            result = op.func(loaded, params, area, caps)
            frame = result.frame
            if getattr(frame, "crs", None) is None and hasattr(frame, "geometry"):
                raise ToolkitError("crs_missing", "result has no coordinate system")
            name = f"{op.name}.{_EXT[fmt]}"
            local = os.path.join(tmpdir, name) if out_spec else str(Path(output_dir) / name)
            write_output(frame, fmt, local, caps)
            location = None
            if out_spec:
                transport.upload(out_spec["system"], out_spec["dir"], local, name)
                location = f"tapis://{out_spec['system']}{out_spec['dir']}{name}"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    key_types = dict(result.key_types)
    counts = {"rows_in": sum(i.source_rows for i in loaded.values() if i.path is None),
              "rows_read": sum(i.rows_read for i in loaded.values() if i.path is None),
              "rows_out": int(len(frame))}
    finished = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out: dict[str, Any] = {"schema_version": 1, "status": "ok", "operation": op.name}
    if location:
        out["output_location"] = location
    else:
        out["output_path"] = local
    out.update({
        "counts": counts, "bounds": frame_bounds(frame), "crs": _crs_string(frame), "key_types": key_types,
        "bytes_read": transport.bytes_read,
        "provenance": {
            "inputs": {r: display_uri(u) for r, u in uris.items()},
            "input_stats": ctx.input_stats,
            "params": params, "study_area_used": bool(op.uses_area and area is not None),
            "username": username, "image": os.environ.get("GEO_ACTOR_IMAGE", "unknown"),
            "finished": finished,
        },
    })
    return out


def run_safely(msg: dict[str, Any], output_dir: Path, **kw: Any) -> dict[str, Any]:
    """Like run(), but every failure becomes token-scrubbed error JSON."""
    try:
        return run(msg, output_dir, **kw)
    except ToolkitError as exc:
        return error_payload(exc.code, exc.message)
    except MemoryError:
        return error_payload("memory", "operation ran out of memory")
    except Exception as exc:  # noqa: BLE001 - geopandas/pyarrow/pyproj text may carry paths or tokens
        return error_payload("internal", f"{type(exc).__name__}: {scrub(str(exc))[:300]}")
