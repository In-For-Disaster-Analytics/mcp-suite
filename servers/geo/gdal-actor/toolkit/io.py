"""Safe reads and writes for toolkit operations.

All network access goes through :class:`HttpTransport`; geopandas, pyarrow and
pyogrio only ever open local files. The transport:

* talks https only, to allowed hosts (initial request) or public addresses
  (redirect targets), pinning the connection to the validated address;
* re-checks scheme and host on every redirect hop and strips ``X-Tapis-Token``
  unless the next host is allowed;
* streams downloads to disk with a byte cap;
* reads GeoParquet by area with HTTP range requests when the server supports
  them, falling back to a capped download.
"""

from __future__ import annotations

import http.client
import io as _stdio
import ipaddress
import json
import os
import re
import socket
import tempfile
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote, urlparse

from .runtime import ToolkitError, scrub

TOKEN_HEADER = "X-Tapis-Token"
_CHUNK = 1024 * 1024
_RANGE_BLOCK = 64 * 1024
_MAX_REDIRECTS = 5
_RE_CONTENT_RANGE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+)")


# ---------------------------------------------------------------------------
# Address checks and the pinned/redirect-safe opener
# ---------------------------------------------------------------------------


def _resolve(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


def is_public_ip(ip: str) -> bool:
    """True only for globally routable unicast addresses."""
    addr = ipaddress.ip_address(ip.split("%")[0])
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


def assert_public_host(host: str, port: int = 443) -> list[str]:
    try:
        ips = _resolve(host, port)
    except OSError as exc:
        raise ToolkitError("network_error", "cannot resolve a redirect target") from exc
    if not ips or not all(is_public_ip(ip) for ip in ips):
        raise ToolkitError("blocked_address", "refusing to connect to a private or internal address")
    return ips


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connects to non-allowed hosts only at a validated public address."""

    allowed_hosts: frozenset[str] = frozenset()

    def connect(self) -> None:
        if self.host.lower() in self.allowed_hosts:
            return super().connect()
        ips = assert_public_host(self.host, self.port)
        sock = socket.create_connection((ips[0], self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        super().__init__()
        self._allowed = allowed_hosts

    def https_open(self, req):  # noqa: ANN001
        allowed = self._allowed

        def factory(host, **kwargs):  # noqa: ANN001, ANN003
            conn = _PinnedHTTPSConnection(host, **kwargs)
            conn.allowed_hosts = allowed
            return conn

        return self.do_open(factory, req, context=self._context)


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-checks every hop; strips the token unless the next host is allowed."""

    max_redirections = _MAX_REDIRECTS

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        parsed = urlparse(newurl)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ToolkitError("blocked_redirect", "redirect to a non-https target refused")
        if parsed.username or parsed.password or parsed.port not in (None, 443):
            raise ToolkitError("blocked_redirect", "redirect target has credentials or a non-default port")
        host = parsed.hostname.lower()
        allowed = host in self.allowed_hosts
        if not allowed:
            assert_public_host(host)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        if not allowed:
            for store in (new.headers, new.unredirected_hdrs):
                for key in [k for k in store if k.lower() == TOKEN_HEADER.lower()]:
                    del store[key]
        return new


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None


def build_opener(allowed_hosts: frozenset[str], follow_redirects: bool = True) -> urllib.request.OpenerDirector:
    redirect = SafeRedirectHandler(allowed_hosts) if follow_redirects else _NoRedirect()
    return urllib.request.build_opener(_PinnedHTTPSHandler(allowed_hosts), redirect)


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


class RangeUnsupported(Exception):
    """The server did not honour a Range request."""


class RangeFile(_stdio.RawIOBase):
    """Read-only seekable file backed by HTTP range requests (for pyarrow)."""

    def __init__(self, transport: "HttpTransport", uri: str, size: int, tail: tuple[int, bytes]) -> None:
        super().__init__()
        self._t, self._uri, self.size = transport, uri, size
        self._pos = 0
        self._blocks: dict[int, bytes] = {}
        self._tail_start, self._tail = tail

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0) -> int:
        base = {0: 0, 1: self._pos, 2: self.size}[whence]
        self._pos = max(base + offset, 0)
        return self._pos

    def _get(self, start: int, end: int) -> bytes:
        """Bytes [start, end) using the tail cache, block cache or an exact range."""
        if start >= self._tail_start:
            return self._tail[start - self._tail_start:end - self._tail_start]
        if end - start >= _RANGE_BLOCK:
            return self._t.fetch_range(self._uri, start, end)
        idx = start // _RANGE_BLOCK
        if idx not in self._blocks:
            if len(self._blocks) >= 8:
                self._blocks.pop(next(iter(self._blocks)))
            b0 = idx * _RANGE_BLOCK
            self._blocks[idx] = self._t.fetch_range(self._uri, b0, min(b0 + _RANGE_BLOCK, self.size))
        block = self._blocks[idx]
        return block[start - idx * _RANGE_BLOCK:end - idx * _RANGE_BLOCK]

    def readinto(self, buffer) -> int:  # noqa: ANN001
        want = min(len(buffer), max(self.size - self._pos, 0))
        out = bytearray()
        pos = self._pos
        while len(out) < want:
            # never cross the tail boundary or a block boundary in one piece
            limit = pos + (want - len(out))
            if pos < self._tail_start < limit:
                limit = self._tail_start
            if limit - pos < _RANGE_BLOCK:
                limit = min(limit, (pos // _RANGE_BLOCK + 1) * _RANGE_BLOCK)
            piece = self._get(pos, limit)
            if not piece:
                break
            out += piece
            pos += len(piece)
        buffer[:len(out)] = out
        self._pos += len(out)
        return len(out)


class HttpTransport:
    def __init__(self, allowed_hosts: frozenset[str], tapis_base: str, token: str,
                 caps: dict[str, int], opener: urllib.request.OpenerDirector | None = None) -> None:
        self.allowed_hosts = allowed_hosts
        self.tapis_base = tapis_base.rstrip("/")
        self.token = token
        self.caps = caps
        self.opener = opener or build_opener(allowed_hosts)
        self.bytes_read = 0

    # -- helpers ---------------------------------------------------------
    def request_url(self, uri: str) -> str:
        parsed = urlparse(uri)
        if parsed.scheme == "tapis":
            if not self.token:
                raise ToolkitError("token_required", "read_token is required for tapis:// inputs")
            return (f"{self.tapis_base}/v3/files/content/{quote(parsed.netloc, safe='')}/"
                    f"{quote(parsed.path.lstrip('/'), safe='/')}")
        return uri

    def _open(self, uri: str, extra_headers: dict[str, str] | None = None):
        headers = {"Accept-Encoding": "identity", **(extra_headers or {})}
        if self.token:
            headers[TOKEN_HEADER] = self.token
        req = urllib.request.Request(self.request_url(uri), headers=headers)
        try:
            return self.opener.open(req, timeout=self.caps["http_timeout_s"])
        except urllib.error.HTTPError as exc:
            raise ToolkitError("http_error", f"HTTP {exc.code} reading input") from None
        except urllib.error.URLError:
            raise ToolkitError("network_error", "cannot reach input host") from None

    def _count(self, n: int) -> None:
        self.bytes_read += n
        if self.bytes_read > self.caps["max_download_bytes"]:
            raise ToolkitError("cap_exceeded", "input byte cap exceeded")

    # -- reads -----------------------------------------------------------
    def download(self, uri: str, dest: str) -> int:
        """Stream *uri* to *dest*; refuse above max_download_bytes."""
        cap = self.caps["max_download_bytes"]
        resp = self._open(uri)
        try:
            length = resp.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > cap:
                raise ToolkitError("cap_exceeded", f"input is {length} bytes; cap is {cap}")
            total = 0
            with open(dest, "wb") as fh:
                while True:
                    chunk = resp.read(_CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > cap:
                        raise ToolkitError("cap_exceeded", f"input exceeds {cap} bytes")
                    fh.write(chunk)
        finally:
            resp.close()
        self._count(total)
        return total

    @staticmethod
    def _whole_files_only(uri: str) -> bool:
        """Tapis Files serves whole files: a Range header gets HTTP 500 and startByte/count are ignored
        (checked against ls6, 2026-12-14). Such inputs are downloaded instead of read in ranges."""
        return urlparse(uri).scheme == "tapis"

    def fetch_range(self, uri: str, start: int, end: int) -> bytes:
        if self._whole_files_only(uri):
            raise RangeUnsupported()
        resp = self._open(uri, {"Range": f"bytes={start}-{end - 1}"})
        try:
            if getattr(resp, "status", resp.getcode()) != 206:
                raise RangeUnsupported()
            data = resp.read(end - start + 1)
        finally:
            resp.close()
        if len(data) != end - start:
            raise ToolkitError("http_error", "short range read")
        self._count(len(data))
        return data

    def open_ranged(self, uri: str) -> RangeFile:
        if self._whole_files_only(uri):
            raise RangeUnsupported()
        resp = self._open(uri, {"Range": f"bytes=-{_RANGE_BLOCK}"})
        try:
            if getattr(resp, "status", resp.getcode()) != 206:
                raise RangeUnsupported()
            match = _RE_CONTENT_RANGE.match(resp.headers.get("Content-Range", ""))
            if not match:
                raise RangeUnsupported()
            start, _end, total = (int(g) for g in match.groups())
            data = resp.read(_RANGE_BLOCK + 1)
        finally:
            resp.close()
        self._count(len(data))
        return RangeFile(self, uri, total, (start, data))

    # -- upload ----------------------------------------------------------
    def upload(self, system: str, path: str, local_path: str, filename: str) -> None:
        """POST a file to Tapis Files with the caller's token (no redirects followed)."""
        url = f"{self.tapis_base}/v3/files/ops/{quote(system, safe='')}{quote(path.rstrip('/') + '/' + filename, safe='/')}"
        body = _MultipartBody(filename, local_path)
        req = urllib.request.Request(url, data=body, method="POST", headers={
            TOKEN_HEADER: self.token,
            "Content-Type": f"multipart/form-data; boundary={body.boundary}",
            "Content-Length": str(body.length),
        })
        opener = build_opener(self.allowed_hosts, follow_redirects=False)
        try:
            with opener.open(req, timeout=self.caps["http_timeout_s"] * 10) as resp:
                if not 200 <= getattr(resp, "status", resp.getcode()) < 300:
                    raise ToolkitError("upload_failed", "Tapis Files upload was not accepted")
        except urllib.error.HTTPError as exc:
            raise ToolkitError("upload_failed", f"Tapis Files upload failed: HTTP {exc.code}") from None
        except urllib.error.URLError:
            raise ToolkitError("upload_failed", "cannot reach Tapis Files") from None
        finally:
            body.close()


class _MultipartBody:
    """Streaming multipart/form-data body with one ``file`` field."""

    def __init__(self, filename: str, path: str) -> None:
        self.boundary = uuid.uuid4().hex
        head = (f"--{self.boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
        tail = f"\r\n--{self.boundary}--\r\n".encode()
        self.length = len(head) + os.path.getsize(path) + len(tail)
        self._parts = [_stdio.BytesIO(head), open(path, "rb"), _stdio.BytesIO(tail)]

    def read(self, n: int = -1) -> bytes:
        out = b""
        while self._parts and (n < 0 or len(out) < n):
            chunk = self._parts[0].read(-1 if n < 0 else n - len(out))
            if not chunk:
                self._parts.pop(0)
            out += chunk
        return out

    def close(self) -> None:
        for part in self._parts:
            part.close()


# ---------------------------------------------------------------------------
# Context, study area, loaded inputs
# ---------------------------------------------------------------------------


@dataclass
class Context:
    token: str
    caps: dict[str, int]
    transport: Any
    tmpdir: str
    input_stats: dict[str, dict[str, int]] = field(default_factory=dict)

    def tmp_path(self, suffix: str) -> str:
        fd, path = tempfile.mkstemp(suffix=suffix, dir=self.tmpdir)
        os.close(fd)
        return path


class StudyArea:
    """EPSG:4326 study area (already validated by validators.validate_study_area)."""

    def __init__(self, validated: dict[str, Any]) -> None:
        import shapely
        from shapely.geometry import shape

        self.spec = validated
        geom = shapely.box(*validated["bbox"]) if validated["kind"] == "bbox" else shape(validated["geometry"])
        if geom.is_empty or not geom.is_valid:
            raise ToolkitError("invalid_area", "study_area geometry is empty or invalid")
        self.geometry = geom
        self._cache: dict[str, Any] = {}

    def in_crs(self, crs):  # noqa: ANN001
        import pyproj
        import shapely
        from shapely.ops import transform

        crs = pyproj.CRS.from_user_input(crs)
        if crs.equals(pyproj.CRS.from_epsg(4326)) or crs.equals(pyproj.CRS.from_user_input("OGC:CRS84")):
            return self.geometry
        key = crs.to_wkt()
        if key not in self._cache:
            t = pyproj.Transformer.from_crs("EPSG:4326", crs, always_xy=True)
            geom = transform(t.transform, shapely.segmentize(self.geometry, 0.01))
            if not all(map(lambda v: v == v and abs(v) != float("inf"), geom.bounds)):
                raise ToolkitError("invalid_area", "study_area cannot be projected to the input's CRS")
            self._cache[key] = geom
        return self._cache[key]


@dataclass
class Loaded:
    frame: Any
    source_rows: int
    rows_read: int
    bytes_read: int
    uri: str
    crs: Any = None
    path: str | None = None  # local path, set for raster inputs only


def key_category(series) -> str:  # noqa: ANN001
    import pandas as pd

    if pd.api.types.is_bool_dtype(series):
        return "boolean"
    if pd.api.types.is_integer_dtype(series):
        return "integer"
    if pd.api.types.is_float_dtype(series):
        return "float"
    if pd.api.types.is_string_dtype(series) or series.dtype == object:
        return "string"
    return "other"


def display_uri(uri: str) -> str:
    """Input URI without query string or fragment (never carries credentials)."""
    p = urlparse(uri)
    return f"{p.scheme}://{p.hostname or p.netloc}{p.path}"


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------

_VECTOR_EXT = {".parquet": "parquet", ".geojson": "ogr", ".json": "ogr", ".gpkg": "ogr", ".fgb": "ogr"}


def input_format(uri: str) -> str:
    ext = PurePosixPath(urlparse(uri).path).suffix.lower()
    if ext in (".tif", ".tiff"):
        return "raster"
    if ext not in _VECTOR_EXT:
        raise ToolkitError("unsupported_format", f"input format {ext or '(none)'} is not supported; "
                           "use Parquet, GeoJSON, GeoPackage, FlatGeobuf (or GeoTIFF for rasters)")
    return _VECTOR_EXT[ext]


def _check_vertices(frame, cap: int) -> None:
    import shapely

    geoms = getattr(frame, "geometry", None)
    if geoms is not None and len(frame):
        n = int(shapely.get_num_coordinates(geoms.values).sum())
        if n > cap:
            raise ToolkitError("cap_exceeded", f"input has {n} vertices; cap is {cap}")


def _geo_meta(schema) -> dict[str, Any] | None:  # noqa: ANN001
    raw = (schema.metadata or {}).get(b"geo")
    if raw is None:
        return None
    try:
        geo = json.loads(raw)
        primary = geo["primary_column"]
        col = geo["columns"][primary]
    except (ValueError, KeyError, TypeError) as exc:
        raise ToolkitError("bad_file", "GeoParquet 'geo' metadata is unreadable") from exc
    if col.get("encoding") != "WKB":
        raise ToolkitError("unsupported_format", "only WKB-encoded GeoParquet geometry is supported")
    bbox = (col.get("covering") or {}).get("bbox")
    return {"primary": primary, "crs": col.get("crs"), "bbox": bbox}


def _select_row_groups(meta, bbox_cov: dict | None, qbounds) -> list[int]:  # noqa: ANN001
    """Row groups whose bbox statistics overlap *qbounds* (all if no stats/area)."""
    n = meta.num_row_groups
    if qbounds is None or not bbox_cov or n == 0:
        return list(range(n))
    paths = {k: ".".join(bbox_cov[k]) for k in ("xmin", "ymin", "xmax", "ymax")}
    first = meta.row_group(0)
    idx = {first.column(j).path_in_schema: j for j in range(first.num_columns)}
    if any(p not in idx for p in paths.values()):
        return list(range(n))
    qxmin, qymin, qxmax, qymax = qbounds
    keep = []
    for g in range(n):
        rg = meta.row_group(g)
        st = {k: rg.column(idx[p]).statistics for k, p in paths.items()}
        if any(s is None or not s.has_min_max for s in st.values()):
            keep.append(g)
            continue
        if (st["xmin"].min <= qxmax and st["xmax"].max >= qxmin
                and st["ymin"].min <= qymax and st["ymax"].max >= qymin):
            keep.append(g)
    return keep


def _read_parquet(ctx: Context, uri: str, kind: str, area: StudyArea | None) -> Loaded:
    import geopandas as gpd
    import pyarrow.parquet as pq
    import pyproj
    import shapely

    caps, transport = ctx.caps, ctx.transport
    before = transport.bytes_read
    try:
        try:
            pf = pq.ParquetFile(transport.open_ranged(uri))
        except RangeUnsupported:
            path = ctx.tmp_path(".parquet")
            transport.download(uri, path)
            pf = pq.ParquetFile(path)
        meta = pf.metadata
        geo = _geo_meta(pf.schema_arrow)
        if meta.num_rows > caps["max_source_rows"]:
            raise ToolkitError("cap_exceeded", f"input has {meta.num_rows} rows; cap is {caps['max_source_rows']}")
        if kind == "vector" and geo is None:
            raise ToolkitError("not_vector", "input has no GeoParquet geometry metadata")

        crs = None
        qbounds = None
        if geo is not None and kind != "table":
            if not geo["crs"]:
                raise ToolkitError("crs_missing", "input geometry has no coordinate system")
            crs = pyproj.CRS.from_json_dict(geo["crs"])
            if area is not None:
                qbounds = area.in_crs(crs).bounds
        groups = _select_row_groups(meta, geo["bbox"] if geo else None, qbounds)
        rows = sum(meta.row_group(g).num_rows for g in groups)
        nbytes = sum(meta.row_group(g).total_byte_size for g in groups)
        if rows > caps["max_read_rows"]:
            raise ToolkitError("cap_exceeded", f"read would load {rows} rows; cap is {caps['max_read_rows']}")
        if nbytes > caps["max_read_uncompressed_bytes"]:
            raise ToolkitError("cap_exceeded", f"read would load {nbytes} bytes; cap is "
                               f"{caps['max_read_uncompressed_bytes']}")

        cov_col = geo["bbox"]["xmin"][0] if geo and geo["bbox"] else None
        drop = {cov_col} if cov_col else set()
        if geo is not None and kind == "table":
            drop.add(geo["primary"])
        columns = [n for n in pf.schema_arrow.names if n not in drop]
        if groups:
            table = pf.read_row_groups(groups, columns=columns, use_threads=False)
        else:
            table = pf.schema_arrow.empty_table().select(columns)
        df = table.to_pandas().reset_index(drop=True)
    except ToolkitError:
        raise
    except Exception as exc:  # pyarrow errors may carry paths or URLs
        raise ToolkitError("bad_file", f"cannot read Parquet input: {scrub(str(exc))[:200]}") from None

    if geo is not None and kind != "table":
        g = geo["primary"]
        df[g] = shapely.from_wkb(df[g].to_numpy())
        frame = gpd.GeoDataFrame(df, geometry=g, crs=crs)
        _check_vertices(frame, caps["max_vertices"])
    else:
        frame = df
    return Loaded(frame, meta.num_rows, len(df), transport.bytes_read - before, uri, crs)


def _read_ogr(ctx: Context, uri: str, kind: str, area: StudyArea | None) -> Loaded:
    import pyogrio

    caps, transport = ctx.caps, ctx.transport
    before = transport.bytes_read
    ext = PurePosixPath(urlparse(uri).path).suffix.lower()
    path = ctx.tmp_path(ext)
    transport.download(uri, path)
    try:
        if len(pyogrio.list_layers(path)) > 1:
            raise ToolkitError("unsupported_format", "input has more than one layer")
        info = pyogrio.read_info(path)
        features = int(info["features"])
        if features > caps["max_source_rows"]:
            raise ToolkitError("cap_exceeded", f"input has {features} features; cap is {caps['max_source_rows']}")
        if kind == "table":
            frame = pyogrio.read_dataframe(path, read_geometry=False)
            crs = None
        else:
            if not info.get("crs"):
                raise ToolkitError("crs_missing", "input geometry has no coordinate system")
            import pyproj

            crs = pyproj.CRS.from_user_input(info["crs"])
            bbox = tuple(area.in_crs(crs).bounds) if area is not None else None
            frame = pyogrio.read_dataframe(path, bbox=bbox)
    except ToolkitError:
        raise
    except Exception as exc:
        raise ToolkitError("bad_file", f"cannot read input: {scrub(str(exc))[:200]}") from None
    if len(frame) > caps["max_read_rows"]:
        raise ToolkitError("cap_exceeded", f"read loaded {len(frame)} rows; cap is {caps['max_read_rows']}")
    if kind != "table":
        _check_vertices(frame, caps["max_vertices"])
    return Loaded(frame, features if features >= 0 else len(frame), len(frame),
                  transport.bytes_read - before, uri, crs)


def read_input(ctx: Context, uri: str, kind: str, area: StudyArea | None = None) -> Loaded:
    """Read a vector or table input (kind: vector | table | vector_or_table)."""
    fmt = input_format(uri)
    if fmt == "raster":
        raise ToolkitError("unsupported_format", "a raster is not valid for this role")
    return (_read_parquet if fmt == "parquet" else _read_ogr)(ctx, uri, kind, area)


def fetch_raster(ctx: Context, uri: str) -> str:
    """Download a GeoTIFF to a temp path (capped) and return the path."""
    if input_format(uri) != "raster":
        raise ToolkitError("unsupported_format", "raster input must be a .tif/.tiff file")
    path = ctx.tmp_path(".tif")
    ctx.transport.download(uri, path)
    return path


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def hilbert_sorted(gdf):  # noqa: ANN001
    """Sort rows along a Hilbert curve (empty/null geometries last), stably."""
    import numpy as np

    if len(gdf) == 0:
        return gdf
    geoms = gdf.geometry
    valid = ~(geoms.isna() | geoms.is_empty).to_numpy()
    if not valid.any():
        return gdf
    dist = np.full(len(gdf), np.inf)
    sub = geoms[valid]
    dist[valid] = sub.hilbert_distance(total_bounds=sub.total_bounds).to_numpy()
    return gdf.iloc[np.argsort(dist, kind="stable")].reset_index(drop=True)


def frame_bounds(frame) -> list[float] | None:  # noqa: ANN001
    if not hasattr(frame, "total_bounds") or len(frame) == 0:
        return None
    b = [float(v) for v in frame.total_bounds]
    return b if all(v == v for v in b) else None


def write_output(frame, fmt: str, path: str, caps: dict[str, int]) -> int:  # noqa: ANN001
    """Write *frame* (GeoParquet 1,000-row groups, Hilbert sorted, bbox column; GeoJSON; or CSV)."""
    import geopandas as gpd

    is_geo = isinstance(frame, gpd.GeoDataFrame)
    if len(frame) > caps["max_output_rows"]:
        raise ToolkitError("cap_exceeded", f"output has {len(frame)} rows; cap is {caps['max_output_rows']}")
    if fmt == "geojson":
        if not is_geo:
            raise ToolkitError("bad_format", "geojson output needs a vector result; use parquet")
        if len(frame) > caps["max_geojson_rows"]:
            raise ToolkitError("cap_exceeded", f"geojson output is limited to {caps['max_geojson_rows']} rows")
        frame.to_file(path, driver="GeoJSON")
    elif fmt == "csv":
        # Tables only: geometry (and the bbox covering column) are dropped; text keys stay text.
        if is_geo:
            frame = frame.drop(columns=[c for c in (frame.geometry.name, "bbox") if c in frame.columns])
        frame.to_csv(path, index=False)
    elif is_geo:
        frame = hilbert_sorted(frame)
        frame.to_parquet(path, index=False, row_group_size=1000, write_covering_bbox=len(frame) > 0)
    else:
        frame.to_parquet(path, index=False, row_group_size=1000)
    size = os.path.getsize(path)
    if size > caps["max_output_bytes"]:
        raise ToolkitError("cap_exceeded", f"output is {size} bytes; cap is {caps['max_output_bytes']}")
    return size
