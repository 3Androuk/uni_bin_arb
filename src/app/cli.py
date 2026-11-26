import argparse
import asyncio
import json
import logging
import shutil
import sqlite3
import time
from dataclasses import asdict, replace
from pathlib import Path

from .config import load_config
from ..data.binance import BinanceReadOnlyClient
from ..data.uniswap import UniswapV3ReadOnlyClient
from ..arb.gas import DynamicGasModel
from .monitor import MarketMonitor
from .mev import MinedBlockOutcomeTracker, PendingOrderingAnalyzer
from ..arb.optimizer import BidirectionalOptimizer, build_quantity_grid
from .pending import AlchemyPendingCollector, PendingScenarioSimulator, PendingTransactionDecoder
from .paper import BinanceFirstPaperSession
from .storage import ResearchStore


def _runtime(config_path):
    config = load_config(config_path)
    binance = BinanceReadOnlyClient(config.binance)
    uniswap = UniswapV3ReadOnlyClient(config.ethereum, config.uniswap)
    gas = DynamicGasModel(uniswap.w3, config.gas)
    optimizer = BidirectionalOptimizer(uniswap, gas, config.strategy, config.inventory)
    store = ResearchStore(config.monitor.database_path)
    return config, binance, uniswap, gas, optimizer, store


def _print_sample(sample):
    observation_id, pool, book, result, stale, recheck = sample
    best = result.best
    output = {
        "observation_id": observation_id,
        "block_number": pool.block_number,
        "uniswap_price_usdc": str(pool.price_usdc_per_weth),
        "binance_best_bid": str(book.best_bid),
        "binance_best_ask": str(book.best_ask),
        "stale": stale,
        "decision": best.direction.value,
        "quantity_eth": str(best.quantity_eth),
        "estimated_profit_usdc": str(best.net_profit_usdc),
        "profit_bps": str(best.profit_bps),
    }
    if recheck is not None:
        candidate = recheck.candidate
        output["execution_recheck"] = {
            "latency_ms": recheck.latency_ms,
            "block_number": recheck.block_number,
            "stale": recheck.stale,
            "survived": recheck.profitable,
            "rechecked_profit_usdc": (
                str(candidate.net_profit_usdc) if candidate is not None else None
            ),
            "profit_change_usdc": (
                str(candidate.net_profit_usdc - best.net_profit_usdc)
                if candidate is not None else None
            ),
            "error": recheck.error,
        }
    print(json.dumps(output, indent=2))


def cmd_init(args):
    destination = Path(args.destination).resolve()
    source = Path(__file__).resolve().parents[2] / "config.example.toml"
    if destination.exists() and not args.force:
        raise FileExistsError("{} already exists; use --force to replace it".format(destination))
    shutil.copyfile(str(source), str(destination))
    print("Created {}".format(destination))


def cmd_once(args):
    config, binance, uniswap, gas, optimizer, store = _runtime(args.config)
    try:
        _print_sample(MarketMonitor(config, binance, uniswap, optimizer, store).sample_once())
    finally:
        store.close()


def cmd_monitor(args):
    config, binance, uniswap, gas, optimizer, store = _runtime(args.config)
    try:
        for sample in MarketMonitor(config, binance, uniswap, optimizer, store).run(args.iterations):
            _print_sample(sample)
    finally:
        store.close()


def cmd_paper(args):
    if args.iterations is not None and args.iterations < 1:
        raise ValueError("--iterations must be positive")
    if args.max_trades is not None and args.max_trades < 1:
        raise ValueError("--max-trades must be positive")

    config, binance, uniswap, gas, optimizer, store = _runtime(args.config)
    if not -20_000 < config.strategy.rebalancing_bps < 20_000:
        store.close()
        raise ValueError("paper price limits require rebalancing_bps between -20000 and 20000")
    inventory = replace(config.inventory)
    optimizer.inventory = inventory

    def emit(event):
        print(json.dumps(event, default=str, indent=2))

    session = BinanceFirstPaperSession(config, binance, uniswap, gas, inventory, store, emit)
    monitor = MarketMonitor(config, binance, uniswap, optimizer, store)
    emit({
        "event": "paper_session_started", "session_id": session.session_id,
        "placement": config.paper.placement, "inventory": asdict(inventory),
    })
    count = 0
    try:
        while args.iterations is None or count < args.iterations:
            started = time.monotonic()
            try:
                if session.attempt is None:
                    sample = monitor.sample_once(immediate_recheck=False)
                    _print_sample(sample)
                    session.consider(sample)
                else:
                    session.advance()
            except sqlite3.Error:
                raise
            except Exception:
                logging.getLogger(__name__).exception("paper cycle failed")
            count += 1
            if args.max_trades is not None and session.trades >= args.max_trades:
                break
            remaining = config.monitor.poll_interval_seconds - (time.monotonic() - started)
            if remaining > 0 and (args.iterations is None or count < args.iterations):
                time.sleep(remaining)
    finally:
        try:
            session.close()
            emit({
                "event": "paper_session_ended", "session_id": session.session_id,
                "paper_trades": session.trades,
                "cumulative_pnl_usdc": session.realized_pnl_usdc,
                "open_eth": session.attempt.open_eth if session.attempt else 0,
                "inventory": asdict(inventory),
            })
        finally:
            store.close()


