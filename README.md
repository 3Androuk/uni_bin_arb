# Uniswap V3–Binance arbitrage research

A read-only, paper-trading research system for the Ethereum mainnet Uniswap V3 USDC/WETH 0.05% pool and Binance `ETHUSDC` spot market. It measures instantaneous CEX–DEX opportunities; it does **not** place Binance orders, sign Ethereum transactions, or claim that quoted profits are achievable.

## Motivation

The same asset can trade at different prices on a centralized exchange and a decentralized exchange because the two venues have different participants, liquidity, update mechanisms and execution constraints. A visible price difference is not automatically an arbitrage opportunity: the usable edge depends on trade size, Binance order-book depth and taker fees, Uniswap liquidity and price impact, Ethereum gas, inventory placement, rebalancing and the time required to complete both legs.

This project was built to study the gap between a displayed CEX–DEX spread and a realistically costed paper opportunity. Its main questions are:

- Does either trade direction remain profitable after all modeled costs?
- What ETH quantity maximizes expected net profit instead of merely maximizing the raw spread?
- How quickly do detected opportunities disappear as the two markets move?
- Can provider-visible pending Uniswap transactions add useful conditional information about the next DEX state or subsequent CEX movement?

The objective is measurement and falsifiable research, not a production trading claim. Storing every observation—including no-trade results—makes it possible to analyse selection bias, latency survival and model assumptions rather than reporting only attractive snapshots.

## What is implemented

- Bidirectional adaptive optimization:
  - buy exact WETH on Uniswap through QuoterV2, sell into Binance bids;
  - buy WETH through Binance asks, sell exact WETH through Uniswap QuoterV2.
- Uniswap fees, concentrated-liquidity price impact and tick crossings via QuoterV2.
- Binance order-book depth and account-specific taker fees through the optional signed, read-only `tradeFee` endpoint, with a configured fallback.
- EIP-1559 gas estimates using current base/priority fees, QuoterV2 gas, a configurable multiplier and router overhead.
- Venue inventories, native ETH gas balance, minimum profit, profit-bps and explicit rebalancing assumptions.
- A persistent SQLite monitor that stores all observations and all candidates, including no-trade periods.
- A fixed-size execution recheck: after a positive discovery, both markets are fetched again immediately and the chosen direction and ETH quantity are repriced without re-optimizing.
- Binance-first paper execution with partial fills, next-block Uniswap placement scenarios, a simulated builder payment, and a costed Binance unwind when the DEX leg misses.
- Latency paper evaluation: selected candidates are repriced after configured delays and recorded as survived/failed opportunities.
- Alchemy pending-transaction collection for configured router addresses, direct SwapRouter decoding and Universal Router V3 command/path decoding.
- Conditional pending-swap scenarios using a local, single-active-liquidity-range V3 model with limitations attached to every result.
- Read-only MEV research: bounded pending-transaction permutations, replacement detection, mined inclusion/revert outcomes and exact mined Uniswap swap ordering.

The live monitor starts with seven geometrically spaced quantities in each direction, then performs two local refinement rounds around each direction's best result. This normally requires about 26 QuoterV2 calls instead of 60 calls for the former fixed 30-size grid. Set `search_mode = "exhaustive"` to restore the full configured grid for comparison.

