# Morpho Blue Liquidation Bot — Project Context

This file captures the full context of this project so a new Claude Code session
started from this directory can pick up exactly where we left off.

---

## What this project is

An atomic Morpho Blue liquidation bot:
- **Python off-chain monitor** watches borrower health factors in real-time
- **When HF < 1.0**, fires an on-chain Solidity contract
- **The contract**: flash-borrows debt token (Morpho flash loan — free), calls
  `morpho.liquidate()`, swaps received collateral → debt token via UniV3
  SwapRouter02 (multi-hop), repays flash loan, keeps profit

This was chosen over DEX-DEX arbitrage because:
- Liquidations have 5-15% bonus (vs 0.2-0.5% arb spreads)
- Smaller competitors — mainnet arb is dominated by MEV bots
- Feast-or-famine: $0/day calm, $500–50k on a price crash

---

## Repository layout

```
liquidation_bot/
├── contracts/
│   └── MorphoLiquidator.sol       ← atomic flash loan + liquidate + swap
├── script/
│   └── DeployMorphoLiquidator.s.sol
├── test/
│   └── MorphoLiquidator.t.sol     ← Foundry fork tests (mainnet pin)
├── scripts/
│   ├── liq_config.py              ← addresses, ABIs, market definitions
│   ├── morpho_health.py           ← HF math, interest accrual, profit estimate
│   ├── morpho_indexer.py          ← event-driven position tracker
│   ├── liq_executor.py            ← pre-sim + tx submission
│   ├── liq_bot.py                 ← main loop (Multicall3 + HF scan per block)
│   └── backtest_liquidations.py   ← read-only historical P&L backtest (Step 0)
├── tests/
│   ├── test_morpho_health.py      ← 21 unit tests (all pass)
│   └── test_morpho_indexer.py     ← 11 unit tests (all pass)
├── lib/
│   ├── forge-std/
│   └── openzeppelin-contracts/    ← v5.6.1
├── foundry.toml                   ← via_ir = true (needed for stack depth)
├── config.yaml
├── Makefile
└── .env                           ← RPC_URL filled in (Alchemy mainnet)
```

---

## Architecture decisions (verified by Claude Opus)

### Flash loan: Morpho (free), NOT Aave (0.05% fee)
`IMorpho.flashLoan(token, assets, data)` — zero fee, token is already in vault.
Use Aave only as last resort.

### Health factor formula
Morpho does NOT use a "HF" number. Position is liquidatable when:
```
borrowed * price < collateral * LLTV
```
where:
- `borrowed = borrowShares.toAssetsUp(totalBorrowAssets, totalBorrowShares)` — with accrued interest
- `price` = oracle.price() — scaled by `1e36 / 10^(collateralDec - loanDec + 18)`
- Must replicate IRM interest accrual off-chain or HF is stale

We express as: `HF = (collateral * price / 1e36 * LLTV / WAD) / borrowed`
HF < 1.0 → liquidatable.

### liquidate() signature
`morpho.liquidate(params, borrower, seizedAssets, repaidShares, data)`
**Exactly one** of seizedAssets / repaidShares must be non-zero. Passing both
non-zero reverts with `InconsistentInput`.

### Swap paths (multi-hop required for some pairs)
- wstETH → USDC: `wstETH → (100bp) → WETH → (500bp) → USDC`
- cbETH → USDC: `cbETH → (500bp) → WETH → (500bp) → USDC`
- WBTC → USDC: single hop OK
- USDC → WETH: single hop OK
- wstETH → WETH: single hop (100bp pool)

Use `ISwapRouter02.exactInput(ExactInputParams)` with encoded path bytes.

### Incentive factor formula (confirmed correct)
```python
LIF_CURSOR = 0.3
MAX_LIF = 1.15
lif = min(1.15, 1.0 / (1.0 - 0.3 * (1.0 - lltv / WAD)))
```
Examples: LLTV=86% → ~1.044x bonus; LLTV=94.5% → ~1.017x bonus

### Per-block efficiency: Multicall3 batching for positions
`liq_bot._fetch_positions()` batches every `position(market_id, borrower)`
call across all markets into one Multicall3 `aggregate3` (chunked at 500 calls).
Without this, the per-block scan was N+1 RPCs (one per tracked borrower) and
would exceed block time once any market crossed ~50 borrowers. With it,
per-block RPC count is ~2 regardless of borrower set size.

