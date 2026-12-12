import json
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from ai.route_optimizer import RouteOptimizer
from ai.traffic_predictor import TrafficPredictor
from config import Config
from database.db import execute_db, query_all, query_one
from services.notification_service import NotificationService
from services.priority_manager import PriorityManager
from services.route_engine import RouteEngine, RoutePlanningError, compute_bearing, haversine_meters, validate_coords
from services.signal_controller import SignalController


class CorridorEngine:
    """
    Core Predictive Emergency Corridor orchestrator:
    - Creates emergency sessions and virtual emergency lane corridors
    - Predicts junction ETAs continuously as ambulance moves (GPS or simulated)
    - Drives virtual signal preparation, clearance, priority green, and normal recovery
    - Detects congestion spikes and coordinates dynamic route switching
    - Sends real-time hospital & control-room notifications
    """

    def __init__(self, notifier: Optional[NotificationService] = None, db_path: Optional[str] = None):
        self.db_path = db_path
        self.notifier = notifier or NotificationService(db_path=db_path)
        self.route_engine = RouteEngine(db_path=db_path)
        self.traffic_predictor = TrafficPredictor()
        self.optimizer = RouteOptimizer()
        self.signal_controller = SignalController(notifier=self.notifier, db_path=db_path)
        self.priority_manager = PriorityManager(notifier=self.notifier, db_path=db_path)

    def plan_two_leg_routes(
        self,
        *,
        ambulance_id: Optional[int] = None,
        origin_lat: Any = None,
        origin_lng: Any = None,
        patient_from_location: Optional[str] = None,
        patient_pickup_lat: Any = None,
        patient_pickup_lng: Any = None,
        hospital_id: Optional[int] = None,
        hospital_to_location: Optional[str] = None,
        force_routing_fallback: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Preview a two-leg route: ambulance -> patient pickup -> nearest (or specified) hospital."""
        try:
            selected_amb = None
            auto_selected_amb = False
            evaluated_ambulances: list[dict[str, Any]] = []
            leg1_pack_override = None

            if origin_lat is not None or origin_lng is not None:
                o_lat, o_lng = validate_coords(origin_lat, origin_lng, label="Ambulance current position")
            elif ambulance_id is not None:
                selected_amb = query_one("SELECT * FROM ambulances WHERE id = ?", (int(ambulance_id),), db_path=self.db_path)
                if not selected_amb:
                    return {"ok": False, "error": "Ambulance not found.", "status_code": 404}
                o_lat, o_lng = validate_coords(
                    selected_amb.get("current_lat"),
                    selected_amb.get("current_lng"),
                    label=f"Ambulance {selected_amb['vehicle_number']} current position",
                )
            else:
                ambulances = query_all("SELECT * FROM ambulances ORDER BY id ASC", db_path=self.db_path)
                selected_amb, leg1_pack_override, eval_amb_list = self.route_engine.find_nearest_ambulance(
                    patient_pickup_lat,
                    patient_pickup_lng,
                    ambulances,
                    speed_kmph=Config.DEFAULT_AMBULANCE_SPEED_KMPH,
                    force_fallback=force_routing_fallback,
                )
                o_lat = float(selected_amb["current_lat"])
                o_lng = float(selected_amb["current_lng"])
                auto_selected_amb = True
                evaluated_ambulances = [
                    {
                        "ambulance_id": item["ambulance"]["id"],
                        "vehicle_number": item["ambulance"]["vehicle_number"],
                        "route_distance_meters": item["route_distance_meters"],
                        "route_duration_sec": item["route_duration_sec"],
                        "straight_distance_meters": item["straight_distance_meters"],
                    }
                    for item in eval_amb_list
                ]

            hospitals = query_all("SELECT * FROM hospitals ORDER BY id ASC", db_path=self.db_path)
            pack = self.route_engine.plan_two_leg_route(
                o_lat,
                o_lng,
                patient_pickup_lat,
                patient_pickup_lng,
                hospitals,
                hospital_id=int(hospital_id) if hospital_id is not None else None,
                patient_from_location=patient_from_location,
                hospital_to_location=hospital_to_location,
                speed_kmph=Config.DEFAULT_AMBULANCE_SPEED_KMPH,
                force_fallback=force_routing_fallback,
                leg1_pack_override=leg1_pack_override,
            )
            return {
                "ok": True,
                "ambulance": selected_amb,
                "nearest_ambulance_auto_selected": auto_selected_amb,
                "evaluated_ambulances": evaluated_ambulances,
                **pack,
            }
        except RoutePlanningError as exc:
            return {"ok": False, "error": exc.message, "status_code": exc.status_code}

    def start_emergency(
        self,
        *,
        ambulance_id: Optional[int] = None,
        hospital_id: Optional[int] = None,
        emergency_category: str = "CRITICAL_CARDIAC",
        driver_user_id: Optional[int] = None,
        selected_route_id: Optional[str] = None,
        origin_lat: Optional[float] = None,
        origin_lng: Optional[float] = None,
        two_leg: bool = False,
        patient_from_location: Optional[str] = None,
        patient_pickup_lat: Optional[float] = None,
        patient_pickup_lng: Optional[float] = None,
        hospital_to_location: Optional[str] = None,
        force_routing_fallback: Optional[bool] = None,
    ) -> dict[str, Any]:
        is_two_leg = bool(
            two_leg
            or patient_pickup_lat is not None
            or patient_pickup_lng is not None
            or patient_from_location is not None
            or hospital_id is None
            or ambulance_id is None
        )

        leg1_pack_override = None
        if ambulance_id is None:
            ambulances = query_all("SELECT * FROM ambulances ORDER BY id ASC", db_path=self.db_path)
            try:
                ambulance, leg1_pack_override, _ = self.route_engine.find_nearest_ambulance(
                    patient_pickup_lat,
                    patient_pickup_lng,
                    ambulances,
                    speed_kmph=Config.DEFAULT_AMBULANCE_SPEED_KMPH,
                    force_fallback=force_routing_fallback,
                )
            except RoutePlanningError as exc:
                return {"ok": False, "error": exc.message, "status_code": exc.status_code}
            ambulance_id = int(ambulance["id"])
        else:
            ambulance = query_one("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,), db_path=self.db_path)
            if not ambulance:
                return {"ok": False, "error": "Ambulance not found.", "status_code": 404}

        # Guard against duplicate active emergency request for the same ambulance
        existing = query_one(
            "SELECT id, emergency_code FROM emergency_sessions WHERE ambulance_id = ? AND status = 'ACTIVE'",
            (ambulance_id,),
            db_path=self.db_path,
        )
        if existing:
            return {
                "ok": False,
                "error": f"Duplicate request blocked: {ambulance['vehicle_number']} already has active emergency {existing['emergency_code']}.",
                "existing_emergency_id": existing["id"],
                "existing_emergency_code": existing["emergency_code"],
                "status_code": 409,
            }

        raw_start_lat = origin_lat if origin_lat is not None else ambulance.get("current_lat")
        raw_start_lng = origin_lng if origin_lng is not None else ambulance.get("current_lng")
        try:
            start_lat, start_lng = validate_coords(
                raw_start_lat,
                raw_start_lng,
                label=f"Ambulance {ambulance['vehicle_number']} current position",
            )
        except RoutePlanningError as exc:
            return {"ok": False, "error": exc.message, "status_code": exc.status_code}

        if is_two_leg:
            hospitals = query_all("SELECT * FROM hospitals ORDER BY id ASC", db_path=self.db_path)
            try:
                route_pack = self.route_engine.plan_two_leg_route(
                    start_lat,
                    start_lng,
                    patient_pickup_lat,
                    patient_pickup_lng,
                    hospitals,
                    hospital_id=int(hospital_id) if hospital_id is not None else None,
                    patient_from_location=patient_from_location,
                    hospital_to_location=hospital_to_location,
                    speed_kmph=Config.DEFAULT_AMBULANCE_SPEED_KMPH,
                    force_fallback=force_routing_fallback,
                    leg1_pack_override=leg1_pack_override,
                )
            except RoutePlanningError as exc:
                return {"ok": False, "error": exc.message, "status_code": exc.status_code}

            hospital = route_pack["hospital"]
            hospital_id = int(hospital["id"])
            stored_from_loc = route_pack["patient_from_location"]
            stored_pickup_lat = route_pack["patient_pickup_lat"]
            stored_pickup_lng = route_pack["patient_pickup_lng"]
            stored_to_loc = route_pack["hospital_to_location"]
            stored_dest_lat = route_pack["hospital_dest_lat"]
            stored_dest_lng = route_pack["hospital_dest_lng"]
        else:
            hospital = query_one("SELECT * FROM hospitals WHERE id = ?", (hospital_id,), db_path=self.db_path)
            if not hospital:
                return {"ok": False, "error": "Hospital not found.", "status_code": 404}
            try:
                h_lat, h_lng = self.route_engine.validate_hospital_coords(hospital)
            except RoutePlanningError as exc:
                return {"ok": False, "error": exc.message, "status_code": exc.status_code}

            route_pack = self.route_engine.calculate_routes(
                start_lat,
                start_lng,
                h_lat,
                h_lng,
                hospital_name=hospital["name"],
                speed_kmph=Config.DEFAULT_AMBULANCE_SPEED_KMPH,
                force_fallback=force_routing_fallback,
            )
            stored_from_loc = None
            stored_pickup_lat = None
            stored_pickup_lng = None
            stored_to_loc = (hospital_to_location or "").strip() or (
                f"{hospital['name']} — {hospital['address']}" if hospital.get("address") else hospital["name"]
            )
            stored_dest_lat = h_lat
            stored_dest_lng = h_lng

        routes = route_pack["routes"]
        if not routes:
            return {"ok": False, "error": "Unable to calculate any route to destination.", "status_code": 422}

        chosen = next((r for r in routes if r["route_id"] == selected_route_id), routes[0])
        alternatives = [r for r in routes if r["route_id"] != chosen["route_id"]]

        if is_two_leg:
            trip_waypoints = chosen.get("trip_waypoints") or route_pack.get("trip_waypoints") or []
            leg1_dist = (chosen.get("leg_1") or route_pack.get("leg_1") or {}).get("distance_meters")
            leg1_dur = (chosen.get("leg_1") or route_pack.get("leg_1") or {}).get("duration_sec")
            leg2_dist = (chosen.get("leg_2") or route_pack.get("leg_2") or {}).get("distance_meters")
            leg2_dur = (chosen.get("leg_2") or route_pack.get("leg_2") or {}).get("duration_sec")
        else:
            coords = chosen.get("geojson", {}).get("coordinates", [])
            trip_waypoints = [
                {
                    "sequence": 1,
                    "role": "AMBULANCE_ORIGIN",
                    "label": "Ambulance Current Position",
                    "lat": start_lat,
                    "lng": start_lng,
                    "vertex_index": 0,
                },
                {
                    "sequence": 2,
                    "role": "NEAREST_HOSPITAL",
                    "label": stored_to_loc,
                    "hospital_id": hospital["id"],
                    "hospital_code": hospital.get("code"),
                    "lat": stored_dest_lat,
                    "lng": stored_dest_lng,
                    "vertex_index": max(0, len(coords) - 1),
                },
            ]
            leg1_dist = None
            leg1_dur = None
            leg2_dist = None
            leg2_dur = None

        emergency_code = f"EMG-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
        clinical_priority = Config.EMERGENCY_PRIORITIES.get(emergency_category, 3)

        distance_m = float(chosen["distance_meters"])
        est_duration_sec = float(chosen["duration_sec"])
        baseline_duration_sec = round(
            distance_m / (Config.BASELINE_AMBULANCE_SPEED_KMPH / 3.6) + len(chosen["junctions"]) * 28.0, 1
        )
        est_saved_sec = max(0.0, round(baseline_duration_sec - est_duration_sec, 1))

        emg_id = execute_db(
            """
            INSERT INTO emergency_sessions (
                emergency_code, ambulance_id, hospital_id, driver_user_id, emergency_category,
                clinical_priority, status, corridor_status, origin_lat, origin_lng,
                patient_from_location, patient_pickup_lat, patient_pickup_lng,
                hospital_to_location, hospital_dest_lat, hospital_dest_lng,
                trip_waypoints_json, leg1_distance_meters, leg1_duration_sec,
                leg2_distance_meters, leg2_duration_sec,
                selected_route_id, selected_route_name, route_source, route_geojson,
                alternative_routes_json, distance_meters, estimated_duration_sec,
                baseline_duration_sec, estimated_time_saved_sec, signal_wait_saved_sec
            ) VALUES (?, ?, ?, ?, ?, ?, 'ACTIVE', 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                emergency_code,
                ambulance_id,
                hospital_id,
                driver_user_id,
                emergency_category,
                clinical_priority,
                start_lat,
                start_lng,
                stored_from_loc,
                stored_pickup_lat,
                stored_pickup_lng,
                stored_to_loc,
                stored_dest_lat,
                stored_dest_lng,
                json.dumps(trip_waypoints),
                leg1_dist,
                leg1_dur,
                leg2_dist,
                leg2_dur,
                chosen["route_id"],
                chosen["name"],
                chosen["source"],
                json.dumps(chosen["geojson"]),
                json.dumps(alternatives),
                distance_m,
                est_duration_sec,
                baseline_duration_sec,
                est_saved_sec,
                round(len(chosen["junctions"]) * 26.0, 1),
            ),
            db_path=self.db_path,
        )

        # Update ambulance status & initial movement telemetry
        execute_db(
            """
            UPDATE ambulances
            SET status = 'ON_EMERGENCY',
                current_lat = ?,
                current_lng = ?,
                speed_kmph = ?,
                last_updated = datetime('now')
            WHERE id = ?
            """,
            (start_lat, start_lng, Config.DEFAULT_AMBULANCE_SPEED_KMPH, ambulance_id),
            db_path=self.db_path,
        )

        execute_db(
            """
            INSERT INTO ambulance_locations (emergency_id, ambulance_id, lat, lng, speed_kmph, source)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                emg_id,
                ambulance_id,
                start_lat,
                start_lng,
                Config.DEFAULT_AMBULANCE_SPEED_KMPH,
                "GPS" if ambulance["gps_mode"] == "LIVE_GPS" else "SIMULATED",
            ),
            db_path=self.db_path,
        )

        self._populate_corridor_junctions(emg_id, chosen["junctions"])
        self._evaluate_junction_states(emg_id)

        # Notify Hospital, Admin, and Junction Dashboard
        self.notifier.create_and_send(
            emergency_id=emg_id,
            target_role="HOSPITAL",
            target_hospital_id=hospital_id,
            target_ambulance_id=ambulance_id,
            title=f"Incoming Ambulance {ambulance['vehicle_number']}",
            message=(
                f"Emergency {emergency_code} ({emergency_category}, Priority {clinical_priority}) dispatched "
                f"to {hospital['name']}. ETA: {max(1, round(est_duration_sec / 60))} min via {chosen['name']}."
            ),
            event_type="EMERGENCY_STARTED",
            severity="CRITICAL",
            payload={
                "emergency_code": emergency_code,
                "ambulance_number": ambulance["vehicle_number"],
                "emergency_category": emergency_category,
                "eta_sec": est_duration_sec,
                "corridor_name": chosen["name"],
            },
        )
        self.notifier.create_and_send(
            emergency_id=emg_id,
            target_role="ADMIN",
            target_ambulance_id=ambulance_id,
            title=f"Emergency Corridor Activated: {emergency_code}",
            message=f"{ambulance['vehicle_number']} -> {hospital['name']} ({len(chosen['junctions'])} virtual junctions queued).",
            event_type="CORRIDOR_ACTIVATED",
            severity="INFO",
            payload={"emergency_code": emergency_code, "junction_count": len(chosen["junctions"])},
        )

        session = self.get_emergency_detail(emg_id)
        self.notifier.emit("corridor_created", {"emergency": session})
        return {"ok": True, "emergency": session, "routes": routes}

    def _populate_corridor_junctions(self, emergency_id: int, junctions: list[dict[str, Any]]) -> None:
        for j in junctions:
            execute_db(
                """
                INSERT INTO corridor_junctions (
                    emergency_id, junction_id, sequence_order, approach_direction,
                    distance_along_route_m, remaining_distance_m, predicted_eta_sec, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING')
                """,
                (
                    emergency_id,
                    j["junction_id"],
                    j["sequence_order"],
                    j["approach_direction"],
                    j["distance_along_route_m"],
                    j["distance_along_route_m"],
                    j["predicted_eta_sec"],
                ),
                db_path=self.db_path,
            )

    def update_ambulance_position(
        self,
        ambulance_id: int,
        *,
        lat: Optional[float] = None,
        lng: Optional[float] = None,
        speed_kmph: Optional[float] = None,
        gps_available: bool = True,
        advance_simulation_step: bool = False,
        step_vertices: int = 2,
    ) -> dict[str, Any]:
        """Update ambulance coordinates from live GPS, GPS-loss fallback, or simulated route progression."""
        ambulance = query_one("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,), db_path=self.db_path)
        if not ambulance:
            return {"ok": False, "error": "Ambulance not found"}

        active = query_one(
            "SELECT * FROM emergency_sessions WHERE ambulance_id = ? AND status = 'ACTIVE'",
            (ambulance_id,),
            db_path=self.db_path,
        )

        source = "GPS" if gps_available and lat is not None and lng is not None else "SIMULATED"
        spd = float(speed_kmph if speed_kmph is not None else (ambulance["speed_kmph"] or Config.DEFAULT_AMBULANCE_SPEED_KMPH))
        new_lat = float(lat) if lat is not None else ambulance["current_lat"]
        new_lng = float(lng) if lng is not None else ambulance["current_lng"]
        new_heading = ambulance["heading"]

        if not gps_available:
            source = "FALLBACK"
            # Notify GPS loss if active emergency and switch smoothly to simulated corridor projection
            if active and ambulance["gps_mode"] != "GPS_LOST":
                execute_db("UPDATE ambulances SET gps_mode = 'GPS_LOST' WHERE id = ?", (ambulance_id,), db_path=self.db_path)
                self.notifier.create_and_send(
                    emergency_id=active["id"],
                    target_role="ADMIN",
                    target_ambulance_id=ambulance_id,
                    title=f"GPS Signal Lost: {ambulance['vehicle_number']}",
                    message="Switched automatically to simulated route-projection fallback mode.",
                    event_type="GPS_LOST_FALLBACK",
                    severity="WARNING",
                )
            advance_simulation_step = active is not None

        if active and advance_simulation_step:
            geojson = json.loads(active["route_geojson"])
            coords = geojson.get("coordinates", [])
            if coords:
                idx = min(len(coords) - 1, int(active["progress_index"]) + step_vertices)
                prev_pt = coords[max(0, idx - 1)]
                next_pt = coords[idx]
                new_lng, new_lat = float(next_pt[0]), float(next_pt[1])
                if prev_pt != next_pt:
                    new_heading = round(compute_bearing(prev_pt[1], prev_pt[0], new_lat, new_lng), 1)
                execute_db(
                    "UPDATE emergency_sessions SET progress_index = ? WHERE id = ?",
                    (idx, active["id"]),
                    db_path=self.db_path,
                )

        execute_db(
            """
            UPDATE ambulances
            SET current_lat = ?, current_lng = ?, speed_kmph = ?, heading = ?,
                gps_mode = ?, last_updated = datetime('now')
            WHERE id = ?
            """,
            (
                new_lat,
                new_lng,
                spd,
                new_heading,
                "LIVE_GPS" if source == "GPS" else ("GPS_LOST" if source == "FALLBACK" else "SIMULATED"),
                ambulance_id,
            ),
            db_path=self.db_path,
        )

        execute_db(
            """
            INSERT INTO ambulance_locations (emergency_id, ambulance_id, lat, lng, speed_kmph, source)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (active["id"] if active else None, ambulance_id, new_lat, new_lng, spd, source),
            db_path=self.db_path,
        )

        self.notifier.emit(
            "ambulance_location",
            {
                "ambulance_id": ambulance_id,
                "vehicle_number": ambulance["vehicle_number"],
                "lat": new_lat,
                "lng": new_lng,
                "speed_kmph": spd,
                "heading": new_heading,
                "source": source,
                "emergency_id": active["id"] if active else None,
            },
        )

        if not active:
            return {"ok": True, "ambulance": query_one("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,), db_path=self.db_path)}

        # Update ETAs, junction signals, congestion check, and arrival detection
        self._evaluate_junction_states(active["id"])
        self.check_congestion_and_recommend_reroute(active["id"])

        hospital = query_one("SELECT * FROM hospitals WHERE id = ?", (active["hospital_id"],), db_path=self.db_path)
        dist_to_hosp = haversine_meters(new_lat, new_lng, hospital["lat"], hospital["lng"])
        eta_hosp_sec = round(dist_to_hosp / max(spd / 3.6, 5.0), 1)

        geojson = json.loads(active["route_geojson"])
        coords = geojson.get("coordinates", [])
        next_idx = int(active["progress_index"] + (step_vertices if advance_simulation_step else 0))
        at_final_waypoint = bool(coords) and next_idx >= len(coords) - 1
        if coords:
            remaining_route_m = self._route_distance_between(coords, min(next_idx, len(coords) - 1), len(coords) - 1)
            if remaining_route_m > 0:
                eta_hosp_sec = round(remaining_route_m / max(spd / 3.6, 5.0), 1)

        # In a two-leg trip, do not treat passing near the hospital during Leg 1 as final arrival
        trip_wps = json.loads(active["trip_waypoints_json"]) if active.get("trip_waypoints_json") else []
        pickup_wp = next((w for w in trip_wps if w.get("role") == "PATIENT_PICKUP"), None)
        pickup_completed = True
        if pickup_wp is not None:
            pickup_idx = int(pickup_wp.get("vertex_index", 0))
            if advance_simulation_step:
                pickup_completed = next_idx >= pickup_idx
            elif active.get("patient_pickup_lat") is not None and active.get("patient_pickup_lng") is not None:
                # For live GPS, require either progress past pickup or proximity not prematurely triggering on start
                pickup_completed = next_idx >= pickup_idx or (
                    haversine_meters(new_lat, new_lng, active["patient_pickup_lat"], active["patient_pickup_lng"]) > dist_to_hosp
                    and int(active["progress_index"]) > 0
                )

        # Approaching hospital alert (< 600m)
        if pickup_completed and 150 < dist_to_hosp <= 600:
            self.notifier.emit(
                "hospital_eta_update",
                {"emergency_id": active["id"], "eta_sec": eta_hosp_sec, "status": "APPROACHING"},
                room=f"hospital_{hospital['id']}",
            )

        if (pickup_completed and dist_to_hosp <= Config.HOSPITAL_ARRIVAL_THRESHOLD_M) or (advance_simulation_step and at_final_waypoint):
            return self.complete_emergency(active["id"], auto_arrived=True)

        execute_db(
            "UPDATE emergency_sessions SET estimated_duration_sec = ? WHERE id = ?",
            (eta_hosp_sec, active["id"]),
            db_path=self.db_path,
        )

        detail = self.get_emergency_detail(active["id"])
        self.notifier.emit("corridor_update", {"emergency": detail})
        return {"ok": True, "emergency": detail, "distance_to_hospital_m": round(dist_to_hosp, 1)}

    def _evaluate_junction_states(self, emergency_id: int) -> None:
        """
        Recalculate ETA = Distance / Speed for every corridor junction and advance
        virtual signal states safely based on ambulance progress and priority conflicts.
        """
        emg = query_one("SELECT * FROM emergency_sessions WHERE id = ?", (emergency_id,), db_path=self.db_path)
        if not emg or emg["status"] != "ACTIVE":
            return

        amb = query_one("SELECT * FROM ambulances WHERE id = ?", (emg["ambulance_id"],), db_path=self.db_path)
        speed_mps = max((amb["speed_kmph"] or Config.DEFAULT_AMBULANCE_SPEED_KMPH) / 3.6, 5.0)
        geojson = json.loads(emg["route_geojson"])
        coords = geojson.get("coordinates", [])
        progress_idx = int(emg["progress_index"])

        c_juncs = query_all(
            """
            SELECT cj.*, j.lat, j.lng, j.code, j.name, j.signal_state, j.congestion_level
            FROM corridor_junctions cj
            JOIN junctions j ON j.id = cj.junction_id
            WHERE cj.emergency_id = ? AND cj.status != 'CANCELLED'
            ORDER BY cj.sequence_order ASC
            """,
            (emergency_id,),
            db_path=self.db_path,
        )

        # Compute route vertex index for each junction so passing works accurately even on step jumps
        for cj in c_juncs:
            if cj["status"] == "PASSED":
                continue

            dist_direct = haversine_meters(amb["current_lat"], amb["current_lng"], cj["lat"], cj["lng"])
            # Estimate remaining distance along route
            j_vertex = self._nearest_vertex_index(coords, cj["lat"], cj["lng"])
            passed_by_vertex = bool(coords) and progress_idx > j_vertex + 1
            passed_by_proximity = cj["status"] in ("CLEARANCE", "PRIORITY_GREEN") and dist_direct <= Config.JUNCTION_PASSED_THRESHOLD_M

            if passed_by_vertex or passed_by_proximity or dist_direct <= Config.JUNCTION_PASSED_THRESHOLD_M:
                execute_db(
                    """
                    UPDATE corridor_junctions
                    SET status = 'PASSED', remaining_distance_m = 0, predicted_eta_sec = 0,
                        passed_at = datetime('now'), updated_at = datetime('now')
                    WHERE id = ?
                    """,
                    (cj["id"],),
                    db_path=self.db_path,
                )
                self.signal_controller.restore_junction_after_passage(
                    cj["junction_id"], emergency_id, emg["ambulance_id"], immediate_normal=True
                )
                # Promote any other active emergency corridor waiting on this newly freed junction
                waiting = query_all(
                    """
                    SELECT DISTINCT cj2.emergency_id
                    FROM corridor_junctions cj2
                    JOIN emergency_sessions es ON es.id = cj2.emergency_id
                    WHERE cj2.junction_id = ?
                      AND cj2.emergency_id != ?
                      AND es.status = 'ACTIVE'
                      AND cj2.status IN ('PENDING', 'STANDBY')
                    """,
                    (cj["junction_id"], emergency_id),
                    db_path=self.db_path,
                )
                for w in waiting:
                    self._evaluate_junction_states(w["emergency_id"])
                continue

            # Still ahead: ETA = Distance / Speed
            remaining_m = max(dist_direct, self._route_distance_between(coords, progress_idx, j_vertex))
            eta_sec = round(remaining_m / speed_mps, 1)

            desired_state = None
            if eta_sec <= Config.ETA_PRIORITY_GREEN_THRESHOLD_SEC:
                desired_state = "PRIORITY_GREEN"
            elif eta_sec <= Config.ETA_CLEARANCE_THRESHOLD_SEC:
                desired_state = "CLEARANCE"
            elif eta_sec <= Config.ETA_PREPARING_THRESHOLD_SEC:
                desired_state = "PREPARING"
            elif eta_sec <= Config.ETA_STANDBY_THRESHOLD_SEC:
                desired_state = "STANDBY"

            new_cj_status = cj["status"]
            if desired_state:
                access = self.priority_manager.evaluate_junction_access(
                    cj["junction_id"], emergency_id, cj["approach_direction"], eta_sec
                )
                if access["granted"]:
                    # If preempting another emergency, restore or shift cleanly
                    if access.get("preempted_emergency_id"):
                        execute_db(
                            "UPDATE corridor_junctions SET status = 'STANDBY' WHERE emergency_id = ? AND junction_id = ?",
                            (access["preempted_emergency_id"], cj["junction_id"]),
                            db_path=self.db_path,
                        )
                    res = self.signal_controller.transition_state(
                        cj["junction_id"],
                        desired_state,
                        emergency_id=emergency_id,
                        ambulance_id=emg["ambulance_id"],
                        approach_direction=cj["approach_direction"],
                        predicted_eta_seconds=eta_sec,
                        reason=f"{emg['emergency_code']} ETA {eta_sec}s ({cj['approach_direction']})",
                        bypass_min_duration=True,
                    )
                    if res.get("ok"):
                        new_cj_status = desired_state
                        if cj["activated_at"] is None and desired_state in ("PREPARING", "CLEARANCE", "PRIORITY_GREEN"):
                            execute_db(
                                "UPDATE emergency_sessions SET junctions_activated_count = junctions_activated_count + 1 WHERE id = ?",
                                (emergency_id,),
                                db_path=self.db_path,
                            )
                else:
                    # Conflict prevented: hold this corridor junction in STANDBY
                    new_cj_status = "STANDBY"

            execute_db(
                """
                UPDATE corridor_junctions
                SET remaining_distance_m = ?, predicted_eta_sec = ?, status = ?,
                    activated_at = CASE WHEN ? IN ('PREPARING','CLEARANCE','PRIORITY_GREEN') AND activated_at IS NULL THEN datetime('now') ELSE activated_at END,
                    updated_at = datetime('now')
                WHERE id = ?
                """,
                (round(remaining_m, 1), eta_sec, new_cj_status, new_cj_status, cj["id"]),
                db_path=self.db_path,
            )

    def check_congestion_and_recommend_reroute(self, emergency_id: int) -> Optional[dict[str, Any]]:
        """Detect HIGH/SEVERE congestion on upcoming junctions and compute an alternative route recommendation."""
        emg = query_one("SELECT * FROM emergency_sessions WHERE id = ?", (emergency_id,), db_path=self.db_path)
        if not emg or emg["status"] != "ACTIVE":
            return None

        congested_ahead = query_all(
            """
            SELECT cj.junction_id, j.code, j.name, j.congestion_level
            FROM corridor_junctions cj
            JOIN junctions j ON j.id = cj.junction_id
            WHERE cj.emergency_id = ?
              AND cj.status NOT IN ('PASSED', 'CANCELLED')
              AND j.congestion_level IN ('HIGH', 'SEVERE')
            """,
            (emergency_id,),
            db_path=self.db_path,
        )

        if not congested_ahead:
            if emg["congestion_alert_active"]:
                execute_db(
                    "UPDATE emergency_sessions SET congestion_alert_active = 0, corridor_status = 'ACTIVE' WHERE id = ?",
                    (emergency_id,),
                    db_path=self.db_path,
                )
            return None

        amb = query_one("SELECT * FROM ambulances WHERE id = ?", (emg["ambulance_id"],), db_path=self.db_path)
        hosp = query_one("SELECT * FROM hospitals WHERE id = ?", (emg["hospital_id"],), db_path=self.db_path)
        route_pack = self.route_engine.calculate_routes(
            amb["current_lat"],
            amb["current_lng"],
            hosp["lat"],
            hosp["lng"],
            hospital_name=hosp["name"],
            speed_kmph=amb["speed_kmph"] or Config.DEFAULT_AMBULANCE_SPEED_KMPH,
            force_fallback=True,
        )
        routes = route_pack["routes"]
        if not routes:
            return None

        best_alt = next((r for r in routes if r["route_id"] != emg["selected_route_id"]), routes[0])
        recommendation = {
            "reason": f"Congestion spike ({congested_ahead[0]['congestion_level']}) detected at {congested_ahead[0]['name']}",
            "congested_junctions": congested_ahead,
            "recommended_route": best_alt,
        }

        was_alert_active = bool(emg["congestion_alert_active"])
        execute_db(
            """
            UPDATE emergency_sessions
            SET congestion_alert_active = 1,
                corridor_status = 'REROUTE_RECOMMENDED',
                recommended_alt_route_json = ?,
                alternative_routes_json = ?
            WHERE id = ?
            """,
            (json.dumps(recommendation), json.dumps(routes), emergency_id),
            db_path=self.db_path,
        )

        if not was_alert_active:
            self.notifier.create_and_send(
                emergency_id=emergency_id,
                target_role="DRIVER",
                target_ambulance_id=emg["ambulance_id"],
                title="Congestion Detected — Alternative Route Recommended",
                message=f"{recommendation['reason']}. Suggested switch: {best_alt['name']}.",
                event_type="REROUTE_RECOMMENDED",
                severity="WARNING",
                payload=recommendation,
            )
            self.notifier.create_and_send(
                emergency_id=emergency_id,
                target_role="ADMIN",
                target_ambulance_id=emg["ambulance_id"],
                title=f"Reroute Suggested for {emg['emergency_code']}",
                message=f"{recommendation['reason']}. Alternative ready: {best_alt['name']}.",
                event_type="REROUTE_RECOMMENDED",
                severity="WARNING",
                payload=recommendation,
            )
        return recommendation

    def switch_route(self, emergency_id: int, new_route_id: Optional[str] = None) -> dict[str, Any]:
        """Confirm route switch: cancel obsolete corridor junctions, build new corridor, notify hospital & control room."""
        emg = query_one("SELECT * FROM emergency_sessions WHERE id = ?", (emergency_id,), db_path=self.db_path)
        if not emg or emg["status"] != "ACTIVE":
            return {"ok": False, "error": "Active emergency session not found."}

        chosen = None
        if emg["recommended_alt_route_json"]:
            rec_pack = json.loads(emg["recommended_alt_route_json"])
            rec_route = rec_pack.get("recommended_route")
            if rec_route and (new_route_id is None or rec_route["route_id"] == new_route_id):
                chosen = rec_route

        if chosen is None and emg["alternative_routes_json"]:
            alts = json.loads(emg["alternative_routes_json"])
            if new_route_id:
                chosen = next((r for r in alts if r["route_id"] == new_route_id), None)
            elif alts:
                chosen = alts[0]

        if chosen is None:
            amb = query_one("SELECT * FROM ambulances WHERE id = ?", (emg["ambulance_id"],), db_path=self.db_path)
            hosp = query_one("SELECT * FROM hospitals WHERE id = ?", (emg["hospital_id"],), db_path=self.db_path)
            pack = self.route_engine.calculate_routes(
                amb["current_lat"], amb["current_lng"], hosp["lat"], hosp["lng"], hospital_name=hosp["name"], force_fallback=True
            )
            chosen = pack["routes"][-1] if pack["routes"] else None

        if chosen is None:
            return {"ok": False, "error": "No alternative route available to switch to."}

        # Cancel unpassed junctions from obsolete corridor & release owned signals
        execute_db(
            """
            UPDATE corridor_junctions
            SET status = 'CANCELLED', updated_at = datetime('now')
            WHERE emergency_id = ? AND status NOT IN ('PASSED', 'CANCELLED')
            """,
            (emergency_id,),
            db_path=self.db_path,
        )
        self.signal_controller.release_emergency_junctions(emergency_id, emg["ambulance_id"])

        execute_db(
            """
            UPDATE emergency_sessions
            SET selected_route_id = ?,
                selected_route_name = ?,
                route_source = ?,
                route_geojson = ?,
                distance_meters = ?,
                estimated_duration_sec = ?,
                progress_index = 0,
                corridor_status = 'ACTIVE',
                congestion_alert_active = 0,
                recommended_alt_route_json = NULL,
                route_switches_count = route_switches_count + 1
            WHERE id = ?
            """,
            (
                chosen["route_id"],
                chosen["name"],
                chosen.get("source", "LOCAL_FALLBACK"),
                json.dumps(chosen["geojson"]),
                float(chosen["distance_meters"]),
                float(chosen["duration_sec"]),
                emergency_id,
            ),
            db_path=self.db_path,
        )

        self._populate_corridor_junctions(emergency_id, chosen.get("junctions", []))
        self._evaluate_junction_states(emergency_id)

        hosp = query_one("SELECT * FROM hospitals WHERE id = ?", (emg["hospital_id"],), db_path=self.db_path)
        amb = query_one("SELECT * FROM ambulances WHERE id = ?", (emg["ambulance_id"],), db_path=self.db_path)
        self.notifier.create_and_send(
            emergency_id=emergency_id,
            target_role="HOSPITAL",
            target_hospital_id=emg["hospital_id"],
            target_ambulance_id=emg["ambulance_id"],
            title=f"Route Updated: {amb['vehicle_number']}",
            message=f"Switched corridor to {chosen['name']}. Updated ETA: {max(1, round(chosen['duration_sec']/60))} min.",
            event_type="ROUTE_SWITCHED",
            severity="INFO",
            payload={"new_route": chosen["name"], "eta_sec": chosen["duration_sec"]},
        )
        self.notifier.create_and_send(
            emergency_id=emergency_id,
            target_role="ADMIN",
            title=f"Corridor Switched for {emg['emergency_code']}",
            message=f"{amb['vehicle_number']} switched to {chosen['name']} heading to {hosp['name']}.",
            event_type="ROUTE_SWITCHED",
            severity="INFO",
        )

        detail = self.get_emergency_detail(emergency_id)
        self.notifier.emit("corridor_update", {"emergency": detail})
        return {"ok": True, "emergency": detail}

    def complete_emergency(self, emergency_id: int, auto_arrived: bool = False) -> dict[str, Any]:
        """Close an emergency corridor upon hospital arrival, release junctions, and store performance metrics."""
        emg = query_one("SELECT * FROM emergency_sessions WHERE id = ?", (emergency_id,), db_path=self.db_path)
        if not emg:
            return {"ok": False, "error": "Emergency session not found."}
        if emg["status"] in ("COMPLETED", "CANCELLED"):
            return {"ok": True, "emergency": self.get_emergency_detail(emergency_id)}

        hosp = query_one("SELECT * FROM hospitals WHERE id = ?", (emg["hospital_id"],), db_path=self.db_path)
        amb = query_one("SELECT * FROM ambulances WHERE id = ?", (emg["ambulance_id"],), db_path=self.db_path)

        # Compute elapsed actual duration (or use simulated route travel time if test stepped rapidly)
        started_dt = datetime.strptime(emg["started_at"], "%Y-%m-%d %H:%M:%S")
        elapsed_real = max(15.0, (datetime.now(timezone.utc).replace(tzinfo=None) - started_dt).total_seconds())
        actual_dur = round(min(max(elapsed_real, emg["estimated_duration_sec"] * 0.85), emg["baseline_duration_sec"]), 1)
        saved_sec = max(0.0, round(emg["baseline_duration_sec"] - actual_dur, 1))

        # Mark remaining unpassed corridor junctions passed & restore signals
        execute_db(
            """
            UPDATE corridor_junctions
            SET status = 'PASSED', remaining_distance_m = 0, predicted_eta_sec = 0,
                passed_at = COALESCE(passed_at, datetime('now')), updated_at = datetime('now')
            WHERE emergency_id = ? AND status NOT IN ('PASSED', 'CANCELLED')
            """,
            (emergency_id,),
            db_path=self.db_path,
        )
        self.signal_controller.release_emergency_junctions(emergency_id, emg["ambulance_id"])

        execute_db(
            """
            UPDATE emergency_sessions
            SET status = 'COMPLETED',
                corridor_status = 'CLOSED',
                actual_duration_sec = ?,
                estimated_time_saved_sec = ?,
                congestion_alert_active = 0,
                arrived_at = COALESCE(arrived_at, datetime('now')),
                completed_at = datetime('now')
            WHERE id = ?
            """,
            (actual_dur, saved_sec, emergency_id),
            db_path=self.db_path,
        )

        execute_db(
            """
            UPDATE ambulances
            SET status = 'AVAILABLE', current_lat = ?, current_lng = ?, speed_kmph = 0.0,
                last_updated = datetime('now')
            WHERE id = ?
            """,
            (hosp["lat"], hosp["lng"], emg["ambulance_id"]),
            db_path=self.db_path,
        )

        self.notifier.create_and_send(
            emergency_id=emergency_id,
            target_role="HOSPITAL",
            target_hospital_id=emg["hospital_id"],
            target_ambulance_id=emg["ambulance_id"],
            title=f"Ambulance Arrived: {amb['vehicle_number']}",
            message=f"{emg['emergency_code']} arrived at {hosp['name']}. Corridor closed & signals restored.",
            event_type="EMERGENCY_COMPLETED",
            severity="SUCCESS",
            payload={"emergency_code": emg["emergency_code"], "time_saved_sec": saved_sec},
        )
        self.notifier.create_and_send(
            emergency_id=emergency_id,
            target_role="ADMIN",
            title=f"Emergency Completed: {emg['emergency_code']}",
            message=f"Simulated baseline savings: {round(saved_sec)}s. All junctions restored to NORMAL.",
            event_type="EMERGENCY_COMPLETED",
            severity="SUCCESS",
        )

        detail = self.get_emergency_detail(emergency_id)
        self.notifier.emit("corridor_closed", {"emergency": detail, "auto_arrived": auto_arrived})
        return {"ok": True, "emergency": detail}

    def cancel_emergency(self, emergency_id: int, reason: str = "Cancelled by authorized operator") -> dict[str, Any]:
        """Safely cancel an emergency corridor and restore all owned virtual junctions."""
        emg = query_one("SELECT * FROM emergency_sessions WHERE id = ?", (emergency_id,), db_path=self.db_path)
        if not emg:
            return {"ok": False, "error": "Emergency session not found."}
        if emg["status"] in ("COMPLETED", "CANCELLED"):
            return {"ok": False, "error": f"Emergency is already {emg['status']}."}

        execute_db(
            """
            UPDATE corridor_junctions
            SET status = 'CANCELLED', updated_at = datetime('now')
            WHERE emergency_id = ? AND status NOT IN ('PASSED', 'CANCELLED')
            """,
            (emergency_id,),
            db_path=self.db_path,
        )
        self.signal_controller.release_emergency_junctions(emergency_id, emg["ambulance_id"])

        execute_db(
            """
            UPDATE emergency_sessions
            SET status = 'CANCELLED',
                corridor_status = 'CANCELLED',
                congestion_alert_active = 0,
                cancelled_reason = ?,
                completed_at = datetime('now')
            WHERE id = ?
            """,
            (reason, emergency_id),
            db_path=self.db_path,
        )

        execute_db(
            "UPDATE ambulances SET status = 'AVAILABLE', speed_kmph = 0.0, last_updated = datetime('now') WHERE id = ?",
            (emg["ambulance_id"],),
            db_path=self.db_path,
        )

        amb = query_one("SELECT vehicle_number FROM ambulances WHERE id = ?", (emg["ambulance_id"],), db_path=self.db_path)
        self.notifier.create_and_send(
            emergency_id=emergency_id,
            target_role="HOSPITAL",
            target_hospital_id=emg["hospital_id"],
            title=f"Emergency Cancelled: {emg['emergency_code']}",
            message=f"Incoming ambulance {amb['vehicle_number']} journey was cancelled ({reason}).",
            event_type="EMERGENCY_CANCELLED",
            severity="WARNING",
        )
        self.notifier.create_and_send(
            emergency_id=emergency_id,
            target_role="ADMIN",
            title=f"Corridor Cancelled: {emg['emergency_code']}",
            message=f"Reason: {reason}. Virtual signals restored to NORMAL.",
            event_type="EMERGENCY_CANCELLED",
            severity="WARNING",
        )

        detail = self.get_emergency_detail(emergency_id)
        self.notifier.emit("corridor_closed", {"emergency": detail, "cancelled": True})
        return {"ok": True, "emergency": detail}

    def update_emergency_locations(
        self,
        emergency_id: int,
        *,
        patient_from_location: Optional[str] = None,
        patient_pickup_lat: Any = None,
        patient_pickup_lng: Any = None,
        hospital_id: Optional[int] = None,
        hospital_to_location: Optional[str] = None,
        auto_nearest_hospital: bool = False,
        force_routing_fallback: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Edit stored patient 'from location' and/or hospital 'to location' and recompute the two-leg route."""
        emg = query_one("SELECT * FROM emergency_sessions WHERE id = ?", (emergency_id,), db_path=self.db_path)
        if not emg:
            return {"ok": False, "error": "Emergency session not found.", "status_code": 404}
        if emg["status"] != "ACTIVE":
            return {"ok": False, "error": f"Cannot edit locations on {emg['status']} emergency.", "status_code": 409}

        amb = query_one("SELECT * FROM ambulances WHERE id = ?", (emg["ambulance_id"],), db_path=self.db_path)
        if not amb:
            return {"ok": False, "error": "Ambulance not found.", "status_code": 404}

        new_pickup_lat = patient_pickup_lat if patient_pickup_lat is not None else emg.get("patient_pickup_lat")
        new_pickup_lng = patient_pickup_lng if patient_pickup_lng is not None else emg.get("patient_pickup_lng")
        new_from_loc = patient_from_location if patient_from_location is not None else emg.get("patient_from_location")
        target_hospital_id = None if auto_nearest_hospital else (int(hospital_id) if hospital_id is not None else emg["hospital_id"])
        new_to_loc = hospital_to_location if hospital_to_location is not None else (
            None if (auto_nearest_hospital or (hospital_id is not None and int(hospital_id) != emg["hospital_id"])) else emg.get("hospital_to_location")
        )

        try:
            o_lat, o_lng = validate_coords(
                amb.get("current_lat"),
                amb.get("current_lng"),
                label=f"Ambulance {amb['vehicle_number']} current position",
            )
            hospitals = query_all("SELECT * FROM hospitals ORDER BY id ASC", db_path=self.db_path)
            pack = self.route_engine.plan_two_leg_route(
                o_lat,
                o_lng,
                new_pickup_lat,
                new_pickup_lng,
                hospitals,
                hospital_id=target_hospital_id,
                patient_from_location=new_from_loc,
                hospital_to_location=new_to_loc,
                speed_kmph=Config.DEFAULT_AMBULANCE_SPEED_KMPH,
                force_fallback=force_routing_fallback,
            )
        except RoutePlanningError as exc:
            return {"ok": False, "error": exc.message, "status_code": exc.status_code}

        chosen = pack["recommended_route"]
        alternatives = [r for r in pack["routes"] if r["route_id"] != chosen["route_id"]]
        hosp = pack["hospital"]

        execute_db(
            """
            UPDATE corridor_junctions
            SET status = 'CANCELLED', updated_at = datetime('now')
            WHERE emergency_id = ? AND status NOT IN ('PASSED', 'CANCELLED')
            """,
            (emergency_id,),
            db_path=self.db_path,
        )
        self.signal_controller.release_emergency_junctions(emergency_id, emg["ambulance_id"])

        distance_m = float(chosen["distance_meters"])
        est_duration_sec = float(chosen["duration_sec"])
        baseline_duration_sec = round(
            distance_m / (Config.BASELINE_AMBULANCE_SPEED_KMPH / 3.6) + len(chosen["junctions"]) * 28.0, 1
        )
        est_saved_sec = max(0.0, round(baseline_duration_sec - est_duration_sec, 1))

        execute_db(
            """
            UPDATE emergency_sessions
            SET hospital_id = ?,
                patient_from_location = ?,
                patient_pickup_lat = ?,
                patient_pickup_lng = ?,
                hospital_to_location = ?,
                hospital_dest_lat = ?,
                hospital_dest_lng = ?,
                trip_waypoints_json = ?,
                leg1_distance_meters = ?,
                leg1_duration_sec = ?,
                leg2_distance_meters = ?,
                leg2_duration_sec = ?,
                selected_route_id = ?,
                selected_route_name = ?,
                route_source = ?,
                route_geojson = ?,
                alternative_routes_json = ?,
                distance_meters = ?,
                estimated_duration_sec = ?,
                baseline_duration_sec = ?,
                estimated_time_saved_sec = ?,
                progress_index = 0,
                corridor_status = 'ACTIVE',
                congestion_alert_active = 0,
                recommended_alt_route_json = NULL
            WHERE id = ?
            """,
            (
                hosp["id"],
                pack["patient_from_location"],
                pack["patient_pickup_lat"],
                pack["patient_pickup_lng"],
                pack["hospital_to_location"],
                pack["hospital_dest_lat"],
                pack["hospital_dest_lng"],
                json.dumps(pack["trip_waypoints"]),
                pack["leg_1"]["distance_meters"],
                pack["leg_1"]["duration_sec"],
                pack["leg_2"]["distance_meters"],
                pack["leg_2"]["duration_sec"],
                chosen["route_id"],
                chosen["name"],
                chosen["source"],
                json.dumps(chosen["geojson"]),
                json.dumps(alternatives),
                distance_m,
                est_duration_sec,
                baseline_duration_sec,
                est_saved_sec,
                emergency_id,
            ),
            db_path=self.db_path,
        )

        self._populate_corridor_junctions(emergency_id, chosen["junctions"])
        self._evaluate_junction_states(emergency_id)

        detail = self.get_emergency_detail(emergency_id)
        self.notifier.emit("corridor_update", {"emergency": detail})
        return {"ok": True, "emergency": detail, "routes": pack["routes"]}

    def get_emergency_detail(self, emergency_id: int) -> Optional[dict[str, Any]]:
        emg = query_one(
            """
            SELECT e.*,
                   a.vehicle_number, a.driver_name, a.current_lat AS ambulance_lat,
                   a.current_lng AS ambulance_lng, a.speed_kmph, a.heading, a.gps_mode,
                   h.name AS hospital_name, h.code AS hospital_code, h.lat AS hospital_lat, h.lng AS hospital_lng
            FROM emergency_sessions e
            JOIN ambulances a ON a.id = e.ambulance_id
            JOIN hospitals h ON h.id = e.hospital_id
            WHERE e.id = ?
            """,
            (emergency_id,),
            db_path=self.db_path,
        )
        if not emg:
            return None

        emg["route_geojson_obj"] = json.loads(emg["route_geojson"])
        emg["alternative_routes"] = json.loads(emg["alternative_routes_json"] or "[]")
        emg["trip_waypoints"] = json.loads(emg["trip_waypoints_json"]) if emg.get("trip_waypoints_json") else []
        emg["recommended_alt_route"] = (
            json.loads(emg["recommended_alt_route_json"]) if emg["recommended_alt_route_json"] else None
        )
        emg["corridor_junctions"] = query_all(
            """
            SELECT cj.*, j.code AS junction_code, j.name AS junction_name,
                   j.lat, j.lng, j.signal_state, j.congestion_level
            FROM corridor_junctions cj
            JOIN junctions j ON j.id = cj.junction_id
            WHERE cj.emergency_id = ?
            ORDER BY cj.sequence_order ASC
            """,
            (emergency_id,),
            db_path=self.db_path,
        )
        return emg

    @staticmethod
    def _nearest_vertex_index(coords_lonlat: list[list[float]], lat: float, lng: float) -> int:
        if not coords_lonlat:
            return 0
        best_i = 0
        best_d = float("inf")
        for i, pt in enumerate(coords_lonlat):
            d = haversine_meters(lat, lng, pt[1], pt[0])
            if d < best_d:
                best_d = d
                best_i = i
        return best_i

    @staticmethod
    def _route_distance_between(coords_lonlat: list[list[float]], idx1: int, idx2: int) -> float:
        if not coords_lonlat or idx2 <= idx1:
            return 0.0
        total = 0.0
        for i in range(max(0, idx1), min(len(coords_lonlat) - 1, idx2)):
            total += haversine_meters(
                coords_lonlat[i][1],
                coords_lonlat[i][0],
                coords_lonlat[i + 1][1],
                coords_lonlat[i + 1][0],
            )
        return total
