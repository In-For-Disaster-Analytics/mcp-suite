"""Safe IO: redirects, address checks, range reads, caps, upload (no live network)."""

from __future__ import annotations

import io
import os
import sys
import urllib.error

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytest.importorskip("geopandas")
pytest.importorskip("pyarrow")

import toolkit.io as tio  # noqa: E402
from toolkit.runtime import DEFAULT_CAPS, ToolkitError  # noqa: E402

from tests.toolkit_fixtures import CKAN, TAPIS, grid_blocks, make_token, write_geoparquet  # noqa: E402

HOSTS = frozenset({CKAN, TAPIS})
TOKEN = make_token()


class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status, self._body, self.headers = status, io.BytesIO(body), headers or {}

    def getcode(self):
        return self.status

    def read(self, n=-1):
        return self._body.read(n)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Serves one byte string with HTTP Range support; records requests."""

    def __init__(self, data, honour_range=True, content_length=True):
        self.data, self.honour, self.requests, self.cl = data, honour_range, [], content_length

    def open(self, req, timeout=None):
        self.requests.append(req)
        rng = req.get_header("Range")
        if rng and self.honour:
            spec = rng.split("=")[1]
            if spec.startswith("-"):
                start, end = max(len(self.data) - int(spec[1:]), 0), len(self.data) - 1
            else:
                a, b = spec.split("-")
                start, end = int(a), min(int(b), len(self.data) - 1)
            return FakeResponse(206, self.data[start:end + 1],
                                {"Content-Range": f"bytes {start}-{end}/{len(self.data)}"})
        headers = {"Content-Length": str(len(self.data))} if self.cl else {}
        return FakeResponse(200, self.data, headers)


def transport(opener, **caps):
    return tio.HttpTransport(HOSTS, f"https://{TAPIS}", TOKEN, {**DEFAULT_CAPS, **caps}, opener=opener)


class TestAddressChecks:
    @pytest.mark.parametrize("ip", ["127.0.0.1", "10.1.2.3", "192.168.0.5", "172.16.0.1", "169.254.169.254",
                                    "::1", "fd00::1", "fe80::1", "::ffff:10.0.0.1", "100.64.0.1", "0.0.0.0",
                                    "224.0.0.1"])
    def test_non_public_refused(self, ip):
        assert not tio.is_public_ip(ip)

    def test_public_allowed(self):
        assert tio.is_public_ip("8.8.8.8") and tio.is_public_ip("2606:4700:4700::1111")

    def test_assert_public_host_blocks_internal_resolution(self, monkeypatch):
        monkeypatch.setattr(tio, "_resolve", lambda h, p: ["93.184.216.34", "10.0.0.7"])
        with pytest.raises(ToolkitError) as e:
            tio.assert_public_host("mixed.example.org")
        assert e.value.code == "blocked_address"

    def test_connection_to_non_allowed_host_is_pinned_and_checked(self, monkeypatch):
        monkeypatch.setattr(tio, "_resolve", lambda h, p: ["127.0.0.1"])
        conn = tio._PinnedHTTPSConnection("evil.example.org")
        conn.allowed_hosts = HOSTS
        with pytest.raises(ToolkitError) as e:
            conn.connect()
        assert e.value.code == "blocked_address"


class TestRedirects:
    def req(self):
        import urllib.request

        return urllib.request.Request(f"https://{CKAN}/f", headers={tio.TOKEN_HEADER: TOKEN, "Range": "bytes=0-9"})

    def follow(self, url, monkeypatch, public=True):
        monkeypatch.setattr(tio, "_resolve", lambda h, p: ["93.184.216.34"] if public else ["10.0.0.9"])
        handler = tio.SafeRedirectHandler(HOSTS)
        return handler.redirect_request(self.req(), None, 302, "Found", {}, url)

    def has_token(self, req):
        return any(k.lower() == "x-tapis-token" for k in {**req.headers, **req.unredirected_hdrs})

    def test_token_kept_for_allowed_host(self, monkeypatch):
        assert self.has_token(self.follow(f"https://{TAPIS}/x", monkeypatch))

    def test_token_stripped_for_other_public_host(self, monkeypatch):
        new = self.follow("https://storage.example.net/blob", monkeypatch)
        assert not self.has_token(new)
        assert new.get_header("Range") == "bytes=0-9"

    @pytest.mark.parametrize("url", ["http://storage.example.net/x", "file:///etc/passwd", "ftp://a.b/c",
                                     "https://user:pw@storage.example.net/x", "https://storage.example.net:8443/x"])
    def test_bad_scheme_credentials_or_port_refused(self, url, monkeypatch):
        with pytest.raises(ToolkitError) as e:
            self.follow(url, monkeypatch)
        assert e.value.code == "blocked_redirect"

    @pytest.mark.parametrize("url", ["https://169.254.169.254/latest/meta-data", "https://internal.example.org/x"])
    def test_private_target_refused(self, url, monkeypatch):
        if url.split("/")[2][0].isdigit():
            monkeypatch.undo()  # real resolution of a literal IP, no DNS needed
            with pytest.raises(ToolkitError) as e:
                tio.SafeRedirectHandler(HOSTS).redirect_request(self.req(), None, 302, "Found", {}, url)
        else:
            with pytest.raises(ToolkitError) as e:
                self.follow(url, monkeypatch, public=False)
        assert e.value.code == "blocked_address"

    def test_allowed_host_redirect_skips_address_check(self, monkeypatch):
        monkeypatch.setattr(tio, "_resolve", lambda h, p: pytest.fail("must not resolve allowed hosts"))
        assert tio.SafeRedirectHandler(HOSTS).redirect_request(
            self.req(), None, 302, "Found", {}, f"https://{TAPIS}/y") is not None

    def test_upload_opener_never_follows_redirects(self):
        assert tio._NoRedirect().redirect_request(None, None, 302, "", {}, "https://x/") is None


class TestTransport:
    def test_download_streams_with_token_header(self, tmp_path):
        op = FakeOpener(b"x" * 5000)
        t = transport(op)
        assert t.download(f"https://{CKAN}/a.parquet", str(tmp_path / "o")) == 5000
        assert op.requests[0].get_header("X-tapis-token") == TOKEN
        assert t.bytes_read == 5000

    def test_content_length_over_cap_refused_before_reading(self, tmp_path):
        with pytest.raises(ToolkitError) as e:
            transport(FakeOpener(b"x" * 5000), max_download_bytes=1000).download(
                f"https://{CKAN}/a", str(tmp_path / "o"))
        assert e.value.code == "cap_exceeded"

    def test_stream_over_cap_without_content_length(self, tmp_path):
        with pytest.raises(ToolkitError) as e:
            transport(FakeOpener(b"x" * 5000, content_length=False), max_download_bytes=1000).download(
                f"https://{CKAN}/a", str(tmp_path / "o"))
        assert e.value.code == "cap_exceeded"

    def test_tapis_uri_maps_to_files_content_endpoint(self):
        t = transport(FakeOpener(b""))
        assert t.request_url("tapis://ls6/scratch/06659/alice/f.parquet") == \
            f"https://{TAPIS}/v3/files/content/ls6/scratch/06659/alice/f.parquet"

    def test_tapis_uri_needs_token(self):
        t = tio.HttpTransport(HOSTS, f"https://{TAPIS}", "", dict(DEFAULT_CAPS), opener=FakeOpener(b""))
        with pytest.raises(ToolkitError):
            t.request_url("tapis://ls6/a/b")

    def test_http_errors_hide_body_and_token(self):
        class Boom:
            def open(self, req, timeout=None):
                raise urllib.error.HTTPError(req.full_url, 403, f"denied {TOKEN}", {}, io.BytesIO(TOKEN.encode()))

        with pytest.raises(ToolkitError) as e:
            transport(Boom()).download(f"https://{CKAN}/a", "/dev/null")
        assert TOKEN not in e.value.message and "403" in e.value.message

    def test_range_read_fetches_only_needed_row_groups(self, tmp_path):
        import pyarrow.parquet as pq

        path = tmp_path / "big.parquet"
        write_geoparquet(grid_blocks(150), path, row_group_size=100)  # 22,500 rows, 225 groups
        data = path.read_bytes()
        t = transport(FakeOpener(data))
        ctx = tio.Context(TOKEN, t.caps, t, str(tmp_path))
        area = tio.StudyArea({"kind": "bbox", "bbox": [-105.0, 40.0, -104.97, 40.03]})
        loaded = tio.read_input(ctx, f"https://{CKAN}/big.parquet", "vector", area)
        assert loaded.source_rows == 22500 and 0 < loaded.rows_read < 1500
        assert loaded.bytes_read < len(data) / 4
        assert pq.ParquetFile(io.BytesIO(data)).metadata.num_rows == 22500

    def test_range_unsupported_falls_back_to_download(self, tmp_path):
        path = tmp_path / "b.parquet"
        write_geoparquet(grid_blocks(), path)
        t = transport(FakeOpener(path.read_bytes(), honour_range=False))
        ctx = tio.Context(TOKEN, t.caps, t, str(tmp_path))
        loaded = tio.read_input(ctx, f"https://{CKAN}/b.parquet", "vector", None)
        assert loaded.rows_read == 100

    def test_a_tapis_input_is_downloaded_whole_never_read_in_ranges(self, tmp_path):
        # Tapis Files answers any Range header with HTTP 500; the read must not send one.
        path = tmp_path / "b.parquet"
        write_geoparquet(grid_blocks(), path)

        class TapisFiles(FakeOpener):
            def open(self, req, timeout=None):
                if req.get_header("Range"):
                    raise urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", {}, None)
                return super().open(req, timeout)

        opener = TapisFiles(path.read_bytes())
        t = transport(opener)
        ctx = tio.Context(TOKEN, t.caps, t, str(tmp_path))
        loaded = tio.read_input(ctx, "tapis://ls6/scratch/06659/alice/b.parquet", "vector", None)
        assert loaded.rows_read == 100
        assert opener.requests and not any(r.get_header("Range") for r in opener.requests)
        assert all("/v3/files/content/ls6/" in r.full_url for r in opener.requests)

    def test_unsupported_extension_refused(self, tmp_path):
        ctx = tio.Context(TOKEN, dict(DEFAULT_CAPS), None, str(tmp_path))
        with pytest.raises(ToolkitError) as e:
            tio.read_input(ctx, f"https://{CKAN}/a.csv", "table")
        assert e.value.code == "unsupported_format"

    def test_footer_row_count_cap(self, tmp_path):
        path = tmp_path / "b.parquet"
        write_geoparquet(grid_blocks(), path)
        t = transport(FakeOpener(path.read_bytes()), max_source_rows=10)
        ctx = tio.Context(TOKEN, t.caps, t, str(tmp_path))
        with pytest.raises(ToolkitError) as e:
            tio.read_input(ctx, f"https://{CKAN}/b.parquet", "vector")
        assert e.value.code == "cap_exceeded"

    def test_uncompressed_size_cap(self, tmp_path):
        path = tmp_path / "b.parquet"
        write_geoparquet(grid_blocks(), path)
        t = transport(FakeOpener(path.read_bytes()), max_read_uncompressed_bytes=100)
        ctx = tio.Context(TOKEN, t.caps, t, str(tmp_path))
        with pytest.raises(ToolkitError) as e:
            tio.read_input(ctx, f"https://{CKAN}/b.parquet", "vector")
        assert e.value.code == "cap_exceeded"

    def test_geojson_input_read_by_area(self, tmp_path):
        path = tmp_path / "b.geojson"
        grid_blocks().to_file(path, driver="GeoJSON")
        t = transport(FakeOpener(path.read_bytes()))
        ctx = tio.Context(TOKEN, t.caps, t, str(tmp_path))
        area = tio.StudyArea({"kind": "bbox", "bbox": [-105.0, 40.0, -104.985, 40.015]})
        loaded = tio.read_input(ctx, f"https://{CKAN}/b.geojson", "vector", area)
        assert 0 < loaded.rows_read < 100 and loaded.source_rows == 100

    def test_upload_posts_multipart_without_redirects(self, tmp_path, monkeypatch):
        f = tmp_path / "cut_to_area.parquet"
        f.write_bytes(b"PAR1-data")
        seen = {}

        class Up:
            def open(self, req, timeout=None):
                seen["req"], seen["body"] = req, req.data.read()
                return FakeResponse(201, b"{}")

        monkeypatch.setattr(tio, "build_opener", lambda hosts, follow_redirects=True:
                            seen.setdefault("follow", follow_redirects) is None or Up())
        t = transport(FakeOpener(b""))
        t.upload("ls6", "/scratch/06659/alice/dynamo-runs/run-1/step-1/", str(f), "cut_to_area.parquet")
        req = seen["req"]
        assert req.full_url == (f"https://{TAPIS}/v3/files/ops/ls6/scratch/06659/alice/dynamo-runs/run-1/"
                                "step-1/cut_to_area.parquet")
        assert req.get_method() == "POST" and req.get_header("X-tapis-token") == TOKEN
        assert b"PAR1-data" in seen["body"] and b'filename="cut_to_area.parquet"' in seen["body"]
        assert int(req.get_header("Content-length")) == len(seen["body"])
        assert seen["follow"] is False
