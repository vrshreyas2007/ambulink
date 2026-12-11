from flask import Blueprint, current_app, jsonify, request, session

from database.db import query_all, query_one
from routes.auth import login_required, roles_required
from services.route_engine import RoutePlanningError, validate_coords

emergency_bp = Blueprint("emergency", __name__)


def _engine():
    return current_app.extensions["corridor_engine"]


def _db_path():
    return current_app.config.get("DATABASE_PATH")


def _apply_reused_locations(data: dict, db_path: str | None) -> dict:
    """Populate missing pickup/destination fields from a prior emergency session when reuse_emergency_id is given."""
    reuse_id = data.get("reuse_emergency_id")
    if not reuse_id:
        return data
    prev = query_one("SELECT * FROM emergency_sessions WHERE id = ?", (int(reuse_id),), db_path=db_path)
    if not prev:
        raise RoutePlanningError("Referenced emergency session to reuse was not found.", status_code=404)
    merged = dict(data)
    if merged.get("patient_from_location") is None:
        merged["patient_from_location"] = prev.get("patient_from_location")
    if merged.get("patient_pickup_lat") is None and merged.get("pickup_lat") is None:
        merged["patient_pickup_lat"] = prev.get("patient_pickup_lat")
    if merged.get("patient_pickup_lng") is None and merged.get("pickup_lng") is None:
        merged["patient_pickup_lng"] = prev.get("patient_pickup_lng")
    if merged.get("hospital_to_location") is None:
        merged["hospital_to_location"] = prev.get("hospital_to_location")
    return merged


@emergency_bp.route("/api/emergency/routes-preview", methods=["POST"])
@login_required
def routes_preview():
    data = request.get_json(silent=True) or {}
    try:
        data = _apply_reused_locations(data, _db_path())
    except RoutePlanningError as exc:
        return jsonify({"ok": False, "error": exc.message}), exc.status_code

    auto_nearest_ambulance = bool(data.get("auto_nearest_ambulance", False))
    ambulance_id = None if auto_nearest_ambulance else data.get("ambulance_id")
    hospital_id = data.get("hospital_id")
    force_fallback = data.get("force_fallback")
    pickup_lat = data.get("patient_pickup_lat", data.get("pickup_lat"))
    pickup_lng = data.get("patient_pickup_lng", data.get("pickup_lng"))
    patient_from = data.get("patient_from_location")
    hospital_to = data.get("hospital_to_location")
    two_leg = bool(
        data.get("two_leg")
        or pickup_lat is not None
        or pickup_lng is not None
        or patient_from is not None
        or not hospital_id
        or (not ambulance_id and data.get("origin_lat") is None and data.get("origin_lng") is None)
    )

    if two_leg:
        res = _engine().plan_two_leg_routes(
            ambulance_id=int(ambulance_id) if ambulance_id else None,
            origin_lat=data.get("origin_lat"),
            origin_lng=data.get("origin_lng"),
            patient_from_location=patient_from,
            patient_pickup_lat=pickup_lat,
            patient_pickup_lng=pickup_lng,
            hospital_id=int(hospital_id) if hospital_id else None,
            hospital_to_location=hospital_to,
            force_routing_fallback=force_fallback,
        )
        status_code = res.pop("status_code", 200 if res.get("ok") else 400)
        return jsonify(res), status_code

    hosp = query_one("SELECT * FROM hospitals WHERE id = ?", (int(hospital_id),), db_path=_db_path())
    if not hosp:
        return jsonify({"ok": False, "error": "Hospital not found"}), 404

    try:
        dest_lat, dest_lng = _engine().route_engine.validate_hospital_coords(hosp)
        if data.get("origin_lat") is not None or data.get("origin_lng") is not None:
            origin_lat, origin_lng = validate_coords(data.get("origin_lat"), data.get("origin_lng"), label="Origin")
        elif ambulance_id:
            amb = query_one("SELECT * FROM ambulances WHERE id = ?", (int(ambulance_id),), db_path=_db_path())
            if not amb:
                return jsonify({"ok": False, "error": "Ambulance not found"}), 404
            origin_lat, origin_lng = validate_coords(
                amb.get("current_lat"), amb.get("current_lng"), label=f"Ambulance {amb['vehicle_number']} current position"
            )
        else:
            return jsonify({"ok": False, "error": "ambulance_id or origin coordinates required"}), 400
    except RoutePlanningError as exc:
        return jsonify({"ok": False, "error": exc.message}), exc.status_code

    pack = _engine().route_engine.calculate_routes(
        origin_lat,
        origin_lng,
        dest_lat,
        dest_lng,
        hospital_name=hosp["name"],
        force_fallback=force_fallback,
    )
    return jsonify({"ok": True, **pack})


