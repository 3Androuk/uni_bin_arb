import asyncio
import itertools
import logging
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from statistics import median
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

from eth_abi import decode
from eth_utils import keccak

from .models import PendingSwap, PoolState
from .pending import ActiveLiquidityQuoter
from ..arb.optimizer import BidirectionalOptimizer


LOGGER = logging.getLogger(__name__)
SWAP_TOPIC = "0x" + keccak(
    text="Swap(address,address,int256,int256,uint160,uint128,int24)"
).hex()

MEV_ORDERING_LIMITATIONS = (
    "Provider-visible pending transactions exclude private order flow and unseen bundles.",
    "Transaction permutations preserve command order within each transaction but cannot infer builder bundles.",
    "The local V3 model assumes every swap remains in the current active liquidity range.",
    "The calculation does not replay arbitrary EVM state or initialized ticks across ranges.",
    "Ordering results are bounded research scenarios, not inclusion or execution guarantees.",
)


def _rpc_int(value) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    return int(str(value), 0)


def _hex(value) -> str:
    if isinstance(value, str):
        return value.lower()
    if hasattr(value, "hex"):
        text = value.hex()
        return (text if text.startswith("0x") else "0x" + text).lower()
    return str(value).lower()


def _topic_address(value) -> str:
    raw = bytes(value)
    return "0x" + raw[-20:].hex()


@dataclass(frozen=True)
class BufferedPendingTransaction:
    tx_hash: str
    sender: str
    nonce: Optional[int]
    observed_at: datetime
    swaps: Tuple[PendingSwap, ...]


class PendingOrderingAnalyzer:
    """Bounded transaction-order counterfactuals for provider-visible pending swaps."""

    def __init__(self, app_config, gas_model, store):
        self.config = app_config
        self.gas_model = gas_model
        self.store = store
        self.buffer = deque()

    def _eligible(self, swap: PendingSwap) -> bool:
        uni = self.config.uniswap
        if len(swap.path) != 2 or swap.fee != uni.pool_fee:
            return False
        endpoints = {swap.token_in.lower(), swap.token_out.lower()}
        return endpoints == {uni.token0_address.lower(), uni.token1_address.lower()}

    def _notional(self, swap: PendingSwap, price: Decimal) -> Decimal:
        uni = self.config.uniswap
        specified = swap.token_in if swap.exact_input else swap.token_out
        if specified.lower() == uni.token0_address.lower():
            return Decimal(swap.amount_specified_raw) / (Decimal(10) ** uni.token0_decimals)
        if specified.lower() == uni.token1_address.lower():
            return (
                Decimal(swap.amount_specified_raw)
                / (Decimal(10) ** uni.token1_decimals)
                * price
            )
        return Decimal("Infinity")

    def _add_to_buffer(self, tx: Dict[str, Any], swaps: Sequence[PendingSwap]) -> Optional[str]:
        eligible = tuple(sorted(
            (swap for swap in swaps if self._eligible(swap)),
            key=lambda swap: -1 if swap.command_index is None else swap.command_index,
        ))
        if not eligible:
            return None
        now = eligible[0].observed_at
        cutoff = now - timedelta(seconds=self.config.mev.ordering_window_seconds)
        self.buffer = deque(item for item in self.buffer if item.observed_at >= cutoff)

        tx_hash = (tx.get("hash") or eligible[0].tx_hash).lower()
        sender = (tx.get("from") or "").lower()
        nonce = _rpc_int(tx.get("nonce"))
        retained = []
        for item in self.buffer:
            same_hash = item.tx_hash == tx_hash
            replacement = bool(sender and nonce is not None and item.sender == sender and item.nonce == nonce)
            if not same_hash and not replacement:
                retained.append(item)
        self.buffer = deque(retained)
        self.buffer.append(BufferedPendingTransaction(tx_hash, sender, nonce, now, eligible))
        while len(self.buffer) > self.config.mev.max_ordering_transactions:
            self.buffer.popleft()
        return tx_hash

    def _orders(self) -> List[Tuple[BufferedPendingTransaction, ...]]:
        entries = tuple(self.buffer)
        candidates: List[Tuple[BufferedPendingTransaction, ...]] = [tuple()]
        candidates.extend((entry,) for entry in entries)
        candidates.extend(itertools.permutations(entries))
        unique = []
        seen = set()
        for order in candidates:
            key = tuple(item.tx_hash for item in order)
            if key in seen:
                continue
            seen.add(key)
            unique.append(order)
            if len(unique) >= self.config.mev.max_orderings:
                break
        return unique

    def analyze(self, tx: Dict[str, Any], swaps: Sequence[PendingSwap], pool: PoolState,
                book, taker_fee_rate: Decimal, quantities: Sequence[Decimal]) -> Optional[Dict[str, Any]]:
        trigger = self._add_to_buffer(tx, swaps)
        if trigger is None:
            return None

        uni = self.config.uniswap
        baseline = ActiveLiquidityQuoter(
            pool.sqrt_price_x96, pool.liquidity, pool.fee,
            uni.token0_decimals, uni.token1_decimals,
        )
        group = uuid4().hex
        profits = []
        valid_count = 0

        orders = self._orders()
        for ordering_index, order in enumerate(orders):
            conditional = baseline
            candidate = None
            valid = True
            reason = None
            try:
                for transaction in order:
                    for swap in transaction.swaps:
                        if self._notional(swap, conditional.price) > self.config.pending.max_scenario_notional_usdc:
                            raise ValueError("specified amount exceeds pending.max_scenario_notional_usdc")
                        conditional = conditional.apply(
                            swap, uni.token0_address, uni.token1_address
                        )
                optimizer = BidirectionalOptimizer(
                    conditional, self.gas_model, self.config.strategy, self.config.inventory
                )
                result = optimizer.optimize(
                    quantities, pool.block_number, book, taker_fee_rate
                )
                candidate = result.best
                profits.append(candidate.net_profit_usdc)
                valid_count += 1
            except Exception as exc:
                valid = False
                reason = str(exc)

            self.store.record_ordering_scenario(
                group, trigger, ordering_index,
                [item.tx_hash for item in order], baseline.price,
                conditional.price if valid else None, candidate, valid, reason,
                MEV_ORDERING_LIMITATIONS,
            )

        return {
            "scenario_group": group,
            "trigger_tx_hash": trigger,
            "buffered_transactions": len(self.buffer),
            "orderings": len(orders),
            "valid_orderings": valid_count,
            "profitable_orderings": sum(value > 0 for value in profits),
            "minimum_profit_usdc": str(min(profits)) if profits else None,
            "median_profit_usdc": str(median(profits)) if profits else None,
            "maximum_profit_usdc": str(max(profits)) if profits else None,
        }


