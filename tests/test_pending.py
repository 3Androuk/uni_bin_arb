from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from eth_abi import encode

from src.app.config import MevConfig, StrategyConfig
from src.app.mev import MinedBlockOutcomeTracker, PendingOrderingAnalyzer, SWAP_TOPIC
from src.app.models import Inventory, OrderBook, PendingSwap, PoolState
from src.app.pending import (
    EXECUTE_WITH_DEADLINE, ActiveLiquidityQuoter, PendingTransactionDecoder, decode_v3_path,
)
from src.app.storage import ResearchStore
from src.arb.gas import FixedGasModel


USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"


def path(token_in, fee, token_out):
    return bytes.fromhex(token_in[2:]) + fee.to_bytes(3, "big") + bytes.fromhex(token_out[2:])


def test_decodes_universal_router_v3_exact_input():
    route = path(USDC, 500, WETH)
    command_input = encode(
        ["address", "uint256", "uint256", "bytes", "bool"],
        ["0x0000000000000000000000000000000000000001", 2_000_000_000, 900_000_000_000_000_000, route, True],
    )
    payload = encode(["bytes", "bytes[]", "uint256"], [b"\x00", [command_input], 2_000_000_000])
    tx = {"hash": "0xabc", "to": "0x0000000000000000000000000000000000000002",
          "input": "0x" + (EXECUTE_WITH_DEADLINE + payload).hex()}
    swaps = PendingTransactionDecoder().decode(tx)
    assert len(swaps) == 1
    assert swaps[0].exact_input
    assert swaps[0].fee == 500
    assert swaps[0].token_in.lower() == USDC.lower()
    assert swaps[0].token_out.lower() == WETH.lower()


def test_exact_output_path_is_reversed_to_trade_direction():
    tokens, fees = decode_v3_path(path(WETH, 500, USDC), exact_input=False)
    assert tokens[0].lower() == USDC.lower()
    assert tokens[-1].lower() == WETH.lower()
    assert fees == [500]


def test_active_liquidity_price_moves_in_expected_directions():
    sqrt_x96 = int((Decimal("0.0005").sqrt()) * Decimal(2 ** 96) / Decimal(10 ** 6))
    # Use a realistic on-chain-scale sqrt directly: sqrt(raw token1/token0).
    sqrt_x96 = int((Decimal("500000000").sqrt()) * Decimal(2 ** 96))
    base = ActiveLiquidityQuoter(sqrt_x96, 10 ** 18, 500)
    buy_weth = PendingSwap("0x1", "0xrouter", "0x", 0, USDC, WETH, 500, True,
                           1_000_000_000, 0, [USDC, WETH], datetime.now(timezone.utc))
    sell_weth = PendingSwap("0x2", "0xrouter", "0x", 0, WETH, USDC, 500, True,
                            10 ** 18, 0, [WETH, USDC], datetime.now(timezone.utc))
    assert base.apply(buy_weth, USDC, WETH).price > base.price
    assert base.apply(sell_weth, USDC, WETH).price < base.price


def test_pending_outcomes_track_replacement_and_inclusion(tmp_path):
    store = ResearchStore(str(tmp_path / "research.sqlite3"))
    first = {
        "hash": "0xaaa", "from": "0x0000000000000000000000000000000000000001",
        "nonce": "0x7", "to": "0xrouter", "input": "0x",
    }
    replacement = {**first, "hash": "0xbbb"}
    store.record_pending(first, [])
    store.record_pending(replacement, [])

    original = store.connection.execute(
        "SELECT * FROM pending_outcomes WHERE tx_hash='0xaaa'"
    ).fetchone()
    assert original["status"] == "replaced"
    assert original["replaced_by_hash"] == "0xbbb"
    assert set(store.active_pending_hashes(datetime.min.replace(tzinfo=timezone.utc))) == {
        "0xaaa", "0xbbb"
    }

    included_at = datetime.now(timezone.utc)
    store.mark_pending_included("0xaaa", 100, 3, included_at, 1, 25_000_000_000)
    mined = store.connection.execute(
        "SELECT * FROM pending_outcomes WHERE tx_hash='0xaaa'"
    ).fetchone()
    assert mined["status"] == "included"
    assert mined["included_block"] == 100
    assert mined["transaction_index"] == 3
    losing_replacement = store.connection.execute(
        "SELECT * FROM pending_outcomes WHERE tx_hash='0xbbb'"
    ).fetchone()
    assert losing_replacement["status"] == "replaced"
    assert losing_replacement["replaced_by_hash"] == "0xaaa"
    store.close()