def cmd_summary(args):
    config = load_config(args.config)
    store = ResearchStore(config.monitor.database_path)
    try:
        print(json.dumps(store.summary(), indent=2))
    finally:
        store.close()


def cmd_pending(args):
    config, binance, uniswap, gas, optimizer, store = _runtime(args.config)
    if not config.ethereum.ws_url:
        raise ValueError("ethereum.ws_url is empty; set ALCHEMY_WS_URL")
    if not config.pending.router_addresses:
        raise ValueError("pending.router_addresses is empty")
    quantities = build_quantity_grid(
        config.strategy.min_quantity_eth, config.strategy.max_quantity_eth,
        config.strategy.quantity_steps, config.strategy.grid,
    )
    simulator = PendingScenarioSimulator(config, gas)
    ordering_analyzer = (
        PendingOrderingAnalyzer(config, gas, store)
        if config.mev.enabled and config.mev.simulate_orderings else None
    )

    def process(tx, swaps):
        if not config.pending.simulate_matching_swaps and ordering_analyzer is None:
            return
        book = binance.get_order_book()
        fee = binance.get_taker_fee_rate()
        pool = uniswap.get_pool_state()
        if config.pending.simulate_matching_swaps:
            for swap in swaps:
                scenario = simulator.simulate(swap, pool, book, fee, quantities)
                store.record_scenario(scenario)
                print(json.dumps({
                    "event": "pending_single_swap_scenario",
                    "tx_hash": scenario.tx_hash, "valid": scenario.valid,
                    "baseline_price": str(scenario.baseline_price),
                    "conditional_price": str(scenario.conditional_price),
                    "price_change_bps": str(scenario.price_change_bps),
                    "reason": scenario.reason,
                }))
        if ordering_analyzer is not None:
            analysis = ordering_analyzer.analyze(
                tx, swaps, pool, book, fee, quantities
            )
            if analysis is not None:
                print(json.dumps({"event": "mev_ordering_analysis", **analysis}))

    collector = AlchemyPendingCollector(
        config.ethereum.ws_url, config.pending.router_addresses,
        PendingTransactionDecoder(), store, process,
    )

    async def run_pending_research():
        tasks = [asyncio.create_task(collector.run())]
        if config.mev.enabled and config.mev.track_mined_outcomes:
            tracker = MinedBlockOutcomeTracker(uniswap, store, config.mev)
            tasks.append(asyncio.create_task(tracker.run()))
        await asyncio.gather(*tasks)

    try:
        asyncio.run(run_pending_research())
    finally:
        store.close()


def build_parser():
    parser = argparse.ArgumentParser(description="Read-only Uniswap V3 / Binance arbitrage research")
    parser.add_argument("--config", default="config.toml", help="TOML configuration path")
    parser.add_argument("--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init-config", help="copy the sample configuration")
    init.add_argument("destination", nargs="?", default="config.toml")
    init.add_argument("--force", action="store_true")
    init.set_defaults(handler=cmd_init)
    once = sub.add_parser("once", help="record one market observation")
    once.set_defaults(handler=cmd_once)
    monitor = sub.add_parser("monitor", help="run the persistent polling monitor")
    monitor.add_argument("--iterations", type=int, default=None)
    monitor.set_defaults(handler=cmd_monitor)
    paper = sub.add_parser("paper", help="simulate a Binance fill and a next-block Uniswap hedge")
    paper.add_argument("--iterations", type=int, default=None)
    paper.add_argument("--max-trades", type=int, default=None)
    paper.set_defaults(handler=cmd_paper)
    pending = sub.add_parser("pending", help="collect/decode pending router transactions")
    pending.set_defaults(handler=cmd_pending)
    summary = sub.add_parser("summary", help="show stored research counts")
    summary.set_defaults(handler=cmd_summary)
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        args.handler(args)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        parser.exit(1, "error: {}\n".format(exc))

