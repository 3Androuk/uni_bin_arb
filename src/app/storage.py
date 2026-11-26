import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .models import (
    Candidate, ExecutionRecheck, OptimizationResult, OrderBook, PendingScenario,
    PendingSwap, PoolState,
)


def _json_default(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "value"):
        return value.value
    raise TypeError("cannot serialize {}".format(type(value).__name__))


def _rpc_int(value) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    return int(str(value), 0)


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  observed_at TEXT NOT NULL,
  block_number INTEGER NOT NULL,
  block_timestamp TEXT,
  book_received_at TEXT NOT NULL,
  market_age_ms INTEGER NOT NULL,
  binance_best_bid TEXT NOT NULL,
  binance_best_ask TEXT NOT NULL,
  uniswap_price TEXT NOT NULL,
  binance_taker_fee TEXT NOT NULL,
  stale INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS candidates (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  observation_id INTEGER NOT NULL REFERENCES observations(id),
  direction TEXT NOT NULL,
  quantity_eth TEXT NOT NULL,
  gross_buy_usdc TEXT NOT NULL,
  gross_sell_usdc TEXT NOT NULL,
  exchange_fee_usdc TEXT NOT NULL,
  gas_cost_usdc TEXT NOT NULL,
  gas_cost_eth TEXT NOT NULL,
  rebalancing_cost_usdc TEXT NOT NULL,
  net_profit_usdc TEXT NOT NULL,
  profit_bps TEXT NOT NULL,
  feasible INTEGER NOT NULL,
  rejection_reason TEXT,
  selected INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS paper_signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  observation_id INTEGER NOT NULL REFERENCES observations(id),
  created_at TEXT NOT NULL,
  due_at TEXT NOT NULL,
  delay_ms INTEGER NOT NULL,
  direction TEXT NOT NULL,
  quantity_eth TEXT NOT NULL,
  expected_profit_usdc TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS latency_evaluations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  signal_id INTEGER NOT NULL UNIQUE REFERENCES paper_signals(id),
  evaluated_observation_id INTEGER REFERENCES observations(id),
  evaluated_at TEXT NOT NULL,
  actual_delay_ms INTEGER NOT NULL,
  repriced_profit_usdc TEXT,
  repriced_profit_bps TEXT,
  survived INTEGER NOT NULL,
  error TEXT
);
CREATE TABLE IF NOT EXISTS execution_rechecks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  discovery_observation_id INTEGER NOT NULL REFERENCES observations(id),
  decision_at TEXT NOT NULL,
  evaluated_at TEXT NOT NULL,
  latency_ms INTEGER NOT NULL,
  direction TEXT NOT NULL,
  quantity_eth TEXT NOT NULL,
  discovery_profit_usdc TEXT NOT NULL,
  discovery_profit_bps TEXT NOT NULL,
  rechecked_block_number INTEGER,
  rechecked_market_age_ms INTEGER,
  rechecked_binance_best_bid TEXT,
  rechecked_binance_best_ask TEXT,
  rechecked_uniswap_price TEXT,
  gross_buy_usdc TEXT,
  gross_sell_usdc TEXT,
  exchange_fee_usdc TEXT,
  gas_cost_usdc TEXT,
  gas_cost_eth TEXT,
  rebalancing_cost_usdc TEXT,
  rechecked_profit_usdc TEXT,
  rechecked_profit_bps TEXT,
  feasible INTEGER NOT NULL,
  profitable INTEGER NOT NULL,
  stale INTEGER NOT NULL,
  error TEXT
);
CREATE TABLE IF NOT EXISTS paper_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  observation_id INTEGER NOT NULL REFERENCES observations(id),
  executed_at TEXT NOT NULL,
  direction TEXT NOT NULL,
  quantity_eth TEXT NOT NULL,
  estimated_profit_usdc TEXT NOT NULL,
  cumulative_pnl_usdc TEXT NOT NULL,
  inventory_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_block_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  discovery_observation_id INTEGER NOT NULL REFERENCES observations(id),
  submitted_at TEXT NOT NULL,
  submission_block INTEGER NOT NULL,
  direction TEXT NOT NULL,
  quantity_eth TEXT NOT NULL,
  discovery_profit_usdc TEXT NOT NULL,
  recheck_profit_usdc TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'waiting',
  evaluation_observation_id INTEGER REFERENCES observations(id),
  evaluated_at TEXT,
  evaluated_block INTEGER,
  elapsed_ms INTEGER,
  repriced_profit_usdc TEXT,
  reason TEXT,
  paper_trade_id INTEGER REFERENCES paper_trades(id)
);
CREATE TABLE IF NOT EXISTS paper_cex_attempts (
  attempt_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  discovery_observation_id INTEGER NOT NULL REFERENCES observations(id),
  status TEXT NOT NULL,
  direction TEXT NOT NULL,
  opened_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  target_block INTEGER,
  open_eth TEXT NOT NULL,
  pnl_usdc TEXT NOT NULL,
  cumulative_pnl_usdc TEXT NOT NULL,
  details_json TEXT NOT NULL,
  inventory_json TEXT NOT NULL,
  paper_trade_id INTEGER REFERENCES paper_trades(id)
);
CREATE INDEX IF NOT EXISTS idx_paper_cex_session ON paper_cex_attempts(session_id, opened_at);
CREATE TABLE IF NOT EXISTS pending_transactions (
  tx_hash TEXT PRIMARY KEY,
  observed_at TEXT NOT NULL,
  router TEXT NOT NULL,
  selector TEXT NOT NULL,
  decoded INTEGER NOT NULL,
  swaps_json TEXT NOT NULL,
  raw_json TEXT NOT NULL,
  error TEXT
);
CREATE TABLE IF NOT EXISTS pending_scenarios (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tx_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  baseline_price TEXT NOT NULL,
  conditional_price TEXT NOT NULL,
  price_change_bps TEXT NOT NULL,
  valid INTEGER NOT NULL,
  reason TEXT,
  limitations_json TEXT NOT NULL,
  candidate_json TEXT
);
CREATE TABLE IF NOT EXISTS pending_outcomes (
  tx_hash TEXT PRIMARY KEY,
  sender TEXT,
  nonce INTEGER,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  status TEXT NOT NULL,
  replaced_by_hash TEXT,
  included_block INTEGER,
  transaction_index INTEGER,
  included_at TEXT,
  inclusion_delay_ms INTEGER,
  receipt_status INTEGER,
  effective_gas_price_wei TEXT,
  error TEXT
);
CREATE TABLE IF NOT EXISTS pool_swap_events (
  tx_hash TEXT NOT NULL,
  log_index INTEGER NOT NULL,
  block_number INTEGER NOT NULL,
  transaction_index INTEGER NOT NULL,
  block_timestamp TEXT NOT NULL,
  sender TEXT NOT NULL,
  recipient TEXT NOT NULL,
  amount0_raw TEXT NOT NULL,
  amount1_raw TEXT NOT NULL,
  sqrt_price_x96 TEXT NOT NULL,
  liquidity TEXT NOT NULL,
  tick INTEGER NOT NULL,
  PRIMARY KEY (tx_hash, log_index)
);
CREATE TABLE IF NOT EXISTS mev_ordering_scenarios (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scenario_group TEXT NOT NULL,
  trigger_tx_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  ordering_index INTEGER NOT NULL,
  ordering_json TEXT NOT NULL,
  baseline_price TEXT NOT NULL,
  conditional_price TEXT,
  price_change_bps TEXT,
  valid INTEGER NOT NULL,
  reason TEXT,
  candidate_json TEXT,
  net_profit_usdc TEXT,
  limitations_json TEXT NOT NULL,
  UNIQUE (scenario_group, ordering_index)
);
CREATE TABLE IF NOT EXISTS research_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_candidates_observation ON candidates(observation_id);
CREATE INDEX IF NOT EXISTS idx_signals_due ON paper_signals(status, due_at);
CREATE INDEX IF NOT EXISTS idx_execution_rechecks_observation ON execution_rechecks(discovery_observation_id);
CREATE INDEX IF NOT EXISTS idx_paper_trades_session ON paper_trades(session_id, id);
CREATE INDEX IF NOT EXISTS idx_pending_outcomes_status ON pending_outcomes(status, first_seen_at);
CREATE INDEX IF NOT EXISTS idx_pending_outcomes_sender_nonce ON pending_outcomes(sender, nonce, status);
CREATE INDEX IF NOT EXISTS idx_pool_swap_events_block_order ON pool_swap_events(block_number, transaction_index, log_index);
CREATE INDEX IF NOT EXISTS idx_mev_ordering_trigger ON mev_ordering_scenarios(trigger_tx_hash, created_at);
"""


class ResearchStore:
    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(self.path))
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(SCHEMA)

    def close(self):
        self.connection.close()

    def record_observation(self, pool: PoolState, book: OrderBook, fee_rate: Decimal,
                           result: OptimizationResult, market_age_ms: int, stale: bool = False,
                           metadata: Optional[Dict[str, Any]] = None) -> int:
        cursor = self.connection.execute(
            """INSERT INTO observations (
              observed_at, block_number, block_timestamp, book_received_at, market_age_ms,
              binance_best_bid, binance_best_ask, uniswap_price, binance_taker_fee, stale, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                result.evaluated_at.isoformat(), pool.block_number,
                pool.block_timestamp.isoformat() if pool.block_timestamp else None,
                book.received_at.isoformat(), market_age_ms, str(book.best_bid), str(book.best_ask),
                str(pool.price_usdc_per_weth), str(fee_rate), int(stale),
                json.dumps(metadata or {}, default=_json_default),
            ),
        )
        observation_id = int(cursor.lastrowid)
        for candidate in result.candidates:
            self.connection.execute(
                """INSERT INTO candidates (
                  observation_id, direction, quantity_eth, gross_buy_usdc, gross_sell_usdc,
                  exchange_fee_usdc, gas_cost_usdc, gas_cost_eth, rebalancing_cost_usdc,
                  net_profit_usdc, profit_bps, feasible, rejection_reason, selected
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    observation_id, candidate.direction.value, str(candidate.quantity_eth),
                    str(candidate.gross_buy_usdc), str(candidate.gross_sell_usdc),
                    str(candidate.exchange_fee_usdc), str(candidate.gas_cost_usdc),
                    str(candidate.gas_cost_eth), str(candidate.rebalancing_cost_usdc),
                    str(candidate.net_profit_usdc), str(candidate.profit_bps), int(candidate.feasible),
                    candidate.rejection_reason, int(candidate == result.best),
                ),
            )
        self.connection.commit()
        return observation_id

    def schedule_paper_signals(self, observation_id: int, candidate: Candidate,
                               created_at: datetime, delays_ms: Iterable[int]) -> None:
        for delay in delays_ms:
            due = created_at + timedelta(milliseconds=int(delay))
            self.connection.execute(
                """INSERT INTO paper_signals (
                   observation_id, created_at, due_at, delay_ms, direction, quantity_eth,
                   expected_profit_usdc, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')""",
                (observation_id, created_at.isoformat(), due.isoformat(), int(delay),
                 candidate.direction.value, str(candidate.quantity_eth), str(candidate.net_profit_usdc)),
            )
        self.connection.commit()

    def due_signals(self, now: datetime) -> List[sqlite3.Row]:
        return list(self.connection.execute(
            "SELECT * FROM paper_signals WHERE status='pending' AND due_at <= ? ORDER BY due_at",
            (now.isoformat(),),
        ))

    def record_latency(self, signal, observation_id: int, evaluated_at: datetime,
                       candidate: Optional[Candidate], error: Optional[str] = None) -> None:
        created = datetime.fromisoformat(signal["created_at"])
        actual_delay = int((evaluated_at - created).total_seconds() * 1000)
        survived = bool(candidate and candidate.feasible and candidate.net_profit_usdc > 0)
        self.connection.execute(
            """INSERT INTO latency_evaluations (
              signal_id, evaluated_observation_id, evaluated_at, actual_delay_ms,
              repriced_profit_usdc, repriced_profit_bps, survived, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (signal["id"], observation_id, evaluated_at.isoformat(), actual_delay,
             str(candidate.net_profit_usdc) if candidate else None,
             str(candidate.profit_bps) if candidate else None, int(survived), error),
        )
        self.connection.execute("UPDATE paper_signals SET status='evaluated' WHERE id=?", (signal["id"],))
        self.connection.commit()

    def record_execution_recheck(self, observation_id: int, discovery: Candidate,
                                 recheck: ExecutionRecheck) -> int:
        candidate = recheck.candidate

        def value(name):
            return str(getattr(candidate, name)) if candidate is not None else None

        cursor = self.connection.execute(
            """INSERT INTO execution_rechecks (
              discovery_observation_id, decision_at, evaluated_at, latency_ms,
              direction, quantity_eth, discovery_profit_usdc, discovery_profit_bps,
              rechecked_block_number, rechecked_market_age_ms,
              rechecked_binance_best_bid, rechecked_binance_best_ask, rechecked_uniswap_price,
              gross_buy_usdc, gross_sell_usdc, exchange_fee_usdc, gas_cost_usdc,
              gas_cost_eth, rebalancing_cost_usdc, rechecked_profit_usdc,
              rechecked_profit_bps, feasible, profitable, stale, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                observation_id, recheck.decision_at.isoformat(), recheck.evaluated_at.isoformat(),
                recheck.latency_ms, discovery.direction.value, str(discovery.quantity_eth),
                str(discovery.net_profit_usdc), str(discovery.profit_bps),
                recheck.block_number, recheck.market_age_ms,
                str(recheck.binance_best_bid) if recheck.binance_best_bid is not None else None,
                str(recheck.binance_best_ask) if recheck.binance_best_ask is not None else None,
                str(recheck.uniswap_price) if recheck.uniswap_price is not None else None,
                value("gross_buy_usdc"), value("gross_sell_usdc"),
                value("exchange_fee_usdc"), value("gas_cost_usdc"), value("gas_cost_eth"),
                value("rebalancing_cost_usdc"), value("net_profit_usdc"), value("profit_bps"),
                int(bool(candidate and candidate.feasible)), int(recheck.profitable),
                int(recheck.stale), recheck.error,
            ),
        )
        self.connection.commit()
        return int(cursor.lastrowid)

    def record_paper_trade(self, session_id: str, observation_id: int,
                           candidate: Candidate, cumulative_pnl: Decimal,
                           inventory: Dict[str, Any]) -> int:
        with self.connection:
            return self._insert_paper_trade(
                session_id, observation_id, candidate.direction.value, candidate.quantity_eth,
                candidate.net_profit_usdc, cumulative_pnl, inventory, datetime.now(timezone.utc),
            )

    def _insert_paper_trade(self, session_id: str, observation_id: int,
                            direction: str, quantity: Decimal, profit: Decimal,
                            cumulative_pnl: Decimal, inventory: Dict[str, Any],
                            executed_at: datetime) -> int:
        cursor = self.connection.execute(
            """INSERT INTO paper_trades (
              session_id, observation_id, executed_at, direction, quantity_eth,
              estimated_profit_usdc, cumulative_pnl_usdc, inventory_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (session_id, observation_id, executed_at.isoformat(),
             direction, str(quantity), str(profit), str(cumulative_pnl),
             json.dumps(inventory, default=_json_default)),
        )
        return int(cursor.lastrowid)

    def save_cex_first_attempt(self, session_id: str, attempt: Dict[str, Any],
                               cumulative_pnl: Decimal, inventory: Dict[str, Any],
                               updated_at: datetime) -> Optional[int]:
        attempt_id = attempt["attempt_id"]
        status = attempt["status"]
        entry = attempt["entry"]
        with self.connection:
            previous = self.connection.execute(
                "SELECT paper_trade_id FROM paper_cex_attempts WHERE attempt_id=?", (attempt_id,),
            ).fetchone()
            trade_id = previous["paper_trade_id"] if previous else None
            if status in ("filled_early", "filled_late") and trade_id is None:
                trade_id = self._insert_paper_trade(
                    session_id, attempt["observation_id"], attempt["direction"].value,
                    entry["quantity_eth"], attempt["pnl_usdc"], cumulative_pnl, inventory, updated_at,
                )
            self.connection.execute(
                """INSERT INTO paper_cex_attempts (
                   attempt_id, session_id, discovery_observation_id, status, direction,
                   opened_at, updated_at, target_block, open_eth, pnl_usdc, cumulative_pnl_usdc,
                   details_json, inventory_json, paper_trade_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(attempt_id) DO UPDATE SET
                   status=excluded.status, updated_at=excluded.updated_at,
                   target_block=excluded.target_block, open_eth=excluded.open_eth,
                   pnl_usdc=excluded.pnl_usdc, cumulative_pnl_usdc=excluded.cumulative_pnl_usdc,
                   details_json=excluded.details_json, inventory_json=excluded.inventory_json,
                   paper_trade_id=excluded.paper_trade_id""",
                (attempt_id, session_id, attempt["observation_id"], status, attempt["direction"].value,
                 entry["at"].isoformat(), updated_at.isoformat(), attempt["target_block"],
                 str(attempt["open_eth"]), str(attempt["pnl_usdc"]), str(cumulative_pnl),
                 json.dumps(attempt, default=_json_default),
                 json.dumps(inventory, default=_json_default), trade_id),
            )
        return trade_id

    def recent_pending_transactions(self, since: datetime, as_of: datetime,
                                    limit: int) -> List[Dict[str, Any]]:
        rows = self.connection.execute(
            """SELECT tx.raw_json FROM pending_transactions AS tx
               JOIN pending_outcomes AS outcome ON outcome.tx_hash=tx.tx_hash
               WHERE tx.decoded=1 AND outcome.status='pending'
                 AND outcome.first_seen_at > ? AND tx.observed_at <= ?
               ORDER BY outcome.first_seen_at DESC, tx.tx_hash LIMIT ?""",
            (since.isoformat(), as_of.isoformat(), limit),
        )
        return [json.loads(row["raw_json"]) for row in rows]

    def record_pending(self, tx: Dict[str, Any], swaps: List[PendingSwap], error: Optional[str] = None) -> None:
        tx_hash = tx.get("hash", "")
        observed_at = swaps[0].observed_at if swaps else datetime.now(timezone.utc)
        self.connection.execute(
            """INSERT OR REPLACE INTO pending_transactions (
              tx_hash, observed_at, router, selector, decoded, swaps_json, raw_json, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (tx_hash, observed_at.isoformat(), tx.get("to") or "", (tx.get("input") or "")[:10],
             int(bool(swaps)), json.dumps([swap.__dict__ for swap in swaps], default=_json_default),
             json.dumps(tx, default=_json_default), error),
        )
        sender = (tx.get("from") or "").lower() or None
        nonce = _rpc_int(tx.get("nonce"))
        if sender is not None and nonce is not None:
            self.connection.execute(
                """UPDATE pending_outcomes
                   SET status='replaced', replaced_by_hash=?, last_seen_at=?
                   WHERE sender=? AND nonce=? AND status='pending' AND tx_hash<>?""",
                (tx_hash, observed_at.isoformat(), sender, nonce, tx_hash),
            )
        self.connection.execute(
            """INSERT INTO pending_outcomes (
                 tx_hash, sender, nonce, first_seen_at, last_seen_at, status, error
               ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
               ON CONFLICT(tx_hash) DO UPDATE SET
                 last_seen_at=excluded.last_seen_at,
                 status=CASE
                   WHEN pending_outcomes.status IN ('included', 'reverted')
                     THEN pending_outcomes.status
                   ELSE 'pending'
                 END,
                 replaced_by_hash=CASE
                   WHEN pending_outcomes.status IN ('included', 'reverted')
                     THEN pending_outcomes.replaced_by_hash
                   ELSE NULL
                 END,
                 error=COALESCE(excluded.error, pending_outcomes.error)""",
            (tx_hash, sender, nonce, observed_at.isoformat(), observed_at.isoformat(), error),
        )
        self.connection.commit()

    def active_pending_hashes(self, replaced_since: Optional[datetime] = None) -> List[str]:
        if replaced_since is not None:
            return [row[0] for row in self.connection.execute(
                """SELECT tx_hash FROM pending_outcomes
                   WHERE status='pending' OR (status='replaced' AND last_seen_at >= ?)""",
                (replaced_since.isoformat(),),
            )]
        return [row[0] for row in self.connection.execute(
            "SELECT tx_hash FROM pending_outcomes WHERE status='pending'"
        )]

    def mark_pending_included(self, tx_hash: str, block_number: int,
                              transaction_index: int, included_at: datetime,
                              receipt_status: Optional[int],
                              effective_gas_price_wei: Optional[int]) -> None:
        row = self.connection.execute(
            "SELECT first_seen_at, sender, nonce FROM pending_outcomes WHERE tx_hash=?", (tx_hash,)
        ).fetchone()
        if row is None:
            return
        first_seen = datetime.fromisoformat(row["first_seen_at"])
        delay_ms = max(0, int((included_at - first_seen).total_seconds() * 1000))
        status = "included" if receipt_status in (None, 1) else "reverted"
        self.connection.execute(
            """UPDATE pending_outcomes SET
                 status=?, included_block=?, transaction_index=?, included_at=?,
                 inclusion_delay_ms=?, receipt_status=?, effective_gas_price_wei=?
               WHERE tx_hash=?""",
            (status, block_number, transaction_index, included_at.isoformat(), delay_ms,
             receipt_status, str(effective_gas_price_wei)
             if effective_gas_price_wei is not None else None, tx_hash),
        )
        if row["sender"] is not None and row["nonce"] is not None:
            self.connection.execute(
                """UPDATE pending_outcomes
                   SET status='replaced', replaced_by_hash=?
                   WHERE sender=? AND nonce=? AND tx_hash<>?
                     AND status IN ('pending', 'replaced', 'expired_unseen')""",
                (tx_hash, row["sender"], row["nonce"], tx_hash),
            )
        self.connection.commit()

    def expire_pending(self, now: datetime, expiry_seconds: float) -> int:
        cutoff = now - timedelta(seconds=float(expiry_seconds))
        cursor = self.connection.execute(
            """UPDATE pending_outcomes SET status='expired_unseen'
               WHERE status='pending' AND last_seen_at < ?""",
            (cutoff.isoformat(),),
        )
        self.connection.commit()
        return int(cursor.rowcount)

    def record_pool_swap_events(self, events: Sequence[Dict[str, Any]]) -> None:
        for event in events:
            self.connection.execute(
                """INSERT OR IGNORE INTO pool_swap_events (
                  tx_hash, log_index, block_number, transaction_index, block_timestamp,
                  sender, recipient, amount0_raw, amount1_raw, sqrt_price_x96, liquidity, tick
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    event["tx_hash"], event["log_index"], event["block_number"],
                    event["transaction_index"], event["block_timestamp"].isoformat(),
                    event["sender"], event["recipient"], str(event["amount0_raw"]),
                    str(event["amount1_raw"]), str(event["sqrt_price_x96"]),
                    str(event["liquidity"]), event["tick"],
                ),
            )
        self.connection.commit()

    def record_ordering_scenario(self, scenario_group: str, trigger_tx_hash: str,
                                 ordering_index: int, ordering: Sequence[str],
                                 baseline_price: Decimal,
                                 conditional_price: Optional[Decimal],
                                 candidate: Optional[Candidate], valid: bool,
                                 reason: Optional[str], limitations: Sequence[str]) -> None:
        price_change = None
        if conditional_price is not None and baseline_price:
            price_change = (conditional_price / baseline_price - Decimal("1")) * Decimal("10000")
        self.connection.execute(
            """INSERT OR REPLACE INTO mev_ordering_scenarios (
              scenario_group, trigger_tx_hash, created_at, ordering_index, ordering_json,
              baseline_price, conditional_price, price_change_bps, valid, reason,
              candidate_json, net_profit_usdc, limitations_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                scenario_group, trigger_tx_hash, datetime.now(timezone.utc).isoformat(),
                ordering_index, json.dumps(list(ordering)), str(baseline_price),
                str(conditional_price) if conditional_price is not None else None,
                str(price_change) if price_change is not None else None, int(valid), reason,
                json.dumps(candidate.to_dict(), default=_json_default) if candidate else None,
                str(candidate.net_profit_usdc) if candidate else None,
                json.dumps(list(limitations)),
            ),
        )
        self.connection.commit()

    def get_state(self, key: str) -> Optional[str]:
        row = self.connection.execute(
            "SELECT value FROM research_state WHERE key=?", (key,)
        ).fetchone()
        return row[0] if row else None

    def set_state(self, key: str, value: Any) -> None:
        self.connection.execute(
            """INSERT INTO research_state (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (key, str(value)),
        )
        self.connection.commit()

    def record_scenario(self, scenario: PendingScenario) -> None:
        self.connection.execute(
            """INSERT INTO pending_scenarios (
              tx_hash, created_at, baseline_price, conditional_price, price_change_bps,
              valid, reason, limitations_json, candidate_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (scenario.tx_hash, datetime.now(timezone.utc).isoformat(), str(scenario.baseline_price),
             str(scenario.conditional_price), str(scenario.price_change_bps), int(scenario.valid),
             scenario.reason, json.dumps(list(scenario.limitations)),
             json.dumps(scenario.conditional_best.to_dict(), default=_json_default)
             if scenario.conditional_best else None),
        )
        self.connection.commit()

    def summary(self) -> Dict[str, Any]:
        def scalar(query):
            return self.connection.execute(query).fetchone()[0]
        return {
            "observations": scalar("SELECT COUNT(*) FROM observations"),
            "profitable_observations": scalar("SELECT COUNT(DISTINCT observation_id) FROM candidates WHERE selected=1"),
            "paper_signals": scalar("SELECT COUNT(*) FROM paper_signals"),
            "paper_trades": scalar("SELECT COUNT(*) FROM paper_trades"),
            "paper_block_attempts": scalar("SELECT COUNT(*) FROM paper_block_attempts"),
            "paper_block_fills": scalar("SELECT COUNT(*) FROM paper_block_attempts WHERE status='filled'"),
            "paper_cex_attempts": scalar("SELECT COUNT(*) FROM paper_cex_attempts"),
            "paper_cex_fills": scalar(
                "SELECT COUNT(*) FROM paper_cex_attempts WHERE status IN ('filled_early', 'filled_late')"
            ),
            "paper_cex_unwound": scalar("SELECT COUNT(*) FROM paper_cex_attempts WHERE status='unwound'"),
            "paper_cex_open_exposures": scalar(
                "SELECT COUNT(*) FROM paper_cex_attempts WHERE status IN "
                "('binance_filled', 'waiting_for_block', 'unwinding', 'open_at_shutdown')"
            ),
            "latency_evaluations": scalar("SELECT COUNT(*) FROM latency_evaluations"),
            "execution_rechecks": scalar("SELECT COUNT(*) FROM execution_rechecks"),
            "profitable_execution_rechecks": scalar(
                "SELECT COUNT(*) FROM execution_rechecks WHERE profitable=1"
            ),
            "pending_transactions": scalar("SELECT COUNT(*) FROM pending_transactions"),
            "pending_scenarios": scalar("SELECT COUNT(*) FROM pending_scenarios"),
            "pending_included": scalar(
                "SELECT COUNT(*) FROM pending_outcomes WHERE status='included'"
            ),
            "pending_replaced": scalar(
                "SELECT COUNT(*) FROM pending_outcomes WHERE status='replaced'"
            ),
            "pending_reverted": scalar(
                "SELECT COUNT(*) FROM pending_outcomes WHERE status='reverted'"
            ),
            "pending_active": scalar(
                "SELECT COUNT(*) FROM pending_outcomes WHERE status='pending'"
            ),
            "pending_expired_unseen": scalar(
                "SELECT COUNT(*) FROM pending_outcomes WHERE status='expired_unseen'"
            ),
            "pool_swap_events": scalar("SELECT COUNT(*) FROM pool_swap_events"),
            "mev_ordering_scenarios": scalar("SELECT COUNT(*) FROM mev_ordering_scenarios"),
        }

