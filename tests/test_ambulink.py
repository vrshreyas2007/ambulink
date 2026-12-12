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


def test_13_two_leg_route_explicit_fields_edit_and_reuse(app_ctx):
    """Covers two-leg route sequence, explicit stored from/to fields, editing, and reuse."""
    app, _ = app_ctx
    client = app.test_client()
    login_as(client, "driver1", "driver123")

    # Preview two-leg route from AMB-BLR-101 -> Indiranagar pickup -> nearest hospital
    prev = client.post(
        "/api/emergency/two-leg-preview",
        json={
            "ambulance_id": 1,
            "patient_from_location": "Indiranagar 100ft Rd Metro",
            "patient_pickup_lat": 12.9718,
            "patient_pickup_lng": 77.6412,
            "force_fallback": True,
        },
    )
    assert prev.status_code == 200
    pdata = prev.get_json()
    assert pdata["two_leg"] is True
    assert pdata["nearest_hospital_auto_selected"] is True
    assert pdata["hospital"]["code"] == "HOSP-MNP"
    assert pdata["patient_from_location"] == "Indiranagar 100ft Rd Metro"
    assert "Manipal Hospital" in pdata["hospital_to_location"]

    wps = pdata["trip_waypoints"]
    assert [w["role"] for w in wps] == ["AMBULANCE_ORIGIN", "PATIENT_PICKUP", "NEAREST_HOSPITAL"]
    assert 0 < wps[1]["vertex_index"] < wps[2]["vertex_index"]
    assert pdata["leg_1"]["distance_meters"] > 0
    assert pdata["leg_2"]["distance_meters"] > 0
    assert pdata["recommended_route"]["distance_meters"] == pytest.approx(
        pdata["leg_1"]["distance_meters"] + pdata["leg_2"]["distance_meters"], abs=0.5
    )

    # Start two-leg emergency and verify explicit stored fields persist
    start = client.post(
        "/api/emergency/start",
        json={
            "ambulance_id": 1,
            "emergency_category": "CRITICAL_CARDIAC",
            "patient_from_location": "Indiranagar 100ft Rd Metro",
            "patient_pickup_lat": 12.9718,
            "patient_pickup_lng": 77.6412,
            "force_fallback": True,
        },
    )
    assert start.status_code == 201
    emg = start.get_json()["emergency"]
    assert emg["patient_from_location"] == "Indiranagar 100ft Rd Metro"
    assert emg["patient_pickup_lat"] == pytest.approx(12.9718)
    assert emg["patient_pickup_lng"] == pytest.approx(77.6412)
    assert "Manipal Hospital" in emg["hospital_to_location"]
    assert [w["role"] for w in emg["trip_waypoints"]] == [
        "AMBULANCE_ORIGIN",
        "PATIENT_PICKUP",
        "NEAREST_HOSPITAL",
    ]

    # Edit stored pickup & auto-reselect nearest hospital (Koramangala -> St. John's)
    edit_resp = client.patch(
        f"/api/emergency/{emg['id']}/locations",
        json={
            "patient_from_location": "Koramangala Sony World",
            "patient_pickup_lat": 12.9362,
            "patient_pickup_lng": 77.6267,
            "auto_nearest_hospital": True,
            "force_fallback": True,
        },
    )
    assert edit_resp.status_code == 200
    edited = edit_resp.get_json()["emergency"]
    assert edited["patient_from_location"] == "Koramangala Sony World"
    assert edited["hospital_code"] == "HOSP-STJ"
    assert "St. John's" in edited["hospital_to_location"]

    # Reuse stored locations on a second unit
    login_as(client, "admin", "admin123")
    reuse_resp = client.post(
        "/api/emergency/start",
        json={
            "ambulance_id": 2,
            "reuse_emergency_id": emg["id"],
            "emergency_category": "TRAUMA",
            "force_fallback": True,
        },
    )
    assert reuse_resp.status_code == 201
    reused = reuse_resp.get_json()["emergency"]
    assert reused["patient_from_location"] == "Koramangala Sony World"
    assert reused["patient_pickup_lat"] == pytest.approx(12.9362)
    assert reused["hospital_to_location"] == edited["hospital_to_location"]


