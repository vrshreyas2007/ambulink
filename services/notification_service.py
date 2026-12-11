import json
from typing import Any, Optional

from database.db import execute_db, query_all


class NotificationService:
    """Persists notifications in SQLite and broadcasts real-time events via Flask-SocketIO."""

    def __init__(self, socketio=None, db_path: Optional[str] = None):
        self.socketio = socketio
        self.db_path = db_path

    def attach_socketio(self, socketio) -> None:
        self.socketio = socketio

    def emit(self, event: str, data: dict[str, Any], room: Optional[str] = None) -> None:
        if self.socketio is None:
            return
        try:
            if room:
                self.socketio.emit(event, data, to=room)
            else:
                self.socketio.emit(event, data)
        except Exception:
            # Never crash core emergency workflows due to socket transport errors
            pass

    def create_and_send(
        self,
        *,
        emergency_id: Optional[int],
        target_role: str,
        title: str,
        message: str,
        event_type: str,
        severity: str = "INFO",
        target_hospital_id: Optional[int] = None,
        target_ambulance_id: Optional[int] = None,
        payload: Optional[dict[str, Any]] = None,
    ) -> int:
        payload_dict = payload or {}
        notif_id = execute_db(
            """
            INSERT INTO notifications (
                emergency_id, target_role, target_hospital_id, target_ambulance_id,
                title, message, severity, event_type, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                emergency_id,
                target_role,
                target_hospital_id,
                target_ambulance_id,
                title,
                message,
                severity,
                event_type,
                json.dumps(payload_dict),
            ),
            db_path=self.db_path,
        )

        event_data = {
            "id": notif_id,
            "emergency_id": emergency_id,
            "target_role": target_role,
            "target_hospital_id": target_hospital_id,
            "target_ambulance_id": target_ambulance_id,
            "title": title,
            "message": message,
            "severity": severity,
            "event_type": event_type,
            "payload": payload_dict,
        }

        self.emit("notification", event_data)
        if target_hospital_id:
            self.emit("hospital_notification", event_data, room=f"hospital_{target_hospital_id}")
        if target_ambulance_id:
            self.emit("ambulance_notification", event_data, room=f"ambulance_{target_ambulance_id}")
        if target_role == "ADMIN":
            self.emit("admin_notification", event_data, room="admin")

        return notif_id

    def get_notifications(
        self,
        *,
        role: Optional[str] = None,
        hospital_id: Optional[int] = None,
        ambulance_id: Optional[int] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if role and role != "ADMIN":
            clauses.append("(target_role = ? OR target_role = 'ALL')")
            params.append(role)
        if hospital_id is not None:
            clauses.append("(target_hospital_id = ? OR target_hospital_id IS NULL)")
            params.append(hospital_id)
        if ambulance_id is not None:
            clauses.append("(target_ambulance_id = ? OR target_ambulance_id IS NULL)")
            params.append(ambulance_id)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        return query_all(
            f"SELECT * FROM notifications {where_sql} ORDER BY id DESC LIMIT ?",
            tuple(params),
            db_path=self.db_path,
        )
