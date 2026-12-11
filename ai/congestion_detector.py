import os
from typing import Any, Optional

import joblib
import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.model_selection import train_test_split

from config import Config

CONGESTION_LABELS = ["LOW", "MEDIUM", "HIGH", "SEVERE"]
CONGESTION_NUMERIC = {"LOW": 0.15, "MEDIUM": 0.45, "HIGH": 0.75, "SEVERE": 1.0}


def build_synthetic_traffic_dataset(n_samples: int = 1600, seed: int = 42):
    """Create a reproducible synthetic urban traffic dataset for model training."""
    rng = np.random.default_rng(seed)

    # 4 balanced regimes + realistic overlap
    per_class = n_samples // 4
    X_list = []
    y_list = []

    for label_idx, label in enumerate(CONGESTION_LABELS):
        if label == "LOW":
            veh = rng.normal(28, 10, per_class).clip(5, 65)
            spd = rng.normal(46, 6, per_class).clip(32, 65)
            occ = rng.normal(22, 8, per_class).clip(5, 45)
            hr = rng.choice([0, 1, 2, 3, 4, 5, 6, 11, 14, 15, 22, 23], per_class)
            hist = rng.normal(0.20, 0.08, per_class).clip(0.05, 0.45)
        elif label == "MEDIUM":
            veh = rng.normal(68, 14, per_class).clip(35, 110)
            spd = rng.normal(30, 5, per_class).clip(18, 42)
            occ = rng.normal(50, 9, per_class).clip(30, 70)
            hr = rng.choice([7, 11, 12, 13, 15, 16, 21], per_class)
            hist = rng.normal(0.48, 0.10, per_class).clip(0.25, 0.72)
        elif label == "HIGH":
            veh = rng.normal(122, 18, per_class).clip(80, 175)
            spd = rng.normal(16, 4, per_class).clip(8, 25)
            occ = rng.normal(76, 8, per_class).clip(58, 92)
            hr = rng.choice([8, 9, 10, 17, 18, 19, 20], per_class)
            hist = rng.normal(0.75, 0.09, per_class).clip(0.55, 0.92)
        else:  # SEVERE
            veh = rng.normal(175, 22, per_class).clip(125, 240)
            spd = rng.normal(7, 3, per_class).clip(2, 14)
            occ = rng.normal(92, 5, per_class).clip(80, 100)
            hr = rng.choice([8, 9, 10, 18, 19, 20], per_class)
            hist = rng.normal(0.91, 0.06, per_class).clip(0.75, 1.0)

        X_cls = np.column_stack([veh, spd, occ, hr, hist])
        y_cls = np.full(per_class, label_idx, dtype=int)
        X_list.append(X_cls)
        y_list.append(y_cls)

    X = np.vstack(X_list)
    y = np.concatenate(y_list)
    return X, y