def test_14_nearest_hospital_selection_multiple_hospitals(app_ctx):
    """Nearest hospital dynamically follows patient pickup across all 4 seeded Bengaluru hospitals."""
    app, _ = app_ctx
    client = app.test_client()
    login_as(client, "admin", "admin123")

    # Near Banashankari -> Sagar Hospital (HOSP-BSK)
    bsk = client.post(
        "/api/emergency/two-leg-preview",
        json={
            "ambulance_id": 1,
            "patient_from_location": "Banashankari BDA Complex",
            "patient_pickup_lat": 12.9230,
            "patient_pickup_lng": 77.5685,
            "force_fallback": True,
        },
    )
    assert bsk.status_code == 200
    assert bsk.get_json()["hospital"]["code"] == "HOSP-BSK"
    assert len(bsk.get_json()["evaluated_hospitals"]) == 8

    # Near Jayanagar -> Apollo Specialty Hospital (HOSP-APO)
    jyn = client.post(
        "/api/emergency/two-leg-preview",
        json={
            "ambulance_id": 1,
            "patient_from_location": "Jayanagar 3rd Block",
            "patient_pickup_lat": 12.9262,
            "patient_pickup_lng": 77.5935,
            "force_fallback": True,
        },
    )
    assert jyn.status_code == 200
    assert jyn.get_json()["hospital"]["code"] == "HOSP-APO"


def test_15_two_leg_dispatcher_failure_cases(app_ctx):
    """Covers missing pickup, missing ambulance position, missing hospital coords, and no reachable hospital."""
    app, db_path = app_ctx
    client = app.test_client()
    login_as(client, "admin", "admin123")

    # 1. Missing patient pickup location
    missing_pickup = client.post(
        "/api/emergency/two-leg-preview",
        json={"ambulance_id": 1, "patient_from_location": "Unknown Street", "force_fallback": True},
    )
    assert missing_pickup.status_code == 400
    assert "patient pickup location" in missing_pickup.get_json()["error"].lower()

    # 2. Missing ambulance position
    execute_db("UPDATE ambulances SET current_lat = NULL, current_lng = NULL WHERE id = 3", db_path=db_path)
    missing_amb = client.post(
        "/api/emergency/two-leg-preview",
        json={
            "ambulance_id": 3,
            "patient_pickup_lat": 12.9718,
            "patient_pickup_lng": 77.6412,
            "force_fallback": True,
        },
    )
    assert missing_amb.status_code == 400
    assert "current position" in missing_amb.get_json()["error"].lower()

    # 3. Hospital with missing coordinates
    execute_db(
        """
        INSERT INTO hospitals (name, code, address, lat, lng, emergency_beds_available, contact_phone, is_demo)
        VALUES ('Broken Coords Hospital', 'HOSP-BAD', 'Unknown', NULL, NULL, 5, '+91-80-0000', 1)
        """,
        db_path=db_path,
    )
    bad_hosp = client.post(
        "/api/emergency/two-leg-preview",
        json={
            "ambulance_id": 1,
            "patient_pickup_lat": 12.9718,
            "patient_pickup_lng": 77.6412,
            "force_fallback": True,
        },
    )
    assert bad_hosp.status_code == 400
    assert "missing coordinates" in bad_hosp.get_json()["error"].lower()
    assert "broken coords hospital" in bad_hosp.get_json()["error"].lower()

    # Remove corrupt hospital for reachability checks
    execute_db("DELETE FROM hospitals WHERE code = 'HOSP-BAD'", db_path=db_path)

    # 4a. No reachable hospital when pickup is outside local routing network
    far_pickup = client.post(
        "/api/emergency/two-leg-preview",
        json={
            "ambulance_id": 1,
            "patient_pickup_lat": 0.0,
            "patient_pickup_lng": 0.0,
            "force_fallback": True,
        },
    )
    assert far_pickup.status_code == 422
    assert "no reachable hospital" in far_pickup.get_json()["error"].lower()

    # 4b. No reachable hospital when no hospitals exist
    execute_db("DELETE FROM hospitals", db_path=db_path)
    no_hosp = client.post(
        "/api/emergency/two-leg-preview",
        json={
            "ambulance_id": 1,
            "patient_pickup_lat": 12.9718,
            "patient_pickup_lng": 77.6412,
            "force_fallback": True,
        },
    )
    assert no_hosp.status_code == 422
    assert "no reachable hospital" in no_hosp.get_json()["error"].lower()


