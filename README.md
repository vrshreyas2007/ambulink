# AMBULINK – AI-Powered Intelligent Ambulance Emergency Corridor Management System

AMBULINK is an end-to-end smart-city emergency corridor demonstration platform built with **Flask**, **Flask-SocketIO**, **SQLite**, **Leaflet.js / OpenStreetMap**, and **Scikit-learn**.

> **Important Simulation Notice:** All traffic signals, emergency lanes, patient records, hospitals, and Bengaluru junctions in this application operate on **virtual demonstration infrastructure**. AMBULINK does **not** interface with or control real-world municipal traffic hardware.

---

## Features Implemented

1. **Four Role-Based Dashboards (with Authentication & RBAC)**
   - **Admin / Traffic Control Authority** (`/control-room`): Citywide live map, fleet & hospital status, multi-ambulance priority queue, conflict resolution logs, and safety-checked emergency cancellation override.
   - **Ambulance Driver** (`/ambulance`): GPS / Simulated Movement mode, GPS-loss fallback, hospital & clinical category selection, candidate route scoring, live journey timer, virtual emergency lane banner, dynamic congestion reroute confirmation, and stop/complete controls.
   - **Traffic Junction Dashboard** (`/junctions`): 10 Bengaluru demonstration junctions with independent virtual signal state machines (`NORMAL -> STANDBY -> PREPARING -> CLEARANCE -> PRIORITY_GREEN -> COMPLETED -> RECOVERING -> NORMAL`), 3-bulb signal indicators, conflict protection, and congestion simulation controls.
   - **Hospital Dashboard** (`/hospital`): Live Socket.IO incoming ambulance alerts, ETA updates, corridor details, and one-click arrival confirmation.

2. **AI Traffic Congestion Detection & Route Optimization**
   - `ai/congestion_detector.py` trains and persists a Scikit-learn `RandomForestClassifier` (`ai/congestion_model.joblib`) using vehicle count, average speed, road occupancy, hour of day, and historical congestion index.
   - Outputs `LOW`, `MEDIUM`, `HIGH`, or `SEVERE` with real class probabilities/confidence scores, and explicitly reports `rule_based_fallback` whenever fallback mode is active.
   - `ai/route_optimizer.py` ranks routes using:
     `Route Score = 0.50 * Normalized Travel Time + 0.30 * Normalized Congestion + 0.20 * Normalized Signal Delay`.

3. **Routing with Deterministic Bengaluru Fallback**
   - Queries OSRM (`router.project-osrm.org`) for primary and alternative routes, and automatically falls back to a deterministic Bengaluru road-corridor Dijkstra graph if OSRM is unreachable or returns insufficient alternatives.

---

## Quick Setup & Startup (Windows / VS Code / Cursor)

1. **Open the project folder** (`AMBULINK`) in VS Code or Cursor.
2. **Create/activate the virtual environment and install dependencies** (already pre-configured in `.venv` if you used the automated setup):
   ```powershell
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
3. **Run the application**:
   ```powershell
   .\.venv\Scripts\python.exe app.py
   ```
4. **Open in your browser**:
   Navigate to `http://127.0.0.1:5000`

---

## Demo Accounts

| Role | Username | Password | Dashboard |
|---|---|---|---|
| Admin / Traffic Authority | `admin` | `admin123` | `/control-room` |
| Ambulance Driver 1 (`AMB-BLR-101`) | `driver1` | `driver123` | `/ambulance` |
| Ambulance Driver 2 (`AMB-BLR-102`) | `driver2` | `driver123` | `/ambulance` |
| Ambulance Driver 3 (`AMB-BLR-103`) | `driver3` | `driver123` | `/ambulance` |
| Junction Operator | `junction_op` | `junction123` | `/junctions` |
| Hospital 1 (`Manipal Demo`) | `hospital1` | `hospital123` | `/hospital` |
| Hospital 2 (`St. John's Demo`) | `hospital2` | `hospital123` | `/hospital` |

*(You can also click the quick demo buttons on `/login` or register a new Driver/Hospital at `/register`.)*

---

## Sample Demonstration Walkthrough

1. Sign in as **Driver 1** (`driver1` / `driver123`).
2. Select **Manipal Demo Hospital (Old Airport Rd)** and **CRITICAL_CARDIAC**, then click **Calculate Candidate Routes**.
3. Keep **Auto-simulate ambulance movement** checked and click **Start Emergency Corridor**.
4. Watch the virtual emergency lane activate, junction ETAs count down, and virtual junctions progress safely through `STANDBY -> PREPARING -> CLEARANCE -> PRIORITY_GREEN -> NORMAL` as the ambulance advances.
5. Open **Junction Management** (`/junctions`) in another tab and click `SEVERE` on an upcoming junction to trigger a live congestion reroute recommendation, then confirm the switch on the driver screen.
6. Open **Hospital Notifications** (`/hospital`) to see live Socket.IO notifications and confirm arrival, then inspect the generated report under **Analytics** (`/analytics`).

---

## Running Automated Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

---

## Future Online Deployment Guide

1. Set a strong secret key and production database/WSGI configuration:
   - `AMBULINK_SECRET_KEY=<random-64-char-secret>`
   - Replace SQLite with PostgreSQL or persist `database/ambulink.db` on a mounted volume.
2. Run behind a production Socket.IO-capable server (e.g., `gunicorn -k gthread -w 1 --threads 8 app:app` or `eventlet`/`gevent`) behind Nginx/Caddy with HTTPS/WSS enabled.
3. For browser geolocation in production, serve over HTTPS (required by browser `navigator.geolocation`).
