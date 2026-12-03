"""Inference wrapper — загружает обученную модель и применяет к live features.

Используется из `src/signals/ml_predictor.py` (future task).

Usage:
    from research.models.inference import ModelInference
    model = ModelInference.load("research/models/weights/model.pkl")
    prediction = model.predict(features_dict)   # returns float in roughly [-4, +4]
"""
from __future__ import annotations

import json
import pickle
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd


@dataclass
class ModelMeta:
    feature_names: list[str]
    horizon_min:   int
    trained_at:    str
    algo:          str
    metrics:       dict


class ModelInference:
    """Простая обёртка над pickled ridge/lgbm моделью с metadata."""

    def __init__(self, model, meta: ModelMeta, calibrator=None):
        self.model = model
        self.meta = meta
        self.calibrator = calibrator

    @classmethod
    def load(cls, path: str) -> "ModelInference":
        with open(path, "rb") as f:
            payload = pickle.load(f)
        return cls(
            model=payload["model"],
            meta=ModelMeta(**payload["meta"]),
            calibrator=payload.get("calibrator"),
        )

    def save(self, path: str):
        payload = {
            "model":      self.model,
            "meta":       self.meta.__dict__,
            "calibrator": self.calibrator,
        }
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as f:
            pickle.dump(payload, f)

    def predict(self, features: dict | pd.DataFrame | np.ndarray) -> float:
        """Принимает dict{feature_name: value} / DataFrame row / np.array."""
        if isinstance(features, dict):
            x = np.array([[features.get(n, 0.0) for n in self.meta.feature_names]])
        elif isinstance(features, pd.DataFrame):
            x = features[self.meta.feature_names].values
        else:
            x = np.asarray(features).reshape(1, -1)

        # sklearn / lgbm совместимость
        if hasattr(self.model, "predict"):
            raw = float(self.model.predict(x)[0])
        else:
            raw = float(x.flatten() @ self.model)

        if self.calibrator is not None:
            return float(self.calibrator(raw))
        return raw
