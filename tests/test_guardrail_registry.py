"""Machine-check the guardrail table in `docs/quant/risk.md` (T12).

Each row's "Trip test" cell must name tests that are really in the suite or say NOT IMPLEMENTED,
so a row cannot claim coverage it does not have. Not checked: that the named test really trips
the guardrail. Nothing static can know that.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
RISK_MD = REPO_ROOT / "docs" / "quant" / "risk.md"
NOT_IMPLEMENTED = "NOT IMPLEMENTED"
# tests/test_gates.py::test_unknown_input_rejects, with or without backticks around it.
TEST_REF = re.compile(r"(tests/[\w/]+\.py)::(test_\w+)")


def guardrail_rows(markdown: str) -> list[tuple[str, str]]:
    """(guardrail, trip-test cell) for every row of the first table headed `| Guardrail |`."""
    rows: list[tuple[str, str]] = []
    for line in ("\n" + markdown).partition("\n| Guardrail |")[2].splitlines()[1:]:
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if set(cells[0]) - {"-"}:  # not the separator row
            # A row cut short has an empty trip-test cell, which is reported, not skipped.
            rows.append((cells[0], "".join(cells[3:4])))
    return rows


def unbacked_claims(rows: list[tuple[str, str]]) -> list[str]:
    """Why each row that claims a trip test does not have one."""
    problems: list[str] = []
    for guardrail, cell in rows:
        if NOT_IMPLEMENTED in cell:
            continue
        refs = TEST_REF.findall(cell)
        if not refs:
            problems.append(f"{guardrail!r}: {cell!r} is neither a test id nor {NOT_IMPLEMENTED}")
        for path, name in refs:
            file = REPO_ROOT / path
            if not file.exists() or f"def {name}(" not in file.read_text(encoding="utf-8"):
                problems.append(f"{guardrail!r}: there is no {path}::{name}")
    return problems


def test_every_guardrail_names_a_real_trip_test_or_admits_it_has_none() -> None:
    rows = guardrail_rows(RISK_MD.read_text(encoding="utf-8"))
    # Guard the guard: a parser that matches nothing would pass. A floor, so adding a row is free.
    assert len(rows) >= 32, f"parsed only {len(rows)} guardrail rows from {RISK_MD}"
    assert any("kill switch" in name.lower() for name, _ in rows), "the last row was not reached"
    assert any(TEST_REF.search(cell) for _, cell in rows)
    assert any(NOT_IMPLEMENTED in cell for _, cell in rows), "the open gaps must stay visible"
    problems = unbacked_claims(rows)
    assert not problems, "the table claims coverage it does not have:\n  " + "\n  ".join(problems)


def test_a_fabricated_claim_is_caught() -> None:
    # The check is only worth trusting if it fails on a table that lies. Built in memory.
    head = "| Guardrail | Enforced where | Must show | Trip test |\n| --- | --- | --- | --- |\n"
    real = "`tests/test_guardrail_registry.py::test_a_fabricated_claim_is_caught`"
    rows = f"| Backed | here | trips | {real} |\n| Admitted | nowhere | trips | NOT IMPLEMENTED |\n"
    honest = guardrail_rows(head + rows + "\nA paragraph, | with | pipes |\n| Next | table |\n")
    assert [name for name, _ in honest] == ["Backed", "Admitted"]
    assert unbacked_claims(honest) == []
    lies = {
        "names a test that is not in the file": "`tests/test_guardrail_registry.py::test_no_such`",
        "names a file that is not there": "`tests/test_no_such_file.py::test_anything`",
        "claims coverage in prose": "covered by the gate tests",
        "is empty": "",
        "names one real test and one invented": f"{real}, `tests/test_gates.py::test_invented`",
    }
    for why, cell in lies.items():
        rows = guardrail_rows(head + f"| Liar | here | trips | {cell} |\n")
        assert len(rows) == 1 and unbacked_claims(rows), f"a trip-test cell that {why}"
    assert unbacked_claims(guardrail_rows(head + "| Cut short | here |\n")), "a row cut short"
