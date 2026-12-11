from typing import Any

from ai.congestion_detector import CONGESTION_NUMERIC
from config import Config


class RouteOptimizer:
    """Weighted multi-criteria route scorer and dynamic alternative-route recommender."""

    def __init__(
        self,
        weight_time: float = Config.ROUTE_WEIGHT_TIME,
        weight_congestion: float = Config.ROUTE_WEIGHT_CONGESTION,
        weight_signal_delay: float = Config.ROUTE_WEIGHT_SIGNAL_DELAY,
    ):
        self.weight_time = weight_time
        self.weight_congestion = weight_congestion
        self.weight_signal_delay = weight_signal_delay

    def score_and_rank_routes(
        self,
        candidate_routes: list[dict[str, Any]],
        traffic_snapshot: dict[int, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        Compute normalized weighted scores for candidate routes.
        Route Score = w_time * norm_time + w_cong * norm_congestion + w_sig * norm_signal_delay
        Lower score is better.
        """
        if not candidate_routes:
            return []

        enriched = []
        for route in candidate_routes:
            junctions = route.get("junctions", [])
            if junctions:
                cong_values = []
                total_signal_delay = 0.0
                for j in junctions:
                    snap = traffic_snapshot.get(j["junction_id"], {})
                    level = snap.get("congestion_level", j.get("congestion_level", "LOW"))
                    cong_values.append(CONGESTION_NUMERIC.get(level, 0.25))
                    # With corridor active, virtual priority cuts delay significantly,
                    # but high-congestion junctions still carry clearance/queue residual delay
                    raw_delay = snap.get("expected_signal_delay_sec", 10.0)
                    total_signal_delay += raw_delay
                avg_cong = sum(cong_values) / len(cong_values)
            else:
                avg_cong = 0.20
                total_signal_delay = 5.0

            base_duration = float(route.get("duration_sec", 300.0))
            # Adjust effective travel time slightly for severe congestion segments
            effective_time = base_duration * (1.0 + avg_cong * 0.65)

            enriched.append(
                {
                    **route,
                    "avg_congestion_index": round(avg_cong, 4),
                    "congestion_label": self._index_to_label(avg_cong),
                    "estimated_signal_delay_sec": round(total_signal_delay, 1),
                    "effective_duration_sec": round(effective_time, 1),
                }
            )

        max_time = max(r["effective_duration_sec"] for r in enriched) or 1.0
        max_cong = max(r["avg_congestion_index"] for r in enriched) or 1.0
        max_delay = max(r["estimated_signal_delay_sec"] for r in enriched) or 1.0

        for r in enriched:
            norm_time = r["effective_duration_sec"] / max_time
            norm_cong = r["avg_congestion_index"] / max_cong
            norm_delay = r["estimated_signal_delay_sec"] / max_delay

            score = (
                self.weight_time * norm_time
                + self.weight_congestion * norm_cong
                + self.weight_signal_delay * norm_delay
            )
            r["score"] = round(score, 4)
            r["score_breakdown"] = {
                "normalized_time": round(norm_time, 3),
                "normalized_congestion": round(norm_cong, 3),
                "normalized_signal_delay": round(norm_delay, 3),
                "weights": {
                    "time": self.weight_time,
                    "congestion": self.weight_congestion,
                    "signal_delay": self.weight_signal_delay,
                },
            }

        enriched.sort(key=lambda item: item["score"])
        for idx, r in enumerate(enriched):
            r["is_recommended"] = idx == 0
            r["rank"] = idx + 1
        return enriched

    @staticmethod
    def _index_to_label(idx: float) -> str:
        if idx >= 0.80:
            return "SEVERE"
        if idx >= 0.60:
            return "HIGH"
        if idx >= 0.35:
            return "MEDIUM"
        return "LOW"