class MinedBlockOutcomeTracker:
    """Persist actual pool swap order and outcomes for provider-visible pending transactions."""

    def __init__(self, uniswap, store, mev_config):
        self.uniswap = uniswap
        self.store = store
        self.config = mev_config

    def _decode_swap_log(self, log, block_timestamp: datetime) -> Dict[str, Any]:
        amount0, amount1, sqrt_price_x96, liquidity, tick = decode(
            ["int256", "int256", "uint160", "uint128", "int24"], bytes(log["data"])
        )
        return {
            "tx_hash": _hex(log["transactionHash"]),
            "log_index": _rpc_int(log["logIndex"]),
            "block_number": _rpc_int(log["blockNumber"]),
            "transaction_index": _rpc_int(log["transactionIndex"]),
            "block_timestamp": block_timestamp,
            "sender": _topic_address(log["topics"][1]),
            "recipient": _topic_address(log["topics"][2]),
            "amount0_raw": amount0,
            "amount1_raw": amount1,
            "sqrt_price_x96": sqrt_price_x96,
            "liquidity": liquidity,
            "tick": tick,
        }

    def _fetch_block(self, block_number: int, active_hashes: Sequence[str]):
        w3 = self.uniswap.w3
        block = w3.eth.get_block(block_number, full_transactions=True)
        timestamp = datetime.fromtimestamp(_rpc_int(block["timestamp"]), tz=timezone.utc)
        active = {value.lower() for value in active_hashes}
        included = []
        for tx in block["transactions"]:
            tx_hash = _hex(tx["hash"])
            if tx_hash not in active:
                continue
            receipt = w3.eth.get_transaction_receipt(tx["hash"])
            included.append({
                "tx_hash": tx_hash,
                "transaction_index": _rpc_int(receipt.get("transactionIndex")),
                "receipt_status": _rpc_int(receipt.get("status")),
                "effective_gas_price_wei": _rpc_int(receipt.get("effectiveGasPrice")),
            })

        logs = w3.eth.get_logs({
            "address": self.uniswap.pool.address,
            "fromBlock": block_number,
            "toBlock": block_number,
            "topics": [SWAP_TOPIC],
        })
        events = [self._decode_swap_log(log, timestamp) for log in logs]
        return timestamp, included, events

    async def run(self):
        saved = self.store.get_state("mev_last_processed_block")
        if saved is None:
            head = await asyncio.to_thread(self.uniswap.current_block)
            last = max(0, head - 1)
        else:
            last = int(saved)

        while True:
            try:
                head = await asyncio.to_thread(self.uniswap.current_block)
                for block_number in range(last + 1, head + 1):
                    cutoff = datetime.now(timezone.utc) - timedelta(
                        seconds=self.config.pending_expiry_seconds
                    )
                    active = self.store.active_pending_hashes(cutoff)
                    timestamp, included, events = await asyncio.to_thread(
                        self._fetch_block, block_number, active
                    )
                    self.store.record_pool_swap_events(events)
                    for item in included:
                        self.store.mark_pending_included(
                            item["tx_hash"], block_number, item["transaction_index"], timestamp,
                            item["receipt_status"], item["effective_gas_price_wei"],
                        )
                    self.store.set_state("mev_last_processed_block", block_number)
                    last = block_number
                self.store.expire_pending(
                    datetime.now(timezone.utc), self.config.pending_expiry_seconds
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("mined MEV outcome tracker failed; retrying")
            await asyncio.sleep(self.config.block_poll_interval_seconds)
