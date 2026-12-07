"""The written rules as static checks: T6, T3, T4, venue containment and ASCII-only.

Each scanner is also fed violating lines in memory, because a scanner that matches nothing passes
every file. They see what the source says, not what it does: a dynamic import, `getattr`, an
aliased module or class, or a clock read inside a library call is invisible to all of them.
"""

from __future__ import annotations

import ast
import re
import subprocess
from collections.abc import Callable, Iterable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "nautilus_zerodte"
SRC = REPO_ROOT / "src" / PACKAGE
# The modules whose code runs inside engine callbacks.
ORDER_PATH = ("strategy.py", "gates.py", "pricing.py", "costs.py", "journal.py")


def violations(scan: Callable[[str], list[str]], modules: Iterable[str]) -> list[str]:
    sources = {module: (SRC / module).read_text(encoding="utf-8") for module in modules}
    return [f"{module}: {hit}" for module, source in sources.items() for hit in scan(source)]


def imports_under(source: str, roots: tuple[str, ...]) -> list[str]:
    """Dotted names under `roots` that an import in `source` could load, at any nesting depth.

    `from a import b` yields `a` and `a.b`: `b` may be a submodule. A relative import is read as
    if the file sat at the top of the package, which is true of every module scanned.
    """
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = ".".join(filter(None, [PACKAGE if node.level else None, node.module]))
            names.update([base, *(f"{base}.{alias.name}" for alias in node.names)])
    return sorted(n for n in names if any(n == root or n.startswith(root + ".") for root in roots))


# --- T6: never block the order path ---

FORBIDDEN_ON_ORDER_PATH = (
    # Setup, recording and data generation: disk, network and venue wiring.
    *(f"{PACKAGE}.{name}" for name in ("node", "recorder", "synthetic", "cli", "venues")),
    # Pools, threads, processes and sockets.
    *("concurrent.futures", "multiprocessing", "threading", "subprocess", "socket"),
    *("requests", "urllib", "http", "asyncio"),
)


def forbidden_imports(source: str) -> list[str]:
    return imports_under(source, FORBIDDEN_ON_ORDER_PATH)


def test_order_path_does_not_import_setup_io_or_concurrency() -> None:
    assert violations(forbidden_imports, ORDER_PATH) == [], "T6: these run in engine callbacks"


# --- T3: one clock ---

# Matched on the tail of a dotted name: `dt.datetime.now` and `pd.Timestamp.now` are caught.
CLOCK_READ = re.compile(
    r"(^|\.)((datetime|Timestamp)\.(now|utcnow|today)|date\.today"
    r"|time\.(time|monotonic|perf_counter)(_ns)?)$"
)


def clock_reads(source: str) -> list[str]:
    """Wall-clock reads. An attribute reference counts, called or not: `now_ns=time.time_ns`."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        dotted: list[str] = []
        if isinstance(node, ast.Attribute):
            dotted = [ast.unparse(node)]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            dotted = [f"{node.module}.{alias.name}" for alias in node.names]
        found += [f"line {node.lineno}: {name}" for name in dotted if CLOCK_READ.search(name)]
    return found


def test_order_path_reads_no_clock_but_the_engines() -> None:
    assert violations(clock_reads, ORDER_PATH) == [], "T3: the engine clock only"


# --- T4: one strategy object, no mode flag ---

# `dry_run` is deliberately absent: it means "do not submit", in every mode.
MODE_FLAGS = {"is_backtest", "is_live", "is_paper", "mode", "backtest_plumbing", "environment"}
MODE_IMPORTS = ("nautilus_trader.backtest", "nautilus_trader.live")
NAME_FIELDS = ("id", "attr", "arg", "name", "asname", "value")


def mode_switches(source: str) -> list[str]:
    """Identifiers, string literals and imports that tell backtest from paper from live.

    A string counts only when it is a flag name, or a dotted path ending in one, so prose that
    mentions a mode is not flagged.
    """
    found = imports_under(source, MODE_IMPORTS)
    for node in ast.walk(ast.parse(source)):
        names = [getattr(node, field, None) for field in NAME_FIELDS]
        flags = [n for n in names if isinstance(n, str) and n.split(".")[-1].lower() in MODE_FLAGS]
        found += [f"line {node.lineno}: {flag}" for flag in flags]
    return found


def test_strategy_and_gates_have_no_mode_flag() -> None:
    assert violations(mode_switches, ["strategy.py", "gates.py"]) == [], "T4"


# --- hard rule 1: venue containment ---

# Upper case on purpose: these are the spellings of venue symbols. ETH needs a non-letter in
# front of it so that METHOD and SOMETHING are not venues.
VENUE_WORDS = re.compile(r"DERIBIT|BTC|USDC|PERPETUAL|(?<![A-Z])ETH")


def venue_references(source: str) -> list[str]:
    """Adapter imports, and string literals naming a venue, coin or product.

    A docstring, like any string that is a statement of its own, is prose and so is a comment.
    Cannot see an identifier: `from nautilus_trader.model.currencies import BTC` passes.
    """
    tree = ast.parse(source)
    prose = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    literals = [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and id(n) not in prose]
    return imports_under(source, ("nautilus_trader.adapters",)) + [
        f"line {n.lineno}: {n.value!r}" for n in literals if VENUE_WORDS.search(str(n.value))
    ]


def test_core_has_no_venue_literal_and_imports_no_venue_adapter() -> None:
    # Every module must stay venue-neutral except `venues/` and the synthetic market.
    core = [
        str(path.relative_to(SRC))
        for path in sorted(SRC.rglob("*.py"))
        if "venues" not in path.relative_to(SRC).parts and path.name != "synthetic.py"
    ]
    assert {"gates.py", "strategy.py", "config.py"} <= set(core), "guard: an empty list passes"
    assert violations(venue_references, core) == [], "hard rule 1: venues/ and the profile only"


# --- guard the guards ---

# Per scanner: lines it must flag one by one, then after `# ok` a module it must pass whole.
SAMPLES = {
    forbidden_imports: """