### Critical gaps (NOT yet implemented)
1. ~~**Flashbots bundle submission**~~ ✅ DONE 2026-04-26 — `_send_flashbots_bundle`
   in `liq_executor.py` posts a single-tx bundle to the relay for the next
   `FLASHBOTS_TARGET_BLOCKS` blocks (default 2). Header signed with a separate
   `FLASHBOTS_AUTH_KEY` (no funds, just relay reputation). On failure: by
   default refuses to fall back to the public mempool — opt in with
   `FLASHBOTS_FALLBACK_PUBLIC=1`. **eth_callBundle simulation** runs against
   the relay's next-block view before submission; aborts on revert.
   **Inclusion monitoring**: `check_pending_bundles(block)` (called from
   `liq_bot._process_block`) classifies each pending bundle as MINED /
   REVERTED / MISSED / still pending and logs accordingly.
2. ~~**Partial liquidation sizing**~~ ✅ DONE 2026-04-26 —
   `_cap_seize_by_pool_depth` calls UniV3 QuoterV2 (`UNIV3_QUOTER_V2`)
   `quoteExactInput` on the market's swap path; if the quote can't cover
   `flash_amount × (1 + SWAP_DEPTH_SAFETY_BPS/10000)` (default 1.5 %), bisects
   the seize down up to 4 rounds and either returns the converged size or 0
   (caller skips). Quoter unavailability is non-blocking: falls back to the
   original seize and lets the contract revert if the swap really fails.
3. ~~**Oracle staleness check** — Chainlink heartbeat before trusting price~~
   ✅ DONE 2026-04-26 — `_check_oracle_freshness` in `liq_executor.py:223`
   discovers up to 4 underlying feeds via `BASE_FEED_1/2`, `QUOTE_FEED_1/2`,
   rejects if any has `updatedAt < now - 3600s`. Fail-closed on RPC error.
4. **Bad-debt branch** — collateral=0 post-liquidation needs handling

### Additional gaps surfaced by audit (mainnet-blocking but not fork-blocking)
5. **No wallet ETH balance check** before tx send — fails unhelpfully on empty wallet
6. **No gas-price escalation** under MEV competition — fixed 2 gwei priority tip
   (`liq_config.PRIORITY_FEE_GWEI`); same bid as everyone else, lose by submission order
7. **Hardcoded swap paths per market** — no fallback if a UniV3 pool's liquidity migrates
8. **Indexer re-backfills from `CreateMarket`** on every restart — gets expensive
   as Morpho ages; needs a snapshot/checkpoint
9. **`_estimate_eth_price` heuristic in `liq_bot.py`** has a no-op `wstETH/WETH_945`
   branch and scaling-factor bugs in the wstETH/USDC math — fallback only, but worth fixing

---

## Correct mainnet market params (verified from Morpho API)

These are the REAL oracle addresses — the original guesses were wrong.

| Market | Borrow TVL | Oracle | IRM | Market ID |
|--------|-----------|--------|-----|-----------|
| wstETH/USDT 86% | $149M | `0x95DB30fAb9A3754e42423000DF27732CB2396992` | `0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC` | `0xe7e9694b754c4d4f7e21faf7223f6fa71abaeb10296a4c43a54a7977149687d2` |
| WBTC/USDC 86% | $142M | `0xDddd770BADd886dF3864029e4B377B5F6a2B6b83` | `0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC` | `0x3a85e619751152991742810df6ec69ce473daef99e28a64ab2340d7b7ccfee49` |
| wstETH/WETH 96.5% | $70M | `0xbD60A6770b27E084E8617335ddE769241B0e71D8` | `0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC` | `0xb8fc70e82bc5bb53e773626fcc6a23f7eefa036918d7ef216ecfb1950a94a85e` |
| WBTC/USDT 86% | $50M | `0x008bF4B1cDA0cc9f0e882E0697f036667652E1ef` | `0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC` | `0xa921ef34e2fc7a27ccc50ae7e4b154e16c9799d3387076c421423ef52ac4df99` |
| wstETH/USDC 86% | $40M | `0x48F7E36EB6B826B2dF4B2E630B62Cd25e89E40e2` | `0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC` | `0xb323495f7e4148be5643a4ea4a8221eef163e4bccfdedc2a6f4696baacbc86cc` |
| wstETH/WETH 94.5% | $5M | `0xbD60A6770b27E084E8617335ddE769241B0e71D8` | `0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC` | `0xd0e50cdac92fe2172043f5e0c36532c6369d24947e40968f34a5e8819ca9ec5d` |
| cbETH/USDC 86% | low | `0xDddd770BADd886dF3864029e4B377B5F6a2B6b83` ⚠ | `0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC` | `0xdc3c7f4442b03efb0c` |

