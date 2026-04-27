# ISSUES — Morpho Blue Liquidation Bot

Tracker derived from architecture audit (2026-04-26). Items grouped by impact
on whether the bot makes money. Mark with `[x]` when done. Add `Resolved:`
line + commit ref when closing.

Status legend: **P0** = blocks deploy or loses principal. **P1** = systematic
mis-pricing or mis-bidding. **P2** = robustness. **P3** = nice-to-have.

---

## P0 — Blocks deploy / loses money

### [x] #1  USDC/WETH_915 oracle address looks fabricated
- **Where:** `scripts/liq_config.py:149`
- **Symptom:** Oracle `0x48F7E36EB6B826B2dF4B2b18bF4bF3b8F1CcC1Ba` shares
  first 22 hex chars with `wstETH/USDC_86` oracle then diverges into a
  low-entropy tail. Almost certainly a copy-paste typo.
- **Impact:** `oracle.price()` reverts (bot logs and skips) or returns
  garbage (bot fires losing tx). Either way: dead market.
- **Fix:** Pull real oracle from Morpho API for `USDC/WETH_91.5%` market.
  Replace and add a Foundry fork test that asserts `oracle.price() > 0`.
  Until verified: market is disabled (see commit removing it from MARKETS).
Resolved: 2026-04-27 — Morpho API (chainId=1) returns no USDC/WETH market. Market does not exist on mainnet. Stays disabled permanently; no fix needed.

### [x] #2  cbETH/USDC_86 oracle unverified
- **Where:** `scripts/liq_config.py:137`
- **Symptom:** CLAUDE.md flagged: original table copied WBTC/USDC's oracle.
  Current value `0x1C0b4537f13E2b5Ebf977aE7b74d7f2e1326c69E` is the prior
  guess, not API-verified.
- **Impact:** Same as #1.
- **Fix:** Same as #1. Until verified: disabled.
Resolved: 2026-04-27 — Verified against Morpho API + on-chain `idToMarketParams`. The cbETH/USDC_86 market (0xdc3c7f44...) was created with oracle `0xDddd770BADd886dF3864029e4B377B5F6a2B6b83` — which is the WBTC/USDC oracle (returns BTC/USD price ~$76k). The market is broken by construction; `price()` returns WBTC-scale values for cbETH collateral, making liquidation math nonsensical. Market stays disabled permanently; this is a Morpho market creation error, not a config typo we can fix.

### [x] #3  Indexer breaks on Alchemy free tier
- **Where:** `scripts/morpho_indexer.py:31` (`BACKFILL_CHUNK = 2_000`),
  `:153` (`5_000_000` block lookback in `_find_earliest_market_block`),
  `:184` (`get_logs` in `_fetch_events_range`).
- **Symptom:** Alchemy free tier caps `eth_getLogs` at 10 blocks
  (memory: `reference_alchemy_getlogs_cap.md`). All three calls exceed cap.
  `_find_earliest_market_block` swallows the error, falls back to
  `current - 1_000_000`. `_fetch_events_range` logs "getLogs failed",
  `time.sleep(1)`, advances chunk pointer. **Net: zero borrowers indexed,
  bot finds zero candidates forever.**
- **Impact:** Bot looks healthy in logs; never executes.
- **Fix:** Add `LOGS_RPC` env (default `https://ethereum-rpc.publicnode.com`,
  same as backtester). Pass a separate `Web3` instance to `MorphoIndexer` for
  `get_logs` calls; keep main RPC for archive `eth_call`. Drop chunk to ~500
  to fit publicnode 50k cap with margin.
Resolved: 2026-04-26 — LOGS_RPC env routed through MorphoIndexer; BACKFILL_CHUNK=500; liq_bot._connect_logs()

### [ ] #4  Step 0 hypothesis only validated on a calm window
- **Where:** `CLAUDE.md` Step 0 result.
- **Symptom:** 30d backtest = $5,626 net, single liquidator captured 144%
  of net total, 0/100 contested blocks. CLAUDE.md decision rule says
  "*one outlier dominates → unstable income; not worth bot infra.*" The
  window had no major price crash.
- **Impact:** No evidence the bot can win bids when liquidations actually
  fire. Real revenue concentrates in volatility windows.