def test_16_nearest_ambulance_auto_selection(app_ctx):
    """Nearest available ambulance is automatically chosen and dispatched to the patient's pickup location."""
    app, db_path = app_ctx
    client = app.test_client()
    login_as(client, "admin", "admin123")

    # Pickup in Indiranagar (12.9718, 77.6412) -> nearest unit is id=3 (12.9770, 77.6440)
    prev = client.post(
        "/api/emergency/two-leg-preview",
        json={
            "patient_from_location": "Indiranagar 100ft Rd",
            "patient_pickup_lat": 12.9718,
            "patient_pickup_lng": 77.6412,
            "force_fallback": True,
        },
    )
    assert prev.status_code == 200
    pdata = prev.get_json()
    assert pdata["nearest_ambulance_auto_selected"] is True
    assert pdata["ambulance"]["id"] == 3
    assert len(pdata["evaluated_ambulances"]) == 4

    # Start emergency without ambulance_id -> dispatches unit 3 automatically
    start = client.post(
        "/api/emergency/start",
        json={
            "patient_from_location": "Indiranagar 100ft Rd",
            "patient_pickup_lat": 12.9718,
            "patient_pickup_lng": 77.6412,
            "emergency_category": "STROKE",
            "force_fallback": True,
        },
    )
    assert start.status_code == 201
    emg = start.get_json()["emergency"]
    assert emg["ambulance_id"] == 3
    assert emg["hospital_code"] == "HOSP-MNP"

    # Step simulation along Leg 1 (pickup) -> Leg 2 (nearest hospital) until arrival
    completed_emg = None
    for _ in range(40):
        step = client.post(
            "/api/ambulances/3/location",
            json={"advance_simulation_step": True, "step_vertices": 3},
        )
        assert step.status_code == 200
        d = step.get_json().get("emergency")
        if d and d["status"] == "COMPLETED":
            completed_emg = d
            break
    assert completed_emg is not None
    assert completed_emg["hospital_code"] == "HOSP-MNP"

    # Start another auto-selected trip near Banashankari -> picks nearest unit (id=4) and nearest hospital (HOSP-BSK)
    bsk_start = client.post(
        "/api/emergency/start",
        json={
            "patient_from_location": "Banashankari 2nd Stage",
            "patient_pickup_lat": 12.9230,
            "patient_pickup_lng": 77.5685,
            "emergency_category": "CRITICAL_CARDIAC",
            "force_fallback": True,
        },
    )
    assert bsk_start.status_code == 201
    bsk_emg = bsk_start.get_json()["emergency"]
    assert bsk_emg["ambulance_id"] == 4
    assert bsk_emg["hospital_code"] == "HOSP-BSK"

    # Now unit 4 is ON_EMERGENCY; another request near Banashankari picks next nearest available (!= 4)
    prev2 = client.post(
        "/api/emergency/two-leg-preview",
        json={
            "patient_from_location": "Banashankari 2nd Stage",
            "patient_pickup_lat": 12.9230,
            "patient_pickup_lng": 77.5685,
            "force_fallback": True,
        },
    )
    assert prev2.status_code == 200
    assert prev2.get_json()["ambulance"]["id"] != 4

    # If all ambulances are busy/unavailable -> fails clearly with 422
    execute_db("UPDATE ambulances SET status = 'ON_EMERGENCY'", db_path=db_path)
    none_avail = client.post(
        "/api/emergency/two-leg-preview",
        json={
            "patient_pickup_lat": 12.9718,
            "patient_pickup_lng": 77.6412,
            "force_fallback": True,
        },
    )
    assert none_avail.status_code == 422
    assert "no available ambulance" in none_avail.get_json()["error"].lower()


