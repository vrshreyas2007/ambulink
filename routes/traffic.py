from datetime import datetime
from flask import Blueprint, current_app, jsonify, request, session

from database.db import execute_db, query_all, query_one
from routes.auth import login_required, roles_required

traffic_bp = Blueprint("traffic", __name__)


def _engine():
    return current_app.extensions["corridor_engine"]


def _db_path():
    return current_app.config.get("DATABASE_PATH")


@traffic_bp.route("/api/junctions", methods=["GET"])
@login_required
def list_junctions():
    rows = query_all(
        """
        SELECT j.*,
               e.emergency_code AS active_emergency_code,
               a.vehicle_number AS active_ambulance_number
        FROM junctions j
        LEFT JOIN emergency_sessions e ON e.id = j.active_emergency_id
        LEFT JOIN ambulances a ON a.id = j.active_ambulance_id
        ORDER BY j.id ASC
        """,
        db_path=_db_path(),
    )
    return jsonify({"ok": True, "junctions": rows})


@traffic_bp.route("/api/junctions/<int:junction_id>/logs", methods=["GET"])
@login_required
def junction_logs(junction_id: int):
    logs = query_all(
        """
        SELECT sl.*, j.code AS junction_code, e.emergency_code
        FROM signal_logs sl
        JOIN junctions j ON j.id = sl.junction_id
        LEFT JOIN emergency_sessions e ON e.id = sl.emergency_id
        WHERE sl.junction_id = ?
        ORDER BY sl.id DESC
        LIMIT 40
        """,
        (junction_id,),
        db_path=_db_path(),
    )
    return jsonify({"ok": True, "logs": logs})


@traffic_bp.route("/api/junctions/<int:junction_id>/signal", methods=["POST"])
@roles_required("ADMIN", "JUNCTION_OPERATOR")
def manual_signal_override(junction_id: int):
    """Server-side authorized virtual signal transition with strict safety FSM validation."""
    data = request.get_json(silent=True) or {}
    target_state = (data.get("target_state") or "").strip().upper()
    direction = data.get("approach_direction")
    reason = (data.get("reason") or "").strip()
    user = session["user"]

    if not target_state:
        return jsonify({"ok": False, "error": "target_state is required"}), 400
    if not reason:
        return jsonify({"ok": False, "error": "Safety audit requires a reason for manual signal override."}), 400

    res = _engine().signal_controller.transition_state(
        junction_id,
        target_state,
        approach_direction=direction,
        reason=f"Manual operator override ({user['username']}): {reason}",
        authorized_by=f"{user['role']}:{user['username']}",
        bypass_min_duration=bool(data.get("force_bypass_min_duration", False)),
    )
    return jsonify(res), (200 if res.get("ok") else 400)