class CongestionDetector:
    """Scikit-learn Random Forest traffic congestion classifier with explicit rule-based fallback."""

    def __init__(self, model_path: Optional[str] = None):
        self.model_path = model_path or Config.AI_MODEL_PATH
        self.model: Optional[RandomForestClassifier] = None
        self.model_accuracy: Optional[float] = None
        self.feature_names = [
            "vehicle_count",
            "avg_speed_kmph",
            "road_occupancy_pct",
            "hour_of_day",
            "historical_congestion_idx",
        ]
        self._load_or_train()

    def _load_or_train(self) -> None:
        if self.model_path and os.path.exists(self.model_path):
            try:
                bundle = joblib.load(self.model_path)
                self.model = bundle["model"]
                self.model_accuracy = bundle.get("accuracy")
                return
            except Exception:
                self.model = None

        self.train_and_save()

    def train_and_save(self, n_samples: int = 1600) -> dict[str, Any]:
        X, y = build_synthetic_traffic_dataset(n_samples=n_samples)
        X_train, X_test, y_train, y_test = train_test_split(
            X, y, test_size=0.2, random_state=42, stratify=y
        )
        clf = RandomForestClassifier(
            n_estimators=80, max_depth=10, random_state=42, n_jobs=1
        )
        clf.fit(X_train, y_train)
        acc = float(clf.score(X_test, y_test))

        self.model = clf
        self.model_accuracy = round(acc, 4)

        if self.model_path:
            os.makedirs(os.path.dirname(self.model_path), exist_ok=True)
            joblib.dump(
                {
                    "model": clf,
                    "accuracy": self.model_accuracy,
                    "labels": CONGESTION_LABELS,
                    "features": self.feature_names,
                },
                self.model_path,
            )

        return {
            "status": "trained",
            "model_type": "RandomForestClassifier",
            "samples": n_samples,
            "validation_accuracy": self.model_accuracy,
            "model_path": self.model_path,
        }

    def predict(
        self,
        vehicle_count: float,
        avg_speed_kmph: float,
        road_occupancy_pct: float,
        hour_of_day: int,
        historical_congestion_idx: float,
        force_fallback: bool = False,
    ) -> dict[str, Any]:
        """Predict congestion category; falls back to transparent rule-based logic if model unavailable."""
        features = np.array(
            [
                [
                    float(vehicle_count),
                    float(avg_speed_kmph),
                    float(road_occupancy_pct),
                    int(hour_of_day) % 24,
                    float(historical_congestion_idx),
                ]
            ],
            dtype=float,
        )

        if self.model is not None and not force_fallback:
            probs = self.model.predict_proba(features)[0]
            pred_idx = int(np.argmax(probs))
            label = CONGESTION_LABELS[pred_idx]
            confidence = round(float(probs[pred_idx]), 4)
            return {
                "congestion_level": label,
                "confidence_score": confidence,
                "class_probabilities": {
                    CONGESTION_LABELS[i]: round(float(probs[i]), 4)
                    for i in range(len(CONGESTION_LABELS))
                },
                "prediction_source": "RandomForestClassifier",
                "model_accuracy": self.model_accuracy,
                "is_simulated": True,
                "inputs": {
                    "vehicle_count": float(vehicle_count),
                    "avg_speed_kmph": float(avg_speed_kmph),
                    "road_occupancy_pct": float(road_occupancy_pct),
                    "hour_of_day": int(hour_of_day) % 24,
                    "historical_congestion_idx": float(historical_congestion_idx),
                },
            }

        # Deterministic, transparent rule-based fallback when ML model is unavailable
        if avg_speed_kmph <= 11 or road_occupancy_pct >= 84 or vehicle_count >= 145:
            label = "SEVERE"
        elif avg_speed_kmph <= 21 or road_occupancy_pct >= 65 or vehicle_count >= 100:
            label = "HIGH"
        elif avg_speed_kmph <= 35 or road_occupancy_pct >= 40 or vehicle_count >= 55:
            label = "MEDIUM"
        else:
            label = "LOW"

        return {
            "congestion_level": label,
            "confidence_score": None,
            "class_probabilities": None,
            "prediction_source": "rule_based_fallback",
            "model_accuracy": None,
            "is_simulated": True,
            "inputs": {
                "vehicle_count": float(vehicle_count),
                "avg_speed_kmph": float(avg_speed_kmph),
                "road_occupancy_pct": float(road_occupancy_pct),
                "hour_of_day": int(hour_of_day) % 24,
                "historical_congestion_idx": float(historical_congestion_idx),
            },
        }

    def analyze_camera_frame(self, image_path: Optional[str] = None) -> dict[str, Any]:
        """Optional OpenCV/YOLO extension hook; reports availability honestly without delaying core app."""
        try:
            import cv2  # type: ignore
        except ImportError:
            return {
                "available": False,
                "reason": "Optional OpenCV/YOLO vision extension is not installed in this environment. Core AI traffic telemetry uses Scikit-learn RandomForestClassifier on sensor/simulated inputs.",
            }

        if not image_path or not os.path.exists(image_path):
            return {"available": True, "reason": "OpenCV is available; upload a sample image/video frame to inspect."}

        img = cv2.imread(image_path)
        if img is None:
            return {"available": False, "reason": "Could not decode uploaded frame."}
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray, 80, 180)
        edge_density = float(np.mean(edges > 0))
        est_vehicles = int(max(10, min(180, edge_density * 900)))
        return {
            "available": True,
            "estimated_vehicle_count": est_vehicles,
            "method": "opencv_edge_density_fallback",
            "is_simulated": True,
        }


_DETECTOR_SINGLETON: Optional[CongestionDetector] = None


def get_congestion_detector() -> CongestionDetector:
    global _DETECTOR_SINGLETON
    if _DETECTOR_SINGLETON is None:
        _DETECTOR_SINGLETON = CongestionDetector()
    return _DETECTOR_SINGLETON
