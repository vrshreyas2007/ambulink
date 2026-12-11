from datetime import datetime
from typing import Any

from ai.congestion_detector import CONGESTION_NUMERIC, get_congestion_detector
from database.db import query_all


class TrafficPredictor:
    """Estimates junction congestion and expected signal delay using ML + latest telemetry."""

    DELAY_BY_LEVEL_SEC = {
        "LOW": 6.0,
        "MEDIUM": 18.0,
        "HIGH": 38.0,
        "SEVERE": 65.0,
    }

    SPEED_MULTIPLIER_BY_LEVEL = {
        "LOW": 1.0,
        "MEDIUM": 0.78,
        "HIGH": 0.55,
        "SEVERE": 0.35,
    }

    def __init__(self):
        self.detector = get_congestion_detector()

    def get_junction_traffic_snapshot(self, db_path: str | None = None) -> dict[int, dict[str, Any]]:
        """Return latest simulated/ML congestion status keyed by junction_id."""
        junctions = query_all("SELECT id, code, name, congestion_level FROM junctions", db_path=db_path)
        latest_records = query_all(
            """
            SELECT t.*
            FROM traffic_records t
            INNER JOIN (
                SELECT junction_id, MAX(id) AS max_id
                FROM traffic_records
                GROUP BY junction_id
            ) latest ON t.id = latest.max_id
            """,
            db_path=db_path,
        )
        rec_by_junc = {r["junction_id"]: r for r in latest_records}

        snapshot: dict[int, dict[str, Any]] = {}
        hour_now = datetime.now().hour
        for j in junctions:
            jid = j["id"]
            rec = rec_by_junc.get(jid)
            level = j["congestion_level"]
            if rec:
                level = rec["predicted_congestion"] if j["congestion_level"] == rec["predicted_congestion"] else j["congestion_level"]
            snapshot[jid] = {
                "junction_id": jid,
                "code": j["code"],
                "name": j["name"],
                "congestion_level": level,
                "congestion_numeric": CONGESTION_NUMERIC.get(level, 0.25),
                "expected_signal_delay_sec": self.DELAY_BY_LEVEL_SEC.get(level, 15.0),
                "speed_factor": self.SPEED_MULTIPLIER_BY_LEVEL.get(level, 0.8),
                "vehicle_count": rec["vehicle_count"] if rec else 40,
                "avg_speed_kmph": rec["avg_speed_kmph"] if rec else 40.0,
                "confidence_score": rec["confidence_score"] if rec else None,
                "prediction_source": rec["prediction_source"] if rec else "junction_state",
                "hour_of_day": hour_now,
                "is_simulated": True,
            }
        return snapshot

    def predict_and_classify(
        self,
        vehicle_count: float,
        avg_speed_kmph: float,
        road_occupancy_pct: float,
        hour_of_day: int,
        historical_congestion_idx: float,
        force_fallback: bool = False,
    ) -> dict[str, Any]:
        return self.detector.predict(
            vehicle_count=vehicle_count,
            avg_speed_kmph=avg_speed_kmph,
            road_occupancy_pct=road_occupancy_pct,
            hour_of_day=hour_of_day,
            historical_congestion_idx=historical_congestion_idx,
            force_fallback=force_fallback,
        )