⚠ **cbETH/USDC oracle in this table matches WBTC/USDC's** — almost certainly
a copy-paste error in the original table source. Different price feeds shouldn't
share an oracle. `liq_config.py` keeps the prior value `0x1C0b…c69E` until
re-verified against the Morpho API. **Do not propagate the table value blindly.**

**Oracle update status (2026-04 session):**
- ✅ wstETH/USDC 86% — fixed in `liq_config.py`
- ✅ WBTC/USDC 86%  — fixed in `liq_config.py`
- ⚠ cbETH/USDC 86%  — left at prior value, see warning above
- ❌ wstETH/USDT, WBTC/USDT, wstETH/WETH 96.5% — not yet added as markets
  (config currently tracks 5 markets; add these 3 when expanding coverage)

---

## Current status

**Local checks: PASSING.** Last verified 2026-04 session:
- `forge build` — clean (style warnings only, no errors)
- `make test` (Python) — **32/32 pass** (21 health + 11 indexer)
- All call sites coherent: `MorphoLiquidator.liquidate()` is now 7-arg
  (`flashAmount` between `repaidShares` and `swapPath`); `liq_executor.py`
  computes `flashAmount = seized × oracle_price × WAD / 1e36 / lif × 1.005`
  and passes it through both the pre-sim and the build_transaction call;
  the Foundry test computes it inline via the LIF formula.

**Fork run: PASSING (verified 2026-04-26).** `make test-fork` runs all 8 tests
(2 Counter + 6 MorphoLiquidator) green. `test_fork_liquidate_underwater_position`
nets **12,140 USDC profit** on a 10 wstETH seize with a 30% price crash
simulated via `vm.mockCall` on the oracle. The 0.5% LIF buffer holds — no
adjustment needed.

**What was fixed in the 2026-04 session:**
- Removed dead `_estimateFlashAmount` / `_getStoredRepaidShares` stubs from contract
- Added `_cbRepaidShares` to the callback's `delete` cleanup
- Threaded `flashAmount` through `liq_executor.py` (both pre-sim and tx-build)
- Added `_compute_lif_wad()` helper in `liq_executor.py` (pure integer WAD math)
- Fixed wstETH/USDC and WBTC/USDC oracle addresses in `liq_config.py`
- Fixed wstETH/USDC oracle in the Foundry test
- Added LIF computation + `flashAmount` arg to all three test call sites
- Refactored `liq_bot._process_block` to batch all `position()` calls via
  Multicall3 (`_fetch_positions`, chunked at 500) — fixes the N+1 latency bug

**What was fixed in the 2026-04-26 session:**
- web3.py v7 API: `fromBlock`/`toBlock` → `from_block`/`to_block` in
  `backtest_liquidations.py`
- web3.py v7 ABI: added `"anonymous": False` to all event entries in
  `MORPHO_EVENTS_ABI` (v7 requires this field)
- `backtest_liquidations.py` now splits RPCs: `LOGS_RPC` (default
  `https://ethereum-rpc.publicnode.com`) for `eth_getLogs` because Alchemy
  free tier caps `eth_getLogs` at 10 blocks; `RPC_URL` (Alchemy) for archive
  `oracle.price()` eth_calls. CHUNK bumped to 49,000 (publicnode caps at 50k).