@traffic_bp.route("/api/junctions/<int:junction_id>/congestion", methods=["POST"])
@roles_required("ADMIN", "JUNCTION_OPERATOR", "DRIVER")
def update_junction_congestion(junction_id: int):
    """Simulate or AI-classify congestion at a junction and re-evaluate active emergency corridors."""
    junc = query_one("SELECT * FROM junctions WHERE id = ?", (junction_id,), db_path=_db_path())
    if not junc:
        return jsonify({"ok": False, "error": "Junction not found"}), 404

    data = request.get_json(silent=True) or {}
    preset = (data.get("level") or "").strip().upper()

    # Use AI classifier either from custom inputs or preset simulated sensor values
    presets = {
        "LOW": (30, 46.0, 22.0, 0.20),
        "MEDIUM": (72, 28.0, 52.0, 0.48),
        "HIGH": (128, 15.0, 78.0, 0.78),
        "SEVERE": (182, 7.0, 93.0, 0.92),
    }

    if preset in presets:
        vc, spd, occ, hist = presets[preset]
        hr = int(data.get("hour_of_day", datetime.now().hour))
    else:
        vc = float(data.get("vehicle_count", 80))
        spd = float(data.get("avg_speed_kmph", 24.0))
        occ = float(data.get("road_occupancy_pct", 55.0))
        hr = int(data.get("hour_of_day", datetime.now().hour))
        hist = float(data.get("historical_congestion_idx", 0.5))

    pred = _engine().traffic_predictor.predict_and_classify(
        vehicle_count=vc,
        avg_speed_kmph=spd,
        road_occupancy_pct=occ,
        hour_of_day=hr,
        historical_congestion_idx=hist,
        force_fallback=bool(data.get("force_fallback", False)),
    )
    final_level = preset if preset in presets else pred["congestion_level"]

    execute_db(
        "UPDATE junctions SET congestion_level = ?, last_updated = datetime('now') WHERE id = ?",
        (final_level, junction_id),
        db_path=_db_path(),
    )
    execute_db(
        """
        INSERT INTO traffic_records (
            junction_id, segment_name, vehicle_count, avg_speed_kmph, road_occupancy_pct,
            hour_of_day, historical_congestion_idx, predicted_congestion, confidence_score,
            prediction_source, is_simulated
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            junction_id,
            junc["name"],
            int(vc),
            float(spd),
            float(occ),
            hr % 24,
            float(hist),
            final_level,
            pred["confidence_score"],
            pred["prediction_source"],
        ),
        db_path=_db_path(),
    )

    # Re-evaluate any active emergency corridors passing through this junction
    active_emgs = query_all("SELECT id FROM emergency_sessions WHERE status = 'ACTIVE'", db_path=_db_path())
    reroutes_triggered = []
    for row in active_emgs:
        rec = _engine().check_congestion_and_recommend_reroute(row["id"])
        if rec:
            reroutes_triggered.append({"emergency_id": row["id"], "recommendation": rec})

    updated_junc = query_one("SELECT * FROM junctions WHERE id = ?", (junction_id,), db_path=_db_path())
    _engine().notifier.emit("junction_update", {"junction": updated_junc})
    return jsonify(
        {
            "ok": True,
            "junction": updated_junc,
            "ai_prediction": pred,
            "reroutes_triggered": reroutes_triggered,
        }
    )


@traffic_bp.route("/api/ai/predict-congestion", methods=["POST"])
@login_required
def predict_congestion():
    data = request.get_json(silent=True) or {}
    vc = float(data.get("vehicle_count", 65))
    spd = float(data.get("avg_speed_kmph", 28.0))
    occ = float(data.get("road_occupancy_pct", 50.0))
    hr = int(data.get("hour_of_day", datetime.now().hour))
    hist = float(data.get("historical_congestion_idx", 0.45))
    force_fallback = bool(data.get("force_fallback", False))

    pred = _engine().traffic_predictor.predict_and_classify(
        vehicle_count=vc,
        avg_speed_kmph=spd,
        road_occupancy_pct=occ,
        hour_of_day=hr,
        historical_congestion_idx=hist,
        force_fallback=force_fallback,
    )

    junction_id = data.get("junction_id")
    if junction_id:
        junc = query_one("SELECT * FROM junctions WHERE id = ?", (int(junction_id),), db_path=_db_path())
        if junc:
            execute_db(
                "UPDATE junctions SET congestion_level = ?, last_updated = datetime('now') WHERE id = ?",
                (pred["congestion_level"], int(junction_id)),
                db_path=_db_path(),
            )
            execute_db(
                """
                INSERT INTO traffic_records (
                    junction_id, segment_name, vehicle_count, avg_speed_kmph, road_occupancy_pct,
                    hour_of_day, historical_congestion_idx, predicted_congestion, confidence_score,
                    prediction_source, is_simulated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    int(junction_id),
                    junc["name"],
                    int(vc),
                    spd,
                    occ,
                    hr % 24,
                    hist,
                    pred["congestion_level"],
                    pred["confidence_score"],
                    pred["prediction_source"],
                ),
                db_path=_db_path(),
            )

    return jsonify({"ok": True, "prediction": pred})


@traffic_bp.route("/api/ai/status", methods=["GET"])
@login_required
def ai_status():
    det = _engine().traffic_predictor.detector
    recent = query_all(
        """
        SELECT t.*, j.code AS junction_code
        FROM traffic_records t
        JOIN junctions j ON j.id = t.junction_id
        ORDER BY t.id DESC
        LIMIT 20
        """,
        db_path=_db_path(),
    )
    return jsonify(
        {
            "ok": True,
            "model_loaded": det.model is not None,
            "model_type": "RandomForestClassifier",
            "model_accuracy": det.model_accuracy,
            "features": det.feature_names,
            "camera_extension": det.analyze_camera_frame(None),
            "recent_records": recent,
        }
    )
