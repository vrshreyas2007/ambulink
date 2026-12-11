import os
import tempfile
import pytest

from app import create_app
from database.db import execute_db, query_all, query_one


@pytest.fixture()
def temp_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    yield path
    for ext in ("", "-wal", "-shm"):
        p = path + ext
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


@pytest.fixture()
def app_ctx(temp_db):
    app, _ = create_app(
        test_config={
            "TESTING": True,
            "DATABASE_PATH": temp_db,
            "FORCE_ROUTING_FALLBACK": True,
        },
        start_background_sim=False,
    )
    return app, temp_db


def login_as(client, username, password):
    resp = client.post("/login", json={"username": username, "password": password})
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


def test_1_to_6_corridor_lifecycle_eta_and_signal_restoration(app_ctx):
    """Covers TEST 1, 2, 3, 4, 5, and 6 end-to-end."""
    app, db_path = app_ctx
    client = app.test_client()
    login_as(client, "driver1", "driver123")

    # TEST 2: Preview routes to Manipal Demo Hospital (id=1)
    prev = client.post(
        "/api/emergency/routes-preview",
        json={"ambulance_id": 1, "hospital_id": 1, "force_fallback": True},
    )
    assert prev.status_code == 200
    prev_data = prev.get_json()
    assert len(prev_data["routes"]) >= 2
    assert prev_data["recommended_route"]["score"] <= prev_data["routes"][-1]["score"]

    # TEST 1 & 3: Start emergency -> unique EMG- code + multi-junction corridor
    start_resp = client.post(
        "/api/emergency/start",
        json={
            "ambulance_id": 1,
            "hospital_id": 1,
            "emergency_category": "CRITICAL_CARDIAC",
            "force_fallback": True,
        },
    )
    assert start_resp.status_code == 201
    emg = start_resp.get_json()["emergency"]
    assert emg["emergency_code"].startswith("EMG-")
    assert len(emg["corridor_junctions"]) >= 2

    # Verify TEST 4: predicted ETAs exist for upcoming junctions
    first_cj = emg["corridor_junctions"][0]
    assert first_cj["predicted_eta_sec"] is not None
    assert first_cj["predicted_eta_sec"] >= 0

    # TEST 5 & 6: Step simulated movement until at least one junction enters priority and later restores to NORMAL
    saw_active_signal = False
    passed_first_junction = False
    for _ in range(35):
        step = client.post(
            "/api/ambulances/1/location",
            json={"advance_simulation_step": True, "step_vertices": 2},
        )
        assert step.status_code == 200
        payload = step.get_json()
        detail = payload.get("emergency")
        if detail:
            for cj in detail["corridor_junctions"]:
                if cj["status"] in ("PREPARING", "CLEARANCE", "PRIORITY_GREEN"):
                    saw_active_signal = True
            if detail["corridor_junctions"][0]["status"] == "PASSED":
                passed_first_junction = True
            if detail["status"] == "COMPLETED":
                break

    assert saw_active_signal is True
    assert passed_first_junction is True

    # Confirm the passed junction has been restored to NORMAL
    j_row = query_one(
        "SELECT signal_state FROM junctions WHERE id = ?",
        (first_cj["junction_id"],),
        db_path=db_path,
    )
    assert j_row["signal_state"] == "NORMAL"