- ✅ Step 4 (`make test-fork`) verified end-to-end
- **Sturdiness pass**:
  - Removed dangerous `* 0.5` discount in `liq_executor.py` `min_profit_raw`
    derivation; bumped `MIN_NET_PROFIT_USD` from $50 → $200 (covers 800k gas
    × 50 gwei × $3.5k ETH × 1.3 margin). On-chain `require(profit >= minProfit)`
    floor is now meaningful again.
  - Added Chainlink oracle staleness check (`_check_oracle_freshness`) called
    before pre-sim. Discovers feeds via Morpho's `*_FEED_*` immutables,
    rejects stale (>1h since `updatedAt`). Fail-closed on RPC error.
  - Added Flashbots bundle submission (`_send_flashbots_bundle`). Refactored
    `_send_transaction` to build+sign once, route via relay when
    `USE_FLASHBOTS` is set, and only touch the public mempool when
    `FLASHBOTS_FALLBACK_PUBLIC=1`. Header auth with a separate
    `FLASHBOTS_AUTH_KEY` (relay reputation only — no funds).
  - Added `eth_callBundle` relay-side simulation before `eth_sendBundle`
    (catches reverts the public eth_call at `latest` would miss). Network
    errors during sim are non-blocking; only relay-confirmed reverts abort.
  - Added `PendingBundle` tracking + `check_pending_bundles(block)` —
    classifies submitted bundles as MINED / REVERTED / MISSED. Wired into
    `liq_bot._process_block` so it runs every poll.
  - Added UniV3 partial liquidation sizing via `_cap_seize_by_pool_depth`
    (QuoterV2 + 1.5 % safety margin, bisects up to 4 rounds, fail-open on
    RPC error to avoid blocking on a transient quoter outage).
  - 23 new unit tests across `tests/test_executor_freshness.py` (6),
    `tests/test_flashbots.py` (7), `tests/test_executor_pending.py` (5), and
    `tests/test_executor_sizing.py` (5). `make test` → **55/55 pass**.

### What needs to happen next

#### Step 0 — Validate the hypothesis before more contract work (recommended first)

Before finishing the contract + Foundry test, confirm the opportunity is real
and capturable. Token-cheap, code-cheap, no on-chain action.

```bash
# Backtest a window of Morpho Blue liquidations on mainnet (read-only)
python scripts/backtest_liquidations.py <start_block> <end_block> out/30d.csv
```

`scripts/backtest_liquidations.py` (~140 LoC) does:
- Pulls all `Liquidate` events in the window via `eth_getLogs` (chunked).
- Resolves unknown market_ids via `idToMarketParams()` (cached).
- Prices each event at its block via the market oracle (one `eth_call`/event).
- Applies pessimistic slippage (`SLIPPAGE_PCT`, default 1.5%) + flat gas
  (`GAS_USD`, default $40).
- Reports: per-market count/gross/net $; top-10 liquidators with $ share;
  count of blocks with >1 distinct liquidator (contested-block proxy).
- Optional per-event CSV for deeper slicing.

**Decision rule from the output:**
- Top 3 callers capture >80% of net $ → MEV-saturated; pivot to lower-TVL or
  newer markets, or shelve mainnet and consider an L2.
- Long-tail of small wins across many callers → opportunity is real; proceed
  to contract fix (Step 1).
- One or two outlier events dominate → unstable income; not worth bot infra.

**Known caveats baked in (read before trusting numbers):**
- WETH/wstETH/cbETH/rETH priced via flat env var `ETH_USD_BACKTEST`. Fine for
  order-of-magnitude; for rigor, fetch Chainlink `latestRoundData` per block.
- Markets with non-stable, non-WETH loan tokens are skipped (no USD reference).
- Race not modeled — every event counted as if we'd have won. Use top-callers
  + contested-blocks numbers as the race-intensity proxy.
- Flat $40 gas undercounts congestion windows (when liquidations actually fire).

#### Step 1 — Finish the contract fix ✅ DONE (2026-04)
Contract `liquidate()` is 7-arg with `flashAmount` between `repaidShares` and
`swapPath`. `_cbRepaidShares` callback storage exists and is cleaned up. Dead
`_estimateFlashAmount` / `_getStoredRepaidShares` stubs removed.

#### Step 2 — Update liq_config.py ⚠ PARTIAL (2026-04)
- ✅ wstETH/USDC oracle fixed
- ✅ WBTC/USDC oracle fixed
- ⚠ cbETH/USDC oracle left at prior value (see warning under the oracle table)
- ❌ wstETH/USDT / WBTC/USDT / wstETH/WETH 96.5% — not yet added as markets

