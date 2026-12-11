from flask import Blueprint, current_app, jsonify, request, session

from database.db import query_all, query_one
from routes.auth import login_required, roles_required

emergency_bp = Blueprint("emergency", __name__)


def _engine():
    return current_app.extensions["corridor_engine"]


def _db_path():
    return current_app.config.get("DATABASE_PATH")


@emergency_bp.route("/api/emergency/routes-preview", methods=["POST"])
@login_required
def routes_preview():
    data = request.get_json(silent=True) or {}
    ambulance_id = data.get("ambulance_id")
    hospital_id = data.get("hospital_id")
    force_fallback = data.get("force_fallback")

    if not hospital_id:
        return jsonify({"ok": False, "error": "hospital_id is required"}), 400

    hosp = query_one("SELECT * FROM hospitals WHERE id = ?", (int(hospital_id),), db_path=_db_path())
    if not hosp:
        return jsonify({"ok": False, "error": "Hospital not found"}), 404

    if data.get("origin_lat") is not None and data.get("origin_lng") is not None:
        origin_lat = float(data["origin_lat"])
        origin_lng = float(data["origin_lng"])
    elif ambulance_id:
        amb = query_one("SELECT * FROM ambulances WHERE id = ?", (int(ambulance_id),), db_path=_db_path())
        if not amb:
            return jsonify({"ok": False, "error": "Ambulance not found"}), 404
        origin_lat, origin_lng = amb["current_lat"], amb["current_lng"]
    else:
        return jsonify({"ok": False, "error": "ambulance_id or origin coordinates required"}), 400

    pack = _engine().route_engine.calculate_routes(
        origin_lat,
        origin_lng,
        hosp["lat"],
        hosp["lng"],
        hospital_name=hosp["name"],
        force_fallback=force_fallback,
    )
    return jsonify({"ok": True, **pack})


@emergency_bp.route("/api/emergency/start", methods=["POST"])
@roles_required("ADMIN", "DRIVER")
def start_emergency():
    data = request.get_json(silent=True) or {}
    user = session["user"]

    ambulance_id = data.get("ambulance_id") or user.get("ambulance_id")
    hospital_id = data.get("hospital_id")
    emergency_category = (data.get("emergency_category") or "CRITICAL_CARDIAC").strip().upper()
    selected_route_id = data.get("selected_route_id")
    origin_lat = data.get("origin_lat")
    origin_lng = data.get("origin_lng")
    auto_simulate = bool(data.get("auto_simulate", False))
    force_fallback = data.get("force_fallback")

    if not ambulance_id or not hospital_id:
        return jsonify({"ok": False, "error": "ambulance_id and hospital_id are required."}), 400

    ambulance_id = int(ambulance_id)
    if user["role"] == "DRIVER" and user.get("ambulance_id") not in (None, ambulance_id):
        return jsonify({"ok": False, "error": "Drivers may only activate emergencies for their assigned ambulance."}), 403

    res = _engine().start_emergency(
        ambulance_id=ambulance_id,
        hospital_id=int(hospital_id),
        emergency_category=emergency_category,
        driver_user_id=user["id"],
        selected_route_id=selected_route_id,
        origin_lat=float(origin_lat) if origin_lat is not None else None,
        origin_lng=float(origin_lng) if origin_lng is not None else None,
        force_routing_fallback=force_fallback,
    )
    if res.get("ok") and auto_simulate:
        current_app.extensions.setdefault("auto_sim_ambulances", set()).add(ambulance_id)

    status_code = res.pop("status_code", 201 if res.get("ok") else 400)
    return jsonify(res), status_code


@emergency_bp.route("/api/emergency/active", methods=["GET"])
@login_required
def list_active_emergencies():
    rows = query_all(
        "SELECT id FROM emergency_sessions WHERE status = 'ACTIVE' ORDER BY clinical_priority DESC, id ASC",
        db_path=_db_path(),
    )
    details = [_engine().get_emergency_detail(r["id"]) for r in rows]
    return jsonify({"ok": True, "emergencies": details})


@emergency_bp.route("/api/emergency/<int:emergency_id>", methods=["GET"])
@login_required
def get_emergency(emergency_id: int):
    detail = _engine().get_emergency_detail(emergency_id)
    if not detail:
        return jsonify({"ok": False, "error": "Emergency not found"}), 404
    return jsonify({"ok": True, "emergency": detail})


@emergency_bp.route("/api/emergency/<int:emergency_id>/switch-route", methods=["POST"])
@roles_required("ADMIN", "DRIVER")
def switch_route(emergency_id: int):
    data = request.get_json(silent=True) or {}
    new_route_id = data.get("route_id")
    res = _engine().switch_route(emergency_id, new_route_id=new_route_id)
    return jsonify(res), (200 if res.get("ok") else 400)


@emergency_bp.route("/api/emergency/<int:emergency_id>/complete", methods=["POST"])
@roles_required("ADMIN", "DRIVER", "HOSPITAL")
def complete_emergency(emergency_id: int):
    res = _engine().complete_emergency(emergency_id, auto_arrived=False)
    if res.get("ok"):
        emg = res["emergency"]
        current_app.extensions.setdefault("auto_sim_ambulances", set()).discard(emg["ambulance_id"])
    return jsonify(res), (200 if res.get("ok") else 400)


@emergency_bp.route("/api/emergency/<int:emergency_id>/cancel", methods=["POST"])
@roles_required("ADMIN", "DRIVER")
def cancel_emergency(emergency_id: int):
    data = request.get_json(silent=True) or {}
    user = session["user"]
    reason = (data.get("reason") or "").strip()
    if user["role"] == "ADMIN" and not reason:
        return jsonify(
            {
                "ok": False,
                "error": "Safety check: Administrative cancellation requires a documented override reason.",
            }
        ), 400
    if not reason:
        reason = f"Cancelled by {user['username']}"

    res = _engine().cancel_emergency(emergency_id, reason=reason)
    if res.get("ok"):
        emg = res["emergency"]
        current_app.extensions.setdefault("auto_sim_ambulances", set()).discard(emg["ambulance_id"])
    return jsonify(res), (200 if res.get("ok") else 400)


@emergency_bp.route("/api/emergency/priority-queue", methods=["GET"])
@login_required
def priority_queue():
    queue = _engine().priority_manager.get_priority_queue()
    conflict_logs = query_all(
        """
        SELECT sl.*, j.code AS junction_code, j.name AS junction_name
        FROM signal_logs sl
        JOIN junctions j ON j.id = sl.junction_id
        WHERE sl.is_conflict_resolved = 1
        ORDER BY sl.id DESC
        LIMIT 25
        """,
        db_path=_db_path(),
    )
    return jsonify({"ok": True, "queue": queue, "conflict_logs": conflict_logs})