The public Binance market-data endpoint follows Binance's [official market-data-only documentation](https://github.com/binance/binance-spot-api-docs/blob/master/faqs/market_data_only.md). Pending subscriptions follow [Alchemy's `alchemy_pendingTransactions` documentation](https://www.alchemy.com/docs/reference/alchemy-pendingtransactions), and Universal Router command decoding follows [Uniswap's command reference](https://developers.uniswap.org/docs/protocols/universal-router/concepts/commands).

## Quick start

Python 3.9 or newer is supported.

```bash
cd /Users/tigrou/Github/uni_bin_arb
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
cp config.example.toml config.toml
```

Put an Ethereum mainnet HTTP endpoint in `.env`. Add an Alchemy WebSocket endpoint only if you intend to run the pending collector. Binance credentials are optional and are used solely to read the account's taker fee; without them, `fallback_taker_fee_bps` is used.

```bash
# Offline unit tests
python -m pytest

# One live, stored observation
python -m src --config config.toml once

# Poll until interrupted; every sample and candidate goes to SQLite
python -m src --config config.toml monitor

# Paper trading: simulate Binance entry, next-block Uniswap, and any Binance unwind
python -m src --config config.toml paper

# A bounded smoke run
python -m src --config config.toml monitor --iterations 2

# Dataset counts
python -m src --config config.toml summary

# Optional, high-volume experimental collector
python -m src --config config.toml pending
```

`python src/app/main.py ...` is also supported. Installing the repository with `python -m pip install -e .` additionally creates the `uni-bin-arb` command.

## Configuration and cost model

`config.example.toml` documents every input. For a WETH quantity `q`:

```text
buy Uniswap / sell Binance:
  net = Binance bid-depth proceeds - Binance taker fee
        - QuoterV2 exact-output USDC cost - dynamic gas - rebalance cost

buy Binance / sell Uniswap:
  net = QuoterV2 exact-input USDC proceeds
        - Binance ask-depth cost - Binance taker fee - dynamic gas - rebalance cost
```

QuoterV2 already includes the Uniswap pool fee and deterministic price impact; the optimizer does not subtract that fee twice. It separately charges gas, Binance fees and the configured rebalancing assumption.

The CEX model conservatively charges the taker commission in quote currency. Accounts configured to pay fees in BNB or receive rebates need a custom fee model; the stored fee and itemized P&L make that assumption auditable.

Inventory constraints assume pre-positioned assets so the two legs can be evaluated without waiting for a cross-venue transfer. Rebalancing is represented as a cost, not as an implemented transfer. Paper fills are marks, not executions.

The supplied configuration starts a discovery cycle every second, requests 100 Binance depth levels, and requires at least $0.10 estimated net profit. If discovery and optimization take longer than one second, the next cycle starts immediately after the current cycle rather than overlapping it. The separate basis-point threshold is disabled, so `$0.10` is the effective discovery threshold at every size.

For a positive discovery, the immediate execution recheck performs a fresh Binance depth request, reads the latest configured Ethereum block and Uniswap pool state, and asks QuoterV2 to price the already-selected quantity again. Its measured latency covers this second market refresh and fixed-size quote. The second pass does **not** choose a new optimum: that would introduce hindsight and would not simulate acting on the original decision.

The default quantity search range is 0.05–10 ETH. Change `min_quantity_eth` and `max_quantity_eth` in `config.toml` if a different inventory range is required.

## Stored data

The SQLite database contains:

- `observations`: timestamps, block, pool price, best CEX prices, freshness and fee;
- `candidates`: every direction/quantity and its itemized P&L;
- `paper_signals` and `latency_evaluations`: original vs delayed marks;
- `execution_rechecks`: discovery P&L, fixed ETH size, second market snapshot, measured refresh latency and rechecked P&L;
- `paper_trades`: completed two-venue paper fills, cumulative session P&L and post-fill inventories;
- `paper_cex_attempts`: Binance entry, pending scenarios used, target block and price limit, assumed placement and bid, early/late quotes, Binance unwind fills, realized P&L, and any still-open ETH exposure;
- `paper_block_attempts`: legacy data from the previous block-aware paper model, if present;
- `pending_transactions`: raw and decoded provider-visible transactions;
- `pending_scenarios`: counterfactual prices, decisions and limitations.
- `pending_outcomes`: first/last seen times, replacements, mined inclusion position, reverts and inclusion delay;
- `pool_swap_events`: actual mined Uniswap swaps ordered by block, transaction and log index;
- `mev_ordering_scenarios`: bounded alternative pending-transaction orders and their conditional arbitrage P&L.

SQLite uses WAL mode so notebooks can read while the monitor writes.

## Binance-first paper execution

The `paper` command compares buying Binance then selling Uniswap with selling Binance then buying Uniswap. It tests the usual ETH sizes and estimates the cost of reversing each Binance leg under an adverse price move. If the decision passes, a second Binance depth snapshot supplies the simulated taker fill. A partial fill locks the smaller quantity. A zero fill leaves the inventory unchanged.

```mermaid
flowchart TD
    A["Score both routes and sizes<br/>Current state + available pending scenarios"]
    A --> B{"Profit and unwind limits pass?"}
    B -->|No| N["No trade"]
    B -->|Yes| C["Simulate Binance fill from fresh depth"]
    C -->|Zero fill| N
    C -->|Full or partial fill| D["Record Binance leg and open ETH exposure"]
    D --> E["Reprice exact filled size<br/>Set DEX price limit and builder payment ceiling"]
    E -->|Within limits| F{"Next Ethereum block"}
    E -->|Outside limits| U["Simulate Binance unwind"]
    F -->|Early or late with valid quote| H["Record Uniswap leg and settled P&L"]
    F -->|Miss, timeout, or quote outside limits| U
    U -->|Fully unwound| H2["Record unwind P&L"]
    U -->|Partial or zero unwind| J["Keep residual exposure open"]
    J -->|Fresh depth while running| U
```

When `pending` runs against the same SQLite database, paper scoring can incorporate recent provider-visible direct pool swaps before rejecting a weak current spread. The model prices each eligible transaction separately, keeps a no-inclusion case, and applies the configured `pending_weight` to the mean scenario P&L. This is a sensitivity weight. Its default of 0.25 represents a research assumption. Set it to zero for a current-state-only comparison.

After the Binance fill, the program recalculates the bid ceiling and Uniswap price limit from the **filled** quantity and price. The ceiling is modeled pre-bid profit minus the required profit. The configured builder payment is an **additional** cost beyond the gas model's priority fee. It is charged only on a simulated successful DEX leg. Price-limit failures are treated as no DEX fill. The unwind stress check is a pre-entry estimate. Actual simulated unwind losses can exceed it if the Binance book moves.

Set `[paper].placement` to `early`, `late`, or `miss` to test execution assumptions. Early prices the fixed size at the target block's **parent** state. Late uses the target block's **closing** state as a proxy for later placement. Miss leaves the Binance position to unwind. These are counterfactual cases. The program uses observed blocks and read-only quotes. The model has no inclusion probability or within-block replay. One position stays active per session. A partial unwind realizes P&L only for the portion closed and leaves the remainder open. On shutdown, any remaining exposure is recorded under that session ID. A new session starts with the configured paper inventory.

`--iterations` limits paper-loop cycles, including block waits. `--max-trades` counts completed two-venue fills. For a session's unwind P&L and open exposure, inspect the `paper_cex_attempts` rows or the emitted session events. The `summary` command reports saved attempts, fills, completed unwinds, and attempts with exposure still open.

## Analysis notebooks

The notebooks locate the repository and open SQLite in read-only mode, so they work when Jupyter is launched from either the repository root or `notebooks/`. Set `ARB_DB_PATH` to analyse a different database.

- `01_profitability_analysis.ipynb` covers data quality, CEX–DEX basis, optimal size, opportunity frequency, itemized costs, break-even price differences and paper-session P&L.
- `02_latency_survival.ipynb` compares requested with actual delay, estimates survival/profit decay and attributes changes separately to the Binance and Uniswap legs.
- `03_pending_scenarios.ipynb` reports the collection/decoding funnel, scenario validity, conditional candidates and recorded limitations. When no pending data exists, it still runs a labelled DEX-shock sensitivity experiment against stored market observations; that experiment is diagnostic, not a mempool forecast.

Start Jupyter with:

```bash
source .venv/bin/activate
jupyter lab
```

## Latency limitations and required expansion

The monitor's immediate recheck measures the time required to refresh both markets and reprice a fixed trade after a positive decision. In paper mode, the Binance entry is marked first and the Uniswap leg waits for the target block. Configured delayed signals are separately repriced on later market observations. These measurements remain sensitive to polling, quote latency, and the time gap between the snapshots and when each leg would execute.

**A substantial latency expansion is still necessary before the paper results can be treated as execution-realistic.** At minimum, future work should add:

- persistent Binance WebSocket depth with exchange event timestamps and local receipt timestamps;
- block, pending-transaction and Quoter/RPC timing at subsecond resolution;
- separate decision, signing, submission, propagation, inclusion and confirmation timestamps for the DEX leg;
- CEX acknowledgement, queue position, partial-fill and adverse-selection assumptions;
- explicit leg ordering and failure cases, including one leg filling while the other fails or becomes unprofitable;
- distributions of RPC, builder and block-inclusion delays rather than a few fixed horizons;
- replay or event-driven evaluation that uses the market state available at each simulated action time.

Until that work is completed, latency survival should be interpreted as a diagnostic of how quickly marked opportunities decay—not as an estimate of achievable fill probability or realized P&L.

## Pending-transaction limitations

This part is intentionally labelled experimental:

1. There is no global public mempool. Alchemy documents that its stream only includes transactions visible to its infrastructure; private transactions and bundles are absent.
2. A seen transaction may be replaced, cancelled, reordered, revert, miss the next block, or execute against changed state.
3. Router-address filtering misses swaps sent through aggregators or unlisted/new router deployments.
4. The decoder covers common direct V3 SwapRouter calls and Universal Router V3 exact-in/out commands. Unsupported commands are stored but not simulated.
5. The conditional model assumes the swap stays inside the currently active Uniswap V3 liquidity range. It does not load initialized ticks, run a stateful EVM fork, or execute arbitrary calldata.
6. A conditional post-swap discrepancy can be removed by builders, searchers or competing arbitrage before any hypothetical strategy can act.

## MEV-aware research mode

The `pending` command runs three read-only activities concurrently when `[mev]` is enabled:

1. It records and decodes provider-visible pending router transactions.
2. It keeps a short rolling window of matching pool transactions and evaluates bounded alternative transaction orders. Commands inside one Universal Router transaction retain their original order; only whole transactions are permuted.
3. It follows new blocks, stores every mined `Swap` event for the configured pool in exact `(block, transaction_index, log_index)` order, and labels observed pending transactions as included, reverted, replaced or expired-unseen.

The ordering analysis includes a no-inclusion case, each visible transaction alone and permutations of the buffered transactions up to the configured caps. It reports minimum, median and maximum conditional P&L across valid scenarios. These are sensitivity bounds over **visible** order flow, not probabilities. Private bundles and builder-only transactions become observable only after block publication.

```toml
[mev]
enabled = true
track_mined_outcomes = true
simulate_orderings = true
ordering_window_seconds = 30
max_ordering_transactions = 4
max_orderings = 24
block_poll_interval_seconds = 1
pending_expiry_seconds = 180
```

The mined outcome tracker is exact about published ordering and receipt status. The pre-block permutation engine remains approximate because it uses the single-active-range V3 model. Research-grade counterfactual execution still requires replaying the parent block and candidate orderings on an archive-backed EVM fork.

For research-grade stateful counterfactuals, replay selected transactions on an archival local EVM fork at a pinned block and enumerate orderings. Even that would remain conditional—not a forecast of builder ordering.

## Project layout

```text
src/
  data/
    binance.py          public depth + optional read-only fee lookup
    uniswap.py          pool state + QuoterV2 calls
  arb/
    optimizer.py        bidirectional sizing and constraints
    gas.py              live EIP-1559 cost model
  app/
    cli.py              command-line application
    config.py           TOML/environment configuration
    models.py           shared data models
    monitor.py          persistent observations + delayed repricing
    pending.py          collection, decoding and conditional simulation
    mev.py              ordering scenarios + mined outcome tracking
    storage.py          SQLite research schema
    paper.py            Binance-first fills, block outcomes and unwind ledger
tests/                  offline deterministic tests
notebooks/              detailed reproducible research analyses
```

## Safety

The codebase has no private-key loader, signer, `eth_sendRawTransaction`, Binance order endpoint or withdrawal endpoint. Treat RPC/API keys as secrets, keep `.env` out of version control, use read-only Binance keys with IP restrictions, and set provider usage limits before running a broad pending stream.

