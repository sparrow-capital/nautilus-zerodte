"""Append-only JSONL audit trail of what the strategy decided and why.

Timestamps come from the engine clock handed in at construction (T3), entries are numbered
rather than given random ids, and keys are sorted, so the same run writes the same bytes (T2).

Writes are buffered in memory and reach disk on `flush()`, which the strategy calls from a
timer and on stop, never from a market-data or order callback (T6).

ponytail: a hand-rolled writer. Ceiling: one process, one file, a hard kill loses the unflushed
buffer. Upgrade path: publish entries as custom data on the message bus and let NautilusTrader's
streaming writer persist them.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nautilus_zerodte.gates import GATE_ORDER, GateStage

_GATE_STAGE_VALUES = {stage.value for stage in GATE_ORDER} | {GateStage.RISK_ENGINE.value}


class JournalEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    seq: int
    ts_ns: int
    ts: datetime
    stage: GateStage
    ref_id: str | None = None
    strategy_id: str | None = None
    level: str = "INFO"
    payload: dict[str, Any] = Field(default_factory=dict)


class Journal:
    def __init__(
        self, path: Path | str, *, now_ns: Callable[[], int], max_buffered: int = 5000
    ) -> None:
        self.path = Path(path)
        self._now_ns = now_ns
        self._max_buffered = max_buffered
        self._buffer: list[str] = []
        self._seq = 0

    def record(
        self,
        stage: GateStage,
        payload: dict[str, Any] | None = None,
        *,
        ref_id: str | None = None,
        strategy_id: str | None = None,
        level: str = "INFO",
    ) -> None:
        ts_ns = self._now_ns()
        line = {
            "seq": self._seq,
            "ts_ns": ts_ns,
            "ts": datetime.fromtimestamp(ts_ns / 1_000_000_000, tz=UTC).isoformat(),
            "stage": stage.value,
            "ref_id": ref_id,
            "strategy_id": strategy_id,
            "level": level,
            "payload": payload or {},
        }
        self._seq += 1
        self._buffer.append(json.dumps(line, sort_keys=True, default=str))
        # A bound, not the normal path: the flush timer should always get there first.
        if len(self._buffer) >= self._max_buffered:
            self.flush()

    def flush(self) -> None:
        if not self._buffer:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(self._buffer) + "\n")
        self._buffer.clear()

    @staticmethod
    def load(path: Path | str) -> list[JournalEntry]:
        journal_path = Path(path)
        if not journal_path.exists():
            return []
        entries: list[JournalEntry] = []
        with journal_path.open(encoding="utf-8") as handle:
            for raw_line in handle:
                # A complete record always ends in a newline, so only the last line can be
                # torn, and only because a running node was caught mid-write. Damage anywhere
                # else is corruption of the audit trail and must surface.
                torn = not raw_line.endswith("\n")
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entries.append(JournalEntry.model_validate_json(line))
                except ValidationError:
                    if torn:
                        break
                    raise
        return entries


@dataclass(frozen=True, slots=True)
class GateReport:
    evaluations: int
    passed: int
    by_stage: dict[str, int]
    by_rule: dict[str, int]

    @property
    def rejected(self) -> int:
        return sum(self.by_stage.values())


def gate_report(entries: list[JournalEntry]) -> GateReport:
    """How often each gate stage and rule rejected.

    The strategy journals a GATE_REJECT only when the reason changes (one line per second of
    "session_blackout" is noise) and writes exact counters in a GATE_SUMMARY at stop. Use the
    summaries when present; a journal cut short has none, and then the GATE_REJECT lines are a
    lower bound.
    """
    summaries = [e for e in entries if e.payload.get("event") == "GATE_SUMMARY"]
    by_stage: dict[str, int] = {}
    by_rule: dict[str, int] = {}
    if summaries:
        evaluations = passed = 0
        for entry in summaries:
            evaluations += int(entry.payload.get("evaluations", 0))
            passed += int(entry.payload.get("passed", 0))
            for key, count in entry.payload.get("by_stage", {}).items():
                by_stage[key] = by_stage.get(key, 0) + int(count)
            for key, count in entry.payload.get("by_rule", {}).items():
                by_rule[key] = by_rule.get(key, 0) + int(count)
        return GateReport(
            evaluations=evaluations, passed=passed, by_stage=by_stage, by_rule=by_rule
        )

    for entry in entries:
        if entry.stage.value not in _GATE_STAGE_VALUES:
            continue
        if entry.payload.get("event") not in {"GATE_REJECT", "ORDER_DENIED"}:
            continue
        by_stage[entry.stage.value] = by_stage.get(entry.stage.value, 0) + 1
        for rule in entry.payload.get("breached_rules", []):
            by_rule[str(rule)] = by_rule.get(str(rule), 0) + 1
    rejected = sum(by_stage.values())
    return GateReport(evaluations=rejected, passed=0, by_stage=by_stage, by_rule=by_rule)


def event_counts(entries: list[JournalEntry]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in entries:
        event = str(entry.payload.get("event", entry.stage.value))
        counts[event] = counts.get(event, 0) + 1
    return counts
