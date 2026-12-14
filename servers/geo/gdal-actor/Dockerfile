# Phase 0b — GDAL Abaco actor image
#
# Base: official GDAL ubuntu-small image pinned to 3.9.2.
# This image already includes:
#   gdalinfo, gdalwarp, gdal_translate, gdaladdo, python3, python3-pip
#
# Python packages are installed into a venv (see below) at exact pinned versions:
# flopy/rasterio/numpy/shapely for the raster and groundwater operations, and
# geopandas/pyogrio/pyproj/pandas/pyarrow/networkx for the geospatial toolkit
# (toolkit/ package). The network and Tapis code paths themselves are stdlib
# (urllib) — geopandas/pyarrow never open URLs.
# TODO (recommended next): install with --require-hashes from a hashed
# requirements file, pin the base image by digest, and run pip-audit in CI.

FROM ghcr.io/osgeo/gdal:ubuntu-small-3.9.2

LABEL org.opencontainers.image.title="dso-geo GDAL actor" \
      org.opencontainers.image.version="0.1.0" \
      org.opencontainers.image.description="Abaco actor that runs validated GDAL operations with /vsicurl/ HTTP reads" \
      gdal_version="3.9.2"

# ubuntu-small ships numpy 1.26.4 via Debian packages. pip cannot uninstall
# Debian-managed packages (no RECORD file), so installing into the system
# Python fails. Use a venv to get a clean install of our pinned versions.
RUN apt-get update -qq && \
    apt-get install -y --no-install-recommends python3-pip python3-venv && \
    rm -rf /var/lib/apt/lists/*

ENV VIRTUAL_ENV=/opt/venv
RUN python3 -m venv $VIRTUAL_ENV
ENV PATH="$VIRTUAL_ENV/bin:$PATH"

RUN pip install --no-cache-dir \
    flopy==3.9.3 \
    rasterio==1.4.3 \
    numpy==2.2.6 \
    shapely==2.1.0 \
    geopandas==1.1.1 \
    pyogrio==0.11.1 \
    pyproj==3.7.1 \
    pandas==2.3.1 \
    pyarrow==21.0.0 \
    networkx==3.5

# GDAL /vsicurl tuning for CKAN-style download endpoints (redirects, and
# servers that may not honor HTTP Range). EMPTY_DIR stops GDAL from probing for
# sidecar files (.aux.xml/.ovr/...), each of which would be a wasted round-trip
# against a redirecting/non-range endpoint; no HEAD avoids an extra request;
# retries smooth over transient proxy hiccups. These are overridable at runtime.
ENV GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR \
    CPL_VSIL_CURL_USE_HEAD=NO \
    GDAL_HTTP_MAX_RETRY=3 \
    GDAL_HTTP_RETRY_DELAY=1

# Create output directory (overridable via OUTPUT_DIR env var at runtime)
RUN mkdir -p /data/out

WORKDIR /app

# Copy Python modules (no __pycache__ or test files)
COPY actor.py          /app/actor.py
COPY validators.py     /app/validators.py
COPY register_to_ckan.py /app/register_to_ckan.py
COPY toolkit/          /app/toolkit/

# Abaco convention: entrypoint reads MSG env var for the operation message.
# Local testing: pass --message '<json>' or pipe JSON to stdin.
ENTRYPOINT ["python3", "/app/actor.py"]
