import os
import threading
import time
from flask import Flask, jsonify, redirect, render_template, session, url_for
from flask_socketio import SocketIO, join_room
from werkzeug.middleware.proxy_fix import ProxyFix

from config import Config
from database.seed import seed_database
from routes import (
    ambulance_bp,
    analytics_bp,
    auth_bp,
    emergency_bp,
    hospital_bp,
    traffic_bp,
)
from routes.auth import login_required, roles_required
from services.corridor_engine import CorridorEngine
from services.notification_service import NotificationService


def create_app(test_config: dict | None = None, start_background_sim: bool = True):
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
    app.config.from_object(Config)
    if test_config:
        app.config.update(test_config)

    db_path = app.config["DATABASE_PATH"]
    seed_database(db_path)

    socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")
    notifier = NotificationService(socketio=socketio, db_path=db_path)
    corridor_engine = CorridorEngine(notifier=notifier, db_path=db_path)

    app.extensions["socketio"] = socketio
    app.extensions["corridor_engine"] = corridor_engine
    app.extensions["auto_sim_ambulances"] = set()

    # Register blueprints
    app.register_blueprint(auth_bp)
    app.register_blueprint(ambulance_bp)
    app.register_blueprint(emergency_bp)
    app.register_blueprint(hospital_bp)
    app.register_blueprint(traffic_bp)
    app.register_blueprint(analytics_bp)

    @app.context_processor
    def inject_globals():
        return {
            "current_user": session.get("user"),
            "map_center": app.config["DEFAULT_MAP_CENTER"],
            "map_zoom": app.config["DEFAULT_MAP_ZOOM"],
        }

    # --- UI Page Routes ---
    @app.route("/")
    def index():
        if "user" not in session:
            return redirect(url_for("auth.login"))
        return render_template("overview.html", active_page="overview")

    @app.route("/control-room")
    @login_required
    def control_room():
        return render_template("control_room.html", active_page="control_room")

    @app.route("/ambulance")
    @login_required
    def ambulance_page():
        return render_template("ambulance.html", active_page="ambulance")

    @app.route("/corridors")
    @login_required
    def corridors_page():
        return render_template("corridors.html", active_page="corridors")

    @app.route("/junctions")
    @login_required
    def junctions_page():
        return render_template("junctions.html", active_page="junctions")

    @app.route("/ai-traffic")
    @login_required
    def ai_traffic_page():
        return render_template("ai_traffic.html", active_page="ai_traffic")

    @app.route("/hospital")
    @login_required
    def hospital_page():
        return render_template("hospital.html", active_page="hospital")

    @app.route("/analytics")
    @login_required
    def analytics_page():
        return render_template("analytics.html", active_page="analytics")

    @app.route("/settings")
    @login_required
    def settings_page():
        return render_template("settings.html", active_page="settings")

    @app.route("/api/health")
    def health():
        return jsonify({"ok": True, "service": "AMBULINK", "simulated_infrastructure": True})

    # --- Socket.IO Room Subscription ---
    @socketio.on("join_dashboard")
    def handle_join(data):
        user = session.get("user") or {}
        role = (data or {}).get("role") or user.get("role")
        if role == "ADMIN":
            join_room("admin")
        if (data or {}).get("hospital_id") or user.get("hospital_id"):
            hid = (data or {}).get("hospital_id") or user.get("hospital_id")
            join_room(f"hospital_{hid}")
        if (data or {}).get("ambulance_id") or user.get("ambulance_id"):
            aid = (data or {}).get("ambulance_id") or user.get("ambulance_id")
            join_room(f"ambulance_{aid}")
        join_room("all_dashboards")

    # --- Background Simulation Ticker for Smooth Live Demo Movement ---
    if start_background_sim and not app.config.get("TESTING"):
        def sim_loop():
            while True:
                time.sleep(Config.SIMULATION_TICK_SEC)
                active_ids = list(app.extensions.get("auto_sim_ambulances", set()))
                for aid in active_ids:
                    try:
                        res = corridor_engine.update_ambulance_position(
                            aid, advance_simulation_step=True, step_vertices=2
                        )
                        emg = res.get("emergency")
                        if not emg or emg.get("status") != "ACTIVE":
                            app.extensions["auto_sim_ambulances"].discard(aid)
                    except Exception:
                        pass

        t = threading.Thread(target=sim_loop, daemon=True)
        t.start()

    return app, socketio


if __name__ == "__main__":
    app, socketio = create_app()
    port = int(os.environ.get("PORT", 5000))
    host = os.environ.get("HOST", "0.0.0.0" if "PORT" in os.environ else "127.0.0.1")
    socketio.run(app, host=host, port=port, debug=False, allow_unsafe_werkzeug=True)