def test_7_congestion_ai_and_alternative_route_switch(app_ctx):
    """Covers TEST 7 & AI ML classification + rule-based fallback honesty."""
    app, db_path = app_ctx
    client = app.test_client()
    login_as(client, "admin", "admin123")

    # Verify ML model returns RandomForestClassifier with confidence
    ai_resp = client.post(
        "/api/ai/predict-congestion",
        json={
            "vehicle_count": 175,
            "avg_speed_kmph": 8.0,
            "road_occupancy_pct": 92.0,
            "hour_of_day": 19,
            "historical_congestion_idx": 0.90,
        },
    )
    assert ai_resp.status_code == 200
    pred = ai_resp.get_json()["prediction"]
    assert pred["prediction_source"] == "RandomForestClassifier"
    assert pred["congestion_level"] in ("HIGH", "SEVERE")
    assert pred["confidence_score"] is not None

    # Verify explicit rule-based fallback indicator
    fb_resp = client.post(
        "/api/ai/predict-congestion",
        json={
            "vehicle_count": 175,
            "avg_speed_kmph": 8.0,
            "road_occupancy_pct": 92.0,
            "hour_of_day": 19,
            "historical_congestion_idx": 0.90,
            "force_fallback": True,
        },
    )
    assert fb_resp.get_json()["prediction"]["prediction_source"] == "rule_based_fallback"
    assert fb_resp.get_json()["prediction"]["confidence_score"] is None

    # Start emergency for AMB-BLR-101 -> Manipal Demo Hospital (1)
    start_resp = client.post(
        "/api/emergency/start",
        json={"ambulance_id": 1, "hospital_id": 1, "emergency_category": "TRAUMA", "force_fallback": True},
    )
    emg = start_resp.get_json()["emergency"]
    target_jid = emg["corridor_junctions"][-1]["junction_id"]
    old_route_id = emg["selected_route_id"]

    # Inject SEVERE congestion on upcoming junction
    cong_resp = client.post(f"/api/junctions/{target_jid}/congestion", json={"level": "SEVERE"})
    assert cong_resp.status_code == 200
    assert len(cong_resp.get_json()["reroutes_triggered"]) >= 1

    # Confirm reroute alert active on session, then switch route
    detail = client.get(f"/api/emergency/{emg['id']}").get_json()["emergency"]
    assert detail["congestion_alert_active"] == 1
    assert detail["recommended_alt_route"] is not None

    sw = client.post(f"/api/emergency/{emg['id']}/switch-route", json={})
    assert sw.status_code == 200
    switched = sw.get_json()["emergency"]
    assert switched["route_switches_count"] == 1
    assert switched["selected_route_id"] != old_route_id or switched["congestion_alert_active"] == 0


def test_8_multi_ambulance_priority_coordination(app_ctx):
    """Covers TEST 8: Two simultaneous ambulances with conflict prevention at shared junction."""
    app, db_path = app_ctx
    client = app.test_client()
    login_as(client, "admin", "admin123")

    # Start Ambulance 1 (Priority 2) and Ambulance 2 (Priority 5)
    r1 = client.post(
        "/api/emergency/start",
        json={"ambulance_id": 1, "hospital_id": 2, "emergency_category": "URGENT_TRANSFER", "force_fallback": True},
    )
    r2 = client.post(
        "/api/emergency/start",
        json={"ambulance_id": 2, "hospital_id": 1, "emergency_category": "CRITICAL_CARDIAC", "force_fallback": True},
    )
    assert r1.status_code == 201 and r2.status_code == 201
    e1 = r1.get_json()["emergency"]
    e2 = r2.get_json()["emergency"]

    # Directly test PriorityManager conflict check on a shared junction with perpendicular axes
    engine = app.extensions["corridor_engine"]
    jnc = query_one("SELECT id FROM junctions WHERE code='JNC-TRN'", db_path=db_path)
    engine.signal_controller.transition_state(
        jnc["id"],
        "PRIORITY_GREEN",
        emergency_id=e2["id"],
        ambulance_id=2,
        approach_direction="E-W",
        predicted_eta_seconds=12.0,
        bypass_min_duration=True,
    )
    decision = engine.priority_manager.evaluate_junction_access(
        jnc["id"],
        requesting_emergency_id=e1["id"],
        requesting_approach_direction="N-S",
        requesting_eta_sec=14.0,
    )
    assert decision["conflict_detected"] is True
    assert decision["granted"] is False

    # Priority queue lists higher priority first
    pq = client.get("/api/emergency/priority-queue").get_json()
    assert len(pq["queue"]) == 2
    assert pq["queue"][0]["emergency_code"] == e2["emergency_code"]
    assert len(pq["conflict_logs"]) >= 1


