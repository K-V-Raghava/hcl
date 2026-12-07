"""Gate deterministic mock prompt size and generously bounded in-process runtimes.
Use one temporary synthetic database so evaluation never changes the demo ledger."""
from pathlib import Path
from typing import Any

import pytest

from evaluation.benchmark import budget_rows, make_database, run_in_process


@pytest.fixture(scope="module")
def performance_report(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Build one seed-42 database and measure every case three times.
    Reuse the results across assertions to keep the gate quick."""
    path: Path = tmp_path_factory.mktemp("performance") / "gri.db"
    make_database(path)
    return {"in_process": run_in_process(path, repeats=3)}


def test_performance_budgets(performance_report: dict[str, Any]) -> None:
    """Require every in-process budget to pass with a readable failure message.
    HTTP errors are checked by the standalone HTTP benchmark in CI."""
    failures = [f"{row['metric']}: {row['value']} exceeds {row['budget']} or has no samples"
                for row in budget_rows(performance_report) if row["status"] == "FAIL"]
    assert not failures, "Performance gate failed: " + "; ".join(failures)
