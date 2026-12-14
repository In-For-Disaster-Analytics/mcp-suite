"""Table operations. Same calling convention as vector.py: (inputs, params, area, caps) -> OpResult."""

from __future__ import annotations

from .io import Loaded
from .runtime import ToolkitError
from .vector import OpResult, _require_columns, key_values


def _field_values(fields: list[str], cells: list[dict]) -> dict[str, list]:
    """Per output field, the value each cell sets. One field holds integers or text, never both."""
    out: dict[str, list] = {}
    for f_i, name in enumerate(fields):
        values = [cell["values"][f_i] for cell in cells]
        kinds = {type(v) for v in values if v is not None}
        if len(kinds) > 1:
            raise ToolkitError("bad_params", f"field {name!r} mixes text and integer values across cells")
        out[name] = values
    return out


def _counts(frame, column: str):  # noqa: ANN001
    """A count column as int64: whole numbers of zero or more; floats, negatives and blanks refused."""
    import pandas as pd

    series = frame[column]
    if not pd.api.types.is_integer_dtype(series) or pd.api.types.is_bool_dtype(series):
        raise ToolkitError("bad_count", f"source.{column} is not an integer column")
    if series.isna().any():
        raise ToolkitError("bad_count", f"source.{column} has blank values")
    values = series.astype("int64").to_numpy()
    if (values < 0).any():
        raise ToolkitError("bad_count", f"source.{column} has negative values")
    return values


def expand_counts(inputs: dict[str, Loaded], params: dict, area, caps: dict) -> OpResult:  # noqa: ANN001
    """One output row per counted unit.

    Each input row is one key (e.g. a Census block). Each cell names a count column and the
    field values its rows get; the key column can be renamed with key_output. Rows come out ordered by key (as text), then cell order; the id
    is the key, the separator and a running number within the key, zero-padded to id_width.
    No random draws: the same input and params always give the same table.
    """
    import numpy as np
    import pandas as pd

    frame = inputs["source"].frame
    key_field, fields, cells = params["key_field"], params["fields"], params["cells"]
    id_field = params.get("id_field", "id")
    key_out_name = params.get("key_output", key_field)
    sep = params.get("id_separator", "-")
    width = params.get("id_width", 4)
    prefixes = params.get("key_prefixes", [])
    carry = params.get("carry_fields", [])

    for i, cell in enumerate(cells):
        if len(cell["values"]) != len(fields):
            raise ToolkitError("bad_params", f"cells[{i}] has {len(cell['values'])} values; fields has {len(fields)}")
    names = [id_field, key_out_name, *(p["name"] for p in prefixes), *fields, *carry]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ToolkitError("bad_params", f"output field name(s) used twice: {dupes}")
    columns = [c["column"] for c in cells]
    if len(set(columns)) != len(columns):
        raise ToolkitError("bad_params", "a count column is named in more than one cell")
    _require_columns(frame, columns + carry, "source")
    key_length = params.get("key_length")
    for p in prefixes:
        if key_length is not None and p["length"] > key_length:
            raise ToolkitError("bad_params", f"key prefix {p['name']!r} is longer than key_length")

    keys = key_values(frame, key_field, "source", key_length)
    if keys.isna().any():
        raise ToolkitError("bad_key", f"source.{key_field} has blank values")
    if keys.duplicated().any():
        raise ToolkitError("duplicate_key", f"source.{key_field} has repeated values; each key must be one row")

    counts = np.column_stack([_counts(frame, c) for c in columns]) if len(frame) else np.zeros((0, len(cells)), "int64")
    total = int(counts.sum())
    if total > caps["max_output_rows"]:
        raise ToolkitError("cap_exceeded", f"expansion gives {total} rows; cap is {caps['max_output_rows']}")
    per_key = counts.sum(axis=1)
    if len(per_key) and int(per_key.max()) >= 10 ** width:
        raise ToolkitError("bad_params", f"a key has {int(per_key.max())} units; raise id_width above {width}")

    order = np.argsort(keys.to_numpy(dtype=object).astype(str), kind="stable")
    keys_sorted = keys.to_numpy(dtype=object)[order]
    counts = counts[order]
    n_rows, n_cells = counts.shape
    reps = counts.ravel()
    row_of = np.repeat(np.repeat(np.arange(n_rows), n_cells), reps)
    cell_of = np.repeat(np.tile(np.arange(n_cells), n_rows), reps)
    starts = np.concatenate([[0], np.cumsum(counts.sum(axis=1))[:-1]]) if n_rows else np.zeros(0, "int64")
    running = np.arange(total) - starts[row_of] + 1

    key_out = pd.Series(keys_sorted[row_of], dtype="string")
    out = pd.DataFrame({id_field: key_out + sep + pd.Series(running, dtype="int64").astype(str).str.zfill(width).astype("string"),
                        key_out_name: key_out})
    for p in prefixes:
        out[p["name"]] = key_out.str.slice(0, p["length"])
    for name, values in _field_values(fields, cells).items():
        picked = [values[c] for c in cell_of]
        is_text = any(isinstance(v, str) for v in values)
        out[name] = pd.Series(picked, dtype="string" if is_text else "Int64")
    source_rows = frame.iloc[order].reset_index(drop=True)
    for name in carry:
        out[name] = source_rows[name].iloc[row_of].reset_index(drop=True)

    key_types = {id_field: "string", key_out_name: "string", **{p["name"]: "string" for p in prefixes}}
    return OpResult(out, key_types)