- **Fix:** Re-run `scripts/backtest_liquidations.py` over a known crash
  window (e.g. 2024-08-05 unwind, or any day with >5% ETH move). If long-tail
  callers still 1-2 deep on a volatile day → shelve mainnet, evaluate Base /
  Arbitrum Morpho where competition is thinner.

---

## P1 — Wrong economics (bot misjudges every opp)

### [x] #5  `_token_price_usd` uses constants instead of oracle
- **Where:** `scripts/liq_executor.py:553`
- **Symptom:**
  ```
  WBTC   = eth_price * 15.0     # real BTC/ETH ratio is 17–28
  wstETH = eth_price * 1.05     # real wstETH/ETH is ~1.18
  cbETH  = eth_price * 1.05     # real cbETH/ETH is ~1.10
  rETH   = eth_price * 1.05     # real rETH/ETH is ~1.13
  ```
- **Impact:** `_estimate_profit` and `_usd_to_raw(MIN_NET_PROFIT_USD)` both
  wrong. WBTC profit estimates ~50% low → real opps gated out. LST `min_profit_raw`
  passed to contract is too low → on-chain floor weaker than intended.
- **Fix:** Use `opp.oracle_price` (already fetched) for collateral USD value
  via the market oracle, and add a Chainlink reader for loan-token USD
  (USDC = 1 anyway, WETH from Chainlink ETH/USD feed).
Resolved: 2026-04-26 — _estimate_profit derives collat_price from opp.oracle_price; fallback to symbol table

### [x] #6  `compute_max_seizable_collateral` returns full collateral
- **Where:** `scripts/morpho_health.py:178`
- **Symptom:** Returns `collateral` unconditionally. `_cap_seize_by_pool_depth`
  caps it later, but only by pool depth, not by what makes the position
  healthy. Result: over-seizes, repays more debt than needed, inflates flash
  loan size, eats more swap slippage, dilutes profit.
- **Fix:** Compute optimal seize that brings HF back to ~1.0:
  `seize = (borrowed * oracle / 1e36 - collateral * lltv / WAD) /
          (lltv / WAD - 1 / lif)`
  Cap by full collateral (bad-debt case).
Resolved: 2026-04-26 — optimal seize formula implemented; bad-debt caps to full collateral; 6 tests added

### [x] #7  Static `PRIORITY_FEE_GWEI = 2.0`
- **Where:** `scripts/liq_config.py:39`
- **Symptom:** Loses every contested liquidation race. Flashbots reduces
  but doesn't eliminate — bundles still bid via priority fee or
  `coinbase.transfer(profit)`.
- **Fix:** Read `eth_feeHistory(20, 'latest', [90])` p90 of recent priority
  tips. Floor 2 gwei, ceiling = whatever still leaves `MIN_NET_PROFIT_USD`.
Resolved: 2026-04-26 — _dynamic_priority_fee_wei() reads eth_feeHistory(20) p90; floors at config

### [x] #8  ETH price source fragile
- **Where:** `scripts/liq_bot.py:453` `_estimate_eth_price`
- **Symptom:** Only derives ETH/USD from `wstETH/USDC_86` market. If that
  market's oracle returns 0 or market is disabled, falls back to constant
  `ETH_PRICE_USD = 3000.0`.
- **Impact:** Stale ETH price → wrong gas USD → wrong profit estimate.
- **Fix:** Direct read of Chainlink ETH/USD aggregator
  (`0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419`), heartbeat-checked.
Resolved: 2026-04-26 — _estimate_eth_price reads CHAINLINK_ETH_USD; falls back to wstETH/USDC oracle

### [x] #9  No wallet ETH balance check
- **Where:** `scripts/liq_executor.py:267` `_send_transaction`
- **Symptom:** First post-deploy gas-out gives confusing "send failed" log.
- **Fix:** Before signing, check `account.balance >= max_fee * gas_limit`.
  Skip + WARN if not.
Resolved: 2026-04-26 — balance check in _send_transaction before signing; WARN + return None if short

---

## P2 — Robustness

### [x] #10  Bad-debt branch unhandled
- **Where:** `contracts/MorphoLiquidator.sol:185`
- **Symptom:** Borrower with collateral=0 post-liquidation: Morpho zeros
  debt, returns less seized than predicted. `require(loanBalanceAfter >= assets)`
  reverts → only gas wasted (~$5–30 per attempt).