def _mev_config():
    return SimpleNamespace(
        uniswap=SimpleNamespace(
            token0_address=USDC, token1_address=WETH,
            token0_decimals=6, token1_decimals=18, pool_fee=500,
        ),
        pending=SimpleNamespace(max_scenario_notional_usdc=Decimal("1000000")),
        mev=MevConfig(max_ordering_transactions=4, max_orderings=24),
        strategy=StrategyConfig(
            min_quantity_eth=Decimal("0.1"), max_quantity_eth=Decimal("0.1"),
            quantity_steps=1, minimum_profit_usdc=Decimal("0"),
            minimum_profit_bps=Decimal("0"), rebalancing_bps=Decimal("0"),
        ),
        inventory=Inventory(
            Decimal("100000"), Decimal("50"), Decimal("1"),
            Decimal("100000"), Decimal("50"),
        ),
    )


def test_ordering_analyzer_preserves_transactions_and_tests_permutations(tmp_path):
    store = ResearchStore(str(tmp_path / "research.sqlite3"))
    config = _mev_config()
    analyzer = PendingOrderingAnalyzer(config, FixedGasModel(0, 0), store)
    now = datetime.now(timezone.utc)
    sqrt_x96 = int((Decimal("500000000").sqrt()) * Decimal(2 ** 96))
    pool = PoolState(10, now, sqrt_x96, 0, 10 ** 24, 500, Decimal("2000"), now)
    book = OrderBook(
        "ETHUSDC", [(Decimal("2000"), Decimal("20"))],
        [(Decimal("2001"), Decimal("20"))], 1, now,
    )
    buy = PendingSwap(
        "0x1", "0xrouter", "0x", 0, USDC, WETH, 500, True,
        1_000_000_000, 0, [USDC, WETH], now,
    )
    sell = PendingSwap(
        "0x2", "0xrouter", "0x", 0, WETH, USDC, 500, True,
        10 ** 18, 0, [WETH, USDC], now,
    )
    analyzer.analyze(
        {"hash": "0x1", "from": "0x01", "nonce": 1}, [buy],
        pool, book, Decimal("0"), [Decimal("0.1")],
    )
    result = analyzer.analyze(
        {"hash": "0x2", "from": "0x02", "nonce": 1}, [sell],
        pool, book, Decimal("0"), [Decimal("0.1")],
    )

    assert result["buffered_transactions"] == 2
    assert result["orderings"] == 5  # none, each alone, and both possible orders
    rows = store.connection.execute(
        "SELECT ordering_json FROM mev_ordering_scenarios WHERE scenario_group=?",
        (result["scenario_group"],),
    ).fetchall()
    assert len(rows) == 5
    assert {row["ordering_json"] for row in rows} >= {'["0x1", "0x2"]', '["0x2", "0x1"]'}
    store.close()


def test_decodes_mined_uniswap_swap_log():
    sender = bytes.fromhex("00" * 12 + "11" * 20)
    recipient = bytes.fromhex("00" * 12 + "22" * 20)
    log = {
        "transactionHash": bytes.fromhex("aa" * 32),
        "logIndex": 4,
        "blockNumber": 10,
        "transactionIndex": 2,
        "topics": [bytes.fromhex(SWAP_TOPIC[2:]), sender, recipient],
        "data": encode(
            ["int256", "int256", "uint160", "uint128", "int24"],
            [-100, 200, 123456, 987654, -42],
        ),
    }
    tracker = MinedBlockOutcomeTracker(SimpleNamespace(), None, MevConfig())
    event = tracker._decode_swap_log(log, datetime.now(timezone.utc))
    assert event["transaction_index"] == 2
    assert event["amount0_raw"] == -100
    assert event["sqrt_price_x96"] == 123456
    assert event["tick"] == -42

