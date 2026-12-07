"""The journal: buffered, clocked by the engine, byte-deterministic, and honest about damage."""

from __future__ import annotations

import itertools
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from nautilus_zerodte.gates import GateStage
from nautilus_zerodte.journal import GateReport, Journal, JournalEntry, event_counts, gate_report

# 2026-05-19T06:00:00Z in nanoseconds.
T0 = 1_779_170_400_000_000_000
SECOND = 1_000_000_000

# (stage, payload, the other fields) of three entries.
SAMPLE: list[tuple[GateStage, dict[str, Any], dict[str, str]]] = [
    (GateStage.LIFECYCLE, {"event": "NODE_START"}, {}),
    (
        GateStage.EDGE,
        {"event": "GATE_REJECT", "breached_rules": ["min_edge_after_cost_bps"], "edge_bps": -3.5},
        {"ref_id": "intent-1", "strategy_id": "ZeroDte-001", "level": "WARN"},
    ),
    (GateStage.FILL, {"qty": 0.1, "event": "FILL", "nested": {"b": 2, "a": 1}}, {}),
]


def new_journal(path: Path, start: int = T0, **kwargs: Any) -> Journal:
    """A journal whose clock advances a second per read, so each entry gets a distinct time."""
    return Journal(path, now_ns=itertools.count(start, SECOND).__next__, **kwargs)


def write_sample(journal: Journal) -> None:
    for stage, payload, extra in SAMPLE:
        journal.record(stage, payload, **extra)


def written(tmp_path: Path, write: Callable[[Journal], None] = write_sample) -> Path:
    journal = new_journal(tmp_path / "journal.jsonl")
    write(journal)
    journal.flush()
    return journal.path


# --- buffering (T6: the order path does not write to disk) ---


def test_nothing_reaches_disk_before_flush(tmp_path: Path) -> None:
    path = tmp_path / "runs" / "2026-05-19" / "journal.jsonl"
    journal = new_journal(path)
    journal.flush()
    write_sample(journal)
    assert not path.parent.exists(), "neither an empty flush nor a record touches the disk"

    journal.flush()
    flushed = path.read_bytes()
    assert flushed.count(b"\n") == 3
    write_sample(journal)
    assert path.read_bytes() == flushed, "a record after a flush is buffered again"


def test_max_buffered_forces_a_flush(tmp_path: Path) -> None:
    journal = new_journal(tmp_path / "journal.jsonl", max_buffered=3)
    journal.record(GateStage.EDGE)
    journal.record(GateStage.EDGE)
    assert not journal.path.exists()
    journal.record(GateStage.EDGE)
    journal.record(GateStage.EDGE)
    assert [e.seq for e in Journal.load(journal.path)] == [0, 1, 2], "the fourth is buffered again"


