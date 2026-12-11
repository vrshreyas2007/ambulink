import os

BASE_DIR = os.path.abspath(os.path.dirname(__file__))


class Config:
    SECRET_KEY = os.environ.get("AMBULINK_SECRET_KEY", "ambulink-dev-secret-key-change-in-prod")
    DATABASE_PATH = os.environ.get(
        "AMBULINK_DB_PATH", os.path.join(BASE_DIR, "database", "ambulink.db")
    )
    AI_MODEL_PATH = os.environ.get(
        "AMBULINK_AI_MODEL_PATH", os.path.join(BASE_DIR, "ai", "congestion_model.joblib")
    )

    # Routing configuration (OSRM public demo server with deterministic local fallback)
    OSRM_BASE_URL = os.environ.get("AMBULINK_OSRM_URL", "https://router.project-osrm.org")
    OSRM_TIMEOUT_SEC = float(os.environ.get("AMBULINK_OSRM_TIMEOUT", "4.0"))
    FORCE_ROUTING_FALLBACK = os.environ.get("AMBULINK_FORCE_ROUTING_FALLBACK", "0") == "1"

    # Weighted route optimization constants (lower score is better)
    ROUTE_WEIGHT_TIME = 0.50
    ROUTE_WEIGHT_CONGESTION = 0.30
    ROUTE_WEIGHT_SIGNAL_DELAY = 0.20

    # Bengaluru demonstration map center (covers Banashankari, Jayanagar, Koramangala, MG Rd, Indiranagar)
    DEFAULT_MAP_CENTER = [12.9490, 77.6060]
    DEFAULT_MAP_ZOOM = 12

    # Predictive emergency corridor ETA thresholds (seconds)
    ETA_STANDBY_THRESHOLD_SEC = 180
    ETA_PREPARING_THRESHOLD_SEC = 90
    ETA_CLEARANCE_THRESHOLD_SEC = 35
    ETA_PRIORITY_GREEN_THRESHOLD_SEC = 20

    # Virtual signal safety timing parameters (seconds)
    MIN_PHASE_DURATION_SEC = 4
    CLEARANCE_PHASE_SEC = 4
    RECOVERY_PHASE_SEC = 5

    # Distance thresholds (meters)
    JUNCTION_ROUTE_MATCH_RADIUS_M = 450
    JUNCTION_PASSED_THRESHOLD_M = 75
    HOSPITAL_ARRIVAL_THRESHOLD_M = 140

    # Simulation parameters
    DEFAULT_AMBULANCE_SPEED_KMPH = 48.0
    SIMULATION_TICK_SEC = 2.0
    BASELINE_AMBULANCE_SPEED_KMPH = 26.0  # Unassisted congested city speed for baseline comparison

    # Clinical urgency priority ranks (higher = more urgent)
    EMERGENCY_PRIORITIES = {
        "CRITICAL_CARDIAC": 5,
        "STROKE": 5,
        "TRAUMA": 4,
        "MATERNITY": 4,
        "RESPIRATORY": 3,
        "URGENT_TRANSFER": 2,
    }
