"""Filter grammar: ``field op value`` combined with and/or and parentheses.

    expr  := and ('or' and)*
    and   := atom ('and' atom)*
    atom  := '(' expr ')' | FIELD OP VALUE | FIELD 'in' '[' VALUE (',' VALUE)* ']'
    OP    := = != < <= > >=
    VALUE := 'text' | "text" | number | true | false

The text is parsed into a syntax tree and evaluated with vectorised pandas
masks. It is never handed to pandas ``query``/``eval`` or any expression
engine. Null values never match any comparison (including ``!=``).
"""

from __future__ import annotations

import re
from typing import Any

from .runtime import ToolkitError

MAX_LENGTH = 20_000
MAX_CLAUSES = 50
MAX_DEPTH = 8
MAX_IN_LIST = 1000
MAX_STRING = 256

_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_TOKEN_RE = re.compile(
    r"""\s*(?:
        (?P<num>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)(?![A-Za-z_0-9.])
      | (?P<str>'(?:[^'\\]|\\['\\])*'|"(?:[^"\\]|\\["\\])*")
      | (?P<op><=|>=|!=|=|<|>)
      | (?P<punct>[()\[\],])
      | (?P<word>[A-Za-z_][A-Za-z0-9_]*)
    )""",
    re.VERBOSE,
)
_COMPARE = {"=", "!=", "<", "<=", ">", ">="}


def _err(msg: str) -> ToolkitError:
    return ToolkitError("bad_filter", msg)


def _tokenize(text: str) -> list[tuple[str, Any]]:
    if not isinstance(text, str) or not text.strip():
        raise _err("filter must be a non-empty string")
    if len(text) > MAX_LENGTH:
        raise _err(f"filter is longer than {MAX_LENGTH} characters")
    tokens: list[tuple[str, Any]] = []
    pos = 0
    while pos < len(text):
        if text[pos:].strip() == "":
            break
        m = _TOKEN_RE.match(text, pos)
        if not m or m.end() == pos:
            raise _err(f"unexpected character at position {pos}")
        pos = m.end()
        if m.group("num") is not None:
            raw = m.group("num")
            val = float(raw) if any(c in raw for c in ".eE") else int(raw)
            if isinstance(val, float) and val - val != 0:  # inf or nan
                raise _err("number out of range")
            if isinstance(val, int) and abs(val) >= 2**63:
                raise _err("integer value out of range")
            tokens.append(("value", val))
        elif m.group("str") is not None:
            body = m.group("str")[1:-1]
            body = re.sub(r"\\(['\"\\])", r"\1", body)
            if len(body) > MAX_STRING:
                raise _err(f"string value longer than {MAX_STRING} characters")
            tokens.append(("value", body))
        elif m.group("op") is not None:
            tokens.append(("op", m.group("op")))
        elif m.group("punct") is not None:
            tokens.append(("punct", m.group("punct")))
        else:
            word = m.group("word")
            low = word.lower()
            if low in ("and", "or", "in"):
                tokens.append(("kw", low))
            elif low in ("true", "false"):
                tokens.append(("value", low == "true"))
            else:
                tokens.append(("field", word))
    return tokens


