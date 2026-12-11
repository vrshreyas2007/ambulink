from flask import Blueprint, current_app, jsonify, request

from database.db import execute_db, query_all, query_one
from routes.auth import login_required, roles_required

hospital_bp = Blueprint("hospital", __name__)


def _engine():
    return current_app.extensions["corridor_engine"]


def _db_path():
    return current_app.config.get("DATABASE_PATH")


@hospital_bp.route("/api/hospitals", methods=["GET"])
@login_required
def list_hospitals():
    hospitals = query_all("SELECT * FROM hospitals ORDER BY id ASC", db_path=_db_path())
    for h in hospitals:
        h["incoming_count"] = query_one(
            "SELECT COUNT(*) AS cnt FROM emergency_sessions WHERE hospital_id = ? AND status = 'ACTIVE'",
            (h["id"],),
            db_path=_db_path(),
        )["cnt"]
    return jsonify({"ok": True, "hospitals": hospitals})


@hospital_bp.route("/api/hospitals", methods=["POST"])
@roles_required("ADMIN", "HOSPITAL")
def create_hospital():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    code = (data.get("code") or "").strip().upper()
    address = (data.get("address") or "Bengaluru (Demo)").strip()
    lat = float(data.get("lat") or 12.9500)
    lng = float(data.get("lng") or 77.6100)
    beds = int(data.get("emergency_beds_available") or 10)
    phone = (data.get("contact_phone") or "+91-80-2000-0000").strip()

    if not name or not code:
        return jsonify({"ok": False, "error": "Hospital name and code are required."}), 400

    if query_one("SELECT id FROM hospitals WHERE code = ?", (code,), db_path=_db_path()):
        return jsonify({"ok": False, "error": "Hospital code already exists."}), 409

    hid = execute_db(
        """
        INSERT INTO hospitals (name, code, address, lat, lng, emergency_beds_available, contact_phone, is_demo)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (name, code, address, lat, lng, beds, phone),
        db_path=_db_path(),
    )
    return jsonify({"ok": True, "hospital": query_one("SELECT * FROM hospitals WHERE id = ?", (hid,), db_path=_db_path())}), 201


@hospital_bp.route("/api/hospitals/<int:hospital_id>/incoming", methods=["GET"])
@login_required
def hospital_incoming(hospital_id: int):
    hosp = query_one("SELECT * FROM hospitals WHERE id = ?", (hospital_id,), db_path=_db_path())
    if not hosp:
        return jsonify({"ok": False, "error": "Hospital not found"}), 404

    sessions = query_all(
        """
        SELECT id FROM emergency_sessions
        WHERE hospital_id = ?
        ORDER BY CASE WHEN status = 'ACTIVE' THEN 0 ELSE 1 END, id DESC
        LIMIT 20
        """,
        (hospital_id,),
        db_path=_db_path(),
    )
    incoming = [_engine().get_emergency_detail(s["id"]) for s in sessions]
    notifications = _engine().notifier.get_notifications(
        role="HOSPITAL", hospital_id=hospital_id, limit=30
    )
    return jsonify(
        {
            "ok": True,
            "hospital": hosp,
            "incoming_emergencies": incoming,
            "notifications": notifications,
        }
    )


@hospital_bp.route("/api/hospitals/<int:hospital_id>/confirm-arrival/<int:emergency_id>", methods=["POST"])
@roles_required("ADMIN", "HOSPITAL")
def confirm_arrival(hospital_id: int, emergency_id: int):
    emg = query_one("SELECT * FROM emergency_sessions WHERE id = ?", (emergency_id,), db_path=_db_path())
    if not emg or emg["hospital_id"] != hospital_id:
        return jsonify({"ok": False, "error": "Matching emergency not found for this hospital."}), 404
    res = _engine().complete_emergency(emergency_id, auto_arrived=False)
    if res.get("ok"):
        current_app.extensions.setdefault("auto_sim_ambulances", set()).discard(emg["ambulance_id"])
    return jsonify(res), (200 if res.get("ok") else 400)
