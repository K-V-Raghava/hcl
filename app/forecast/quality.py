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
        self.checks.append(QualityCheck(check, int(count), action))

    def to_dict(self) -> dict:
        return asdict(self)

    def to_markdown(self) -> str:
        lines = [f"### Data quality: {self.dataset}", "",
                 f"Rows in: {self.rows_in:,} · rows out: {self.rows_out:,}", "",
                 "| Check | Count | Action |", "|---|---:|---|"]
        lines += [f"| {c.check} | {c.count:,} | {c.action} |" for c in self.checks]
        return "\n".join(lines)