import threading as t
from nautilus_zerodte import recorder
from .venues import deribit
def flatten(self): from concurrent.futures import ThreadPoolExecutor
# ok
from .journal import Journal
import subprocess_helpers
from nautilus_zerodte.node_types import Thing
""",
    clock_reads: """
stamp = datetime.now(UTC)
stamp = dt.datetime.utcnow()
day = date.today()
stamp = pd.Timestamp.now(tz="UTC")
from time import monotonic_ns
journal = Journal(path, now_ns=time.time_ns)
# ok
import time
now_ns = self.clock.timestamp_ns()
iso = datetime.fromtimestamp(now_ns / 1e9, tz=UTC).isoformat()
seen = self._last_quote_time.time
""",
    mode_switches: """
if self.config.is_backtest: pass
class Config: is_paper: bool = False
def on_start(self, mode): pass
strategy = Strategy(config, backtest_plumbing=True)
flag = getattr(config, "is_live")
def environment(self): pass
from nautilus_trader.common import Environment
import settings as mode
def f(): import nautilus_trader.backtest.models
# ok
'''Runs the same in backtest, paper and live mode.'''
from nautilus_trader.trading.strategy import Strategy
if self.config.dry_run: self.journal("dry_run: not submitted, whatever the mode")
liveness = self.model_state
""",
    venue_references: """
VENUE = "DERIBIT"
def f(coin): return f"{coin}-PERPETUAL"
coins = ("ETH",)
parser.add_argument("--coin", default="BTC")
settlement = "USDC"
def build(): from nautilus_trader.adapters.deribit.factories import X
# ok
'''Deribit BTC options: DERIBIT and BTC-PERPETUAL are named in this docstring only.'''
from nautilus_trader.model.identifiers import Venue
class C:
    '''Settles in BTC or USDC.'''
    def f(self):
        '''ETH too.'''
        return ["METHOD", "SOMETHING", "ZERODTE_ALLOW_LIVE", "deribit.yaml"]
""",
}


@pytest.mark.parametrize("scan", SAMPLES, ids=lambda scan: scan.__name__)
def test_each_scan_flags_every_violating_line_and_passes_the_lookalikes(scan) -> None:
    bad, ok = SAMPLES[scan].split("# ok\n")
    for line in bad.strip().splitlines():
        assert scan(line), f"not flagged: {line}"
    assert scan(ok) == []


# --- hard rule 9: ASCII only in anything checked in ---

BINARY_SUFFIXES = {".parquet", ".png", ".pdf", ".jpg", ".jpeg", ".gif", ".ico", ".gz", ".zip"}
# The lock file, and the owner's untracked notes.
NOT_CHECKED = ("uv.lock", "docs/dev_summary/")


def is_checked(path: str) -> bool:
    return not path.startswith(NOT_CHECKED) and Path(path).suffix.lower() not in BINARY_SUFFIXES


def non_ascii_lines(data: bytes) -> list[int]:
    return [n for n, line in enumerate(data.splitlines(), start=1) if not line.isascii()]


def test_checked_in_text_is_ascii_only() -> None:
    # Guard the guard: the scan sees a typographic dash, and binaries and notes are left out.
    assert non_ascii_lines(b"plain\nSecrets \xe2\x80\x94 never commit\n\tplain ~\n") == [2]
    skipped = ("data/part-0.parquet", "docs/class-diagram.PNG", "docs/dev_summary/x.md", "uv.lock")
    assert not any(is_checked(path) for path in skipped) and is_checked("docs/quant/risk.md")
    # What git tracks or would track (untracked and not ignored). The index still lists a file
    # deleted in the working tree until the deletion is staged, hence is_file().
    command = ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"]
    try:
        listing = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, check=True).stdout
    except FileNotFoundError, subprocess.CalledProcessError:
        pytest.skip("not a git checkout: cannot list what is checked in")
    paths = listing.decode("utf-8", "surrogateescape").split("\0")
    files = [p for p in paths if p and is_checked(p) and (REPO_ROOT / p).is_file()]
    assert {"CLAUDE.md", "pyproject.toml", f"src/{PACKAGE}/gates.py"} <= set(files), files
    dirty = {p: bad[:10] for p in files if (bad := non_ascii_lines((REPO_ROOT / p).read_bytes()))}
    assert not dirty, f"hard rule 9: non-ASCII bytes on these lines: {dirty}"