def test_17_expanded_hospitals_junctions_and_proper_signal_control(app_ctx):
    """Covers expanded 8 hospitals, 25 junctions, safe FSM resets, conflict protection, and reset-all."""
    app, db_path = app_ctx
    client = app.test_client()
    login_as(client, "driver1", "driver123")

    # 1. Verify 8 hospitals and 25 interconnected junctions are seeded
    hospitals_resp = client.get("/api/hospitals")
    assert hospitals_resp.status_code == 200
    hospitals = hospitals_resp.get_json()["hospitals"]
    assert len(hospitals) == 8
    hosp_codes = {h["code"] for h in hospitals}
    assert {"HOSP-FRT", "HOSP-SKR", "HOSP-STM", "HOSP-AST"}.issubset(hosp_codes)

    junctions_resp = client.get("/api/junctions")
    assert junctions_resp.status_code == 200
    junctions = junctions_resp.get_json()["junctions"]
    assert len(junctions) == 25
    junc_codes = {j["code"] for j in junctions}
    assert {
        "JNC-COR",
        "JNC-MKH",
        "JNC-HBL",
        "JNC-KRP",
        "JNC-MTH",
        "JNC-BLD",
        "JNC-BGT",
    }.issubset(junc_codes)

    # 2. Verify nearest-hospital selection picks new hospitals across Bengaluru
    for label, lat, lng, expected_code in [
        ("Hebbal Flyover", 13.0405, 77.5915, "HOSP-AST"),
        ("Bellandur Gate", 12.9280, 77.6840, "HOSP-SKR"),
        ("Bannerghatta Rd", 12.8945, 77.5980, "HOSP-FRT"),
    ]:
        prev = client.post(
            "/api/emergency/two-leg-preview",
            json={
                "ambulance_id": 1,
                "patient_from_location": label,
                "patient_pickup_lat": lat,
                "patient_pickup_lng": lng,
                "force_fallback": True,
            },
        )
        assert prev.status_code == 200
        assert prev.get_json()["hospital"]["code"] == expected_code

    # 3. Verify proper signal lifecycle & safe reset as ADMIN/operator
    login_as(client, "admin", "admin123")
    j_mg = next(j for j in junctions if j["code"] == "JNC-MG")
    j_hbl = next(j for j in junctions if j["code"] == "JNC-HBL")

    # NORMAL -> PRIORITY_GREEN automatically inserts CLEARANCE first
    pg_resp = client.post(
        f"/api/junctions/{j_mg['id']}/signal",
        json={
            "target_state": "PRIORITY_GREEN",
            "approach_direction": "E-W",
            "reason": "Operator green wave check",
            "force_bypass_min_duration": True,
        },
    )
    assert pg_resp.status_code == 200
    assert pg_resp.get_json()["junction"]["signal_state"] == "PRIORITY_GREEN"

    # PRIORITY_GREEN -> NORMAL walks COMPLETED -> RECOVERING -> NORMAL safely
    norm_resp = client.post(
        f"/api/junctions/{j_mg['id']}/signal",
        json={"target_state": "NORMAL", "reason": "Manual restore check"},
    )
    assert norm_resp.status_code == 200
    assert norm_resp.get_json()["junction"]["signal_state"] == "NORMAL"

    logs = client.get(f"/api/junctions/{j_mg['id']}/logs").get_json()["logs"]
    recent_states = [(l["previous_state"], l["new_state"]) for l in logs[:5]]
    assert ("RECOVERING", "NORMAL") in recent_states
    assert ("COMPLETED", "RECOVERING") in recent_states
    assert ("PRIORITY_GREEN", "COMPLETED") in recent_states

    # 4. Active emergency ownership & perpendicular conflict protection
    login_as(client, "driver1", "driver123")
    start = client.post(
        "/api/emergency/start",
        json={
            "ambulance_id": 1,
            "hospital_id": 1,
            "emergency_category": "CRITICAL_CARDIAC",
            "force_fallback": True,
        },
    )
    assert start.status_code == 201
    emg = start.get_json()["emergency"]
    first_cj = emg["corridor_junctions"][0]
    active_jid = first_cj["junction_id"]
    active_axis = first_cj["approach_direction"]
    perp_axis = "E-W" if active_axis == "N-S" else "N-S"

    # Simulate an active PRIORITY_GREEN owned by this emergency at active_jid
    login_as(client, "admin", "admin123")
    execute_db(
        """
        UPDATE junctions
        SET signal_state = 'PRIORITY_GREEN', active_approach_direction = ?, active_emergency_id = ?
        WHERE id = ?
        """,
        (active_axis, emg["id"], active_jid),
        db_path=db_path,
    )

    # Unprotected NORMAL reset on an actively held emergency junction returns 409
    blocked_reset = client.post(
        f"/api/junctions/{active_jid}/signal",
        json={"target_state": "NORMAL", "reason": "Accidental reset"},
    )
    assert blocked_reset.status_code == 409

    # Perpendicular manual PRIORITY_GREEN conflict is rejected with 400
    conflict = client.post(
        f"/api/junctions/{active_jid}/signal",
        json={
            "target_state": "PRIORITY_GREEN",
            "approach_direction": perp_axis,
            "reason": "Conflicting axis test",
            "force_bypass_min_duration": True,
        },
    )
    assert conflict.status_code == 400
    assert "conflict blocked" in conflict.get_json()["error"].lower()

    # 5. Bulk reset-all resets non-emergency junctions and skips actively protected ones
    prep_hbl = client.post(
        f"/api/junctions/{j_hbl['id']}/signal",
        json={"target_state": "STANDBY", "reason": "Idle standby before bulk reset"},
    )
    assert prep_hbl.status_code == 200

    reset_all = client.post(
        "/api/junctions/reset-all",
        json={"reason": "Restore idle intersections"},
    )
    assert reset_all.status_code == 200
    reset_data = reset_all.get_json()
    assert reset_data["ok"] is True
    assert j_hbl["code"] in reset_data["reset_codes"]
    assert any(item["emergency_code"] == emg["emergency_code"] for item in reset_data["skipped_active"])

    # 6. Verify patient pickup includes Browser GPS control on /ambulance
    login_as(client, "driver1", "driver123")
    amb_page = client.get("/ambulance")
    assert amb_page.status_code == 200
    amb_html = amb_page.get_data(as_text=True)
    assert 'id="pickupGpsBtn"' in amb_html
    assert "usePickupBrowserGPS()" in amb_html

