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
from services.route_engine import RouteEngine, compute_bearing, haversine_meters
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

    def start_emergency(
        self,
        *,
        ambulance_id: int,
        hospital_id: int,
        emergency_category: str = "CRITICAL_CARDIAC",
        driver_user_id: Optional[int] = None,
        selected_route_id: Optional[str] = None,
        origin_lat: Optional[float] = None,
        origin_lng: Optional[float] = None,
        force_routing_fallback: Optional[bool] = None,
    ) -> dict[str, Any]:
        ambulance = query_one("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,), db_path=self.db_path)
        if not ambulance:
            return {"ok": False, "error": "Ambulance not found.", "status_code": 404}

        hospital = query_one("SELECT * FROM hospitals WHERE id = ?", (hospital_id,), db_path=self.db_path)
        if not hospital:
            return {"ok": False, "error": "Hospital not found.", "status_code": 404}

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

        start_lat = float(origin_lat if origin_lat is not None else ambulance["current_lat"])
        start_lng = float(origin_lng if origin_lng is not None else ambulance["current_lng"])

        route_pack = self.route_engine.calculate_routes(
            start_lat,
            start_lng,
            hospital["lat"],
            hospital["lng"],
            hospital_name=hospital["name"],
            speed_kmph=Config.DEFAULT_AMBULANCE_SPEED_KMPH,
            force_fallback=force_routing_fallback,
        )
        routes = route_pack["routes"]
        if not routes:
            return {"ok": False, "error": "Unable to calculate any route to destination.", "status_code": 500}

        chosen = next((r for r in routes if r["route_id"] == selected_route_id), routes[0])
        alternatives = [r for r in routes if r["route_id"] != chosen["route_id"]]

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
                selected_route_id, selected_route_name, route_source, route_geojson,
                alternative_routes_json, distance_meters, estimated_duration_sec,
                baseline_duration_sec, estimated_time_saved_sec, signal_wait_saved_sec
            ) VALUES (?, ?, ?, ?, ?, ?, 'ACTIVE', 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        at_final_waypoint = bool(coords) and int(active["progress_index"] + (step_vertices if advance_simulation_step else 0)) >= len(coords) - 1

        # Approaching hospital alert (< 600m)
        if 150 < dist_to_hosp <= 600:
            self.notifier.emit(
                "hospital_eta_update",
                {"emergency_id": active["id"], "eta_sec": eta_hosp_sec, "status": "APPROACHING"},
                room=f"hospital_{hospital['id']}",
            )

        if dist_to_hosp <= Config.HOSPITAL_ARRIVAL_THRESHOLD_M or (advance_simulation_step and at_final_waypoint):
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
