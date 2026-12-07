.PHONY: setup lint test synth backtest record demo

# Override on the command line: make backtest CATALOG=data/catalogs/<day>
CLI = uv run nautilus-zerodte
CATALOG = data/catalogs/synthetic

setup:
	uv sync --locked --group dev

lint:
	uv run ruff check src tests
	uv run ruff format --check src tests

test:
	uv run pytest

synth:
	$(CLI) synth --out $(CATALOG)

backtest:
	$(CLI) backtest --config configs/btc.yaml --catalog $(CATALOG)

# Network: Deribit mainnet public data. No keys, no orders.
record:
	$(CLI) record --config configs/btc.yaml

demo:
	$(MAKE) synth
	$(MAKE) backtest