def test_journal_is_append_only_across_flushes_and_reopens(tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    first = new_journal(path)
    for event in ("A", "B"):
        first.record(GateStage.LIFECYCLE, {"event": event})
        first.flush()
    second = new_journal(path, start=T0 + 60 * SECOND)
    second.record(GateStage.LIFECYCLE, {"event": "C"})
    second.flush()
    entries = Journal.load(path)
    assert [e.payload["event"] for e in entries] == ["A", "B", "C"]
    # T3: the clock is read once per record and never by a flush or a load.
    assert [e.ts_ns - T0 for e in entries] == [0, SECOND, 60 * SECOND]


# --- determinism (T2) ---


def test_line_format_is_pinned_with_keys_sorted_at_every_depth(tmp_path: Path) -> None:
    # The file is read by reports and by people, and the same run writes the same bytes (T2).
    def write(journal: Journal) -> None:
        payload = {"z": {"k": 1, "j": 2}, "event": "GATE_REJECT"}
        journal.record(GateStage.EDGE, payload, ref_id="r1", strategy_id="S-1")

    assert written(tmp_path, write).read_text(encoding="ascii") == (
        '{"level": "INFO", "payload": {"event": "GATE_REJECT", "z": {"j": 2, "k": 1}}, '
        '"ref_id": "r1", "seq": 0, "stage": "EDGE", "strategy_id": "S-1", '
        '"ts": "2026-05-19T06:00:00+00:00", "ts_ns": 1779170400000000000}\n'
    )


def test_payload_is_captured_at_record_time_and_odd_values_as_strings(tmp_path: Path) -> None:
    # A Decimal fee or an instrument id in a payload must not raise inside an engine callback.
    def write(journal: Journal) -> None:
        legs = ["long"]
        journal.record(GateStage.FILL, {"legs": legs, "fee": Decimal("0.0003"), "path": Path("x")})
        legs.append("short")

    (entry,) = Journal.load(written(tmp_path, write))
    assert entry.payload == {"legs": ["long"], "fee": "0.0003", "path": "x"}


# --- load ---


def test_load_round_trip_with_the_injected_clock_time_and_consecutive_seq(tmp_path: Path) -> None:
    assert Journal.load(written(tmp_path)) == [
        JournalEntry(
            seq=n,
            ts_ns=T0 + n * SECOND,
            ts=datetime(2026, 5, 19, 6, 0, n, tzinfo=UTC),
            stage=stage,
            payload=payload,
            **extra,
        )
        for n, (stage, payload, extra) in enumerate(SAMPLE)
    ]


def test_load_tolerates_a_torn_final_line_blank_lines_and_a_missing_file(tmp_path: Path) -> None:
    path = written(tmp_path)
    complete = path.read_bytes()
    # A running node caught mid-write: the last record stops short and has no newline.
    path.write_bytes(complete.replace(b"\n", b"\n\n") + complete.splitlines()[-1][:40])
    assert [e.seq for e in Journal.load(path)] == [0, 1, 2]
    assert Journal.load(tmp_path / "never_written.jsonl") == []


@pytest.mark.parametrize(
    "damage",
    [
        lambda raw: raw.replace(b"}\n", b"\n", 1),  # a broken line that is not the last
        # It ends in a newline, so it was not torn by a kill: it is damage, and must surface.
        lambda raw: raw + b'{"seq": 3, "ts_ns"\n',
        lambda raw: raw.replace(b'"EDGE"', b'"MADE_UP_STAGE"'),
    ],
    ids=["not_the_last_line", "complete_final_line", "unknown_stage"],
)
def test_damage_other_than_a_torn_final_line_raises(tmp_path: Path, damage) -> None:
    path = written(tmp_path)
    path.write_bytes(damage(path.read_bytes()))
    with pytest.raises(ValidationError):
        Journal.load(path)


# --- reports ---


def reject(journal: Journal, stage: GateStage, *rules: str, event: str = "GATE_REJECT") -> None:
    journal.record(stage, {"event": event, "breached_rules": list(rules)})


def test_reports_count_events_and_rejections_when_there_is_no_summary(tmp_path: Path) -> None:
    def write(journal: Journal) -> None:
        reject(journal, GateStage.SESSION, "session_blackout")
        reject(journal, GateStage.OPERATIONAL, "underlying_quote_stale", "chain_snapshot_stale")
        reject(journal, GateStage.OPERATIONAL, "underlying_quote_stale")
        reject(journal, GateStage.RISK_ENGINE, "MAX_NOTIONAL", event="ORDER_DENIED")
        # Not rejections: a different event, and a stage that is not a gate.
        journal.record(GateStage.EDGE, {"event": "GATE_PASS", "breached_rules": ["ignored"]})
        reject(journal, GateStage.LIFECYCLE, "ignored")
        # No event name: counted under its stage rather than dropped.
        journal.record(GateStage.PNL, {"realized": 0.001})
        journal.record(GateStage.PNL)

    entries = Journal.load(written(tmp_path, write))
    assert event_counts(entries) == {"GATE_REJECT": 4, "ORDER_DENIED": 1, "GATE_PASS": 1, "PNL": 2}
    report = gate_report(entries)
    # Without a summary the rejections are all that is known: a lower bound, no passes.
    assert (report.evaluations, report.passed, report.rejected) == (4, 0, 4)
    assert report.by_stage == {"SESSION": 1, "OPERATIONAL": 2, "RISK_ENGINE": 1}
    assert report.by_rule == {
        "session_blackout": 1,
        "underlying_quote_stale": 2,
        "chain_snapshot_stale": 1,
        "MAX_NOTIONAL": 1,
    }
    assert gate_report([]) == GateReport(evaluations=0, passed=0, by_stage={}, by_rule={})


def test_gate_report_adds_up_the_summaries_and_ignores_reject_lines(tmp_path: Path) -> None:
    def write(journal: Journal) -> None:
        # One journalled line stands for many evaluations; the summaries have the real count.
        reject(journal, GateStage.SESSION, "session_blackout")
        for evaluations, passed, session, edge in ((100, 1, 90, 9), (50, 0, 0, 50)):
            journal.record(
                GateStage.LIFECYCLE,
                {
                    "event": "GATE_SUMMARY",
                    "evaluations": evaluations,
                    "passed": passed,
                    "by_stage": {"SESSION": session, "EDGE": edge},
                    "by_rule": {"min_edge_after_cost_bps": edge},
                },
            )

    report = gate_report(Journal.load(written(tmp_path, write)))
    assert (report.evaluations, report.passed, report.rejected) == (150, 1, 149)
    assert report.by_stage == {"SESSION": 90, "EDGE": 59}
    assert report.by_rule == {"min_edge_after_cost_bps": 59}
