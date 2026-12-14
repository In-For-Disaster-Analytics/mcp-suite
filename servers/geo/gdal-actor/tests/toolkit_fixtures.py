"""Synthetic fixtures for toolkit tests (no real drone, lidar or household data)."""

from __future__ import annotations

import base64
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

CKAN = "ckan.example.org"
TAPIS = "tapis.example.org"
TOKEN_USER = "alice"
LOCATION = f"tapis://ls6/scratch/06659/{TOKEN_USER}/dynamo-runs/run-1/step-1-geo_toolkit/"


def make_token(username: str = TOKEN_USER) -> str:
    def b64(obj) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"eyJ{b64({'alg': 'none'})[3:]}.{b64({'tapis/username': username})}.c2lnbmF0dXJlLXNpZw"


def block_id(n: int) -> str:
    """15-character id with a leading zero (Colorado's state code is 08)."""
    return f"08013{n:010d}"


def grid_blocks(n: int = 10):
    """n x n squares of 0.01 degrees from (-105, 40), EPSG:4326, row-major ids."""
    import geopandas as gpd
    import shapely

    rows = []
    for i in range(n):
        for j in range(n):
            x, y = -105 + 0.01 * i, 40 + 0.01 * j
            rows.append((block_id(i * n + j), i, j, shapely.box(x, y, x + 0.01, y + 0.01)))
    return gpd.GeoDataFrame(rows, columns=["GEOID20", "i", "j", "geometry"], crs=4326)


def write_geoparquet(gdf, path, row_group_size: int = 10) -> None:
    from toolkit.io import hilbert_sorted

    hilbert_sorted(gdf).to_parquet(path, index=False, row_group_size=row_group_size, write_covering_bbox=True)


class FakeTransport:
    """In-memory transport: uri -> local file path. Counts bytes like HttpTransport."""

    def __init__(self, files: dict[str, str], ranged: bool = True) -> None:
        self.files, self.ranged, self.bytes_read, self.uploads = files, ranged, 0, []

    def open_ranged(self, uri):
        import io as stdio

        from toolkit.io import RangeUnsupported

        if not self.ranged:
            raise RangeUnsupported()
        outer = self

        class Counting(stdio.RawIOBase):
            def __init__(self):
                super().__init__()
                self._fh = open(outer.files[uri], "rb")

            def readable(self):
                return True

            def seekable(self):
                return True

            def seek(self, offset, whence=0):
                return self._fh.seek(offset, whence)

            def tell(self):
                return self._fh.tell()

            def readinto(self, b):
                n = self._fh.readinto(b)
                outer.bytes_read += n
                return n

            def close(self):
                self._fh.close()
                super().close()

        return Counting()

    def download(self, uri, dest):
        shutil.copyfile(self.files[uri], dest)
        size = os.path.getsize(dest)
        self.bytes_read += size
        return size

    def upload(self, system, path, local_path, filename):
        with open(local_path, "rb") as fh:
            self.uploads.append((system, path, filename, fh.read()))
