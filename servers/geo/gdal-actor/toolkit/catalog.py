"""One operation catalog: name -> roles, params schema, output kind, caps, function.

The actor dispatches by catalog name; the by-hand tools and the adapter's
registrations are generated from :func:`describe`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .network import network_paths
from .runtime import ToolkitError
from .tables import expand_counts
from .vector import (cut_to_area, filter_by_key, join_by_attribute, join_by_location,
                     reproject_vector, sum_by_area)

IDENT = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
_IDENT_LIST = {"type": "array", "items": {"type": "string", "pattern": IDENT}, "maxItems": 100}
_WHERE = {"type": "string", "maxLength": 2000}
_EMPTY_OK = {"type": "boolean"}


@dataclass(frozen=True)
class Operation:
    name: str
    description: str
    roles: dict[str, dict[str, Any]]        # role -> {kind, required, area_read}
    params: dict[str, Any]                  # JSON Schema (object)
    output_kind: str                        # vector | table
    func: Callable[..., Any]
    caps: dict[str, int] = field(default_factory=dict)
    uses_area: bool = False


def _role(kind: str, required: bool = True, area_read: bool = False) -> dict[str, Any]:
    return {"kind": kind, "required": required, "area_read": area_read}


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": {**props, "allow_empty": _EMPTY_OK},
            "required": required or [], "additionalProperties": False}


CATALOG: dict[str, Operation] = {op.name: op for op in [
    Operation(
        "cut_to_area", "Keep whole features that intersect the study area.",
        {"source": _role("vector", area_read=True)},
        _obj({"key_field": {"type": "string", "pattern": IDENT}, "where": _WHERE}),
        "vector", cut_to_area, uses_area=True),
    Operation(
        "filter_by_key", "Keep rows whose key is in another input's key column or in a list.",
        {"source": _role("vector_or_table"), "keys": _role("vector_or_table", required=False)},
        _obj({"key_field": {"type": "string", "pattern": IDENT},
              "keys_field": {"type": "string", "pattern": IDENT},
              "keys": {"type": "array", "items": {"type": "string", "maxLength": 64}, "maxItems": 100000},
              "key_length": {"type": "integer", "minimum": 1, "maximum": 64},
              "where": _WHERE}, ["key_field"]),
        "vector_or_table", filter_by_key),
    Operation(
        "reproject_vector", "Reproject a vector layer to an EPSG code.",
        {"source": _role("vector")},
        _obj({"target_crs": {"type": "integer", "minimum": 1, "maximum": 999999}}, ["target_crs"]),
        "vector", reproject_vector),
    Operation(
        "join_by_location", "Join attributes of right features to left features by a spatial predicate.",
        {"left": _role("vector"), "right": _role("vector")},
        _obj({"predicate": {"enum": ["intersects", "within", "contains", "touches", "crosses",
                                     "overlaps", "covers", "covered_by", "contains_properly"]},
              "how": {"enum": ["inner", "left"]}, "right_columns": _IDENT_LIST}),
        "vector", join_by_location),
    Operation(
        "join_by_attribute", "Join a table onto a table or vector layer by key.",
        {"left": _role("vector_or_table"), "right": _role("vector_or_table")},
        _obj({"left_key": {"type": "string", "pattern": IDENT},
              "right_key": {"type": "string", "pattern": IDENT},
              "how": {"enum": ["inner", "left"]},
              "validate": {"enum": ["one_to_one", "many_to_one"]},
              "key_length": {"type": "integer", "minimum": 1, "maximum": 64},
              "right_columns": _IDENT_LIST}, ["left_key"]),
        "vector_or_table", join_by_attribute),
    Operation(
        "sum_by_area", "Totals of a vector attribute or raster values inside each zone polygon.",
        {"zones": _role("vector"), "values": _role("vector_or_raster")},
        _obj({"values_kind": {"enum": ["vector", "raster"]}, "value_fields": _IDENT_LIST,
              "assign": {"enum": ["representative_point_within", "intersects", "within"]},
              "where": _WHERE, "band": {"type": "integer", "minimum": 1, "maximum": 1000},
              "stats": {"type": "array", "items": {"enum": ["sum", "mean", "count", "min", "max"]},
                        "minItems": 1, "maxItems": 5},
              "all_touched": {"type": "boolean"}}, ["values_kind"]),
        "vector", sum_by_area),
    Operation(
        "network_paths", "Shortest-path distances between points, or service areas, over a line network.",
        {"network": _role("vector"), "points": _role("vector"), "targets": _role("vector", required=False)},
        _obj({"mode": {"enum": ["distances", "service_area"]},
              "cost_field": {"type": "string", "pattern": IDENT},
              "id_field": {"type": "string", "pattern": IDENT},
              "radius": {"type": "number", "exclusiveMinimum": 0},
              "max_snap_distance": {"type": "number", "minimum": 0, "maximum": 10000},
              "buffer": {"type": "number", "minimum": 0, "maximum": 5000}}, ["mode"]),
        "vector_or_table", network_paths,
        caps={"max_nodes": 200_000, "max_edges": 300_000, "max_radius": 100_000,
              "max_sources": 100, "max_pairs": 10_000}),
    Operation(
        "expand_counts", "One row per counted unit from count columns (e.g. homes per Census block).",
        {"source": _role("vector_or_table")},
        _obj({"key_field": {"type": "string", "pattern": IDENT},
              "key_output": {"type": "string", "pattern": IDENT},
              "key_length": {"type": "integer", "minimum": 1, "maximum": 64},
              "fields": {**_IDENT_LIST, "minItems": 1, "maxItems": 20},
              "cells": {"type": "array", "minItems": 1, "maxItems": 200, "items": {
                  "type": "object", "required": ["column", "values"], "additionalProperties": False,
                  "properties": {
                      "column": {"type": "string", "pattern": IDENT},
                      "values": {"type": "array", "maxItems": 20,
                                 "items": {"type": ["integer", "string", "null"], "maxLength": 64}}}}},
              "id_field": {"type": "string", "pattern": IDENT},
              "id_separator": {"type": "string", "pattern": r"^[A-Za-z_-]{0,4}$"},
              "id_width": {"type": "integer", "minimum": 1, "maximum": 9},
              "key_prefixes": {"type": "array", "maxItems": 10, "items": {
                  "type": "object", "required": ["name", "length"], "additionalProperties": False,
                  "properties": {"name": {"type": "string", "pattern": IDENT},
                                 "length": {"type": "integer", "minimum": 1, "maximum": 64}}}},
              "carry_fields": _IDENT_LIST}, ["key_field", "fields", "cells"]),
        "table", expand_counts),
]}


def validate_params(schema: dict[str, Any], value: Any, path: str = "params") -> None:
    """Minimal JSON-Schema check (type, enum, bounds, pattern, items, required, no extras)."""
    def fail(msg: str) -> ToolkitError:
        return ToolkitError("bad_params", f"{path}: {msg}")

    if "enum" in schema:
        if isinstance(value, (dict, list)) or value not in schema["enum"]:
            raise fail(f"must be one of {schema['enum']}")
        return
    kind = schema.get("type")
    if isinstance(kind, list):  # a value of one of several types, e.g. ["integer", "string", "null"]
        for one in kind:
            if _is_type(one, value):
                validate_params({**schema, "type": one}, value, path)
                return
        raise fail(f"must be one of {kind}")
    if kind == "null":
        if value is not None:
            raise fail("must be null")
        return
    py = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int, "number": (int, float)}[kind]
    if not isinstance(value, py) or (kind in ("integer", "number") and isinstance(value, bool)):
        raise fail(f"must be {kind}")
    if kind in ("integer", "number"):
        if "minimum" in schema and value < schema["minimum"]:
            raise fail(f"must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise fail(f"must be <= {schema['maximum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            raise fail(f"must be > {schema['exclusiveMinimum']}")
        if value != value or value in (float("inf"), float("-inf")):
            raise fail("must be finite")
    elif kind == "string":
        if len(value) > schema.get("maxLength", 10_000):
            raise fail("is too long")
        if "pattern" in schema and not re.match(schema["pattern"], value):
            raise fail("has an invalid format")
    elif kind == "array":
        if len(value) > schema.get("maxItems", 100_000) or len(value) < schema.get("minItems", 0):
            raise fail("has an invalid number of items")
        for i, item in enumerate(value):
            validate_params(schema["items"], item, f"{path}[{i}]")
    elif kind == "object":
        props = schema.get("properties", {})
        extra = sorted(set(value) - set(props))
        if extra and not schema.get("additionalProperties", True):
            raise fail(f"unknown parameter(s) {extra}")
        for name in schema.get("required", []):
            if name not in value:
                raise fail(f"{name} is required")
        for name, item in value.items():
            validate_params(props[name], item, f"{path}.{name}")


def _is_type(kind: str, value: Any) -> bool:
    if kind == "null":
        return value is None
    if kind in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, {"object": dict, "array": list, "string": str, "boolean": bool,
                              "integer": int, "number": (int, float)}[kind])


def describe() -> list[dict[str, Any]]:
    """JSON-serialisable catalog listing (for tool and registration generation)."""
    return [{"name": o.name, "description": o.description, "roles": o.roles, "params": o.params,
             "output_kind": o.output_kind, "uses_area": o.uses_area, "caps": o.caps}
            for o in CATALOG.values()]
