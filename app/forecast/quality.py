"""Data-quality report: every cleaning rule records what it found and what it did."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class QualityCheck:
    check: str
    count: int
    action: str


@dataclass
class QualityReport:
    dataset: str
    rows_in: int
    rows_out: int = 0
    checks: list[QualityCheck] = field(default_factory=list)

    def add(self, check: str, count: int, action: str) -> None:
        """Record how many rows a cleaning rule affected and what it did.
        The report accumulates these decisions for the data-quality endpoint."""
        self.checks.append(QualityCheck(check, int(count), action))

    def to_dict(self) -> dict:
        """Convert this report and its checks into plain JSON-ready dictionaries.
        The batch stores the result with its other artifacts."""
        return asdict(self)

    def to_markdown(self) -> str:
        """Render the report as a short table of checks and row counts.
        This provides a text summary for a human reviewing the dataset."""
        lines = [f"### Data quality: {self.dataset}", "",
                 f"Rows in: {self.rows_in:,} · rows out: {self.rows_out:,}", "",
                 "| Check | Count | Action |", "|---|---:|---|"]
        lines += [f"| {c.check} | {c.count:,} | {c.action} |" for c in self.checks]
        return "\n".join(lines)
