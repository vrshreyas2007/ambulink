PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    full_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('ADMIN', 'DRIVER', 'JUNCTION_OPERATOR', 'HOSPITAL')),
    ambulance_id INTEGER NULL,
    hospital_id INTEGER NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (ambulance_id) REFERENCES ambulances(id) ON DELETE SET NULL,
    FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS ambulances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle_number TEXT NOT NULL UNIQUE,
    driver_name TEXT NOT NULL,
    phone TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'AVAILABLE' CHECK (status IN ('AVAILABLE', 'ON_EMERGENCY', 'MAINTENANCE', 'OFFLINE')),
    current_lat REAL NULL,
    current_lng REAL NULL,
    speed_kmph REAL NOT NULL DEFAULT 0.0,
    heading REAL NOT NULL DEFAULT 0.0,
    gps_mode TEXT NOT NULL DEFAULT 'SIMULATED' CHECK (gps_mode IN ('LIVE_GPS', 'SIMULATED', 'GPS_LOST')),
    last_updated TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS hospitals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    code TEXT NOT NULL UNIQUE,
    address TEXT NOT NULL,
    lat REAL NULL,
    lng REAL NULL,
    emergency_beds_available INTEGER NOT NULL DEFAULT 10,
    contact_phone TEXT NOT NULL,
    is_demo INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS junctions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    lat REAL NOT NULL,
    lng REAL NOT NULL,
    road_axis_ns TEXT NOT NULL,
    road_axis_ew TEXT NOT NULL,
    signal_state TEXT NOT NULL DEFAULT 'NORMAL' CHECK (
        signal_state IN ('NORMAL', 'STANDBY', 'PREPARING', 'CLEARANCE', 'PRIORITY_GREEN', 'COMPLETED', 'RECOVERING')
    ),
    active_approach_direction TEXT NULL,
    active_emergency_id INTEGER NULL,
    active_ambulance_id INTEGER NULL,
    predicted_eta_seconds REAL NULL,
    phase_changed_at TEXT NOT NULL DEFAULT (datetime('now')),
    min_phase_duration_sec INTEGER NOT NULL DEFAULT 4,
    clearance_duration_sec INTEGER NOT NULL DEFAULT 4,
    recovery_duration_sec INTEGER NOT NULL DEFAULT 5,
    congestion_level TEXT NOT NULL DEFAULT 'LOW' CHECK (congestion_level IN ('LOW', 'MEDIUM', 'HIGH', 'SEVERE')),
    is_simulated INTEGER NOT NULL DEFAULT 1,
    last_updated TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS emergency_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emergency_code TEXT NOT NULL UNIQUE,
    ambulance_id INTEGER NOT NULL,
    hospital_id INTEGER NOT NULL,
    driver_user_id INTEGER NULL,
    emergency_category TEXT NOT NULL,
    clinical_priority INTEGER NOT NULL DEFAULT 3 CHECK (clinical_priority BETWEEN 1 AND 5),
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'ARRIVED', 'COMPLETED', 'CANCELLED')),
    corridor_status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (corridor_status IN ('ACTIVE', 'REROUTE_RECOMMENDED', 'ARRIVED', 'CLOSED', 'CANCELLED')),
    origin_lat REAL NOT NULL,
    origin_lng REAL NOT NULL,
    patient_from_location TEXT NULL,
    patient_pickup_lat REAL NULL,
    patient_pickup_lng REAL NULL,
    hospital_to_location TEXT NULL,
    hospital_dest_lat REAL NULL,
    hospital_dest_lng REAL NULL,
    trip_waypoints_json TEXT NULL,
    leg1_distance_meters REAL NULL,
    leg1_duration_sec REAL NULL,
    leg2_distance_meters REAL NULL,
    leg2_duration_sec REAL NULL,
    selected_route_id TEXT NOT NULL,
    selected_route_name TEXT NOT NULL,
    route_source TEXT NOT NULL DEFAULT 'LOCAL_FALLBACK',
    route_geojson TEXT NOT NULL,
    alternative_routes_json TEXT NOT NULL DEFAULT '[]',
    distance_meters REAL NOT NULL DEFAULT 0.0,
    estimated_duration_sec REAL NOT NULL DEFAULT 0.0,
    actual_duration_sec REAL NULL,
    baseline_duration_sec REAL NOT NULL DEFAULT 0.0,
    estimated_time_saved_sec REAL NOT NULL DEFAULT 0.0,
    signal_wait_saved_sec REAL NOT NULL DEFAULT 0.0,
    route_switches_count INTEGER NOT NULL DEFAULT 0,
    junctions_activated_count INTEGER NOT NULL DEFAULT 0,
    congestion_alert_active INTEGER NOT NULL DEFAULT 0,
    recommended_alt_route_json TEXT NULL,
    progress_index INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    arrived_at TEXT NULL,
    completed_at TEXT NULL,
    cancelled_reason TEXT NULL,
    FOREIGN KEY (ambulance_id) REFERENCES ambulances(id) ON DELETE CASCADE,
    FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE,
    FOREIGN KEY (driver_user_id) REFERENCES users(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS ambulance_locations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emergency_id INTEGER NULL,
    ambulance_id INTEGER NOT NULL,
    lat REAL NOT NULL,
    lng REAL NOT NULL,
    speed_kmph REAL NOT NULL DEFAULT 0.0,
    source TEXT NOT NULL DEFAULT 'SIMULATED' CHECK (source IN ('GPS', 'SIMULATED', 'FALLBACK')),
    recorded_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (emergency_id) REFERENCES emergency_sessions(id) ON DELETE CASCADE,
    FOREIGN KEY (ambulance_id) REFERENCES ambulances(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS corridor_junctions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emergency_id INTEGER NOT NULL,
    junction_id INTEGER NOT NULL,
    sequence_order INTEGER NOT NULL,
    approach_direction TEXT NOT NULL DEFAULT 'N-S',
    distance_along_route_m REAL NOT NULL DEFAULT 0.0,
    remaining_distance_m REAL NOT NULL DEFAULT 0.0,
    predicted_eta_sec REAL NULL,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (
        status IN ('PENDING', 'STANDBY', 'PREPARING', 'CLEARANCE', 'PRIORITY_GREEN', 'PASSED', 'CANCELLED')
    ),
    activated_at TEXT NULL,
    passed_at TEXT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (emergency_id) REFERENCES emergency_sessions(id) ON DELETE CASCADE,
    FOREIGN KEY (junction_id) REFERENCES junctions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS signal_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    junction_id INTEGER NOT NULL,
    emergency_id INTEGER NULL,
    ambulance_id INTEGER NULL,
    previous_state TEXT NOT NULL,
    new_state TEXT NOT NULL,
    approach_direction TEXT NULL,
    reason TEXT NOT NULL,
    authorized_by TEXT NOT NULL DEFAULT 'SYSTEM_CORRIDOR_ENGINE',
    is_conflict_resolved INTEGER NOT NULL DEFAULT 0,
    conflict_details TEXT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (junction_id) REFERENCES junctions(id) ON DELETE CASCADE,
    FOREIGN KEY (emergency_id) REFERENCES emergency_sessions(id) ON DELETE SET NULL,
    FOREIGN KEY (ambulance_id) REFERENCES ambulances(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS traffic_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    junction_id INTEGER NOT NULL,
    segment_name TEXT NOT NULL,
    vehicle_count INTEGER NOT NULL,
    avg_speed_kmph REAL NOT NULL,
    road_occupancy_pct REAL NOT NULL,
    hour_of_day INTEGER NOT NULL CHECK (hour_of_day BETWEEN 0 AND 23),
    historical_congestion_idx REAL NOT NULL,
    predicted_congestion TEXT NOT NULL CHECK (predicted_congestion IN ('LOW', 'MEDIUM', 'HIGH', 'SEVERE')),
    confidence_score REAL NULL,
    prediction_source TEXT NOT NULL DEFAULT 'RandomForestClassifier',
    is_simulated INTEGER NOT NULL DEFAULT 1,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (junction_id) REFERENCES junctions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emergency_id INTEGER NULL,
    target_role TEXT NOT NULL,
    target_hospital_id INTEGER NULL,
    target_ambulance_id INTEGER NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'INFO' CHECK (severity IN ('INFO', 'WARNING', 'CRITICAL', 'SUCCESS')),
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (emergency_id) REFERENCES emergency_sessions(id) ON DELETE CASCADE,
    FOREIGN KEY (target_hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE,
    FOREIGN KEY (target_ambulance_id) REFERENCES ambulances(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_emergency_status ON emergency_sessions(status);
CREATE INDEX IF NOT EXISTS idx_emergency_ambulance ON emergency_sessions(ambulance_id);
CREATE INDEX IF NOT EXISTS idx_corridor_junctions_emg ON corridor_junctions(emergency_id, sequence_order);
CREATE INDEX IF NOT EXISTS idx_locations_emg ON ambulance_locations(emergency_id, recorded_at);
CREATE INDEX IF NOT EXISTS idx_signal_logs_junc ON signal_logs(junction_id, created_at);
CREATE INDEX IF NOT EXISTS idx_traffic_junc ON traffic_records(junction_id, recorded_at);
CREATE INDEX IF NOT EXISTS idx_notifications_role ON notifications(target_role, target_hospital_id, created_at);
