# AMBULINK Architecture Documentation

## 1. High-Level System Architecture

```
+-------------------------------------------------------------------+
|               Browser Dashboards (Bootstrap 5 + Leaflet + Chart)  |
|  Admin Control | Driver Nav | Virtual Junctions | Hospital | AI   |
+----------------------------+--------------------------------------+
                             | HTTP REST + Socket.IO WebSockets
+----------------------------v--------------------------------------+
|                   Flask + Flask-SocketIO Server                   |
|  auth.py | ambulance.py | emergency.py | hospital.py | traffic.py |
+----------------------------+--------------------------------------+
                             |
     +-----------------------+-----------------------+
     v                       v                       v
+---------+          +---------------+       +---------------+
| AI Core |          | Corridor &    |       | Priority &    |
| RF Model|          | Route Engine  |       | Signal FSM    |
+----+----+          +-------+-------+       +-------+-------+
     |                       |                       |
     +-----------------------+-----------------------+
                             v
              +-----------------------------+
              |  SQLite Relational Database |
              |   (10 Tables + Indexes)     |
              +-----------------------------+
```

## 2. Virtual Signal Safety State Machine

Each junction manages its own independent state in `services/signal_controller.py`:

`NORMAL` -> `STANDBY` -> `PREPARING` -> `CLEARANCE` -> `PRIORITY_GREEN` -> `COMPLETED` -> `RECOVERING` -> `NORMAL`

Safety guarantees enforced server-side:
- **Mandatory Clearance Buffer:** Direct transitions into `PRIORITY_GREEN` automatically pass through `CLEARANCE` (simulated all-red clearance) first.
- **Conflict Prevention:** `services/priority_manager.py` checks approach axes (`N-S` vs `E-W`). Same-axis emergencies may safely share a phase; perpendicular approaches are serialized by `(clinical_priority, -predicted_eta_sec, -emergency_id)`.
- **Automatic Recovery:** Once the ambulance passes within `75 m` (or crosses the junction vertex along the corridor), `corridor_junctions` marks the node `PASSED` and restores the virtual signal to `NORMAL`.
- **Audit Logging:** Every state change and conflict decision is recorded in `signal_logs`.

## 3. Database Schema (10 Core Tables)

1. `users` – Salted password hashes and role bindings (`ADMIN`, `DRIVER`, `JUNCTION_OPERATOR`, `HOSPITAL`).
2. `ambulances` – Registered vehicles, live coordinates, speed, heading, and GPS mode (`LIVE_GPS`, `SIMULATED`, `GPS_LOST`).
3. `hospitals` – Receiving facilities with coordinates and demo ER bed counts.
4. `junctions` – Virtual signal nodes with road axes, signal state, owner emergency, ETA, and congestion level.
5. `emergency_sessions` – Active and historical corridor runs, selected GeoJSON route, baseline vs actual metrics.
6. `ambulance_locations` – Breadcrumb telemetry trail (`GPS`, `SIMULATED`, `FALLBACK`).
7. `corridor_junctions` – Ordered junctions mapped to each emergency session with live ETA and passage timestamps.
8. `signal_logs` – Immutable transition and multi-ambulance conflict resolution log.
9. `traffic_records` – Sensor/simulated feature vectors and ML congestion classification history.
10. `notifications` – Persistent role-targeted alerts mirrored over Socket.IO.
