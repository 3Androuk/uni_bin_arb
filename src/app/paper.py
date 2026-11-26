from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Dict, List, Optional
from uuid import uuid4

from eth_abi.exceptions import DecodingError

from .models import Candidate, Direction, Inventory, OrderBook, PoolState, ZERO
from .pending import ActiveLiquidityQuoter, PendingTransactionDecoder


BPS = Decimal("10000")
WEI = Decimal("0.000000000000000001")


@dataclass(frozen=True)
class BinanceFill:
    buy: bool
    quantity_eth: Decimal
    notional_usdc: Decimal
    fee_usdc: Decimal
    at: datetime
    book_update_id: int

    @property
    def cash_usdc(self):
        return (-self.notional_usdc if self.buy else self.notional_usdc) - self.fee_usdc


def fill_binance(book: OrderBook, buy: bool, quantity: Decimal, fee: Decimal,
                 inventory: Optional[Inventory] = None) -> BinanceFill:
    """Walk displayed depth, keeping partial fills and capping purchases by cash."""
    remaining, filled, notional = quantity, ZERO, ZERO
    budget = None
    if inventory is not None:
        if buy:
            budget = inventory.binance_usdc / (1 + fee)
        else:
            remaining = min(quantity, inventory.binance_weth)
    for price, depth in (book.asks if buy else book.bids):
        size = min(remaining, depth)
        if budget is not None:
            size = min(size, (budget - notional) / price)
        size = size.quantize(WEI, rounding=ROUND_DOWN)
        if size <= 0:
            break
        filled += size
        notional += size * price
        remaining -= size
        if remaining < WEI:
            break
    return BinanceFill(buy, filled, notional, notional * fee, book.received_at, book.last_update_id)


@dataclass(frozen=True)
class BlockQuote:
    state_block: int
    gas_block: int
    amount_usdc: Decimal
    gas_usdc: Decimal
    gas_eth: Decimal
    rebalancing_usdc: Decimal
    before_bid_usdc: Decimal
    feasible: bool


@dataclass
class PaperAttempt:
    attempt_id: str
    observation_id: int
    direction: Direction
    requested_eth: Decimal
    entry: BinanceFill
    decision_profit_usdc: Decimal
    decision_pending_hashes: List[str]
    placement: str
    builder_bid_usdc: Decimal
    bid_eth: Decimal
    entry_mid_usdc: Decimal
    open_eth: Decimal
    pnl_usdc: Decimal = ZERO
    status: str = "binance_filled"
    reason: Optional[str] = None
    submitted_at: Optional[datetime] = None
    target_block: Optional[int] = None
    bid_cap_usdc: Optional[Decimal] = None
    price_limit_usdc: Optional[Decimal] = None
    parent_quote: Optional[BlockQuote] = None
    placement_quotes: Dict[str, BlockQuote] = field(default_factory=dict)
    quote_errors: Dict[str, str] = field(default_factory=dict)
    unwind_fills: List[BinanceFill] = field(default_factory=list)


