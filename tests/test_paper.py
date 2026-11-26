import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.app import cli
from src.app.config import MevConfig, MonitorConfig, PaperConfig, StrategyConfig
from src.app.models import Inventory, OrderBook, PendingSwap, PoolState, SwapQuote
from src.app.monitor import MarketMonitor
from src.app.paper import BinanceFirstPaperSession, fill_binance
from src.app.storage import ResearchStore
from src.arb.gas import FixedGasModel
from src.arb.optimizer import BidirectionalOptimizer


D = Decimal


class PaperMarket:
    def __init__(self):
        self.now = datetime.now(timezone.utc)
        self.parent_at = self.now - timedelta(seconds=2)
        self.head = 100
        self.parent_sell = D("2015")
        self.target_sell = D("2012")
        self.dex_buy = D("2020")
        self.quote_calls = []
        self.set_book()

    def set_book(self, *, bid="2000", ask="2001", bid_depth="20", ask_depth="20"):
        update = self.book.last_update_id + 1 if hasattr(self, "book") else 1
        self.book = OrderBook(
            "ETHUSDC", [(D(bid), D(bid_depth))], [(D(ask), D(ask_depth))], update, self.now,
        )

    def get_order_book(self):
        return self.book

    def get_taker_fee_rate(self):
        return D("0.001")

    def current_block(self):
        return self.head

    latest_block = current_block

    def get_pool_state(self, block):
        timestamp = self.parent_at if block == 100 else self.now
        return PoolState(block, self.now, 1, 0, 1, 500, D("2015"), timestamp)

    def quote_sell_eth(self, quantity, block):
        self.quote_calls.append(("sell", quantity, block))
        price = self.parent_sell if block == 100 else self.target_sell
        return SwapQuote("sell", quantity, price * quantity, price, 100_000, 1, block_number=block)

    def quote_buy_eth(self, quantity, block):
        self.quote_calls.append(("buy", quantity, block))
        return SwapQuote("buy", quantity, self.dex_buy * quantity, self.dex_buy,
                         100_000, 1, block_number=block)

    def publish(self, head=101):
        self.head = head
        self.now += timedelta(seconds=12)


@pytest.fixture
def setup_paper(tmp_path):
    store = ResearchStore(str(tmp_path / "research.sqlite3"))
    market = PaperMarket()
    config = SimpleNamespace(
        paper=PaperConfig(builder_bid_usdc=D("1"), pending_weight=D("0")),
        monitor=MonitorConfig(poll_interval_seconds=0, latency_delays_ms=[]),
        strategy=StrategyConfig(
            search_mode="exhaustive", min_quantity_eth=D("1"), max_quantity_eth=D("1"),
            quantity_steps=1, rebalancing_bps=D("0"),
        ),
        inventory=Inventory(D("10000"), D("10"), D("1"), D("10000"), D("10")),
        mev=MevConfig(),
    )
    gas = FixedGasModel(D("1"), D("0.0005"))
    optimizer = BidirectionalOptimizer(market, gas, config.strategy, config.inventory)
    monitor = MarketMonitor(config, market, market, optimizer, store)
    yield store, market, config, gas, optimizer, monitor
    store.close()


def make_session(setup_paper, placement="late"):
    store, market, config, gas, _optimizer, monitor = setup_paper
    config.paper = replace(config.paper, placement=placement)
    events = []
    session = BinanceFirstPaperSession(
        config, market, market, gas, config.inventory, store, events.append, now=lambda: market.now,
    )
    return session, events, monitor


@pytest.mark.parametrize(
    "placement, expected",
    [("early", D("3.9995")), ("late", D("2.4995"))],
)
def test_partial_binance_fill_is_fixed_for_both_block_quotes(setup_paper, placement, expected):
    store, market, *_ = setup_paper
    session, events, monitor = make_session(setup_paper, placement)
    sample = monitor.sample_once(immediate_recheck=False)
    market.set_book(ask_depth="0.5")
    session.consider(sample)

    attempt = session.attempt
    assert attempt.requested_eth == 1
    assert attempt.entry.quantity_eth == D("0.5")
    assert attempt.target_block == 101
    assert attempt.bid_cap_usdc > D("1")
    assert session.inventory.binance_weth == D("10.5")
    assert session.inventory.uniswap_weth == D("10")
    session.advance()
    assert attempt.status == "waiting_for_block"

    market.publish(head=102)  # Poll jumps. The quote must still be pinned to target 101.
    session.advance()
    assert session.attempt is None
    assert session.inventory.uniswap_weth == D("9.5")
    assert session.realized_pnl_usdc == expected
    assert [label for label in attempt.placement_quotes] == ["early", "late"]
    assert ("sell", D("0.5"), 100) in market.quote_calls
    assert ("sell", D("0.5"), 101) in market.quote_calls
    assert ("sell", D("0.5"), 102) not in market.quote_calls
    row = store.connection.execute("SELECT * FROM paper_cex_attempts").fetchone()
    assert row["status"] == "filled_" + placement
    assert row["paper_trade_id"]
    assert store.summary()["paper_trades"] == 1
    assert events[-1]["event"] == "paper_fill"


