from flask import Blueprint, current_app, jsonify, request, session

from database.db import execute_db, query_all, query_one
from routes.auth import login_required

analytics_bp = Blueprint("analytics", __name__)


def _engine():
    return current_app.extensions["corridor_engine"]


def _db_path():
    return current_app.config.get("DATABASE_PATH")


@analytics_bp.route("/api/analytics/summary", methods=["GET"])
@login_required
def analytics_summary():
    db = _db_path()
    totals = query_one(
        """
        SELECT
            COUNT(*) AS total_journeys,
            SUM(CASE WHEN status = 'ACTIVE' THEN 1 ELSE 0 END) AS active_journeys,
            SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed_journeys,
            SUM(CASE WHEN status = 'CANCELLED' THEN 1 ELSE 0 END) AS cancelled_journeys,
            ROUND(AVG(CASE WHEN status = 'COMPLETED' THEN actual_duration_sec END), 1) AS avg_journey_duration_sec,
            ROUND(AVG(CASE WHEN status = 'COMPLETED' THEN signal_wait_saved_sec END), 1) AS avg_signal_wait_saved_sec,
            ROUND(SUM(CASE WHEN status = 'COMPLETED' THEN estimated_time_saved_sec ELSE 0 END), 1) AS total_time_saved_sec,
            COALESCE(SUM(junctions_activated_count), 0) AS total_junctions_activated,
            COALESCE(SUM(route_switches_count), 0) AS total_route_switches
        FROM emergency_sessions
        """,
        db_path=db,
    )

    amb_counts = query_one(
        """
        SELECT
            COUNT(*) AS total_ambulances,
            SUM(CASE WHEN status = 'AVAILABLE' THEN 1 ELSE 0 END) AS available_ambulances,
            SUM(CASE WHEN status = 'ON_EMERGENCY' THEN 1 ELSE 0 END) AS busy_ambulances
        FROM ambulances
        """,
        db_path=db,
    )

    congestion_dist = query_all(
        "SELECT congestion_level, COUNT(*) AS count FROM junctions GROUP BY congestion_level",
        db_path=db,
    )

    journeys = query_all(
        """
        SELECT e.id, e.emergency_code, e.emergency_category, e.clinical_priority,
               e.status, e.corridor_status, e.selected_route_name, e.route_source,
               e.distance_meters, e.estimated_duration_sec, e.actual_duration_sec,
               e.baseline_duration_sec, e.estimated_time_saved_sec, e.signal_wait_saved_sec,
               e.junctions_activated_count, e.route_switches_count,
               e.started_at, e.completed_at,
               a.vehicle_number, h.name AS hospital_name
        FROM emergency_sessions e
        JOIN ambulances a ON a.id = e.ambulance_id
        JOIN hospitals h ON h.id = e.hospital_id
        ORDER BY e.id DESC
        LIMIT 30
        """,
        db_path=db,
    )

    return jsonify(
        {
            "ok": True,
            "summary": totals,
            "ambulances": amb_counts,
            "congestion_distribution": congestion_dist,
            "journeys": journeys,
            "simulation_disclaimer": (
                "Estimated time saved is computed against a clearly defined simulated unassisted "
                "city-traffic baseline (26 km/h + 28s average signal wait per junction) and does not represent real-world proven municipal savings."
            ),
        }
    )


@analytics_bp.route("/api/analytics/report/<int:emergency_id>", methods=["GET"])
@login_required
def journey_report(emergency_id: int):
    detail = _engine().get_emergency_detail(emergency_id)
    if not detail:
        return jsonify({"ok": False, "error": "Emergency journey not found."}), 404

    signal_logs = query_all(
        """
        SELECT sl.*, j.code AS junction_code, j.name AS junction_name
        FROM signal_logs sl
        JOIN junctions j ON j.id = sl.junction_id
        WHERE sl.emergency_id = ?
        ORDER BY sl.id ASC
        """,
        (emergency_id,),
        db_path=_db_path(),
    )
    loc_count = query_one(
        "SELECT COUNT(*) AS cnt FROM ambulance_locations WHERE emergency_id = ?",
        (emergency_id,),
        db_path=_db_path(),
    )["cnt"]

    return jsonify(
        {
            "ok": True,
            "report": {
                "emergency": detail,
                "signal_logs": signal_logs,
                "telemetry_points_recorded": loc_count,
                "baseline_methodology": "Simulated city traffic baseline: 26 km/h + 28s average signal queue delay per junction.",
            },
        }
    )


@analytics_bp.route("/api/notifications", methods=["GET"])
@login_required
def list_notifications():
    user = session["user"]
    limit = int(request.args.get("limit", 40))
    items = _engine().notifier.get_notifications(
        role=user["role"],
        hospital_id=user.get("hospital_id"),
        ambulance_id=user.get("ambulance_id"),
        limit=limit,
    )
    return jsonify({"ok": True, "notifications": items})


@analytics_bp.route("/api/notifications/read", methods=["POST"])
@login_required
def mark_notifications_read():
    data = request.get_json(silent=True) or {}
    notif_id = data.get("id")
    if notif_id:
        execute_db("UPDATE notifications SET is_read = 1 WHERE id = ?", (int(notif_id),), db_path=_db_path())
    else:
        execute_db("UPDATE notifications SET is_read = 1", db_path=_db_path())
    return jsonify({"ok": True})
