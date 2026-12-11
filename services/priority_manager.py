from typing import Any, Optional

from database.db import execute_db, query_all, query_one
from services.notification_service import NotificationService


class PriorityManager:
    """
    Centralized multi-ambulance priority and conflict resolution engine.
    Evaluates clinical urgency, ETA, and approach direction compatibility so
    conflicting green phases can never activate simultaneously at a junction.
    """

    def __init__(self, notifier: Optional[NotificationService] = None, db_path: Optional[str] = None):
        self.notifier = notifier or NotificationService(db_path=db_path)
        self.db_path = db_path

    def evaluate_junction_access(
        self,
        junction_id: int,
        requesting_emergency_id: int,
        requesting_approach_direction: str,
        requesting_eta_sec: float,
    ) -> dict[str, Any]:
        """
        Determine whether `requesting_emergency_id` may take or share control of `junction_id`.
        Returns decision dict: {granted, shared_phase, reason, conflict_detected, preempted_emergency_id}.
        """
        junction = query_one("SELECT * FROM junctions WHERE id = ?", (junction_id,), db_path=self.db_path)
        if not junction:
            return {"granted": False, "shared_phase": False, "reason": "Junction not found", "conflict_detected": False}

        req_emg = query_one(
            """
            SELECT e.*, a.vehicle_number
            FROM emergency_sessions e
            JOIN ambulances a ON a.id = e.ambulance_id
            WHERE e.id = ?
            """,
            (requesting_emergency_id,),
            db_path=self.db_path,
        )
        if not req_emg or req_emg["status"] != "ACTIVE":
            return {"granted": False, "shared_phase": False, "reason": "Emergency not active", "conflict_detected": False}

        owner_id = junction["active_emergency_id"]
        owner_state = junction["signal_state"]

        # Unowned or recovering/completed junction -> safe to allocate
        if owner_id is None or owner_id == requesting_emergency_id or owner_state in ("NORMAL", "COMPLETED"):
            return {
                "granted": True,
                "shared_phase": False,
                "reason": "Junction available for emergency corridor assignment.",
                "conflict_detected": False,
                "preempted_emergency_id": None,
            }

        owner_emg = query_one(
            """
            SELECT e.*, a.vehicle_number
            FROM emergency_sessions e
            JOIN ambulances a ON a.id = e.ambulance_id
            WHERE e.id = ?
            """,
            (owner_id,),
            db_path=self.db_path,
        )
        if not owner_emg or owner_emg["status"] != "ACTIVE":
            return {
                "granted": True,
                "shared_phase": False,
                "reason": "Previous owning emergency is no longer active.",
                "conflict_detected": False,
                "preempted_emergency_id": None,
            }

        # Check if both ambulances share the exact same signal phase axis (e.g., both N-S)
        owner_axis = junction["active_approach_direction"]
        if owner_axis == requesting_approach_direction:
            decision_msg = (
                f"Shared {requesting_approach_direction} phase approved at {junction['code']} for "
                f"{req_emg['vehicle_number']} ({req_emg['emergency_code']}) alongside "
                f"{owner_emg['vehicle_number']} ({owner_emg['emergency_code']})."
            )
            self._log_priority_decision(
                junction_id=junction_id,
                emergency_id=requesting_emergency_id,
                ambulance_id=req_emg["ambulance_id"],
                previous_state=owner_state,
                new_state=owner_state,
                approach_direction=requesting_approach_direction,
                reason=decision_msg,
                conflict_details=f"SHARED_PHASE:{owner_emg['emergency_code']}+{req_emg['emergency_code']}",
            )
            return {
                "granted": True,
                "shared_phase": True,
                "reason": decision_msg,
                "conflict_detected": False,
                "preempted_emergency_id": None,
            }

        # Conflicting approach axes (N-S vs E-W): compare priority rank
        owner_cj = query_one(
            "SELECT predicted_eta_sec FROM corridor_junctions WHERE emergency_id = ? AND junction_id = ?",
            (owner_id, junction_id),
            db_path=self.db_path,
        )
        owner_eta = owner_cj["predicted_eta_sec"] if owner_cj and owner_cj["predicted_eta_sec"] is not None else 999.0

        req_rank = (int(req_emg["clinical_priority"]), -float(requesting_eta_sec), -int(requesting_emergency_id))
        owner_rank = (int(owner_emg["clinical_priority"]), -float(owner_eta), -int(owner_id))

        # Safety rule: Never preempt if owner is already in CLEARANCE or PRIORITY_GREEN and closer than 25s
        owner_locked_in = owner_state in ("CLEARANCE", "PRIORITY_GREEN") and owner_eta <= 25.0

        if req_rank > owner_rank and not owner_locked_in:
            decision_msg = (
                f"Priority override at {junction['code']}: {req_emg['vehicle_number']} "
                f"(P{req_emg['clinical_priority']}, ETA {round(requesting_eta_sec)}s, {requesting_approach_direction}) "
                f"supersedes {owner_emg['vehicle_number']} (P{owner_emg['clinical_priority']}, ETA {round(owner_eta)}s, {owner_axis})."
            )
            self._log_priority_decision(
                junction_id=junction_id,
                emergency_id=requesting_emergency_id,
                ambulance_id=req_emg["ambulance_id"],
                previous_state=owner_state,
                new_state="CLEARANCE",
                approach_direction=requesting_approach_direction,
                reason=decision_msg,
                conflict_details=f"CONFLICT_PREEMPT:{req_emg['emergency_code']}>{owner_emg['emergency_code']}",
            )
            self.notifier.create_and_send(
                emergency_id=requesting_emergency_id,
                target_role="ADMIN",
                title=f"Conflict Resolved at {junction['code']}",
                message=decision_msg,
                event_type="PRIORITY_CONFLICT_RESOLVED",
                severity="WARNING",
                payload={"junction_id": junction_id, "winner": req_emg["emergency_code"], "held": owner_emg["emergency_code"]},
            )
            return {
                "granted": True,
                "shared_phase": False,
                "reason": decision_msg,
                "conflict_detected": True,
                "preempted_emergency_id": owner_id,
            }

        # Requesting ambulance must wait in queue to avoid conflicting green signals
        hold_msg = (
            f"Conflict prevented at {junction['code']}: Holding {req_emg['vehicle_number']} "
            f"({requesting_approach_direction}, P{req_emg['clinical_priority']}) while "
            f"{owner_emg['vehicle_number']} ({owner_axis}, P{owner_emg['clinical_priority']}, state={owner_state}) clears."
        )
        self._log_priority_decision(
            junction_id=junction_id,
            emergency_id=requesting_emergency_id,
            ambulance_id=req_emg["ambulance_id"],
            previous_state=owner_state,
            new_state=owner_state,
            approach_direction=requesting_approach_direction,
            reason=hold_msg,
            conflict_details=f"CONFLICT_HELD:{req_emg['emergency_code']}@{owner_emg['emergency_code']}",
        )
        self.notifier.create_and_send(
            emergency_id=requesting_emergency_id,
            target_role="ADMIN",
            title=f"Priority Queue Hold at {junction['code']}",
            message=hold_msg,
            event_type="PRIORITY_CONFLICT_HELD",
            severity="WARNING",
            target_ambulance_id=req_emg["ambulance_id"],
            payload={"junction_id": junction_id, "owner": owner_emg["emergency_code"], "held": req_emg["emergency_code"]},
        )
        return {
            "granted": False,
            "shared_phase": False,
            "reason": hold_msg,
            "conflict_detected": True,
            "preempted_emergency_id": None,
        }

    def get_priority_queue(self) -> list[dict[str, Any]]:
        """Return ordered centralized priority queue of all active emergencies and their next contested junctions."""
        active = query_all(
            """
            SELECT e.id, e.emergency_code, e.emergency_category, e.clinical_priority,
                   e.corridor_status, e.estimated_duration_sec, e.started_at,
                   a.vehicle_number, a.driver_name, h.name AS hospital_name
            FROM emergency_sessions e
            JOIN ambulances a ON a.id = e.ambulance_id
            JOIN hospitals h ON h.id = e.hospital_id
            WHERE e.status = 'ACTIVE'
            ORDER BY e.clinical_priority DESC, e.estimated_duration_sec ASC, e.id ASC
            """,
            db_path=self.db_path,
        )
        for rank, row in enumerate(active, start=1):
            row["queue_rank"] = rank
            next_jnc = query_one(
                """
                SELECT cj.*, j.code, j.name, j.signal_state
                FROM corridor_junctions cj
                JOIN junctions j ON j.id = cj.junction_id
                WHERE cj.emergency_id = ? AND cj.status NOT IN ('PASSED', 'CANCELLED')
                ORDER BY cj.sequence_order ASC
                LIMIT 1
                """,
                (row["id"],),
                db_path=self.db_path,
            )
            row["next_junction"] = next_jnc
        return active

    def _log_priority_decision(
        self,
        *,
        junction_id: int,
        emergency_id: int,
        ambulance_id: int,
        previous_state: str,
        new_state: str,
        approach_direction: str,
        reason: str,
        conflict_details: str,
    ) -> None:
        execute_db(
            """
            INSERT INTO signal_logs (
                junction_id, emergency_id, ambulance_id, previous_state, new_state,
                approach_direction, reason, authorized_by, is_conflict_resolved, conflict_details
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PRIORITY_MANAGER', 1, ?)
            """,
            (
                junction_id,
                emergency_id,
                ambulance_id,
                previous_state,
                new_state,
                approach_direction,
                reason,
                conflict_details,
            ),
            db_path=self.db_path,
        )
