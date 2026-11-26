import logging
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from .models import Direction, ExecutionRecheck
from ..arb.optimizer import build_quantity_grid


LOGGER = logging.getLogger(__name__)


class MarketMonitor:
    def __init__(self, config, binance, uniswap, optimizer, store):
        self.config = config
        self.binance = binance
        self.uniswap = uniswap
        self.optimizer = optimizer
        self.store = store
        self.quantities = build_quantity_grid(
            config.strategy.min_quantity_eth, config.strategy.max_quantity_eth,
            config.strategy.quantity_steps, config.strategy.grid,
        )

    def sample_once(self, *, immediate_recheck=True):
        book = self.binance.get_order_book()
        block = self.uniswap.current_block()
        pool = self.uniswap.get_pool_state(block)
        fee_rate = self.binance.get_taker_fee_rate()
        pool_time = pool.block_timestamp or pool.observed_at
        market_age_ms = int(abs((book.received_at - pool_time).total_seconds()) * 1000)
        stale = market_age_ms > int(self.config.monitor.max_market_age_seconds * 1000)
        if self.config.strategy.search_mode == "adaptive":
            result = self.optimizer.optimize_adaptive(block, book, fee_rate)
        else:
            result = self.optimizer.optimize(self.quantities, block, book, fee_rate)

        # Keep the selected direction and quantity fixed, then refresh both venues
        # before any database work so this measures the earliest practical reprice.
        recheck = None
        if (immediate_recheck and result.should_trade and not stale
                and self.config.monitor.immediate_recheck_enabled):
            recheck = self._execution_recheck(result.best, result.evaluated_at, fee_rate)

        observation_id = self.store.record_observation(
            pool, book, fee_rate, result, market_age_ms, stale,
            metadata={"last_update_id": book.last_update_id},
        )
        if recheck is not None:
            self.store.record_execution_recheck(observation_id, result.best, recheck)

        self._evaluate_due(observation_id, book, block, fee_rate, result.evaluated_at)
        if result.should_trade and not stale:
            self.store.schedule_paper_signals(
                observation_id, result.best, result.evaluated_at,
                self.config.monitor.latency_delays_ms,
            )
        return observation_id, pool, book, result, stale, recheck

    def _execution_recheck(self, discovery, decision_at, fee_rate):
        """Reprice the chosen direction and size using immediately refreshed markets."""
        started = time.monotonic()
        try:
            book = self.binance.get_order_book()
            block = self.uniswap.current_block()
            pool = self.uniswap.get_pool_state(block)
            candidate = self.optimizer.evaluate(
                discovery.direction, discovery.quantity_eth, block, book, fee_rate,
            )
            evaluated_at = datetime.now(timezone.utc)
            pool_time = pool.block_timestamp or pool.observed_at
            market_age_ms = int(abs((book.received_at - pool_time).total_seconds()) * 1000)
            stale = market_age_ms > int(self.config.monitor.max_market_age_seconds * 1000)
            recheck = ExecutionRecheck(
                decision_at=decision_at,
                evaluated_at=evaluated_at,
                latency_ms=max(0, int((time.monotonic() - started) * 1000)),
                block_number=block,
                market_age_ms=market_age_ms,
                binance_best_bid=book.best_bid,
                binance_best_ask=book.best_ask,
                uniswap_price=pool.price_usdc_per_weth,
                stale=stale,
                candidate=candidate,
            )
        except Exception as exc:
            evaluated_at = datetime.now(timezone.utc)
            recheck = ExecutionRecheck(
                decision_at=decision_at,
                evaluated_at=evaluated_at,
                latency_ms=max(0, int((time.monotonic() - started) * 1000)),
                block_number=None,
                market_age_ms=None,
                binance_best_bid=None,
                binance_best_ask=None,
                uniswap_price=None,
                stale=True,
                candidate=None,
                error=str(exc),
            )
            LOGGER.exception("immediate execution recheck failed")
        return recheck

    def _evaluate_due(self, observation_id, book, block, fee_rate, evaluated_at):
        for signal in self.store.due_signals(evaluated_at):
            try:
                candidate = self.optimizer.evaluate(
                    Direction(signal["direction"]), Decimal(signal["quantity_eth"]),
                    block, book, fee_rate,
                )
                self.store.record_latency(signal, observation_id, evaluated_at, candidate)
            except Exception as exc:
                self.store.record_latency(signal, observation_id, evaluated_at, None, str(exc))

    def run(self, iterations: Optional[int] = None):
        count = 0
        while iterations is None or count < iterations:
            started = time.monotonic()
            try:
                yield self.sample_once()
            except KeyboardInterrupt:
                return
            except Exception:
                LOGGER.exception("monitor sample failed")
            count += 1
            remaining = self.config.monitor.poll_interval_seconds - (time.monotonic() - started)
            if remaining > 0 and (iterations is None or count < iterations):
                time.sleep(remaining)

