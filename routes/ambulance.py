from flask import Blueprint, current_app, jsonify, request, session

from database.db import execute_db, query_all, query_one
from routes.auth import login_required, roles_required

ambulance_bp = Blueprint("ambulance", __name__)


def _engine():
    return current_app.extensions["corridor_engine"]


def _db_path():
    return current_app.config.get("DATABASE_PATH")


@ambulance_bp.route("/api/ambulances", methods=["GET"])
@login_required
def list_ambulances():
    rows = query_all(
        """
        SELECT a.*,
               e.id AS active_emergency_id,
               e.emergency_code AS active_emergency_code,
               e.corridor_status,
               e.hospital_id AS target_hospital_id,
               h.name AS target_hospital_name
        FROM ambulances a
        LEFT JOIN emergency_sessions e ON e.ambulance_id = a.id AND e.status = 'ACTIVE'
        LEFT JOIN hospitals h ON h.id = e.hospital_id
        ORDER BY a.vehicle_number ASC
        """,
        db_path=_db_path(),
    )
    return jsonify({"ok": True, "ambulances": rows})


@ambulance_bp.route("/api/ambulances/<int:ambulance_id>", methods=["GET"])
@login_required
def get_ambulance(ambulance_id: int):
    amb = query_one("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,), db_path=_db_path())
    if not amb:
        return jsonify({"ok": False, "error": "Ambulance not found"}), 404
    active_emg = query_one(
        "SELECT id FROM emergency_sessions WHERE ambulance_id = ? AND status = 'ACTIVE'",
        (ambulance_id,),
        db_path=_db_path(),
    )
    detail = _engine().get_emergency_detail(active_emg["id"]) if active_emg else None
    return jsonify({"ok": True, "ambulance": amb, "active_emergency": detail})


@ambulance_bp.route("/api/ambulances", methods=["POST"])
@roles_required("ADMIN")
def create_ambulance():
    data = request.get_json(silent=True) or {}
    vehicle_number = (data.get("vehicle_number") or "").strip().upper()
    driver_name = (data.get("driver_name") or "").strip()
    phone = (data.get("phone") or "+91-98450-00000").strip()
    lat = float(data.get("lat") or 12.9716)
    lng = float(data.get("lng") or 77.5946)

    if not vehicle_number or not driver_name:
        return jsonify({"ok": False, "error": "vehicle_number and driver_name are required."}), 400

    existing = query_one("SELECT id FROM ambulances WHERE vehicle_number = ?", (vehicle_number,), db_path=_db_path())
    if existing:
        return jsonify({"ok": False, "error": "Vehicle number already registered."}), 409

    amb_id = execute_db(
        """
        INSERT INTO ambulances (vehicle_number, driver_name, phone, status, current_lat, current_lng, gps_mode)
        VALUES (?, ?, ?, 'AVAILABLE', ?, ?, 'SIMULATED')
        """,
        (vehicle_number, driver_name, phone, lat, lng),
        db_path=_db_path(),
    )
    amb = query_one("SELECT * FROM ambulances WHERE id = ?", (amb_id,), db_path=_db_path())
    return jsonify({"ok": True, "ambulance": amb}), 201


@ambulance_bp.route("/api/ambulances/<int:ambulance_id>/location", methods=["POST"])
@roles_required("ADMIN", "DRIVER")
def update_location(ambulance_id: int):
    user = session["user"]
    if user["role"] == "DRIVER" and user.get("ambulance_id") not in (None, ambulance_id):
        return jsonify({"ok": False, "error": "Drivers can only update their assigned ambulance."}), 403

    data = request.get_json(silent=True) or {}
    lat = data.get("lat")
    lng = data.get("lng")
    speed_kmph = data.get("speed_kmph")
    gps_available = bool(data.get("gps_available", True))
    advance_step = bool(data.get("advance_simulation_step", False))
    step_vertices = int(data.get("step_vertices", 2))

    res = _engine().update_ambulance_position(
        ambulance_id,
        lat=float(lat) if lat is not None else None,
        lng=float(lng) if lng is not None else None,
        speed_kmph=float(speed_kmph) if speed_kmph is not None else None,
        gps_available=gps_available,
        advance_simulation_step=advance_step,
        step_vertices=step_vertices,
    )
    status_code = 200 if res.get("ok") else 400
    return jsonify(res), status_code


@ambulance_bp.route("/api/ambulances/<int:ambulance_id>/auto-sim", methods=["POST"])
@roles_required("ADMIN", "DRIVER")
def toggle_auto_sim(ambulance_id: int):
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled", True))
    sim_set: set[int] = current_app.extensions.setdefault("auto_sim_ambulances", set())
    if enabled:
        sim_set.add(ambulance_id)
    else:
        sim_set.discard(ambulance_id)
    return jsonify({"ok": True, "ambulance_id": ambulance_id, "auto_sim_enabled": enabled})


@ambulance_bp.route("/api/ambulances/<int:ambulance_id>/reset-demo", methods=["POST"])
@roles_required("ADMIN", "DRIVER")
def reset_demo_position(ambulance_id: int):
    amb = query_one("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,), db_path=_db_path())
    if not amb:
        return jsonify({"ok": False, "error": "Ambulance not found"}), 404
    if amb["status"] == "ON_EMERGENCY":
        return jsonify({"ok": False, "error": "Cannot reset position during an active emergency."}), 409

    defaults = {
        "KA-01-AE-0101": (12.9752, 77.5960),
        "KA-03-AE-0102": (12.9690, 77.6030),
        "KA-04-AE-0103": (12.9770, 77.6440),
        "KA-05-AE-0104": (12.9495, 77.5950),
        "AMB-BLR-101": (12.9752, 77.5960),
        "AMB-BLR-102": (12.9690, 77.6030),
        "AMB-BLR-103": (12.9770, 77.6440),
        "AMB-BLR-104": (12.9495, 77.5950),
    }
    lat, lng = defaults.get(amb["vehicle_number"], (12.9716, 77.5946))
    execute_db(
        "UPDATE ambulances SET current_lat = ?, current_lng = ?, speed_kmph = 0, gps_mode = 'SIMULATED', last_updated = datetime('now') WHERE id = ?",
        (lat, lng, ambulance_id),
        db_path=_db_path(),
    )
    return jsonify({"ok": True, "lat": lat, "lng": lng})
