from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from src.app.config import MonitorConfig, StrategyConfig
from src.app.models import Candidate, Direction, OptimizationResult, OrderBook, PoolState
from src.app.monitor import MarketMonitor
from src.app.storage import ResearchStore


def candidate(profit):
    return Candidate(
        direction=Direction.BUY_UNISWAP_SELL_BINANCE,
        quantity_eth=Decimal("1.5"),
        gross_buy_usdc=Decimal("3000"),
        gross_sell_usdc=Decimal("3020"),
        exchange_fee_usdc=Decimal("3.02"),
        gas_cost_usdc=Decimal("4"),
        gas_cost_eth=Decimal("0.002"),
        rebalancing_cost_usdc=Decimal("0"),
        net_profit_usdc=Decimal(str(profit)),
        profit_bps=Decimal(str(profit)) / Decimal("3000") * Decimal("10000"),
        feasible=True,
    )


class FakeBinance:
    def __init__(self):
        self.calls = 0

    def get_order_book(self):
        self.calls += 1
        price = Decimal("2000") if self.calls == 1 else Decimal("1990")
        return OrderBook(
            "ETHUSDC",
            [(price, Decimal("20"))],
            [(price + Decimal("1"), Decimal("20"))],
            self.calls,
            datetime.now(timezone.utc),
        )

    def get_taker_fee_rate(self):
        return Decimal("0.001")


class FakeUniswap:
    def __init__(self):
        self.block = 100

    def current_block(self):
        self.block += 1
        return self.block

    def get_pool_state(self, block):
        now = datetime.now(timezone.utc)
        return PoolState(
            block, now, 1, 1, 1, 500, Decimal("1995"), now,
        )


class FakeOptimizer:
    def __init__(self, discovery, rechecked):
        self.discovery = discovery
        self.rechecked = rechecked
        self.evaluate_calls = []

    def optimize_adaptive(self, block, book, fee_rate):
        return OptimizationResult(self.discovery, [self.discovery])

    def evaluate(self, direction, quantity, block, book, fee_rate):
        self.evaluate_calls.append((direction, quantity, block, book.last_update_id))
        return self.rechecked


def test_positive_signal_is_immediately_rechecked_at_fixed_size(tmp_path):
    discovery = candidate("13")
    rechecked = candidate("-2")
    optimizer = FakeOptimizer(discovery, rechecked)
    binance = FakeBinance()
    config = SimpleNamespace(
        strategy=StrategyConfig(),
        monitor=MonitorConfig(
            database_path=str(tmp_path / "research.sqlite3"),
            poll_interval_seconds=1,
            latency_delays_ms=[],
            immediate_recheck_enabled=True,
        ),
    )
    store = ResearchStore(config.monitor.database_path)

    sample = MarketMonitor(config, binance, FakeUniswap(), optimizer, store).sample_once()
    _observation_id, _pool, _book, result, stale, execution = sample

    assert not stale
    assert result.best.net_profit_usdc == Decimal("13")
    assert execution.candidate.net_profit_usdc == Decimal("-2")
    assert not execution.profitable
    assert execution.latency_ms >= 0
    assert binance.calls == 2
    assert optimizer.evaluate_calls[0][0] == discovery.direction
    assert optimizer.evaluate_calls[0][1] == discovery.quantity_eth
    stored = store.connection.execute("SELECT * FROM execution_rechecks").fetchone()
    assert stored["discovery_profit_usdc"] == "13"
    assert stored["rechecked_profit_usdc"] == "-2"
    assert stored["profitable"] == 0
    store.close()


def test_no_trade_does_not_trigger_second_market_query(tmp_path):
    discovery = candidate("-1")
    optimizer = FakeOptimizer(discovery, discovery)

    def no_trade_result(block, book, fee_rate):
        from src.app.models import no_trade_candidate
        return OptimizationResult(no_trade_candidate(), [discovery])

    optimizer.optimize_adaptive = no_trade_result
    binance = FakeBinance()
    config = SimpleNamespace(
        strategy=StrategyConfig(),
        monitor=MonitorConfig(
            database_path=str(tmp_path / "research.sqlite3"),
            poll_interval_seconds=1,
            latency_delays_ms=[],
            immediate_recheck_enabled=True,
        ),
    )
    store = ResearchStore(config.monitor.database_path)
    sample = MarketMonitor(config, binance, FakeUniswap(), optimizer, store).sample_once()

    assert sample[-1] is None
    assert binance.calls == 1
    assert store.summary()["execution_rechecks"] == 0
    store.close()