class BinanceFirstPaperSession:
    """Binance inventory moves at entry; DEX and unwind outcomes settle it separately."""

    def __init__(self, config, binance, uniswap, gas, inventory, store, emit, *, now=None):
        self.config = config
        self.settings = config.paper
        self.binance, self.uniswap, self.gas = binance, uniswap, gas
        self.inventory, self.store, self.emit = inventory, store, emit
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.session_id = uuid4().hex
        self.attempt = None
        self.realized_pnl_usdc = ZERO
        self.trades = 0
        self.decoder = PendingTransactionDecoder()

    def _fresh_book(self):
        book = self.binance.get_order_book()
        if abs((self.now() - book.received_at).total_seconds()) > self.config.monitor.max_market_age_seconds:
            raise ValueError("stale Binance order book")
        return book

    def _record(self, event):
        attempt = self.attempt
        snapshot = asdict(attempt)
        trade_id = self.store.save_cex_first_attempt(
            self.session_id, snapshot, self.realized_pnl_usdc, asdict(self.inventory), self.now(),
        )
        self.emit({
            "event": event, "session_id": self.session_id, **snapshot,
            "paper_trade_id": trade_id, "cumulative_pnl_usdc": self.realized_pnl_usdc,
        })

    def _pending_states(self, pool: PoolState, as_of: datetime):
        if self.settings.pending_weight == 0 or pool.block_timestamp is None or not self.config.mev.enabled:
            return []
        uni = self.config.uniswap
        since = max(
            pool.block_timestamp, as_of - timedelta(seconds=self.config.mev.ordering_window_seconds),
        )
        states = []
        for tx in self.store.recent_pending_transactions(
            since, as_of, self.config.mev.max_ordering_transactions,
        ):
            try:
                swaps = self.decoder.decode(tx)
                # One direct pool swap per scenario, no assumptions about unrelated commands.
                if len(swaps) != 1:
                    continue
                swap = swaps[0]
                if len(swap.path) != 2 or swap.fee != pool.fee:
                    continue
                token = (swap.token_in if swap.exact_input else swap.token_out).lower()
                if token == uni.token0_address.lower():
                    notional = Decimal(swap.amount_specified_raw) / Decimal(10 ** uni.token0_decimals)
                elif token == uni.token1_address.lower():
                    notional = (Decimal(swap.amount_specified_raw) / Decimal(10 ** uni.token1_decimals)
                                * pool.price_usdc_per_weth)
                else:
                    continue
                if not ZERO < notional <= self.config.pending.max_scenario_notional_usdc:
                    continue
                base = ActiveLiquidityQuoter(
                    pool.sqrt_price_x96, pool.liquidity, pool.fee,
                    uni.token0_decimals, uni.token1_decimals,
                )
                scenario = base.apply(swap, uni.token0_address, uni.token1_address)
                states.append((swap.tx_hash, scenario))
            except (DecodingError, ValueError, ArithmeticError):
                continue
        return states

    def _expected(self, baseline, conditional):
        if not conditional:
            return baseline
        weight = self.settings.pending_weight
        return baseline * (1 - weight) + weight * sum(conditional, ZERO) / len(conditional)

    def _required(self, buy_notional):
        strategy = self.config.strategy
        return max(strategy.minimum_profit_usdc, buy_notional * strategy.minimum_profit_bps / BPS)

    def _mark(self, fill, mid, state_block, gas_block, *, quoter=None):
        quoter = self.uniswap if quoter is None else quoter
        quote = (quoter.quote_sell_eth if fill.buy else quoter.quote_buy_eth)(
            fill.quantity_eth, state_block,
        )
        gas = self.gas.estimate(quote.gas_estimate, mid, gas_block)
        strategy = self.config.strategy
        rebalance = (strategy.rebalancing_fixed_usdc
                     + (quote.quote_usdc + fill.notional_usdc) * strategy.rebalancing_bps / (2 * BPS))
        dex_cash = quote.quote_usdc if fill.buy else -quote.quote_usdc
        feasible = (self.inventory.uniswap_native_eth >= gas.cost_eth + self.settings.builder_bid_usdc / mid
                    and (self.inventory.uniswap_weth >= fill.quantity_eth if fill.buy
                         else self.inventory.uniswap_usdc >= quote.quote_usdc))
        return BlockQuote(state_block, gas_block, quote.quote_usdc, gas.cost_usdc, gas.cost_eth,
                          rebalance, fill.cash_usdc + dex_cash - gas.cost_usdc - rebalance, feasible)

    def _conditional_profits(self, fill, mid, block, states, baseline):
        values = []
        for _tx_hash, quoter in states:
            try:
                mark = self._mark(fill, mid, block, block, quoter=quoter)
                values.append(mark.before_bid_usdc if mark.feasible else baseline)
            except (ValueError, ArithmeticError):
                values.append(baseline)
        return values

    def _within_unwind_limit(self, entry, book, fee):
        reverse = fill_binance(book, not entry.buy, entry.quantity_eth, fee)
        adverse_move = reverse.notional_usdc * (1 + fee) * self.settings.unwind_stress_bps / BPS
        return (reverse.quantity_eth == entry.quantity_eth
                and -(entry.cash_usdc + reverse.cash_usdc - adverse_move)
                <= self.settings.max_unwind_loss_usdc)

    def _choose(self, candidates: List[Candidate], pool, book, fee):
        states = self._pending_states(pool, book.received_at)
        best = None
        for candidate in candidates:
            gas_with_bid = candidate.gas_cost_eth + self.settings.builder_bid_usdc / book.mid
            if not candidate.feasible or gas_with_bid > self.inventory.uniswap_native_eth:
                continue
            buy = candidate.direction == Direction.BUY_BINANCE_SELL_UNISWAP
            fill = fill_binance(book, buy, candidate.quantity_eth, fee, self.inventory)
            if fill.quantity_eth != candidate.quantity_eth or not self._within_unwind_limit(fill, book, fee):
                continue
            expected = self._expected(candidate.net_profit_usdc, self._conditional_profits(
                fill, book.mid, pool.block_number, states, candidate.net_profit_usdc,
            )) - self.settings.builder_bid_usdc
            if (expected >= self._required(candidate.gross_buy_usdc)
                    and (best is None or expected > best[1])):
                best = (candidate, expected, [tx_hash for tx_hash, _ in states])
        return best

    def consider(self, sample):
        observation_id, pool, book, result, stale, _recheck = sample
        if self.attempt is not None or stale:
            return
        fee = self.binance.get_taker_fee_rate()
        selection = self._choose(result.candidates, pool, book, fee)
        if selection is None:
            return
        chosen, expected, hashes = selection
        book = self._fresh_book()
        buy = chosen.direction == Direction.BUY_BINANCE_SELL_UNISWAP
        fill = fill_binance(book, buy, chosen.quantity_eth, fee, self.inventory)
        # Recheck the downside budget using the fresh proposed fill before committing it.
        reason = None
        if fill.quantity_eth == 0:
            reason = "no fill from available Binance depth or inventory"
        elif not self._within_unwind_limit(fill, book, fee):
            reason = "unwind loss/depth limit"
            fill = BinanceFill(buy, ZERO, ZERO, ZERO, book.received_at, book.last_update_id)
        self.attempt = PaperAttempt(
            uuid4().hex, observation_id, chosen.direction, chosen.quantity_eth, fill, expected,
            hashes, self.settings.placement, self.settings.builder_bid_usdc,
            self.settings.builder_bid_usdc / book.mid, book.mid,
            fill.quantity_eth if fill.buy else -fill.quantity_eth,
        )
        if reason is not None:
            self.attempt.reason = reason
            self.attempt.status = "no_binance_fill"
            self._record("paper_binance_no_fill")
            self.attempt = None
            return
        self._apply_binance(fill)
        self._record("paper_binance_fill")
        self._plan(book.mid)

    def _apply_binance(self, fill):
        self.inventory.binance_usdc += fill.cash_usdc
        self.inventory.binance_weth += fill.quantity_eth if fill.buy else -fill.quantity_eth

    def _price_limit(self, entry, mark, bid):
        strategy = self.config.strategy
        rate = strategy.rebalancing_bps / (2 * BPS)
        costs = entry.fee_usdc + mark.gas_usdc + strategy.rebalancing_fixed_usdc + bid
        if entry.buy:
            return (entry.notional_usdc * (1 + rate) + costs + self._required(entry.notional_usdc)) / (1 - rate)
        proceeds = entry.notional_usdc * (1 - rate) - costs
        return min((proceeds - strategy.minimum_profit_usdc) / (1 + rate),
                   proceeds / (1 + rate + strategy.minimum_profit_bps / BPS))

    def _plan(self, mid):
        attempt = self.attempt
        try:
            block = self.uniswap.latest_block()
            pool = self.uniswap.get_pool_state(block)
            as_of = self.now()
            if (pool.block_timestamp is None or
                    abs((as_of - pool.block_timestamp).total_seconds())
                    > self.config.monitor.max_market_age_seconds):
                raise ValueError("stale parent block")
            parent = self._mark(attempt.entry, mid, block, block)
            states = self._pending_states(pool, as_of)
            expected = self._expected(parent.before_bid_usdc, self._conditional_profits(
                attempt.entry, mid, block, states, parent.before_bid_usdc,
            ))
        except Exception as exc:
            self._start_unwind("Uniswap preparation failed: {}".format(exc))
            return
        attempt.parent_quote = parent
        buy_notional = attempt.entry.notional_usdc if attempt.entry.buy else parent.amount_usdc
        attempt.bid_cap_usdc = expected - self._required(buy_notional)
        attempt.price_limit_usdc = self._price_limit(attempt.entry, parent, attempt.builder_bid_usdc)
        if (not parent.feasible or attempt.builder_bid_usdc > attempt.bid_cap_usdc
                or attempt.price_limit_usdc <= 0):
            self._start_unwind("Uniswap inventory, bid or swap-price limit")
            return
        attempt.submitted_at = self.now()
        attempt.target_block = block + 1
        attempt.status = "waiting_for_block"
        self._record("paper_waiting_for_block")

    def advance(self):
        attempt = self.attempt
        if attempt is None:
            return
        if attempt.status == "unwinding":
            self._unwind()
            return
        if attempt.status == "binance_filled":
            self._start_unwind("Uniswap preparation interrupted")
            return
        elapsed = (self.now() - attempt.submitted_at).total_seconds()
        if elapsed >= self.settings.block_timeout_seconds:
            self._start_unwind("target block timed out")
            return
        if self.uniswap.latest_block() < attempt.target_block:
            return
        target = attempt.target_block
        pool = self.uniswap.get_pool_state(target)
        if pool.block_timestamp is None or pool.block_timestamp <= attempt.submitted_at:
            self._start_unwind("target block had already started at simulated submission")
            return
        mid = attempt.entry_mid_usdc
        for placement, state_block in (("early", target - 1), ("late", target)):
            try:
                attempt.placement_quotes[placement] = self._mark(attempt.entry, mid, state_block, target)
            except Exception as exc:
                attempt.quote_errors[placement] = str(exc)
        if attempt.placement == "miss":
            self._start_unwind("simulated next-block miss")
            return
        mark = attempt.placement_quotes.get(attempt.placement)
        if mark is None or not self._acceptable(attempt, mark):
            self._start_unwind("Uniswap quote unavailable or outside execution limits")
            return
        self._settle_uniswap(mark)

    def _acceptable(self, attempt, mark):
        limit = attempt.price_limit_usdc
        if attempt.entry.buy:
            price_ok = mark.amount_usdc >= limit
            buy_notional = attempt.entry.notional_usdc
        else:
            price_ok = mark.amount_usdc <= limit
            buy_notional = mark.amount_usdc
        return (mark.feasible and price_ok
                and mark.before_bid_usdc - attempt.builder_bid_usdc >= self._required(buy_notional))

    def _settle_uniswap(self, mark):
        attempt = self.attempt
        dex_sign = Decimal("-1") if attempt.entry.buy else Decimal("1")
        self.inventory.uniswap_weth += dex_sign * attempt.entry.quantity_eth
        self.inventory.uniswap_usdc -= dex_sign * mark.amount_usdc
        self.inventory.uniswap_native_eth -= mark.gas_eth + attempt.bid_eth
        attempt.open_eth = ZERO
        attempt.pnl_usdc = mark.before_bid_usdc - attempt.builder_bid_usdc
        self.realized_pnl_usdc += attempt.pnl_usdc
        attempt.status = "filled_" + attempt.placement
        self.trades += 1
        self._record("paper_fill")
        self.attempt = None

    def _start_unwind(self, reason):
        self.attempt.status = "unwinding"
        self.attempt.reason = reason
        self._record("paper_unwind_needed")

    def _unwind(self):
        attempt = self.attempt
        book = self._fresh_book()
        if attempt.unwind_fills and book.last_update_id <= attempt.unwind_fills[-1].book_update_id:
            return  # the previous simulated fill already consumed this snapshot
        fill = fill_binance(
            book, not attempt.entry.buy, abs(attempt.open_eth),
            self.binance.get_taker_fee_rate(), self.inventory,
        )
        if fill.quantity_eth == 0:
            return
        self._apply_binance(fill)
        attempt.open_eth += fill.quantity_eth if fill.buy else -fill.quantity_eth
        attempt.unwind_fills.append(fill)
        matched_entry_cash = attempt.entry.cash_usdc * fill.quantity_eth / attempt.entry.quantity_eth
        realized = matched_entry_cash + fill.cash_usdc
        attempt.pnl_usdc += realized
        self.realized_pnl_usdc += realized
        if attempt.open_eth == 0:
            attempt.status = "unwound"
        self._record("paper_unwind_fill")
        if attempt.open_eth == 0:
            self.attempt = None

    def close(self):
        if self.attempt is not None and self.attempt.open_eth != ZERO:
            self.attempt.reason = self.attempt.reason or "session ended with open exposure"
            self.attempt.status = "open_at_shutdown"
            self._record("paper_open_exposure")