def test_9_and_10_hospital_notifications_and_analytics_report(app_ctx):
    """Covers TEST 9 & TEST 10."""
    app, _ = app_ctx
    client = app.test_client()
    login_as(client, "admin", "admin123")

    start = client.post(
        "/api/emergency/start",
        json={"ambulance_id": 3, "hospital_id": 2, "emergency_category": "STROKE", "force_fallback": True},
    )
    emg = start.get_json()["emergency"]

    # Hospital dashboard sees incoming ambulance & live notification
    hosp_feed = client.get("/api/hospitals/2/incoming").get_json()
    assert any(item["id"] == emg["id"] for item in hosp_feed["incoming_emergencies"])
    assert any(n["event_type"] == "EMERGENCY_STARTED" for n in hosp_feed["notifications"])

    # Hospital confirms arrival
    comp = client.post(f"/api/hospitals/2/confirm-arrival/{emg['id']}", json={})
    assert comp.status_code == 200
    assert comp.get_json()["emergency"]["status"] == "COMPLETED"

    # Analytics summary & detailed journey report
    summary = client.get("/api/analytics/summary").get_json()
    assert summary["summary"]["completed_journeys"] >= 2
    assert "simulation_disclaimer" in summary

    rep = client.get(f"/api/analytics/report/{emg['id']}").get_json()["report"]
    assert rep["emergency"]["status"] == "COMPLETED"
    assert rep["telemetry_points_recorded"] >= 1


def test_11_persistence_across_restart(temp_db):
    """Covers TEST 11: Stop and recreate app on same SQLite DB; verify records persist."""
    app1, _ = create_app(
        test_config={"TESTING": True, "DATABASE_PATH": temp_db, "FORCE_ROUTING_FALLBACK": True},
        start_background_sim=False,
    )
    c1 = app1.test_client()
    login_as(c1, "driver1", "driver123")
    res = c1.post(
        "/api/emergency/start",
        json={"ambulance_id": 1, "hospital_id": 1, "emergency_category": "MATERNITY"},
    )
    code = res.get_json()["emergency"]["emergency_code"]
    emg_id = res.get_json()["emergency"]["id"]
    c1.post(f"/api/emergency/{emg_id}/complete", json={})

    # Simulate backend restart with a brand new Flask app instance
    app2, _ = create_app(
        test_config={"TESTING": True, "DATABASE_PATH": temp_db, "FORCE_ROUTING_FALLBACK": True},
        start_background_sim=False,
    )
    c2 = app2.test_client()
    login_as(c2, "admin", "admin123")
    summary = c2.get("/api/analytics/summary").get_json()
    assert any(j["emergency_code"] == code and j["status"] == "COMPLETED" for j in summary["journeys"])


def test_12_edge_cases_gps_loss_duplicates_rbac_and_cancel(app_ctx):
    """Covers TEST 12: GPS failure, duplicate emergency, RBAC enforcement, admin override cancel."""
    app, db_path = app_ctx
    client = app.test_client()

    # Unauthenticated API rejected
    assert client.get("/api/ambulances").status_code == 401

    login_as(client, "driver1", "driver123")
    s1 = client.post(
        "/api/emergency/start",
        json={"ambulance_id": 1, "hospital_id": 1, "emergency_category": "TRAUMA", "force_fallback": True},
    )
    assert s1.status_code == 201
    emg_id = s1.get_json()["emergency"]["id"]

    # Duplicate active emergency blocked (409)
    dup = client.post(
        "/api/emergency/start",
        json={"ambulance_id": 1, "hospital_id": 1, "emergency_category": "TRAUMA"},
    )
    assert dup.status_code == 409

    # GPS loss triggers fallback cleanly
    gps_fail = client.post("/api/ambulances/1/location", json={"gps_available": False})
    assert gps_fail.status_code == 200
    amb = query_one("SELECT gps_mode FROM ambulances WHERE id = 1", db_path=db_path)
    assert amb["gps_mode"] == "GPS_LOST"

    # Driver cannot perform manual junction signal override (403)
    sig_forbid = client.post("/api/junctions/1/signal", json={"target_state": "STANDBY", "reason": "test"})
    assert sig_forbid.status_code == 403

    # Admin cancellation requires reason, then restores all junctions to NORMAL
    login_as(client, "admin", "admin123")
    bad_cancel = client.post(f"/api/emergency/{emg_id}/cancel", json={"reason": ""})
    assert bad_cancel.status_code == 400

    good_cancel = client.post(f"/api/emergency/{emg_id}/cancel", json={"reason": "Test dispatch abort"})
    assert good_cancel.status_code == 200
    assert good_cancel.get_json()["emergency"]["status"] == "CANCELLED"
    non_normal = query_all("SELECT id FROM junctions WHERE signal_state != 'NORMAL'", db_path=db_path)
    assert len(non_normal) == 0