- **Fix:** In `_estimate_profit`, predict bad-debt mode (`collateral_value <
  borrowed_value`) and either skip or size to grab full collateral with a
  realistic post-swap repayment estimate.
Resolved: 2026-04-26 — zero-collateral guard added in execute(); bad-debt mode logged and proceeds (LIF covers repayment)

### [x] #11  Indexer re-backfills from CreateMarket on every restart
- **Where:** `scripts/morpho_indexer.py:73` `backfill`
- **Symptom:** Starts from earliest market block every boot. Cost grows
  linearly as Morpho ages.
- **Fix:** Persist `_borrowers` set and `_last_processed_block` to disk.
  Snapshot every 100 blocks + on shutdown.
Resolved: 2026-04-26 — save_snapshot()/_load_snapshot() to data/indexer_snapshot.json; saved every 100 blocks + on SIGTERM

### [x] #12  Oracle freshness check fail-OPEN for non-Chainlink oracles
- **Where:** `scripts/liq_executor.py:486` `_check_oracle_freshness`
- **Symptom:** If `_discover_oracle_feeds` returns empty (oracle isn't a
  `MorphoChainlinkOracleV2`), function returns `True, "no chainlink feeds"`.
  Morpho has Pyth, Redstone, custom oracles.
- **Fix:** Per-market oracle-type config. If unknown oracle type and no
  freshness handler defined → skip the market entirely, not the check.
Resolved: 2026-04-26 — _discover_oracle_feeds returns (feeds, recognized); unrecognized oracle fails-closed; 2 new tests

### [x] #13  `_send_flashbots_bundle` keeps submitting after first acceptance
- **Where:** `scripts/liq_executor.py:369`
- **Symptom:** Loop continues even after `accepted_any = True`. Wastes
  relay quota. Minor.
- **Fix:** Either intentional (multi-block coverage) or break on first ack.
  Document choice.
Resolved: 2026-04-26 — multi-block intentional; documented in _send_flashbots_bundle comment

### [x] #14  No nonce manager
- **Where:** `scripts/liq_executor.py:318`
- **Symptom:** Two opps in same block both call `get_transaction_count`,
  both get same nonce. Second tx fails silently or wastes a bundle slot.
- **Fix:** Per-bot nonce cache; increment on every signed tx; reset on
  receipt confirmation or error.
Resolved: 2026-04-26 — self._nonce cache in LiqExecutor; increments on sign, reset to None on mined/reverted receipt

---

## P3 — Coverage / niceties

### [ ] #15  Only 5 markets configured
- **Where:** `scripts/liq_config.py:108`
- **Symptom:** Morpho has dozens of markets. Long-tail / low-TVL markets
  often have less competition.
- **Fix:** Auto-discover all markets from Morpho API; filter by min TVL.

### [x] #16  Profit estimate ignores Flashbots bid
- **Where:** `scripts/liq_executor.py:244` `_estimate_profit`
- **Symptom:** Real Flashbots competition is `coinbase.transfer(profit)` to
  builder. Bot's $200 floor doesn't subtract bid you'd actually need.
- **Fix:** Subtract a bid-budget (e.g. 30% of estimated profit) when
  USE_FLASHBOTS=1.
Resolved: 2026-04-26 — profit *= 0.7 when USE_FLASHBOTS in _estimate_profit

### [x] #17  Backtester skips unknown loan tokens
- **Where:** `scripts/backtest_liquidations.py` (LOAN_USD map)
- **Symptom:** Under-counts opportunity.
- **Fix:** Pull loan-token Chainlink price per block; expand TOKENS map.
Resolved: 2026-04-27 — Replaced static `LOAN_USD` dict with `_get_loan_usd_price()`. Stablecoins (USDC/USDT/DAI) return 1.0; WETH and WBTC hit Chainlink `latestRoundData()` at the event block for per-block accuracy. Results are cached `(addr, block)` → float to avoid duplicate RPCs. Unknown tokens still skipped (no feed registered). `ETH_USD_BACKTEST` env var removed.

---

## How to use this file

1. Pick highest-priority `[ ]` item.
2. Branch, fix, add a regression test where applicable.
3. Mark `[x]` and append:
   ```
   Resolved: <commit-sha> — <one-line summary>
   ```
4. Open a PR; reference the issue number from this file in the title.

P0 items must all close before any mainnet deploy. P1 must close before
funding more than test-amount capital.
