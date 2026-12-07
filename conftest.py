"""Shared pytest setup: tests and the release gate run offline in mock mode unless asked otherwise.
Set before app.config loads .env, so a real key or model in .env never leaks into tests (MOCK_LLM=false opts in)."""
import os

if os.environ.setdefault("MOCK_LLM", "true").lower() == "true":
    for name in ("LLM_PROVIDER", "LLM_MODEL", "LLM_LABEL_MODEL", "LLM_API_KEY"):
        os.environ.setdefault(name, "")  # an existing variable, even empty, is not overwritten by .env