@pytest.mark.parametrize("placement", ["miss", "late"])
def test_miss_or_bad_price_unwinds_in_parts(setup_paper, placement):
    store, market, *_ = setup_paper
    session, events, monitor = make_session(setup_paper, placement)
    market.target_sell = D("1995")
    sample = monitor.sample_once(immediate_recheck=False)
    market.set_book(ask_depth="0.5")
    session.consider(sample)
    market.publish()
    session.advance()
    assert session.attempt.status == "unwinding"
    assert session.inventory.uniswap_weth == D("10")
    assert session.inventory.uniswap_native_eth == D("1")

    market.set_book(bid="1999", bid_depth="0.25")
    session.advance()
    assert session.attempt.open_eth == D("0.25")
    assert session.realized_pnl_usdc == D("-1.5")
    session.advance()  # Cannot refill from the identical depth snapshot.
    assert session.attempt.open_eth == D("0.25")
    market.set_book(bid="1999", bid_depth="0.25")
    session.advance()
    assert session.attempt is None
    assert session.inventory.binance_weth == D("10")
    assert session.realized_pnl_usdc == D("-3")
    assert store.summary()["paper_trades"] == 0
    row = store.connection.execute("SELECT * FROM paper_cex_attempts").fetchone()
    assert row["status"] == "unwound"
    assert len(json.loads(row["details_json"])["unwind_fills"]) == 2
    assert events[-1]["event"] == "paper_unwind_fill"


def test_binance_sell_first_buys_same_size_on_uniswap(setup_paper):
    _store, market, *_ = setup_paper
    session, _events, monitor = make_session(setup_paper)
    market.parent_sell = D("1980")
    market.dex_buy = D("1981")
    session.consider(monitor.sample_once(immediate_recheck=False))
    assert not session.attempt.entry.buy
    assert session.attempt.open_eth == D("-1")
    market.publish()
    session.advance()
    assert session.inventory.binance_weth == D("9")
    assert session.inventory.uniswap_weth == D("11")
    assert session.realized_pnl_usdc == D("15")


def test_pending_scenario_can_pass_when_current_spread_does_not(setup_paper, monkeypatch):
    _store, market, config, *_ = setup_paper
    config.paper = replace(config.paper, pending_weight=D("0.5"))
    session, _events, monitor = make_session(setup_paper)
    market.parent_sell = D("2002")
    mock_quoter = SimpleNamespace(
        quote_sell_eth=lambda q, block: SwapQuote("sell", q, q * 2020, D("2020"), 1, 1),
        quote_buy_eth=market.quote_buy_eth,
    )
    monkeypatch.setattr(session, "_pending_states", lambda *args: [("0xseen", mock_quoter)])
    sample = monitor.sample_once(immediate_recheck=False)
    assert not sample[3].should_trade
    session.consider(sample)
    assert session.attempt.status == "waiting_for_block"
    assert session.attempt.decision_pending_hashes == ["0xseen"]


def test_pending_query_excludes_old_future_and_included_transactions(setup_paper):
    store, market, *_ = setup_paper
    for tx_hash, offset in (("old", -8), ("recent", -1), ("included", -1), ("future", 1)):
        observed_at = market.now + timedelta(seconds=offset)
        swap = PendingSwap(
            tx_hash, "router", "selector", None, "USDC", "WETH", 500,
            True, 100, 0, ["USDC", "WETH"], observed_at,
        )
        store.record_pending({"hash": tx_hash, "to": "router"}, [swap])
    store.mark_pending_included("included", 100, 0, market.now, 1, 1)
    rows = store.recent_pending_transactions(market.parent_at, market.now, limit=4)
    assert [row["hash"] for row in rows] == ["recent"]


def test_timeout_and_shutdown_preserve_open_binance_exposure(setup_paper):
    store, market, *_ = setup_paper
    session, _events, monitor = make_session(setup_paper)
    session.consider(monitor.sample_once(immediate_recheck=False))
    market.now += timedelta(seconds=37)
    session.advance()
    assert session.attempt.reason == "target block timed out"
    session.close()
    row = store.connection.execute("SELECT * FROM paper_cex_attempts").fetchone()
    assert row["status"] == "open_at_shutdown"
    assert D(row["open_eth"]) == 1
    assert row["paper_trade_id"] is None


def test_binance_buy_does_not_exceed_cash_with_fee(setup_paper):
    _store, market, config, *_ = setup_paper
    inventory = replace(config.inventory, binance_usdc=D("1001"))
    fill = fill_binance(market.book, True, D("1"), D("0.001"), inventory)
    assert 0 < fill.quantity_eth < 1
    assert -fill.cash_usdc <= inventory.binance_usdc


def test_zero_binance_fill_never_opens_exposure(setup_paper):
    store, market, *_ = setup_paper
    session, events, monitor = make_session(setup_paper)
    sample = monitor.sample_once(immediate_recheck=False)
    market.set_book(ask_depth="0")
    session.consider(sample)
    assert session.attempt is None
    assert session.inventory.binance_weth == D("10")
    row = store.connection.execute("SELECT * FROM paper_cex_attempts").fetchone()
    assert row["status"] == "no_binance_fill"
    assert D(row["open_eth"]) == 0
    assert events[-1]["event"] == "paper_binance_no_fill"


def test_paper_command_persists_open_position_on_bounded_run(setup_paper, monkeypatch, capsys):
    store, market, config, gas, optimizer, _monitor = setup_paper
    db = str(store.path)
    monkeypatch.setattr(
        cli, "_runtime", lambda path: (config, market, market, gas, optimizer, ResearchStore(db)),
    )
    cli.cmd_paper(SimpleNamespace(config="unused", iterations=1, max_trades=None))
    row = store.connection.execute("SELECT * FROM paper_cex_attempts").fetchone()
    assert row["status"] == "open_at_shutdown"
    output = capsys.readouterr().out
    assert "paper_binance_fill" in output
    assert "paper_open_exposure" in output