class _Parser:
    def __init__(self, tokens: list[tuple[str, Any]]) -> None:
        self.t = tokens
        self.i = 0
        self.clauses = 0

    def peek(self) -> tuple[str, Any] | None:
        return self.t[self.i] if self.i < len(self.t) else None

    def take(self) -> tuple[str, Any]:
        tok = self.peek()
        if tok is None:
            raise _err("filter ended unexpectedly")
        self.i += 1
        return tok

    def expect(self, kind: str, val: Any = None) -> Any:
        tok = self.take()
        if tok[0] != kind or (val is not None and tok[1] != val):
            raise _err("filter syntax error")
        return tok[1]

    def parse(self) -> tuple:
        node = self.expr(1)
        if self.peek() is not None:
            raise _err("filter syntax error: unexpected trailing text")
        return node

    def expr(self, depth: int) -> tuple:
        if depth > MAX_DEPTH:
            raise _err(f"filter is nested deeper than {MAX_DEPTH}")
        parts = [self.and_(depth)]
        while self.peek() == ("kw", "or"):
            self.take()
            parts.append(self.and_(depth))
        return parts[0] if len(parts) == 1 else ("or", parts)

    def and_(self, depth: int) -> tuple:
        parts = [self.atom(depth)]
        while self.peek() == ("kw", "and"):
            self.take()
            parts.append(self.atom(depth))
        return parts[0] if len(parts) == 1 else ("and", parts)

    def atom(self, depth: int) -> tuple:
        tok = self.peek()
        if tok == ("punct", "("):
            self.take()
            node = self.expr(depth + 1)
            self.expect("punct", ")")
            return node
        field = self.expect("field")
        self.clauses += 1
        if self.clauses > MAX_CLAUSES:
            raise _err(f"filter has more than {MAX_CLAUSES} clauses")
        if not _FIELD_RE.match(field) or field.startswith("__"):
            raise _err("invalid field name")
        nxt = self.take()
        if nxt == ("kw", "in"):
            self.expect("punct", "[")
            values = [self.expect("value")]
            while self.peek() == ("punct", ","):
                self.take()
                values.append(self.expect("value"))
                if len(values) > MAX_IN_LIST:
                    raise _err(f"in-list has more than {MAX_IN_LIST} values")
            self.expect("punct", "]")
            return ("cmp", field, "in", values)
        if nxt[0] == "op" and nxt[1] in _COMPARE:
            return ("cmp", field, nxt[1], self.expect("value"))
        raise _err("filter syntax error: expected an operator")


def parse_filter(text: str) -> tuple:
    """Parse *text* into a syntax tree (nested tuples). Raises ToolkitError('bad_filter')."""
    return _Parser(_tokenize(text)).parse()


def filter_fields(tree: tuple) -> set[str]:
    if tree[0] == "cmp":
        return {tree[1]}
    return set().union(*(filter_fields(t) for t in tree[1]))


def _kind(series) -> str:
    import pandas as pd

    if pd.api.types.is_bool_dtype(series):
        return "bool"
    if pd.api.types.is_numeric_dtype(series):
        return "number"
    if pd.api.types.is_string_dtype(series) or series.dtype == object:
        return "string"
    raise _err(f"column {series.name!r} has a type filters do not support")


def _value_kind(v: Any) -> str:
    return "bool" if isinstance(v, bool) else "number" if isinstance(v, (int, float)) else "string"


def _eval(tree: tuple, df):
    import numpy as np

    if tree[0] == "and":
        mask = _eval(tree[1][0], df)
        for sub in tree[1][1:]:
            mask = mask & _eval(sub, df)
        return mask
    if tree[0] == "or":
        mask = _eval(tree[1][0], df)
        for sub in tree[1][1:]:
            mask = mask | _eval(sub, df)
        return mask
    _, field, op, value = tree
    series = df[field]
    kind = _kind(series)
    values = value if op == "in" else [value]
    if any(_value_kind(v) != kind for v in values):
        raise _err(f"value type does not match column {field!r} ({kind})")
    notnull = series.notna().to_numpy()
    arr = series
    if op == "in":
        mask = arr.isin(values).to_numpy()
    elif op == "=":
        mask = (arr == value).to_numpy()
    elif op == "!=":
        mask = (arr != value).to_numpy()
    elif kind != "number" and kind != "string":
        raise _err(f"operator {op} is not valid for boolean column {field!r}")
    else:
        mask = {"<": arr < value, "<=": arr <= value, ">": arr > value, ">=": arr >= value}[op].to_numpy()
    return np.asarray(mask, dtype=bool) & notnull


def apply_filter(df, text: str, *, geometry_column: str | None = None):
    """Return a boolean numpy mask of the rows of *df* matching *text*.

    Fields must exist in *df* (and not be the geometry column).
    """
    tree = parse_filter(text)
    missing = sorted(f for f in filter_fields(tree) if f not in df.columns or f == geometry_column)
    if missing:
        raise _err(f"filter field(s) not in data: {missing}")
    return _eval(tree, df)
