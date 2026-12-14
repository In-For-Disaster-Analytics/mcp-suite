"""network_paths: shortest-path distances and service areas over a line network (networkx).

Lines are connected only at their end points (no splitting at mid-line crossings).
Work happens in a metric CRS (the network's own if it is in metres, else an
estimated UTM zone); results are returned in the network's CRS.
"""

from __future__ import annotations

import math
from typing import Any

from .io import Loaded, key_category
from .runtime import ToolkitError
from .vector import OpResult, _require_columns

_NODE_DECIMALS = 3  # snap line ends that agree to a millimetre


def _metric_crs(frame):  # noqa: ANN001
    crs = frame.crs
    if crs.is_projected and abs(crs.axis_info[0].unit_conversion_factor - 1.0) < 1e-9:
        return crs
    return frame.estimate_utm_crs()


def _node(xy) -> tuple[float, float]:  # noqa: ANN001
    return (round(xy[0], _NODE_DECIMALS), round(xy[1], _NODE_DECIMALS))


def _build_graph(net, cost_field: str | None, caps: dict):  # noqa: ANN001
    import networkx as nx

    if not net.geom_type.isin(["LineString", "MultiLineString"]).all():
        raise ToolkitError("bad_geometry", "network must contain only lines")
    lines = net.explode(index_parts=False).reset_index(drop=True)
    lines = lines[~lines.geometry.is_empty]
    if len(lines) > caps["max_edges"]:
        raise ToolkitError("cap_exceeded", f"network has {len(lines)} edges; cap is {caps['max_edges']}")
    if cost_field:
        _require_columns(lines, [cost_field], "network")
        if key_category(lines[cost_field]) not in ("integer", "float"):
            raise ToolkitError("bad_value_type", f"network.{cost_field} is not numeric")
        costs = lines[cost_field].astype("float64").to_numpy()
        if not all(math.isfinite(c) and c >= 0 for c in costs):
            raise ToolkitError("bad_value_type", f"network.{cost_field} must be finite and non-negative")
    else:
        costs = lines.geometry.length.to_numpy()
    graph = nx.Graph()
    for geom, cost in zip(lines.geometry, costs):
        coords = list(geom.coords)
        a, b = _node(coords[0]), _node(coords[-1])
        if a == b:
            continue
        old = graph.get_edge_data(a, b)
        if old is None or cost < old["w"]:
            graph.add_edge(a, b, w=float(cost), geom=geom)
        if graph.number_of_nodes() > caps["max_nodes"]:
            raise ToolkitError("cap_exceeded", f"network has more than {caps['max_nodes']} nodes")
    if graph.number_of_edges() == 0:
        raise ToolkitError("empty_network", "network has no usable edges")
    return graph


def _snap(points, graph, max_snap: float, role: str) -> list[tuple[float, float]]:  # noqa: ANN001
    import shapely

    if not points.geom_type.isin(["Point"]).all():
        raise ToolkitError("bad_geometry", f"{role} must contain only points")
    nodes = list(graph.nodes)
    tree = shapely.STRtree(shapely.points(nodes))
    idx, dist = tree.query_nearest(points.geometry.values, return_distance=True, all_matches=False)
    snapped: dict[int, tuple[float, float]] = {}
    for p, n, d in zip(idx[0], idx[1], dist):
        if d > max_snap:
            raise ToolkitError("unsnapped_point", f"{role} row {int(p)} is {d:.1f} m from the network; "
                               f"limit is {max_snap} m")
        snapped[int(p)] = nodes[int(n)]
    if len(snapped) != len(points):
        raise ToolkitError("unsnapped_point", f"{role} has points that cannot be snapped")
    return [snapped[i] for i in range(len(points))]


def _ids(points, id_field: str | None) -> list[Any]:  # noqa: ANN001
    if id_field:
        _require_columns(points, [id_field], "points")
        return [str(v) for v in points[id_field]]
    return list(range(len(points)))


def network_paths(inputs: dict[str, Loaded], params: dict, area, caps: dict) -> OpResult:  # noqa: ANN001
    import geopandas as gpd
    import pandas as pd
    import networkx as nx
    import shapely
    from shapely.ops import unary_union

    mode = params["mode"]
    network = inputs["network"].frame
    work = _metric_crs(network)
    graph = _build_graph(network.to_crs(work), params.get("cost_field"), caps)
    max_snap = params.get("max_snap_distance", 100)
    origins_gdf = inputs["points"].frame.reset_index(drop=True)
    if len(origins_gdf) > caps["max_sources"]:
        raise ToolkitError("cap_exceeded", f"{len(origins_gdf)} source points; cap is {caps['max_sources']}")
    origins = _snap(origins_gdf.to_crs(work), graph, max_snap, "points")
    ids = _ids(origins_gdf, params.get("id_field"))
    kt = {params["id_field"]: key_category(origins_gdf[params["id_field"]])} if params.get("id_field") else {}

    if mode == "distances":
        if "targets" in inputs:
            tgt_gdf = inputs["targets"].frame.reset_index(drop=True)
            targets = _snap(tgt_gdf.to_crs(work), graph, max_snap, "targets")
            tids = _ids(tgt_gdf, params.get("id_field"))
        else:
            targets, tids = origins, ids
        if len(origins) * len(targets) > caps["max_pairs"]:
            raise ToolkitError("cap_exceeded", f"{len(origins) * len(targets)} pairs; cap is {caps['max_pairs']}")
        rows = []
        for oid, src in zip(ids, origins):
            reach = nx.single_source_dijkstra_path_length(graph, src, weight="w")
            for tid, dst in zip(tids, targets):
                rows.append((oid, tid, reach.get(dst, float("nan"))))
        return OpResult(pd.DataFrame(rows, columns=["origin_id", "target_id", "distance"]), kt)

    radius = params.get("radius")
    if radius is None:
        raise ToolkitError("bad_params", "radius is required for service_area")
    if radius > caps["max_radius"]:
        raise ToolkitError("cap_exceeded", f"radius {radius} is above the cap {caps['max_radius']}")
    buf = params.get("buffer", 50)
    geoms, counts = [], []
    for src in origins:
        reached = nx.single_source_dijkstra_path_length(graph, src, cutoff=radius, weight="w")
        lines = [d["geom"] for a, b, d in graph.subgraph(reached).edges(data=True)]
        shape = unary_union(lines).buffer(buf) if lines else shapely.Point(src).buffer(buf)
        geoms.append(shape)
        counts.append(len(reached))
    out = gpd.GeoDataFrame({"origin_id": ids, "radius": radius, "n_nodes": counts}, geometry=geoms, crs=work)
    return OpResult(out.to_crs(network.crs), kt)
