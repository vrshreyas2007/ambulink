from routes.ambulance import ambulance_bp
from routes.analytics import analytics_bp
from routes.auth import auth_bp
from routes.emergency import emergency_bp
from routes.hospital import hospital_bp
from routes.traffic import traffic_bp

__all__ = [
    "ambulance_bp",
    "analytics_bp",
    "auth_bp",
    "emergency_bp",
    "hospital_bp",
    "traffic_bp",
]
