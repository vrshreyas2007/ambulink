import json
from typing import Optional
from werkzeug.security import generate_password_hash

from database.db import _DB_LOCK, get_db, init_db


def seed_database(db_path: Optional[str] = None) -> None:
    """Idempotently populate Bengaluru demonstration data if tables are empty."""
    init_db(db_path)

    with _DB_LOCK:
        conn = get_db(db_path)
        try:
            cur = conn.cursor()

            # 1. Hospitals
            existing_hospitals = cur.execute("SELECT COUNT(*) FROM hospitals").fetchone()[0]
            if existing_hospitals == 0:
                hospitals = [
                    (
                        "Manipal Hospital (Old Airport Rd)",
                        "HOSP-MNP",
                        "98, HAL Old Airport Rd, Bengaluru (Demo)",
                        12.9592,
                        77.6480,
                        14,
                        "+91-80-2502-4444",
                        1,
                    ),
                    (
                        "St. John's Medical Center (Koramangala)",
                        "HOSP-STJ",
                        "Sarjapur Rd, John Nagar, Koramangala, Bengaluru (Demo)",
                        12.9295,
                        77.6205,
                        18,
                        "+91-80-2206-5000",
                        1,
                    ),
                    (
                        "Apollo Specialty Hospital (Jayanagar)",
                        "HOSP-APO",
                        "21/2, 14th Cross, Jayanagar 3rd Block, Bengaluru (Demo)",
                        12.9260,
                        77.5938,
                        11,
                        "+91-80-2630-4050",
                        1,
                    ),
                ]
                cur.executemany(
                    """
                    INSERT INTO hospitals (name, code, address, lat, lng, emergency_beds_available, contact_phone, is_demo)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    hospitals,
                )

            # Ensure Banashankari and additional Bengaluru hospitals exist (8 total)
            extra_hospitals = [
                (
                    "Sagar Hospital (Banashankari)",
                    "HOSP-BSK",
                    "80 Feet Rd, Banashankari 2nd Stage, Bengaluru (Demo)",
                    12.9225,
                    77.5680,
                    15,
                    "+91-80-2671-8800",
                    1,
                ),
                (
                    "Fortis Hospital (Bannerghatta Rd)",
                    "HOSP-FRT",
                    "154/9, Bannerghatta Main Rd, Opp. IIM-B, Bengaluru (Demo)",
                    12.8939,
                    77.5977,
                    16,
                    "+91-80-6621-4444",
                    1,
                ),
                (
                    "Sakra World Hospital (Bellandur ORR)",
                    "HOSP-SKR",
                    "Outer Ring Rd, Devarabisanahalli, Bellandur, Bengaluru (Demo)",
                    12.9277,
                    77.6844,
                    20,
                    "+91-80-4969-4969",
                    1,
                ),
                (
                    "St. Martha's Hospital (Nrupathunga Rd)",
                    "HOSP-STM",
                    "5, Nrupathunga Rd, Sampangi Rama Nagar, Bengaluru (Demo)",
                    12.9717,
                    77.5868,
                    12,
                    "+91-80-2227-5081",
                    1,
                ),
                (
                    "Aster CMI Hospital (Hebbal)",
                    "HOSP-AST",
                    "43/2, New Airport Rd, NH 44, Hebbal, Bengaluru (Demo)",
                    13.0410,
                    77.5918,
                    18,
                    "+91-80-4342-0100",
                    1,
                ),
            ]
            cur.executemany(
                """
                INSERT OR IGNORE INTO hospitals (name, code, address, lat, lng, emergency_beds_available, contact_phone, is_demo)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                extra_hospitals,
            )
            cur.executemany(
                "UPDATE hospitals SET name = ? WHERE code = ?",
                [
                    ("Manipal Hospital (Old Airport Rd)", "HOSP-MNP"),
                    ("St. John's Medical Center (Koramangala)", "HOSP-STJ"),
                    ("Apollo Specialty Hospital (Jayanagar)", "HOSP-APO"),
                    ("Sagar Hospital (Banashankari)", "HOSP-BSK"),
                    ("Fortis Hospital (Bannerghatta Rd)", "HOSP-FRT"),
                    ("Sakra World Hospital (Bellandur ORR)", "HOSP-SKR"),
                    ("St. Martha's Hospital (Nrupathunga Rd)", "HOSP-STM"),
                    ("Aster CMI Hospital (Hebbal)", "HOSP-AST"),
                ],
            )

            # 2. Ambulances
            existing_amb = cur.execute("SELECT COUNT(*) FROM ambulances").fetchone()[0]
            if existing_amb == 0:
                ambulances = [
                    ("KA-01-AE-0101", "Rajesh Kumar", "+91-98450-10101", "AVAILABLE", 12.9752, 77.5960, 0.0, 90.0, "SIMULATED"),
                    ("KA-03-AE-0102", "Priya Nair", "+91-98450-10102", "AVAILABLE", 12.9690, 77.6030, 0.0, 145.0, "SIMULATED"),
                    ("KA-04-AE-0103", "Karthik Gowda", "+91-98450-10103", "AVAILABLE", 12.9770, 77.6440, 0.0, 180.0, "SIMULATED"),
                    ("KA-05-AE-0104", "Meena Devi", "+91-98450-10104", "AVAILABLE", 12.9495, 77.5950, 0.0, 175.0, "SIMULATED"),
                ]
                cur.executemany(
                    """
                    INSERT INTO ambulances (vehicle_number, driver_name, phone, status, current_lat, current_lng, speed_kmph, heading, gps_mode)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ambulances,
                )

            # Migrate legacy AMB-BLR-10x codes to Karnataka registration plates on existing databases
            cur.executemany(
                "UPDATE ambulances SET vehicle_number = ? WHERE vehicle_number = ?",
                [
                    ("KA-01-AE-0101", "AMB-BLR-101"),
                    ("KA-03-AE-0102", "AMB-BLR-102"),
                    ("KA-04-AE-0103", "AMB-BLR-103"),
                    ("KA-05-AE-0104", "AMB-BLR-104"),
                ],
            )
            cur.executemany(
                "UPDATE users SET full_name = ? WHERE username = ?",
                [
                    ("Rajesh Kumar (KA-01-AE-0101)", "driver1"),
                    ("Priya Nair (KA-03-AE-0102)", "driver2"),
                    ("Karthik Gowda (KA-04-AE-0103)", "driver3"),
                ],
            )

            # 3. Users (role-based accounts)
            existing_users = cur.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if existing_users == 0:
                amb1 = cur.execute("SELECT id FROM ambulances WHERE vehicle_number='KA-01-AE-0101'").fetchone()["id"]
                amb2 = cur.execute("SELECT id FROM ambulances WHERE vehicle_number='KA-03-AE-0102'").fetchone()["id"]
                amb3 = cur.execute("SELECT id FROM ambulances WHERE vehicle_number='KA-04-AE-0103'").fetchone()["id"]
                hosp1 = cur.execute("SELECT id FROM hospitals WHERE code='HOSP-MNP'").fetchone()["id"]
                hosp2 = cur.execute("SELECT id FROM hospitals WHERE code='HOSP-STJ'").fetchone()["id"]

                users = [
                    ("admin", generate_password_hash("admin123"), "Command Center Director", "ADMIN", None, None),
                    ("driver1", generate_password_hash("driver123"), "Rajesh Kumar (KA-01-AE-0101)", "DRIVER", amb1, None),
                    ("driver2", generate_password_hash("driver123"), "Priya Nair (KA-03-AE-0102)", "DRIVER", amb2, None),
                    ("driver3", generate_password_hash("driver123"), "Karthik Gowda (KA-04-AE-0103)", "DRIVER", amb3, None),
                    ("junction_op", generate_password_hash("junction123"), "Bengaluru Signal Supervisor", "JUNCTION_OPERATOR", None, None),
                    ("hospital1", generate_password_hash("hospital123"), "Manipal ER Duty Officer", "HOSPITAL", None, hosp1),
                    ("hospital2", generate_password_hash("hospital123"), "St. John's ER Duty Officer", "HOSPITAL", None, hosp2),
                ]
                cur.executemany(
                    """
                    INSERT INTO users (username, password_hash, full_name, role, ambulance_id, hospital_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    users,
                )

            # 4. Junctions (25 interconnected Bengaluru demonstration junctions)
            all_junctions = [
                ("JNC-MG", "MG Road - Brigade Rd Junction (Demo)", 12.9746, 77.6077, "Brigade Rd (N-S)", "MG Road (E-W)", "MEDIUM"),
                ("JNC-TRN", "Trinity Circle Junction (Demo)", 12.9729, 77.6197, "Kensington Rd (N-S)", "MG Road (E-W)", "LOW"),
                ("JNC-IND", "Indiranagar 100ft Rd Junction (Demo)", 12.9718, 77.6412, "100 Feet Rd (N-S)", "CMH Rd (E-W)", "MEDIUM"),
                ("JNC-DOM", "Domlur Flyover Junction (Demo)", 12.9610, 77.6387, "Inner Ring Rd (N-S)", "Old Airport Rd (E-W)", "LOW"),
                ("JNC-RCH", "Richmond Circle Junction (Demo)", 12.9655, 77.5993, "RRMR Rd (N-S)", "Richmond Rd (E-W)", "MEDIUM"),
                ("JNC-EJP", "Ejipura Signal Junction (Demo)", 12.9447, 77.6242, "Inner Ring Rd (N-S)", "Ejipura Main Rd (E-W)", "HIGH"),
                ("JNC-KRM", "Koramangala Sony World Junction (Demo)", 12.9362, 77.6267, "80 Feet Rd (N-S)", "100 Feet Rd (E-W)", "LOW"),
                ("JNC-WTR", "Koramangala Water Tank Junction (Demo)", 12.9336, 77.6143, "Sarjapur Rd (N-S)", "80 Feet Rd (E-W)", "LOW"),
                ("JNC-DYR", "Dairy Circle Junction (Demo)", 12.9388, 77.6004, "Bannerghatta Rd (N-S)", "Hosur Link Rd (E-W)", "MEDIUM"),
                ("JNC-JYN", "Jayanagar 4th Block Junction (Demo)", 12.9255, 77.5877, "11th Main Rd (N-S)", "32nd Cross Rd (E-W)", "LOW"),
                ("JNC-BSK", "Banashankari Ring Rd Junction (Demo)", 12.9250, 77.5658, "Kanakapura Rd (N-S)", "Outer Ring Rd (E-W)", "LOW"),
                ("JNC-LBG", "Lalbagh South End Circle (Demo)", 12.9365, 77.5802, "RV Road (N-S)", "South End Rd (E-W)", "MEDIUM"),
                ("JNC-BSV", "Basavanagudi Bull Temple Junction (Demo)", 12.9422, 77.5685, "Bull Temple Rd (N-S)", "DVG Rd (E-W)", "LOW"),
                ("JNC-SHN", "Shantinagar Double Rd Junction (Demo)", 12.9562, 77.5935, "KH Double Rd (N-S)", "Langford Rd (E-W)", "MEDIUM"),
                ("JNC-SLK", "Silk Board Flyover Junction (Demo)", 12.9176, 77.6227, "Hosur Rd (N-S)", "Outer Ring Rd (E-W)", "HIGH"),
                ("JNC-HSR", "HSR Agara Flyover Junction (Demo)", 12.9228, 77.6418, "Sarjapur Rd (N-S)", "Outer Ring Rd (E-W)", "MEDIUM"),
                ("JNC-HAL", "HAL Old Airport Rd Junction (Demo)", 12.9598, 77.6490, "Wind Tunnel Rd (N-S)", "Old Airport Rd (E-W)", "LOW"),
                ("JNC-ULS", "Ulsoor Lake Murphy Rd Junction (Demo)", 12.9788, 77.6285, "Kensington Rd (N-S)", "Old Madras Rd (E-W)", "LOW"),
                ("JNC-COR", "Corporation Circle Junction (Demo)", 12.9690, 77.5865, "Nrupathunga Rd (N-S)", "Kasturba Rd (E-W)", "MEDIUM"),
                ("JNC-MKH", "Mekhri Circle Junction (Demo)", 13.0110, 77.5862, "Bellary Rd (N-S)", "CV Raman Rd (E-W)", "HIGH"),
                ("JNC-HBL", "Hebbal Flyover Junction (Demo)", 13.0355, 77.5915, "Bellary Rd (N-S)", "Outer Ring Rd (E-W)", "HIGH"),
                ("JNC-KRP", "KR Puram Tin Factory Junction (Demo)", 12.9958, 77.6615, "Old Madras Rd (N-S)", "Outer Ring Rd (E-W)", "SEVERE"),
                ("JNC-MTH", "Marathahalli Bridge Junction (Demo)", 12.9562, 77.7010, "Outer Ring Rd (N-S)", "HAL Airport Rd (E-W)", "HIGH"),
                ("JNC-BLD", "Bellandur EcoSpace ORR Junction (Demo)", 12.9278, 77.6765, "Outer Ring Rd (N-S)", "Sarjapur Link Rd (E-W)", "MEDIUM"),
                ("JNC-BGT", "Bilekahalli Bannerghatta Junction (Demo)", 12.8995, 77.5998, "Bannerghatta Rd (N-S)", "IIMB Cross Rd (E-W)", "MEDIUM"),
            ]
            cur.executemany(
                """
                INSERT OR IGNORE INTO junctions (code, name, lat, lng, road_axis_ns, road_axis_ew, congestion_level)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                all_junctions,
            )

            # 5. Traffic records (at least two clear congestion scenarios)
            existing_tr = cur.execute("SELECT COUNT(*) FROM traffic_records").fetchone()[0]
            if existing_tr == 0:
                j_ejp = cur.execute("SELECT id FROM junctions WHERE code='JNC-EJP'").fetchone()["id"]
                j_trn = cur.execute("SELECT id FROM junctions WHERE code='JNC-TRN'").fetchone()["id"]
                j_mg = cur.execute("SELECT id FROM junctions WHERE code='JNC-MG'").fetchone()["id"]
                j_krm = cur.execute("SELECT id FROM junctions WHERE code='JNC-KRM'").fetchone()["id"]
                records = [
                    (j_ejp, "Inner Ring Rd - Ejipura (Demo Peak)", 142, 11.5, 86.0, 18, 0.88, "HIGH", 0.94, "RandomForestClassifier", 1),
                    (j_trn, "MG Road - Trinity Circle (Demo Freeflow)", 38, 44.0, 28.0, 14, 0.22, "LOW", 0.96, "RandomForestClassifier", 1),
                    (j_mg, "MG Road - Brigade Rd (Demo Moderate)", 76, 28.5, 54.0, 17, 0.51, "MEDIUM", 0.91, "RandomForestClassifier", 1),
                    (j_krm, "Koramangala 100ft Rd (Demo Clear)", 34, 46.0, 25.0, 15, 0.20, "LOW", 0.95, "RandomForestClassifier", 1),
                ]
                cur.executemany(
                    """
                    INSERT INTO traffic_records (
                        junction_id, segment_name, vehicle_count, avg_speed_kmph, road_occupancy_pct,
                        hour_of_day, historical_congestion_idx, predicted_congestion, confidence_score,
                        prediction_source, is_simulated
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    records,
                )

            # 6. Historical completed journey for analytics & restart persistence demo
            existing_emg = cur.execute("SELECT COUNT(*) FROM emergency_sessions").fetchone()[0]
            if existing_emg == 0:
                amb4 = cur.execute("SELECT id FROM ambulances WHERE vehicle_number='KA-05-AE-0104'").fetchone()["id"]
                hosp3 = cur.execute("SELECT id FROM hospitals WHERE code='HOSP-APO'").fetchone()["id"]
                demo_geojson = json.dumps({
                    "type": "LineString",
                    "coordinates": [
                        [77.5950, 12.9495],
                        [77.6004, 12.9388],
                        [77.5877, 12.9255],
                        [77.5938, 12.9260],
                    ],
                })
                cur.execute(
                    """
                    INSERT INTO emergency_sessions (
                        emergency_code, ambulance_id, hospital_id, emergency_category, clinical_priority,
                        status, corridor_status, origin_lat, origin_lng, selected_route_id, selected_route_name,
                        route_source, route_geojson, distance_meters, estimated_duration_sec, actual_duration_sec,
                        baseline_duration_sec, estimated_time_saved_sec, signal_wait_saved_sec,
                        route_switches_count, junctions_activated_count, started_at, arrived_at, completed_at
                    ) VALUES (?, ?, ?, ?, ?, 'COMPLETED', 'CLOSED', ?, ?, ?, ?, 'LOCAL_FALLBACK', ?, 3650.0, 275.0, 268.0, 505.0, 237.0, 95.0, 0, 2, datetime('now', '-2 hours'), datetime('now', '-115 minutes'), datetime('now', '-115 minutes'))
                    """,
                    (
                        "EMG-DEMO-0001",
                        amb4,
                        hosp3,
                        "CRITICAL_CARDIAC",
                        5,
                        12.9495,
                        77.5950,
                        "demo-route-1",
                        "Bannerghatta - Dairy Circle Corridor (Demo Baseline)",
                        demo_geojson,
                    ),
                )

            conn.commit()
        finally:
            conn.close()
