"""Geospatial toolkit for the DSO Geo Actor.

Kept import-light on purpose: importing ``toolkit`` must not import geopandas.
Heavy modules (``runner``, ``vector``, ``network``, ``io``) are imported only
when a toolkit operation is dispatched, after the memory cap is applied.
"""