@emergency_bp.route("/api/emergency/two-leg-preview", methods=["POST"])
@login_required
def two_leg_preview():
    data = request.get_json(silent=True) or {}
    try:
        data = _apply_reused_locations(data, _db_path())
    except RoutePlanningError as exc:
        return jsonify({"ok": False, "error": exc.message}), exc.status_code

    auto_nearest_ambulance = bool(data.get("auto_nearest_ambulance", False))
    ambulance_id = None if auto_nearest_ambulance else data.get("ambulance_id")
    hospital_id = data.get("hospital_id")
    res = _engine().plan_two_leg_routes(
        ambulance_id=int(ambulance_id) if ambulance_id else None,
        origin_lat=data.get("origin_lat"),
        origin_lng=data.get("origin_lng"),
        patient_from_location=data.get("patient_from_location"),
        patient_pickup_lat=data.get("patient_pickup_lat", data.get("pickup_lat")),
        patient_pickup_lng=data.get("patient_pickup_lng", data.get("pickup_lng")),
        hospital_id=int(hospital_id) if hospital_id else None,
        hospital_to_location=data.get("hospital_to_location"),
        force_routing_fallback=data.get("force_fallback"),
    )
    status_code = res.pop("status_code", 200 if res.get("ok") else 400)
    return jsonify(res), status_code


@emergency_bp.route("/api/emergency/start", methods=["POST"])
@roles_required("ADMIN", "DRIVER")
def start_emergency():
    data = request.get_json(silent=True) or {}
    user = session["user"]
    try:
        data = _apply_reused_locations(data, _db_path())
    except RoutePlanningError as exc:
        return jsonify({"ok": False, "error": exc.message}), exc.status_code

    auto_nearest_ambulance = bool(data.get("auto_nearest_ambulance", False))
    ambulance_id = None if auto_nearest_ambulance else (data.get("ambulance_id") or user.get("ambulance_id"))
    hospital_id = data.get("hospital_id")
    emergency_category = (data.get("emergency_category") or "CRITICAL_CARDIAC").strip().upper()
    selected_route_id = data.get("selected_route_id")
    origin_lat = data.get("origin_lat")
    origin_lng = data.get("origin_lng")
    pickup_lat = data.get("patient_pickup_lat", data.get("pickup_lat"))
    pickup_lng = data.get("patient_pickup_lng", data.get("pickup_lng"))
    patient_from = data.get("patient_from_location")
    hospital_to = data.get("hospital_to_location")
    two_leg = bool(
        data.get("two_leg")
        or pickup_lat is not None
        or pickup_lng is not None
        or patient_from is not None
        or not hospital_id
        or not ambulance_id
    )
    auto_simulate = bool(data.get("auto_simulate", False))
    force_fallback = data.get("force_fallback")

    if not two_leg and (not ambulance_id or not hospital_id):
        return jsonify({"ok": False, "error": "ambulance_id and hospital_id are required."}), 400

    if ambulance_id is not None:
        ambulance_id = int(ambulance_id)
        if user["role"] == "DRIVER" and user.get("ambulance_id") not in (None, ambulance_id):
            return jsonify({"ok": False, "error": "Drivers may only activate emergencies for their assigned ambulance."}), 403
    elif user["role"] == "DRIVER" and user.get("ambulance_id") is not None:
        ambulance_id = int(user["ambulance_id"])

    res = _engine().start_emergency(
        ambulance_id=ambulance_id,
        hospital_id=int(hospital_id) if hospital_id else None,
        emergency_category=emergency_category,
        driver_user_id=user["id"],
        selected_route_id=selected_route_id,
        origin_lat=float(origin_lat) if origin_lat is not None else None,
        origin_lng=float(origin_lng) if origin_lng is not None else None,
        two_leg=two_leg,
        patient_from_location=patient_from,
        patient_pickup_lat=pickup_lat,
        patient_pickup_lng=pickup_lng,
        hospital_to_location=hospital_to,
        force_routing_fallback=force_fallback,
    )
    if res.get("ok") and auto_simulate:
        dispatched_amb_id = res["emergency"]["ambulance_id"]
        current_app.extensions.setdefault("auto_sim_ambulances", set()).add(dispatched_amb_id)

    status_code = res.pop("status_code", 201 if res.get("ok") else 400)
    return jsonify(res), status_code


@emergency_bp.route("/api/emergency/<int:emergency_id>/locations", methods=["PATCH", "PUT"])
@roles_required("ADMIN", "DRIVER")
def update_emergency_locations(emergency_id: int):
    data = request.get_json(silent=True) or {}
    hospital_id = data.get("hospital_id")
    res = _engine().update_emergency_locations(
        emergency_id,
        patient_from_location=data.get("patient_from_location"),
        patient_pickup_lat=data.get("patient_pickup_lat", data.get("pickup_lat")),
        patient_pickup_lng=data.get("patient_pickup_lng", data.get("pickup_lng")),
        hospital_id=int(hospital_id) if hospital_id else None,
        hospital_to_location=data.get("hospital_to_location"),
        auto_nearest_hospital=bool(data.get("auto_nearest_hospital", False)),
        force_routing_fallback=data.get("force_fallback"),
    )
    status_code = res.pop("status_code", 200 if res.get("ok") else 400)
    return jsonify(res), status_code


@emergency_bp.route("/api/emergency/recent-trips", methods=["GET"])
@login_required
def recent_trips():
    rows = query_all(
        """
        SELECT id, emergency_code, hospital_id, patient_from_location, patient_pickup_lat, patient_pickup_lng,
               hospital_to_location, hospital_dest_lat, hospital_dest_lng, status, started_at
        FROM emergency_sessions
        WHERE patient_pickup_lat IS NOT NULL AND patient_pickup_lng IS NOT NULL
        ORDER BY id DESC
        LIMIT 10
        """,
        db_path=_db_path(),
    )
    return jsonify({"ok": True, "trips": rows})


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
