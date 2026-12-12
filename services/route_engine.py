import heapq
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

import requests
from requests.adapters import HTTPAdapter

from ai.route_optimizer import RouteOptimizer
from ai.traffic_predictor import TrafficPredictor
from config import Config
from database.db import query_all


MAX_LOCAL_FALLBACK_DISTANCE_M = 150_000.0
OSRM_CACHE_TTL_SEC = 120.0
OSRM_COOLDOWN_SEC = 30.0
OSRM_INTERACTIVE_TIMEOUT_SEC = 1.6


class RoutePlanningError(ValueError):
    """Domain validation / reachability error raised during route planning."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def validate_coords(lat: Any, lng: Any, label: str = "Location") -> tuple[float, float]:
    """Validate latitude/longitude pair and raise RoutePlanningError if missing or invalid."""
    if lat is None or lng is None or isinstance(lat, bool) or isinstance(lng, bool):
        raise RoutePlanningError(f"{label} is missing coordinates (lat/lng).", status_code=400)
    if (isinstance(lat, str) and not lat.strip()) or (isinstance(lng, str) and not lng.strip()):
        raise RoutePlanningError(f"{label} is missing coordinates (lat/lng).", status_code=400)
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        raise RoutePlanningError(f"{label} has invalid coordinates (lat/lng).", status_code=400)
    if not (math.isfinite(lat_f) and math.isfinite(lng_f)):
        raise RoutePlanningError(f"{label} has non-finite coordinates (lat/lng).", status_code=400)
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0):
        raise RoutePlanningError(f"{label} coordinates are out of valid WGS84 bounds.", status_code=400)
    return lat_f, lng_f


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
        "JNC-MG": ["JNC-TRN", "JNC-RCH", "JNC-COR"],
        "JNC-TRN": ["JNC-MG", "JNC-DOM", "JNC-IND", "JNC-EJP", "JNC-ULS"],
        "JNC-ULS": ["JNC-TRN", "JNC-IND", "JNC-MKH", "JNC-KRP"],
        "JNC-IND": ["JNC-TRN", "JNC-DOM", "JNC-ULS", "JNC-HAL", "JNC-KRP"],
        "JNC-DOM": ["JNC-TRN", "JNC-IND", "JNC-EJP", "JNC-HAL"],
        "JNC-HAL": ["JNC-DOM", "JNC-IND", "JNC-HSR", "JNC-MTH"],
        "JNC-KRP": ["JNC-ULS", "JNC-IND", "JNC-MTH", "JNC-HBL"],
        "JNC-MTH": ["JNC-HAL", "JNC-KRP", "JNC-BLD"],
        "JNC-BLD": ["JNC-HSR", "JNC-MTH"],
        "JNC-HBL": ["JNC-MKH", "JNC-KRP"],
        "JNC-MKH": ["JNC-COR", "JNC-ULS", "JNC-HBL"],
        "JNC-COR": ["JNC-MG", "JNC-RCH", "JNC-SHN", "JNC-BSV", "JNC-MKH"],
        "JNC-RCH": ["JNC-MG", "JNC-COR", "JNC-EJP", "JNC-DYR", "JNC-WTR", "JNC-SHN"],
        "JNC-SHN": ["JNC-COR", "JNC-RCH", "JNC-DYR", "JNC-LBG", "JNC-BSV"],
        "JNC-EJP": ["JNC-TRN", "JNC-DOM", "JNC-KRM", "JNC-WTR", "JNC-RCH"],
        "JNC-KRM": ["JNC-EJP", "JNC-WTR", "JNC-SLK", "JNC-HSR"],
        "JNC-WTR": ["JNC-EJP", "JNC-KRM", "JNC-DYR", "JNC-RCH", "JNC-SLK"],
        "JNC-SLK": ["JNC-WTR", "JNC-KRM", "JNC-HSR", "JNC-JYN", "JNC-BGT"],
        "JNC-HSR": ["JNC-SLK", "JNC-KRM", "JNC-HAL", "JNC-BLD"],
        "JNC-DYR": ["JNC-RCH", "JNC-WTR", "JNC-JYN", "JNC-SHN", "JNC-LBG", "JNC-BGT"],
        "JNC-BGT": ["JNC-DYR", "JNC-SLK", "JNC-JYN"],
        "JNC-LBG": ["JNC-SHN", "JNC-DYR", "JNC-JYN", "JNC-BSV"],
        "JNC-BSV": ["JNC-COR", "JNC-SHN", "JNC-LBG", "JNC-BSK"],
        "JNC-JYN": ["JNC-DYR", "JNC-WTR", "JNC-LBG", "JNC-BSK", "JNC-SLK", "JNC-BGT"],
        "JNC-BSK": ["JNC-JYN", "JNC-BSV"],
    }

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path
        self.traffic_predictor = TrafficPredictor()
        self.optimizer = RouteOptimizer()
        self._cache_lock = threading.Lock()
        self._osrm_cache: dict[tuple[float, float, float, float, float], tuple[float, list[dict[str, Any]]]] = {}
        self._osrm_down_until: float = 0.0
        self._http = requests.Session()
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
        self._http.mount("https://", adapter)
        self._http.mount("http://", adapter)

    def calculate_routes(
        self,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
        hospital_name: str = "Destination Hospital",
        speed_kmph: float = Config.DEFAULT_AMBULANCE_SPEED_KMPH,
        force_fallback: Optional[bool] = None,
        junctions: Optional[list[dict[str, Any]]] = None,
        traffic_snapshot: Optional[dict[int, dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """Return ranked candidate routes with junctions, ETA predictions, and optimization scores."""
        use_fallback = Config.FORCE_ROUTING_FALLBACK if force_fallback is None else force_fallback
        if junctions is None:
            junctions = query_all("SELECT * FROM junctions ORDER BY id", db_path=self.db_path)
        if traffic_snapshot is None:
            traffic_snapshot = self.traffic_predictor.get_junction_traffic_snapshot(db_path=self.db_path)

        candidates: list[dict[str, Any]] = []
        osrm_used = False
        osrm_error: Optional[str] = None

        if not use_fallback:
            with self._cache_lock:
                in_cooldown = force_fallback is None and time.monotonic() < self._osrm_down_until
            if not in_cooldown:
                try:
                    candidates = self._fetch_osrm_routes(
                        origin_lat, origin_lng, dest_lat, dest_lng, junctions, speed_kmph
                    )
                    osrm_used = len(candidates) > 0
                except Exception as exc:
                    osrm_error = str(exc)
                    candidates = []
                    if force_fallback is None:
                        with self._cache_lock:
                            self._osrm_down_until = time.monotonic() + OSRM_COOLDOWN_SEC
            else:
                osrm_error = "OSRM cooldown active; using fast local fallback"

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

    @staticmethod
    def validate_hospital_coords(hospital: dict[str, Any]) -> tuple[float, float]:
        name = hospital.get("name") or hospital.get("code") or f"ID {hospital.get('id')}"
        return validate_coords(
            hospital.get("lat"),
            hospital.get("lng"),
            label=f"Hospital '{name}'",
        )

    def find_nearest_hospital(
        self,
        pickup_lat: Any,
        pickup_lng: Any,
        hospitals: list[dict[str, Any]],
        *,
        speed_kmph: float = Config.DEFAULT_AMBULANCE_SPEED_KMPH,
        force_fallback: Optional[bool] = None,
        junctions: Optional[list[dict[str, Any]]] = None,
        traffic_snapshot: Optional[dict[int, dict[str, Any]]] = None,
    ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        """Select the nearest reachable hospital from patient pickup using the integrated routing service."""
        p_lat, p_lng = validate_coords(pickup_lat, pickup_lng, label="Patient pickup location")
        if not hospitals:
            raise RoutePlanningError("No reachable hospital found: no hospitals are configured.", status_code=422)

        # Validate every hospital's coordinates upfront so corrupt data never fails silently
        validated_hospitals: list[tuple[dict[str, Any], float, float, float]] = []
        for h in hospitals:
            h_lat, h_lng = self.validate_hospital_coords(h)
            straight_m = haversine_meters(p_lat, p_lng, h_lat, h_lng)
            validated_hospitals.append((h, h_lat, h_lng, straight_m))

        if junctions is None:
            junctions = query_all("SELECT * FROM junctions ORDER BY id", db_path=self.db_path)
        if traffic_snapshot is None:
            traffic_snapshot = self.traffic_predictor.get_junction_traffic_snapshot(db_path=self.db_path)

        # Rank by Haversine first; only probe OSRM for top 2 closest candidates in parallel
        validated_hospitals.sort(key=lambda x: x[3])

        def _eval_hospital(idx_item: tuple[int, tuple[dict[str, Any], float, float, float]]) -> Optional[dict[str, Any]]:
            idx, (h, h_lat, h_lng, straight_m) = idx_item
            cand_force_fb = True if (idx >= 2 and force_fallback is None) else force_fallback
            pack = self.calculate_routes(
                p_lat,
                p_lng,
                h_lat,
                h_lng,
                hospital_name=h["name"],
                speed_kmph=speed_kmph,
                force_fallback=cand_force_fb,
                junctions=junctions,
                traffic_snapshot=traffic_snapshot,
            )
            best_route = pack.get("recommended_route")
            if not best_route:
                return None
            return {
                "hospital": h,
                "pack": pack,
                "best_route": best_route,
                "route_distance_meters": float(best_route["distance_meters"]),
                "route_duration_sec": float(best_route["duration_sec"]),
                "straight_distance_meters": round(straight_m, 1),
            }

        if len(validated_hospitals) > 1 and not (Config.FORCE_ROUTING_FALLBACK if force_fallback is None else force_fallback):
            with ThreadPoolExecutor(max_workers=min(4, len(validated_hospitals))) as pool:
                results = list(pool.map(_eval_hospital, enumerate(validated_hospitals)))
        else:
            results = [_eval_hospital(item) for item in enumerate(validated_hospitals)]

        evaluated = [r for r in results if r is not None]

        if not evaluated:
            raise RoutePlanningError(
                "No reachable hospital found from the patient pickup location.",
                status_code=422,
            )

        evaluated.sort(
            key=lambda item: (
                item["route_distance_meters"],
                item["route_duration_sec"],
                item["straight_distance_meters"],
                item["hospital"]["id"],
            )
        )
        winner = evaluated[0]
        return winner["hospital"], winner["pack"], evaluated

    def find_nearest_ambulance(
        self,
        pickup_lat: Any,
        pickup_lng: Any,
        ambulances: list[dict[str, Any]],
        *,
        speed_kmph: float = Config.DEFAULT_AMBULANCE_SPEED_KMPH,
        force_fallback: Optional[bool] = None,
        junctions: Optional[list[dict[str, Any]]] = None,
        traffic_snapshot: Optional[dict[int, dict[str, Any]]] = None,
    ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        """Select the nearest AVAILABLE ambulance to the patient pickup location using the integrated routing service."""
        p_lat, p_lng = validate_coords(pickup_lat, pickup_lng, label="Patient pickup location")
        available = [a for a in (ambulances or []) if a.get("status") == "AVAILABLE"]
        if not available:
            raise RoutePlanningError("No available ambulance found to dispatch.", status_code=422)

        with_coords: list[tuple[dict[str, Any], float, float, float]] = []
        for amb in available:
            try:
                a_lat, a_lng = validate_coords(
                    amb.get("current_lat"),
                    amb.get("current_lng"),
                    label=f"Ambulance {amb.get('vehicle_number', amb.get('id'))} current position",
                )
                straight_m = haversine_meters(a_lat, a_lng, p_lat, p_lng)
                with_coords.append((amb, a_lat, a_lng, straight_m))
            except RoutePlanningError:
                continue

        if not with_coords:
            raise RoutePlanningError(
                "No available ambulance has a valid current position (lat/lng).",
                status_code=400,
            )

        if junctions is None:
            junctions = query_all("SELECT * FROM junctions ORDER BY id", db_path=self.db_path)
        if traffic_snapshot is None:
            traffic_snapshot = self.traffic_predictor.get_junction_traffic_snapshot(db_path=self.db_path)

        with_coords.sort(key=lambda x: x[3])

        def _eval_amb(idx_item: tuple[int, tuple[dict[str, Any], float, float, float]]) -> Optional[dict[str, Any]]:
            idx, (amb, a_lat, a_lng, straight_m) = idx_item
            cand_force_fb = True if (idx >= 2 and force_fallback is None) else force_fallback
            pack = self.calculate_routes(
                a_lat,
                a_lng,
                p_lat,
                p_lng,
                hospital_name="Patient Pickup",
                speed_kmph=speed_kmph,
                force_fallback=cand_force_fb,
                junctions=junctions,
                traffic_snapshot=traffic_snapshot,
            )
            best_route = pack.get("recommended_route")
            if not best_route:
                return None
            return {
                "ambulance": amb,
                "pack": pack,
                "best_route": best_route,
                "route_distance_meters": float(best_route["distance_meters"]),
                "route_duration_sec": float(best_route["duration_sec"]),
                "straight_distance_meters": round(straight_m, 1),
            }

        if len(with_coords) > 1 and not (Config.FORCE_ROUTING_FALLBACK if force_fallback is None else force_fallback):
            with ThreadPoolExecutor(max_workers=min(4, len(with_coords))) as pool:
                results = list(pool.map(_eval_amb, enumerate(with_coords)))
        else:
            results = [_eval_amb(item) for item in enumerate(with_coords)]

        evaluated = [r for r in results if r is not None]

        if not evaluated:
            raise RoutePlanningError(
                "No available ambulance can reach the patient pickup location.",
                status_code=422,
            )

        evaluated.sort(
            key=lambda item: (
                item["route_distance_meters"],
                item["route_duration_sec"],
                item["straight_distance_meters"],
                item["ambulance"]["id"],
            )
        )
        winner = evaluated[0]
        return winner["ambulance"], winner["pack"], evaluated

    def plan_two_leg_route(
        self,
        origin_lat: Any,
        origin_lng: Any,
        pickup_lat: Any,
        pickup_lng: Any,
        hospitals: list[dict[str, Any]],
        *,
        hospital_id: Optional[int] = None,
        patient_from_location: Optional[str] = None,
        hospital_to_location: Optional[str] = None,
        speed_kmph: float = Config.DEFAULT_AMBULANCE_SPEED_KMPH,
        force_fallback: Optional[bool] = None,
        leg1_pack_override: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """
        Plan a single continuous two-leg trip:
          Leg 1: Ambulance current position -> Patient pickup location ("from location")
          Leg 2: Patient pickup location -> Nearest (or specified) hospital ("to location")
        """
        o_lat, o_lng = validate_coords(origin_lat, origin_lng, label="Ambulance current position")
        p_lat, p_lng = validate_coords(pickup_lat, pickup_lng, label="Patient pickup location")

        if not hospitals:
            raise RoutePlanningError("No reachable hospital found: no hospitals are configured.", status_code=422)

        junctions = query_all("SELECT * FROM junctions ORDER BY id", db_path=self.db_path)
        traffic_snapshot = self.traffic_predictor.get_junction_traffic_snapshot(db_path=self.db_path)

        if hospital_id is not None:
            hosp = next((h for h in hospitals if int(h["id"]) == int(hospital_id)), None)
            if not hosp:
                raise RoutePlanningError("Hospital not found.", status_code=404)
            h_lat, h_lng = self.validate_hospital_coords(hosp)
            leg2_pack = self.calculate_routes(
                p_lat,
                p_lng,
                h_lat,
                h_lng,
                hospital_name=hosp["name"],
                speed_kmph=speed_kmph,
                force_fallback=force_fallback,
                junctions=junctions,
                traffic_snapshot=traffic_snapshot,
            )
            if not leg2_pack.get("routes"):
                raise RoutePlanningError(
                    f"No reachable route from patient pickup location to hospital '{hosp['name']}'.",
                    status_code=422,
                )
            evaluated_hospitals = []
        else:
            hosp, leg2_pack, evaluated_hospitals = self.find_nearest_hospital(
                p_lat,
                p_lng,
                hospitals,
                speed_kmph=speed_kmph,
                force_fallback=force_fallback,
                junctions=junctions,
                traffic_snapshot=traffic_snapshot,
            )
            h_lat, h_lng = float(hosp["lat"]), float(hosp["lng"])

        leg1_pack = leg1_pack_override or self.calculate_routes(
            o_lat,
            o_lng,
            p_lat,
            p_lng,
            hospital_name="Patient Pickup",
            speed_kmph=speed_kmph,
            force_fallback=force_fallback,
            junctions=junctions,
            traffic_snapshot=traffic_snapshot,
        )
        leg1_best = leg1_pack.get("recommended_route")
        if not leg1_best:
            raise RoutePlanningError(
                "Patient pickup location is not reachable from the ambulance current position.",
                status_code=422,
            )

        from_label = (patient_from_location or "").strip() or f"Patient Pickup ({p_lat:.4f}, {p_lng:.4f})"
        default_to_label = f"{hosp['name']} — {hosp['address']}" if hosp.get("address") else hosp["name"]
        to_label = (hospital_to_location or "").strip() or default_to_label

        leg1_pts = leg1_best.get("waypoints") or [[c[1], c[0]] for c in leg1_best["geojson"]["coordinates"]]
        combined_candidates: list[dict[str, Any]] = []

        for idx, leg2_route in enumerate(leg2_pack["routes"][:3]):
            leg2_pts = leg2_route.get("waypoints") or [[c[1], c[0]] for c in leg2_route["geojson"]["coordinates"]]
            if (
                leg1_pts
                and leg2_pts
                and haversine_meters(leg1_pts[-1][0], leg1_pts[-1][1], leg2_pts[0][0], leg2_pts[0][1]) < 5.0
            ):
                combined_pts = list(leg1_pts) + list(leg2_pts[1:])
            else:
                combined_pts = list(leg1_pts) + list(leg2_pts)

            pickup_vertex_index = max(0, len(leg1_pts) - 1)
            combined_geojson = {
                "type": "LineString",
                "coordinates": [[p[1], p[0]] for p in combined_pts],
            }
            matched_junctions = self.map_junctions_to_route(combined_pts, junctions, speed_kmph)
            total_dist = round(float(leg1_best["distance_meters"]) + float(leg2_route["distance_meters"]), 1)
            total_dur = round(float(leg1_best["duration_sec"]) + float(leg2_route["duration_sec"]), 1)

            trip_waypoints = [
                {
                    "sequence": 1,
                    "role": "AMBULANCE_ORIGIN",
                    "label": "Ambulance Current Position",
                    "lat": o_lat,
                    "lng": o_lng,
                    "vertex_index": 0,
                },
                {
                    "sequence": 2,
                    "role": "PATIENT_PICKUP",
                    "label": from_label,
                    "lat": p_lat,
                    "lng": p_lng,
                    "vertex_index": pickup_vertex_index,
                },
                {
                    "sequence": 3,
                    "role": "NEAREST_HOSPITAL",
                    "label": to_label,
                    "hospital_id": hosp["id"],
                    "hospital_code": hosp.get("code"),
                    "lat": h_lat,
                    "lng": h_lng,
                    "vertex_index": max(0, len(combined_pts) - 1),
                },
            ]

            combined_candidates.append(
                {
                    "route_id": f"two-leg-{idx + 1}",
                    "name": f"2-Leg Corridor ({from_label} → {hosp['name']})" if idx == 0 else f"2-Leg Alt {idx}: {leg2_route['name']}",
                    "source": leg2_route.get("source", leg1_best.get("source", "LOCAL_FALLBACK")),
                    "geojson": combined_geojson,
                    "waypoints": combined_pts,
                    "trip_waypoints": trip_waypoints,
                    "pickup_vertex_index": pickup_vertex_index,
                    "distance_meters": total_dist,
                    "duration_sec": total_dur,
                    "leg_1": {
                        "from": "Ambulance Current Position",
                        "to": from_label,
                        "distance_meters": float(leg1_best["distance_meters"]),
                        "duration_sec": float(leg1_best["duration_sec"]),
                        "geojson": leg1_best["geojson"],
                        "route_name": leg1_best["name"],
                    },
                    "leg_2": {
                        "from": from_label,
                        "to": to_label,
                        "distance_meters": float(leg2_route["distance_meters"]),
                        "duration_sec": float(leg2_route["duration_sec"]),
                        "geojson": leg2_route["geojson"],
                        "route_name": leg2_route["name"],
                    },
                    "junctions": matched_junctions,
                }
            )

        ranked = self.optimizer.score_and_rank_routes(combined_candidates, traffic_snapshot)
        primary = ranked[0]
        return {
            "two_leg": True,
            "hospital": hosp,
            "nearest_hospital_auto_selected": hospital_id is None,
            "patient_from_location": from_label,
            "patient_pickup_lat": p_lat,
            "patient_pickup_lng": p_lng,
            "hospital_to_location": to_label,
            "hospital_dest_lat": h_lat,
            "hospital_dest_lng": h_lng,
            "trip_waypoints": primary["trip_waypoints"],
            "pickup_vertex_index": primary["pickup_vertex_index"],
            "leg_1": primary["leg_1"],
            "leg_2": primary["leg_2"],
            "evaluated_hospitals": [
                {
                    "hospital_id": item["hospital"]["id"],
                    "hospital_name": item["hospital"]["name"],
                    "hospital_code": item["hospital"].get("code"),
                    "route_distance_meters": item["route_distance_meters"],
                    "route_duration_sec": item["route_duration_sec"],
                    "straight_distance_meters": item["straight_distance_meters"],
                }
                for item in evaluated_hospitals
            ],
            "routes": ranked,
            "recommended_route": primary,
            "routing_provider": leg2_pack.get("routing_provider", "LOCAL_FALLBACK"),
            "fallback_used": leg2_pack.get("fallback_used", True) or leg1_pack.get("fallback_used", True),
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
        cache_key = (
            round(float(origin_lat), 4),
            round(float(origin_lng), 4),
            round(float(dest_lat), 4),
            round(float(dest_lng), 4),
            round(float(speed_kmph), 1),
        )
        now = time.monotonic()
        with self._cache_lock:
            cached = self._osrm_cache.get(cache_key)
            if cached and cached[0] > now:
                return [dict(r) for r in cached[1]]

        url = (
            f"{Config.OSRM_BASE_URL}/route/v1/driving/"
            f"{origin_lng},{origin_lat};{dest_lng},{dest_lat}"
            "?alternatives=true&overview=full&geometries=geojson"
        )
        resp = self._http.get(url, timeout=min(Config.OSRM_TIMEOUT_SEC, OSRM_INTERACTIVE_TIMEOUT_SEC))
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
        with self._cache_lock:
            self._osrm_cache[cache_key] = (time.monotonic() + OSRM_CACHE_TTL_SEC, [dict(r) for r in routes_out])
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
        if haversine_meters(origin_lat, origin_lng, dest_lat, dest_lng) > MAX_LOCAL_FALLBACK_DISTANCE_M:
            return []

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

        # Ensure origin/destination are within Bengaluru local network range
        nearest_origin_dist = min(haversine_meters(origin_lat, origin_lng, j["lat"], j["lng"]) for j in junctions)
        nearest_dest_dist = min(haversine_meters(dest_lat, dest_lng, j["lat"], j["lng"]) for j in junctions)
        if nearest_origin_dist > MAX_LOCAL_FALLBACK_DISTANCE_M or nearest_dest_dist > MAX_LOCAL_FALLBACK_DISTANCE_M:
            return []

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

        # If origin and destination share the same nearest junction and direct travel avoids a backtrack detour,
        # include the direct local segment as the primary candidate while keeping junction-graph alternatives.
        if paths_codes and sorted_start[0]["code"] == sorted_end[0]["code"]:
            j0 = sorted_start[0]
            direct_d = haversine_meters(origin_lat, origin_lng, dest_lat, dest_lng)
            detour_d = haversine_meters(origin_lat, origin_lng, j0["lat"], j0["lng"]) + haversine_meters(
                j0["lat"], j0["lng"], dest_lat, dest_lng
            )
            if direct_d < detour_d * 0.90:
                direct_pts = densify_polyline([[origin_lat, origin_lng], [dest_lat, dest_lng]], step_meters=105.0)
                d_len = self._polyline_length(direct_pts)
                routes_out.append(
                    {
                        "route_id": "fallback-direct",
                        "name": f"Direct Local Corridor to {hospital_name}",
                        "source": "LOCAL_FALLBACK",
                        "geojson": {
                            "type": "LineString",
                            "coordinates": [[p[1], p[0]] for p in direct_pts],
                        },
                        "waypoints": direct_pts,
                        "distance_meters": round(d_len, 1),
                        "duration_sec": round(d_len / speed_mps, 1),
                        "junctions": self.map_junctions_to_route(direct_pts, junctions, speed_kmph),
                    }
                )

        max_graph_routes = 2 if routes_out else 3
        for idx, code_seq in enumerate(paths_codes[:max_graph_routes]):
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
        return []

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