#### Step 3 — Update the fork test ✅ DONE (2026-04)
Oracle fixed; `flashAmount` threaded through all three `liquidator.liquidate(...)`
call sites; the underwater test computes it inline via the LIF formula
(`flashAmt = seize × crashedPrice / 1e36 × WAD / lifWad × 1.005`).

#### Step 4 — Run and verify ✅ DONE (2026-04-26)
```bash
make test          # ✅ 32/32 Python pass
make test-fork     # ✅ 8/8 Foundry pass — underwater test nets 12,140 USDC
```
LIF buffer at 0.5% holds. No adjustment required.

#### Step 0 backtest result (2026-04-26 — quiet 30d window, blocks 24748392–24964392)
- 135 events / 30d, 100 priced; total **net $5,626** after 1.5% slippage + $40 gas/event
- `0x4aA734eD9591F10D8492A2B75A4Cf6914ED35e8D` alone captured $8,143 net
  (144% of total — most other liquidators lost money on small events)
- 0/100 contested blocks (no two distinct liquidators in same block)
- **Decision rule says "one outlier dominates → unstable income; not worth bot
  infra"** — but this was a calm window with no major price crash. Re-run over
  a known crash window (e.g. a multi-percent ETH drawdown day) before shelving.
- Caveats: 35/135 events were skipped (loan token not in `LOAN_USD`); many
  market labels show `?/X` because `TOKENS` map is small. Expanding both would
  improve coverage.

---

## Key addresses (mainnet)

```
Morpho Blue:     0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb
Multicall3:      0xcA11bde05977b3631167028862bE2a173976CA11
SwapRouter02:    0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45
Aave V3 Pool:    0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2  (fallback only)

WETH:   0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2
WBTC:   0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599
USDC:   0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48
USDT:   0xdAC17F958D2ee523a2206206994597C13D831ec7
wstETH: 0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0
cbETH:  0xBe9895146f7AF43049ca1c1AE358B0541Ea49704
```

---

## How to run

```bash
# Python unit tests (no network)
make test

# Compile Solidity
make build

# Start mainnet fork
make fork

# Deploy to local fork (free Anvil test key)
make deploy-fork

# Run bot in detection-only mode (no wallet needed)
make bot-dry

# Run Foundry fork tests (needs RPC_URL in .env)
make test-fork
```

---

## .env template

```
RPC_URL=https://eth-mainnet.g.alchemy.com/v2/YOUR_KEY
SEPOLIA_RPC_URL=https://eth-sepolia.g.alchemy.com/v2/YOUR_KEY
RPC_URL_FALLBACK=https://rpc.ankr.com/eth
CHAIN_ID=1
PRIVATE_KEY=          # dedicated bot wallet — NOT personal
LIQUIDATOR_ADDRESS=   # fill after deploy
ETHERSCAN_API_KEY=
# Flashbots — required on mainnet to avoid public-mempool sandwich risk
USE_FLASHBOTS=1                   # auto-set by CHAIN_ID==1 if unset
FLASHBOTS_AUTH_KEY=               # any random ECDSA key; NOT the wallet key
FLASHBOTS_RELAY_URL=https://relay.flashbots.net
FLASHBOTS_FALLBACK_PUBLIC=0       # 0 = refuse public fallback; 1 = allow
FLASHBOTS_TARGET_BLOCKS=2         # submit to next N blocks for inclusion odds
LOGS_RPC=                         # backtester only; defaults to publicnode
```

---

## Go-live checklist

- [x] Fix contract + test (Step 1–3 above) — done 2026-04
- [ ] **(recommended first)** Run Step 0 backtest; decide whether to proceed
- [ ] `make test-fork` passes end-to-end
- [ ] Add Flashbots bundle submission to liq_executor.py
- [ ] Add partial liquidation sizing (cap by UniV3 pool depth)
- [ ] Add oracle staleness check (Chainlink heartbeat)
- [ ] Add wallet ETH balance pre-check + gas-price escalation under competition
- [ ] Fill PRIVATE_KEY in .env (dedicated wallet)
- [ ] `make fork` → `make deploy-fork` → `make bot-fork` (zero-cost dry run)
- [ ] Fund wallet 0.1 ETH → `make deploy-mainnet` → `make bot`
