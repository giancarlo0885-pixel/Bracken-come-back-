from __future__ import annotations

import json
import math
import logging
import os
from walk_forward_validation import heldout_scope_matches
from typing import Any


log = logging.getLogger("paper-model-validation-gate")


def _signal_value(signal: Any, name: str, default: Any = None) -> Any:
    if isinstance(signal, dict):
        return signal.get(name, default)
    return getattr(signal, name, default)


def _json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, dict) else {}
        except Exception:
            return {}
    return {}


def regime_validation_ok(signal: Any) -> tuple[bool, str]:
    """Require regime-diverse validation before paper economics can boost size.

    This never vetoes exploration or shrinks a trade by itself. It only prevents
    positive size expansion when walk-forward evidence is concentrated in too few
    regimes or has weak regime calibration.
    """
    model = str(_signal_value(signal, "model", "") or _signal_value(signal, "forecast_model", "") or "").strip()
    version = str(
        _signal_value(signal, "model_version", "")
        or _signal_value(signal, "forecast_model_version", "")
        or ""
    ).strip()
    if not model:
        return False, "model_identity_missing"
    symbol = str(_signal_value(signal, "symbol", "") or "").strip().upper()
    if not symbol or not version:
        return False, "model_scope_missing"

    min_regimes = max(1, int(os.getenv("PAPER_MODEL_MIN_VALIDATED_REGIMES", "2")))
    min_samples = max(5, int(os.getenv("PAPER_MODEL_MIN_REGIME_SAMPLES", "20")))
    min_brier_skill = float(os.getenv("PAPER_MODEL_MIN_REGIME_BRIER_SKILL", "0.0"))
    max_ece = max(0.0, min(1.0, float(os.getenv("PAPER_MODEL_MAX_REGIME_ECE", "0.18"))))

    try:
        from database import rows

        evidence = rows(
            """
            SELECT regime_metrics, metrics, status, created_at
            FROM walk_forward_validation_runs
            WHERE model=%s AND COALESCE(model_version,'')=COALESCE(%s,'')
              AND symbol=%s AND created_at <= NOW() AND created_at >= NOW()-INTERVAL '30 days'
            ORDER BY created_at DESC
            LIMIT 12
            """,
            (model, version, symbol),
        )
    except Exception:
        return False, "regime_evidence_unavailable"

    passed: set[str] = set()
    observed: set[str] = set()
    for run in evidence[:1]:
        if str(run.get("status") or "").upper() != "PASS":
            continue
        if not heldout_scope_matches(_json(run.get("metrics")),model=model,model_version=version,
                                     symbol=symbol,created_at=run.get("created_at")):
            continue
        regimes = _json(run.get("regime_metrics"))
        for regime, payload in regimes.items():
            metrics = _json(payload)
            observed.add(str(regime))
            count, brier_skill, ece = (metrics.get(k) for k in ("sample_count","brier_skill_score","expected_calibration_error"))
            try:
                if any(type(v) not in (int,float) or not math.isfinite(v) for v in (count,brier_skill,ece)):
                    continue
                if int(count)==count and count >= min_samples and min_brier_skill <= brier_skill <= 1 and 0 <= ece <= max_ece:
                    passed.add(str(regime))
            except (TypeError, ValueError, OverflowError):
                continue

    if len(passed) >= min_regimes:
        return True, f"regime_validation_pass:{len(passed)}"
    return False, f"regime_validation_insufficient:{len(passed)}/{min_regimes};observed={len(observed)}"
