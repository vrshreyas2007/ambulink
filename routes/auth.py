from functools import wraps
from flask import Blueprint, current_app, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from database.db import execute_db, query_all, query_one

auth_bp = Blueprint("auth", __name__)


def get_db_path():
    return current_app.config.get("DATABASE_PATH")


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if "user" not in session:
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Authentication required"}), 401
            return redirect(url_for("auth.login"))
        return fn(*args, **kwargs)

    return wrapper


def roles_required(*allowed_roles: str):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = session.get("user")
            if not user:
                if request.path.startswith("/api/"):
                    return jsonify({"ok": False, "error": "Authentication required"}), 401
                return redirect(url_for("auth.login"))
            if user["role"] not in allowed_roles:
                if request.path.startswith("/api/"):
                    return jsonify(
                        {
                            "ok": False,
                            "error": f"Forbidden: requires role in {', '.join(allowed_roles)}.",
                        }
                    ), 403
                return render_template(
                    "access_denied.html",
                    user=user,
                    required_roles=allowed_roles,
                ), 403
            return fn(*args, **kwargs)

        return wrapper

    return decorator


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if "user" in session:
            return redirect(url_for("index"))
        return render_template("login.html")

    data = request.get_json(silent=True) if request.is_json else request.form
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    if not username or not password:
        if request.is_json:
            return jsonify({"ok": False, "error": "Username and password are required."}), 400
        return render_template("login.html", error="Username and password are required.")

    user = query_one("SELECT * FROM users WHERE username = ? AND is_active = 1", (username,), db_path=get_db_path())
    if not user or not check_password_hash(user["password_hash"], password):
        if request.is_json:
            return jsonify({"ok": False, "error": "Invalid username or password."}), 401
        return render_template("login.html", error="Invalid username or password.")

    session["user"] = {
        "id": user["id"],
        "username": user["username"],
        "full_name": user["full_name"],
        "role": user["role"],
        "ambulance_id": user["ambulance_id"],
        "hospital_id": user["hospital_id"],
    }

    role_redirect = {
        "ADMIN": "/control-room",
        "DRIVER": "/ambulance",
        "JUNCTION_OPERATOR": "/junctions",
        "HOSPITAL": "/hospital",
    }.get(user["role"], "/")

    if request.is_json:
        return jsonify({"ok": True, "user": session["user"], "redirect": role_redirect})
    return redirect(role_redirect)


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    db_path = get_db_path()
    if request.method == "GET":
        hospitals = query_all("SELECT id, name, code FROM hospitals ORDER BY name", db_path=db_path)
        ambulances = query_all("SELECT id, vehicle_number, driver_name FROM ambulances ORDER BY vehicle_number", db_path=db_path)
        return render_template("register.html", hospitals=hospitals, ambulances=ambulances)

    data = request.get_json(silent=True) if request.is_json else request.form
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    full_name = (data.get("full_name") or "").strip()
    role = (data.get("role") or "DRIVER").strip().upper()

    if role not in ("DRIVER", "HOSPITAL"):
        return jsonify({"ok": False, "error": "Public registration supports DRIVER or HOSPITAL roles only."}), 400
    if not username or len(password) < 6 or not full_name:
        msg = "Username, full name, and password (min 6 chars) are required."
        if request.is_json:
            return jsonify({"ok": False, "error": msg}), 400
        return render_template("register.html", error=msg)

    existing = query_one("SELECT id FROM users WHERE username = ?", (username,), db_path=db_path)
    if existing:
        msg = "Username already exists."
        if request.is_json:
            return jsonify({"ok": False, "error": msg}), 409
        return render_template("register.html", error=msg)

    ambulance_id = None
    hospital_id = None

    if role == "DRIVER":
        vehicle_number = (data.get("vehicle_number") or "").strip().upper()
        phone = (data.get("phone") or "+91-98450-00000").strip()
        if vehicle_number:
            amb = query_one("SELECT id FROM ambulances WHERE vehicle_number = ?", (vehicle_number,), db_path=db_path)
            if amb:
                ambulance_id = amb["id"]
            else:
                ambulance_id = execute_db(
                    """
                    INSERT INTO ambulances (vehicle_number, driver_name, phone, status, current_lat, current_lng, gps_mode)
                    VALUES (?, ?, ?, 'AVAILABLE', 12.9716, 77.5946, 'SIMULATED')
                    """,
                    (vehicle_number, full_name, phone),
                    db_path=db_path,
                )
        elif data.get("ambulance_id"):
            ambulance_id = int(data.get("ambulance_id"))
    elif role == "HOSPITAL":
        hosp_name = (data.get("hospital_name") or "").strip()
        hosp_code = (data.get("hospital_code") or "").strip().upper()
        if hosp_name and hosp_code:
            lat = float(data.get("lat") or 12.9500)
            lng = float(data.get("lng") or 77.6100)
            address = (data.get("address") or "Bengaluru (Demo Registration)").strip()
            hospital_id = execute_db(
                """
                INSERT INTO hospitals (name, code, address, lat, lng, emergency_beds_available, contact_phone, is_demo)
                VALUES (?, ?, ?, ?, ?, 10, '+91-80-2000-0000', 1)
                """,
                (hosp_name, hosp_code, address, lat, lng),
                db_path=db_path,
            )
        elif data.get("hospital_id"):
            hospital_id = int(data.get("hospital_id"))

    execute_db(
        """
        INSERT INTO users (username, password_hash, full_name, role, ambulance_id, hospital_id)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (username, generate_password_hash(password), full_name, role, ambulance_id, hospital_id),
        db_path=db_path,
    )

    if request.is_json:
        return jsonify({"ok": True, "message": "Account registered successfully."}), 201
    return redirect(url_for("auth.login"))


@auth_bp.route("/logout", methods=["GET", "POST"])
def logout():
    session.pop("user", None)
    if request.is_json:
        return jsonify({"ok": True})
    return redirect(url_for("auth.login"))


@auth_bp.route("/api/auth/me", methods=["GET"])
@login_required
def auth_me():
    return jsonify({"ok": True, "user": session["user"]})
