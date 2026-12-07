"""Shared pytest setup: tests and the release gate run offline in mock mode unless asked otherwise.
Set before app.config loads .env, so a real key or model in .env never leaks into tests (MOCK_LLM=false opts in)."""
import importlib.util
import os

if os.environ.setdefault("MOCK_LLM", "true").lower() == "true":
    for name in ("LLM_PROVIDER", "LLM_MODEL", "LLM_LABEL_MODEL", "LLM_API_KEY"):
        os.environ.setdefault(name, "")  # an existing variable, even empty, is not overwritten by .env

# D1 forecasting needs requirements-forecast.txt (lightgbm, statsmodels, holidays). Without those libraries its
# tests and gate are skipped here, so the core suite stays green; install that file to run them.
_D1_LIBRARIES = ("lightgbm", "statsmodels", "holidays")
if not all(importlib.util.find_spec(name) for name in _D1_LIBRARIES):
    collect_ignore_glob = ["tests/forecast/*", "evaluation/test_forecast_gate.py"]
