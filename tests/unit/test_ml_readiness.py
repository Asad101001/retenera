from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any


def _load_readiness_class() -> Any:
    source = (
        Path(__file__).resolve().parents[2]
        / "services"
        / "ml"
        / "retenera_ml"
        / "readiness.py"
    )
    spec = importlib.util.spec_from_file_location("retenera_ml_readiness_test", source)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load readiness module from {source}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ModelReadiness


def test_model_readiness_transitions_and_hides_exception_details() -> None:
    readiness = _load_readiness_class()()

    assert readiness.snapshot() == {"state": "not_started", "ready": False, "error": None}

    readiness.mark_loading()
    assert readiness.snapshot() == {"state": "loading", "ready": False, "error": None}

    readiness.mark_failed(RuntimeError("private filesystem path or token"))
    assert readiness.snapshot() == {"state": "failed", "ready": False, "error": "RuntimeError"}

    readiness.mark_loading()
    assert readiness.snapshot() == {"state": "loading", "ready": False, "error": None}

    readiness.mark_ready()
    assert readiness.snapshot() == {"state": "ready", "ready": True, "error": None}
