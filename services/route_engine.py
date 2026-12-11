import heapq
import math
from typing import Any, Optional

import requests

from ai.route_optimizer import RouteOptimizer
from ai.traffic_predictor import TrafficPredictor
from config import Config
from database.db import query_all


def haversine_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in meters between two WGS84 points."""
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def compute_bearing(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Compass bearing in degrees [0, 360) from point 1 to point 2."""
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dl = math.radians(lng2 - lng1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    deg = math.degrees(math.atan2(y, x))
    return (deg + 360.0) % 360.0


def bearing_to_approach_axis(bearing_deg: float) -> str:
    """Map travel bearing to signal phase axis ('N-S' or 'E-W')."""
    b = bearing_deg % 180.0
    if b <= 45.0 or b >= 135.0:
        return "N-S"
    return "E-W"


def densify_polyline(coords_latlng: list[list[float]], step_meters: float = 110.0) -> list[list[float]]:
    """Interpolate waypoints so simulated ambulance tracking moves smoothly along roads."""
    if len(coords_latlng) < 2:
        return coords_latlng
    result = [coords_latlng[0]]
    for i in range(len(coords_latlng) - 1):
        lat1, lng1 = coords_latlng[i]
        lat2, lng2 = coords_latlng[i + 1]
        dist = haversine_meters(lat1, lng1, lat2, lng2)
        if dist > step_meters:
            steps = max(2, int(math.ceil(dist / step_meters)))
            for s in range(1, steps):
                t = s / steps
                result.append([round(lat1 + (lat2 - lat1) * t, 6), round(lng1 + (lng2 - lng1) * t, 6)])
        result.append([round(lat2, 6), round(lng2, 6)])
    return result


class RouteEngine:
    """Calculates candidate routes via OSRM with a deterministic Bengaluru graph fallback."""

    # Deterministic Bengaluru road-network edges connecting junction codes for multi-route fallback
    FALLBACK_EDGES = {
        "JNC-MG": ["JNC-TRN", "JNC-RCH"],
        "JNC-TRN": ["JNC-MG", "JNC-DOM", "JNC-IND", "JNC-EJP"],
        "JNC-IND": ["JNC-TRN", "JNC-DOM"],
        "JNC-DOM": ["JNC-TRN", "JNC-IND", "JNC-EJP"],
        "JNC-RCH": ["JNC-MG", "JNC-EJP", "JNC-DYR", "JNC-WTR"],
        "JNC-EJP": ["JNC-TRN", "JNC-DOM", "JNC-KRM", "JNC-WTR", "JNC-RCH"],
        "JNC-KRM": ["JNC-EJP", "JNC-WTR"],
        "JNC-WTR": ["JNC-EJP", "JNC-KRM", "JNC-DYR", "JNC-RCH"],
        "JNC-DYR": ["JNC-RCH", "JNC-WTR", "JNC-JYN"],
        "JNC-JYN": ["JNC-DYR", "JNC-WTR"],
    }

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path
        self.traffic_predictor = TrafficPredictor()
        self.optimizer = RouteOptimizer()

    def calculate_routes(
        self,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
        hospital_name: str = "Destination Hospital",
        speed_kmph: float = Config.DEFAULT_AMBULANCE_SPEED_KMPH,
        force_fallback: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Return ranked candidate routes with junctions, ETA predictions, and optimization scores."""
        use_fallback = Config.FORCE_ROUTING_FALLBACK if force_fallback is None else force_fallback
        junctions = query_all("SELECT * FROM junctions ORDER BY id", db_path=self.db_path)
        traffic_snapshot = self.traffic_predictor.get_junction_traffic_snapshot(db_path=self.db_path)

        candidates: list[dict[str, Any]] = []
        osrm_used = False
        osrm_error: Optional[str] = None

        if not use_fallback:
            try:
                candidates = self._fetch_osrm_routes(
                    origin_lat, origin_lng, dest_lat, dest_lng, junctions, speed_kmph
                )
                osrm_used = len(candidates) > 0
            except Exception as exc:
                osrm_error = str(exc)
                candidates = []

        # If OSRM failed or returned fewer than 2 routes, add deterministic local fallback routes
        if len(candidates) < 2:
            fallback_routes = self._build_fallback_routes(
                origin_lat, origin_lng, dest_lat, dest_lng, hospital_name, junctions, speed_kmph
            )
            existing_names = {c["name"] for c in candidates}
            for fb in fallback_routes:
                if fb["name"] not in existing_names:
                    candidates.append(fb)

        ranked = self.optimizer.score_and_rank_routes(candidates, traffic_snapshot)
        return {
            "routes": ranked,
            "recommended_route": ranked[0] if ranked else None,
            "routing_provider": "OSRM" if osrm_used else "LOCAL_FALLBACK",
            "fallback_used": not osrm_used,
            "osrm_error": osrm_error,
        }

    def _fetch_osrm_routes(
        self,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
        junctions: list[dict[str, Any]],
        speed_kmph: float,
    ) -> list[dict[str, Any]]:
        url = (
            f"{Config.OSRM_BASE_URL}/route/v1/driving/"
            f"{origin_lng},{origin_lat};{dest_lng},{dest_lat}"
            "?alternatives=true&overview=full&geometries=geojson"
        )
        resp = requests.get(url, timeout=Config.OSRM_TIMEOUT_SEC)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != "Ok" or not payload.get("routes"):
            return []

        routes_out = []
        speed_mps = max(speed_kmph / 3.6, 5.0)
        for idx, r in enumerate(payload["routes"][:3]):
            coords_lonlat = r["geometry"]["coordinates"]
            coords_latlng = densify_polyline([[c[1], c[0]] for c in coords_lonlat], step_meters=110.0)
            geojson = {
                "type": "LineString",
                "coordinates": [[p[1], p[0]] for p in coords_latlng],
            }
            distance_m = float(r.get("distance", self._polyline_length(coords_latlng)))
            duration_s = max(float(r.get("duration", distance_m / speed_mps)), distance_m / speed_mps)
            matched_junctions = self.map_junctions_to_route(coords_latlng, junctions, speed_kmph)
            routes_out.append(
                {
                    "route_id": f"osrm-{idx + 1}",
                    "name": f"OSRM Route {idx + 1}" + (" (Primary)" if idx == 0 else " (Alternative)"),
                    "source": "OSRM",
                    "geojson": geojson,
                    "waypoints": coords_latlng,
                    "distance_meters": round(distance_m, 1),
                    "duration_sec": round(duration_s, 1),
                    "junctions": matched_junctions,
                }
            )
        return routes_out

    def _build_fallback_routes(
        self,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
        hospital_name: str,
        junctions: list[dict[str, Any]],
        speed_kmph: float,
    ) -> list[dict[str, Any]]:
        """Generate multiple realistic Bengaluru road-corridor routes using shortest-path + penalized alternative."""
        by_code = {j["code"]: j for j in junctions}
        if not by_code:
            pts = densify_polyline([[origin_lat, origin_lng], [dest_lat, dest_lng]])
            dist = self._polyline_length(pts)
            return [
                {
                    "route_id": "fallback-direct",
                    "name": f"Direct Corridor to {hospital_name}",
                    "source": "LOCAL_FALLBACK",
                    "geojson": {"type": "LineString", "coordinates": [[p[1], p[0]] for p in pts]},
                    "waypoints": pts,
                    "distance_meters": round(dist, 1),
                    "duration_sec": round(dist / max(speed_kmph / 3.6, 5.0), 1),
                    "junctions": [],
                }
            ]

        # Pick 2 nearest junctions to origin and 2 nearest to destination so paths diversify cleanly
        sorted_start = sorted(
            junctions, key=lambda j: haversine_meters(origin_lat, origin_lng, j["lat"], j["lng"])
        )
        sorted_end = sorted(
            junctions, key=lambda j: haversine_meters(dest_lat, dest_lng, j["lat"], j["lng"])
        )

        paths_codes: list[list[str]] = []
        seen_signatures: set[tuple[str, ...]] = set()

        # First shortest path
        p1 = self._dijkstra_path(by_code, sorted_start[0]["code"], sorted_end[0]["code"], penalized={})
        if p1:
            paths_codes.append(p1)
            seen_signatures.add(tuple(p1))

        # Penalize intermediate nodes of p1 to find genuine alternative corridors
        if p1 and len(p1) > 2:
            penalized = {code: 3.5 for code in p1[1:-1]}
            p2 = self._dijkstra_path(by_code, sorted_start[0]["code"], sorted_end[0]["code"], penalized=penalized)
            if p2 and tuple(p2) not in seen_signatures:
                paths_codes.append(p2)
                seen_signatures.add(tuple(p2))

        # Second start/end variant for a third candidate route
        for s_j in sorted_start[:2]:
            for e_j in sorted_end[:2]:
                p_alt = self._dijkstra_path(by_code, s_j["code"], e_j["code"], penalized={})
                if p_alt and tuple(p_alt) not in seen_signatures:
                    paths_codes.append(p_alt)
                    seen_signatures.add(tuple(p_alt))
                if len(paths_codes) >= 3:
                    break
            if len(paths_codes) >= 3:
                break

        # Ensure at least 2 distinct routes exist
        if len(paths_codes) == 1:
            # Create a slightly offset alternate via second nearest junction
            alt_node = sorted_start[1]["code"] if len(sorted_start) > 1 else sorted_start[0]["code"]
            p_alt = self._dijkstra_path(by_code, alt_node, sorted_end[-1]["code"] if len(sorted_end) > 1 else sorted_end[0]["code"], penalized={})
            if p_alt and tuple(p_alt) not in seen_signatures:
                paths_codes.append(p_alt)

        routes_out = []
        speed_mps = max(speed_kmph / 3.6, 5.0)
        for idx, code_seq in enumerate(paths_codes[:3]):
            raw_pts = [[origin_lat, origin_lng]]
            for c in code_seq:
                j = by_code[c]
                raw_pts.append([j["lat"], j["lng"]])
            raw_pts.append([dest_lat, dest_lng])

            coords_latlng = densify_polyline(raw_pts, step_meters=105.0)
            dist = self._polyline_length(coords_latlng)
            dur = dist / speed_mps
            via_label = " -> ".join(by_code[c]["name"].split(" Junction")[0] for c in code_seq[:3])
            matched = self.map_junctions_to_route(coords_latlng, junctions, speed_kmph)

            routes_out.append(
                {
                    "route_id": f"fallback-{idx + 1}",
                    "name": f"Corridor {idx + 1}: via {via_label}",
                    "source": "LOCAL_FALLBACK",
                    "geojson": {
                        "type": "LineString",
                        "coordinates": [[p[1], p[0]] for p in coords_latlng],
                    },
                    "waypoints": coords_latlng,
                    "distance_meters": round(dist, 1),
                    "duration_sec": round(dur, 1),
                    "junctions": matched,
                }
            )
        return routes_out

    def _dijkstra_path(
        self,
        by_code: dict[str, dict[str, Any]],
        start_code: str,
        end_code: str,
        penalized: dict[str, float],
    ) -> list[str]:
        if start_code == end_code:
            return [start_code]
        pq: list[tuple[float, str, list[str]]] = [(0.0, start_code, [start_code])]
        best_cost: dict[str, float] = {start_code: 0.0}

        while pq:
            cost, curr, path = heapq.heappop(pq)
            if curr == end_code:
                return path
            if cost > best_cost.get(curr, float("inf")):
                continue
            for nxt in self.FALLBACK_EDGES.get(curr, []):
                if nxt not in by_code:
                    continue
                j1, j2 = by_code[curr], by_code[nxt]
                edge_dist = haversine_meters(j1["lat"], j1["lng"], j2["lat"], j2["lng"])
                mult = penalized.get(nxt, 1.0)
                new_cost = cost + edge_dist * mult
                if new_cost < best_cost.get(nxt, float("inf")):
                    best_cost[nxt] = new_cost
                    heapq.heappush(pq, (new_cost, nxt, path + [nxt]))
        return [start_code, end_code]

    @staticmethod
    def _polyline_length(coords_latlng: list[list[float]]) -> float:
        total = 0.0
        for i in range(len(coords_latlng) - 1):
            total += haversine_meters(
                coords_latlng[i][0],
                coords_latlng[i][1],
                coords_latlng[i + 1][0],
                coords_latlng[i + 1][1],
            )
        return total

    @staticmethod
    def map_junctions_to_route(
        coords_latlng: list[list[float]],
        junctions: list[dict[str, Any]],
        speed_kmph: float = Config.DEFAULT_AMBULANCE_SPEED_KMPH,
    ) -> list[dict[str, Any]]:
        """Identify junctions along a route polyline in sequential order of travel with ETA."""
        if not coords_latlng or not junctions:
            return []

        # Cumulative route distances at each vertex
        cum_dist = [0.0]
        for i in range(1, len(coords_latlng)):
            cum_dist.append(
                cum_dist[-1]
                + haversine_meters(
                    coords_latlng[i - 1][0],
                    coords_latlng[i - 1][1],
                    coords_latlng[i][0],
                    coords_latlng[i][1],
                )
            )

        speed_mps = max(speed_kmph / 3.6, 5.0)
        matched = []
        for j in junctions:
            best_idx = 0
            best_d = float("inf")
            for idx, pt in enumerate(coords_latlng):
                d = haversine_meters(j["lat"], j["lng"], pt[0], pt[1])
                if d < best_d:
                    best_d = d
                    best_idx = idx
            if best_d <= Config.JUNCTION_ROUTE_MATCH_RADIUS_M:
                # Determine approach bearing at best_idx
                p_prev = coords_latlng[max(0, best_idx - 1)]
                p_next = coords_latlng[min(len(coords_latlng) - 1, best_idx + 1)]
                bearing = compute_bearing(p_prev[0], p_prev[1], p_next[0], p_next[1])
                axis = bearing_to_approach_axis(bearing)
                dist_along = cum_dist[best_idx]
                eta_sec = dist_along / speed_mps
                matched.append(
                    {
                        "junction_id": j["id"],
                        "code": j["code"],
                        "name": j["name"],
                        "lat": j["lat"],
                        "lng": j["lng"],
                        "congestion_level": j["congestion_level"],
                        "approach_direction": axis,
                        "distance_from_route_m": round(best_d, 1),
                        "distance_along_route_m": round(dist_along, 1),
                        "predicted_eta_sec": round(eta_sec, 1),
                        "route_vertex_index": best_idx,
                    }
                )

        matched.sort(key=lambda item: item["distance_along_route_m"])
        for seq, item in enumerate(matched, start=1):
            item["sequence_order"] = seq
        return matched
