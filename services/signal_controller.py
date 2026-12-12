from datetime import datetime, timezone
from typing import Any, Optional

from database.db import execute_db, query_all, query_one
from services.notification_service import NotificationService

VALID_TRANSITIONS: dict[str, set[str]] = {
    "NORMAL": {"STANDBY", "PREPARING", "CLEARANCE"},
    "STANDBY": {"PREPARING", "CLEARANCE", "NORMAL"},
    "PREPARING": {"CLEARANCE", "NORMAL", "STANDBY"},
    "CLEARANCE": {"PRIORITY_GREEN", "RECOVERING", "NORMAL"},
    "PRIORITY_GREEN": {"COMPLETED", "RECOVERING", "CLEARANCE"},
    "COMPLETED": {"RECOVERING", "NORMAL"},
    "RECOVERING": {"NORMAL", "STANDBY", "PREPARING"},
}


class SignalController:
    """
    Simulated Virtual Traffic Junction Signal State Machine.
    NOTE: Strictly simulated virtual infrastructure; never controls municipal hardware.
    Enforces safe clearance phases, conflict checks, and normal-cycle recovery.
    """

    def __init__(self, notifier: Optional[NotificationService] = None, db_path: Optional[str] = None):
        self.notifier = notifier or NotificationService(db_path=db_path)
        self.db_path = db_path

    def transition_state(
        self,
        junction_id: int,
        target_state: str,
        *,
        emergency_id: Optional[int] = None,
        ambulance_id: Optional[int] = None,
        approach_direction: Optional[str] = None,
        predicted_eta_seconds: Optional[float] = None,
        reason: str = "Automated corridor progression",
        authorized_by: str = "CORRIDOR_ENGINE",
        bypass_min_duration: bool = False,
    ) -> dict[str, Any]:
        junction = query_one("SELECT * FROM junctions WHERE id = ?", (junction_id,), db_path=self.db_path)
        if not junction:
            return {"ok": False, "error": "Junction not found"}

        current_state = junction["signal_state"]

        # Safety check 4 (conflict check first, even if target_state == current_state):
        # prevent conflicting green/clearance approach if an active emergency holds perpendicular axis
        if (
            target_state in ("PREPARING", "CLEARANCE", "PRIORITY_GREEN")
            and junction["active_emergency_id"] is not None
            and (emergency_id is None or junction["active_emergency_id"] != emergency_id)
            and approach_direction is not None
            and junction["active_approach_direction"] is not None
            and junction["active_approach_direction"] != approach_direction
            and current_state in ("CLEARANCE", "PRIORITY_GREEN")
        ):
            return {
                "ok": False,
                "error": f"Conflict blocked at {junction['code']}: active emergency holds {junction['active_approach_direction']}.",
            }

        if current_state == target_state:
            # Update ETA/metadata without redundant transition log
            execute_db(
                """
                UPDATE junctions
                SET predicted_eta_seconds = COALESCE(?, predicted_eta_seconds),
                    last_updated = datetime('now')
                WHERE id = ?
                """,
                (predicted_eta_seconds, junction_id),
                db_path=self.db_path,
            )
            return {"ok": True, "state": target_state, "unchanged": True}

        # Safety check 1: never jump directly from NORMAL/STANDBY/PREPARING to PRIORITY_GREEN without CLEARANCE
        if target_state == "PRIORITY_GREEN" and current_state != "CLEARANCE":
            # Force intermediate CLEARANCE safety phase first
            step1 = self.transition_state(
                junction_id,
                "CLEARANCE",
                emergency_id=emergency_id,
                ambulance_id=ambulance_id,
                approach_direction=approach_direction,
                predicted_eta_seconds=predicted_eta_seconds,
                reason=f"Safety all-red clearance enforced before PRIORITY_GREEN ({reason})",
                authorized_by=authorized_by,
                bypass_min_duration=True,
            )
            if not step1.get("ok"):
                return step1
            current_state = "CLEARANCE"

        # Safety check 2: verify valid FSM transition
        allowed = VALID_TRANSITIONS.get(current_state, set())
        if target_state not in allowed:
            return {
                "ok": False,
                "error": f"Unsafe transition {current_state} -> {target_state} blocked at {junction['code']}.",
            }

        # Safety check 3: enforce minimum phase duration on active green/clearance unless emergency cancelled/bypassed
        if not bypass_min_duration and current_state in ("CLEARANCE", "PRIORITY_GREEN"):
            elapsed = self._seconds_since(junction["phase_changed_at"])
            min_dur = float(junction["clearance_duration_sec"] if current_state == "CLEARANCE" else junction["min_phase_duration_sec"])
            # Allow completing when ambulance actually passed, otherwise enforce min phase duration
            if target_state not in ("COMPLETED", "RECOVERING") and elapsed < min_dur:
                return {
                    "ok": False,
                    "deferred": True,
                    "error": f"Minimum {current_state} phase duration ({min_dur}s) not yet elapsed ({elapsed:.1f}s).",
                }

        new_emg_id = None if target_state == "NORMAL" else (emergency_id if emergency_id is not None else junction["active_emergency_id"])
        new_amb_id = None if target_state == "NORMAL" else (ambulance_id if ambulance_id is not None else junction["active_ambulance_id"])
        new_dir = None if target_state == "NORMAL" else (approach_direction or junction["active_approach_direction"])
        new_eta = None if target_state in ("NORMAL", "COMPLETED", "RECOVERING") else predicted_eta_seconds

        execute_db(
            """
            UPDATE junctions
            SET signal_state = ?,
                active_emergency_id = ?,
                active_ambulance_id = ?,
                active_approach_direction = ?,
                predicted_eta_seconds = ?,
                phase_changed_at = datetime('now'),
                last_updated = datetime('now')
            WHERE id = ?
            """,
            (target_state, new_emg_id, new_amb_id, new_dir, new_eta, junction_id),
            db_path=self.db_path,
        )

        execute_db(
            """
            INSERT INTO signal_logs (
                junction_id, emergency_id, ambulance_id, previous_state, new_state,
                approach_direction, reason, authorized_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                junction_id,
                emergency_id,
                ambulance_id,
                current_state,
                target_state,
                new_dir,
                reason,
                authorized_by,
            ),
            db_path=self.db_path,
        )

        updated = query_one("SELECT * FROM junctions WHERE id = ?", (junction_id,), db_path=self.db_path)
        self.notifier.emit("junction_update", {"junction": updated})
        return {"ok": True, "previous_state": current_state, "state": target_state, "junction": updated}

    def restore_junction_after_passage(
        self,
        junction_id: int,
        emergency_id: int,
        ambulance_id: int,
        immediate_normal: bool = False,
    ) -> dict[str, Any]:
        """Transition junction safely through COMPLETED -> RECOVERING -> NORMAL after ambulance passes."""
        junction = query_one("SELECT * FROM junctions WHERE id = ?", (junction_id,), db_path=self.db_path)
        if not junction:
            return {"ok": False, "error": "Junction not found"}

        if junction["active_emergency_id"] not in (None, emergency_id):
            return {"ok": True, "skipped": True, "reason": "Owned by another active emergency"}

        if junction["signal_state"] == "NORMAL":
            return {"ok": True, "state": "NORMAL"}

        if junction["signal_state"] == "PRIORITY_GREEN":
            self.transition_state(
                junction_id,
                "COMPLETED",
                emergency_id=emergency_id,
                ambulance_id=ambulance_id,
                reason="Ambulance crossed junction; closing emergency green phase",
                bypass_min_duration=True,
            )

        current = query_one("SELECT signal_state FROM junctions WHERE id = ?", (junction_id,), db_path=self.db_path)["signal_state"]
        if current in ("COMPLETED", "CLEARANCE"):
            self.transition_state(
                junction_id,
                "RECOVERING",
                emergency_id=emergency_id,
                ambulance_id=ambulance_id,
                reason="Running safe post-emergency normal-cycle recovery",
                bypass_min_duration=True,
            )

        current = query_one("SELECT signal_state FROM junctions WHERE id = ?", (junction_id,), db_path=self.db_path)["signal_state"]
        if immediate_normal or current in ("STANDBY", "PREPARING", "RECOVERING"):
            return self.transition_state(
                junction_id,
                "NORMAL",
                emergency_id=emergency_id,
                ambulance_id=ambulance_id,
                reason="Normal virtual traffic signal cycle restored",
                bypass_min_duration=True,
            )
        return {"ok": True, "state": current}

    def safe_reset_to_normal(
        self,
        junction_id: int,
        *,
        reason: str = "Operator reset to normal signal cycle",
        authorized_by: str = "ADMIN",
        bypass_min_duration: bool = True,
    ) -> dict[str, Any]:
        """Safely transition any junction from any phase back to NORMAL through required recovery phases."""
        junction = query_one("SELECT * FROM junctions WHERE id = ?", (junction_id,), db_path=self.db_path)
        if not junction:
            return {"ok": False, "error": "Junction not found"}

        emg_id = junction.get("active_emergency_id")
        amb_id = junction.get("active_ambulance_id")
        state = junction["signal_state"]

        if state == "NORMAL":
            if emg_id is not None or amb_id is not None or junction.get("active_approach_direction") is not None:
                execute_db(
                    """
                    UPDATE junctions
                    SET active_emergency_id = NULL, active_ambulance_id = NULL,
                        active_approach_direction = NULL, predicted_eta_seconds = NULL,
                        last_updated = datetime('now')
                    WHERE id = ?
                    """,
                    (junction_id,),
                    db_path=self.db_path,
                )
            return {"ok": True, "state": "NORMAL", "unchanged": True, "junction": query_one("SELECT * FROM junctions WHERE id = ?", (junction_id,), db_path=self.db_path)}

        if state == "PRIORITY_GREEN":
            res = self.transition_state(
                junction_id,
                "COMPLETED",
                emergency_id=emg_id,
                ambulance_id=amb_id,
                reason=f"Closing priority green ({reason})",
                authorized_by=authorized_by,
                bypass_min_duration=bypass_min_duration,
            )
            if not res.get("ok"):
                return res
            state = "COMPLETED"

        if state in ("COMPLETED", "CLEARANCE"):
            res = self.transition_state(
                junction_id,
                "RECOVERING",
                emergency_id=emg_id,
                ambulance_id=amb_id,
                reason=f"Safety recovery phase ({reason})",
                authorized_by=authorized_by,
                bypass_min_duration=bypass_min_duration,
            )
            if not res.get("ok"):
                return res

        return self.transition_state(
            junction_id,
            "NORMAL",
            emergency_id=emg_id,
            ambulance_id=amb_id,
            reason=reason,
            authorized_by=authorized_by,
            bypass_min_duration=bypass_min_duration,
        )

    def release_emergency_junctions(self, emergency_id: int, ambulance_id: int) -> None:
        """Restore every junction currently owned by `emergency_id` back to NORMAL safely."""
        owned = query_all(
            "SELECT id FROM junctions WHERE active_emergency_id = ?",
            (emergency_id,),
            db_path=self.db_path,
        )
        for j in owned:
            self.restore_junction_after_passage(j["id"], emergency_id, ambulance_id, immediate_normal=True)

    @staticmethod
    def _seconds_since(ts_str: str) -> float:
        try:
            dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - dt).total_seconds()
        except Exception:
            return 999.0
