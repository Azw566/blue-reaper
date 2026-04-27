"""
Morpho Blue liquidation bot — main loop.

On each new block:
  1. Fetch market state + oracle prices via Multicall3
  2. Apply interest accrual off-chain
  3. Recompute health factor for all known borrowers
  4. For positions with HF < 1.0, size the seizure and fire the executor
"""

import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

from web3 import Web3

# Resolve scripts/ directory regardless of CWD
_HERE = Path(__file__).parent
sys.path.insert(0, str(_HERE))

from liq_config import (
    RPC_URL,
    RPC_URL_FALLBACK,
    LOGS_RPC,
    CHAIN_ID,
    MORPHO_BLUE,
    MULTICALL3,
    MORPHO_ABI,
    ORACLE_ABI,
    IRM_ABI,
    MARKETS,
    CHAINLINK_ETH_USD,
    CHAINLINK_AGGREGATOR_ABI,
    USE_FLASHBOTS,
)
from morpho_health import (
    accrue_interest,
    compute_health_factor,
    compute_max_seizable_collateral,
    to_assets_up,
    WAD,
)
from morpho_indexer import MorphoIndexer
from liq_executor import LiqExecutor, LiqOpportunity

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

LIQUIDATOR_ADDRESS = os.getenv("LIQUIDATOR_ADDRESS", "")
LIQUIDATOR_ABI_PATH = _HERE.parent / "out" / "MorphoLiquidator.sol" / "MorphoLiquidator.json"

HF_TRIGGER      = 0.999   # liquidate when HF drops below this (slightly below 1.0 for rounding)
POLL_INTERVAL   = 3.0     # seconds between block polls (mainnet ~12s blocks; 3s = 4 polls/block)
ETH_PRICE_USD   = 3000.0  # fallback if no price feed available

# Multicall3 ABI — aggregate3 only
MULTICALL3_ABI = [
    {
        "name": "aggregate3",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "calls", "type": "tuple[]", "components": [
            {"name": "target",       "type": "address"},
            {"name": "allowFailure", "type": "bool"},
            {"name": "callData",     "type": "bytes"},
        ]}],
        "outputs": [{"name": "returnData", "type": "tuple[]", "components": [
            {"name": "success",     "type": "bool"},
            {"name": "returnData",  "type": "bytes"},
        ]}],
    }
]


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------

class LiqBot:
    def __init__(self):
        self.w3 = self._connect()
        self.logs_w3 = self._connect_logs()
        self.running = False

        self.morpho = self.w3.eth.contract(
            address=Web3.to_checksum_address(MORPHO_BLUE),
            abi=MORPHO_ABI,
        )
        self.multicall = self.w3.eth.contract(
            address=Web3.to_checksum_address(MULTICALL3),
            abi=MULTICALL3_ABI,
        )

        self.indexer = MorphoIndexer(self.w3, logs_w3=self.logs_w3)

        liq_abi = self._load_liquidator_abi()
        self.executor = LiqExecutor(self.w3, LIQUIDATOR_ADDRESS, liq_abi) if LIQUIDATOR_ADDRESS else None

        # Per-market oracle/irm contract instances
        self._oracle_contracts = {
            key: self.w3.eth.contract(
                address=Web3.to_checksum_address(params["oracle"]),
                abi=ORACLE_ABI,
            )
            for key, params in MARKETS.items()
        }
        self._irm_contracts = {
            key: self.w3.eth.contract(
                address=Web3.to_checksum_address(params["irm"]),
                abi=IRM_ABI,
            )
            for key, params in MARKETS.items()
        }

        self._last_block = 0
        self._eth_price = ETH_PRICE_USD

    # ------------------------------------------------------------------
    # Startup
    # ------------------------------------------------------------------

    def start(self):
        if not LIQUIDATOR_ADDRESS:
            logger.warning("LIQUIDATOR_ADDRESS not set — will detect but not execute")
        if USE_FLASHBOTS and not os.getenv("FLASHBOTS_AUTH_KEY"):
            logger.warning(
                "FLASHBOTS_AUTH_KEY not set — transactions will be public-mempool visible "
                "(sandwich risk). Set this before running on mainnet."
            )

        logger.info("Backfilling Morpho position index ...")
        self.indexer.backfill()
        logger.info(f"Index ready: {self.indexer.total_tracked()} positions tracked")

        self.running = True
        signal.signal(signal.SIGINT,  self._handle_stop)
        signal.signal(signal.SIGTERM, self._handle_stop)

        logger.info("Starting block monitoring loop ...")
        self._monitoring_loop()

    def _handle_stop(self, *_):
        logger.info("Shutdown signal received")
        self.running = False
        self.indexer.save_snapshot()

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def _monitoring_loop(self):
        while self.running:
            try:
                current_block = self.w3.eth.block_number
                if current_block <= self._last_block:
                    time.sleep(POLL_INTERVAL)
                    continue

                self._process_block(current_block)
                self._last_block = current_block

            except Exception as e:
                logger.error(f"Loop error: {e}", exc_info=True)
                time.sleep(2)

    def _process_block(self, block: int):
        # Reconcile bundles submitted in earlier blocks (mined / missed / still pending)
        if self.executor:
            self.executor.check_pending_bundles(block)

        # Update position index with new events
        new_positions = self.indexer.poll(block)
        if new_positions:
            logger.info(f"Block {block}: +{new_positions} new positions indexed")

        # Fetch market state + oracle prices for all markets in one Multicall3 call
        market_states = self._fetch_market_states()

        # Update ETH price estimate
        self._eth_price = self._estimate_eth_price(market_states) or self._eth_price

        gas_price = self.w3.eth.gas_price

        # Batch-fetch all positions (was N serial RPCs per block; now ~1 per 500 borrowers)
        market_ids = {k: self._market_id(MARKETS[k]) for k in market_states}
        borrowers_by_market = {
            k: self.indexer.get_borrowers(k) for k in market_ids
        }
        positions = self._fetch_positions(market_ids, borrowers_by_market)

        # Check all known borrowers using already-fetched data — no RPCs in this loop
        candidates = 0
        for market_key, params in MARKETS.items():
            state = market_states.get(market_key)
            if not state:
                continue

            oracle_price, market_data, borrow_rate = state

            # Accrue interest
            tba, tbs, tsa, tss = accrue_interest(
                total_borrow_assets  = market_data["totalBorrowAssets"],
                total_borrow_shares  = market_data["totalBorrowShares"],
                total_supply_assets  = market_data["totalSupplyAssets"],
                total_supply_shares  = market_data["totalSupplyShares"],
                last_update          = market_data["lastUpdate"],
                fee                  = market_data["fee"],
                borrow_rate_per_second = borrow_rate,
            )

            for borrower in borrowers_by_market.get(market_key, set()):
                pos = positions.get((market_key, borrower))
                if pos is None:
                    continue
                borrow_shares, collateral = pos
                if borrow_shares == 0 or collateral == 0:
                    continue

                hf = compute_health_factor(
                    collateral, borrow_shares,
                    tba, tbs,
                    oracle_price, params["lltv"],
                )

                if hf < HF_TRIGGER:
                    candidates += 1
                    self._handle_liquidation(
                        market_key, params, borrower,
                        collateral, borrow_shares, tba, tbs,
                        oracle_price, gas_price, hf,
                    )

        if candidates:
            logger.info(f"Block {block}: {candidates} liquidation candidates found")

    # ------------------------------------------------------------------
    # Liquidation dispatch
    # ------------------------------------------------------------------

    def _handle_liquidation(
        self, market_key, params, borrower,
        collateral, borrow_shares, tba, tbs,
        oracle_price, gas_price, hf,
    ):
        seized = compute_max_seizable_collateral(
            collateral, borrow_shares, tba, tbs, oracle_price, params["lltv"]
        )
        estimated_repaid = to_assets_up(borrow_shares, tba, tbs)

        opp = LiqOpportunity(
            market_key          = market_key,
            borrower            = borrower,
            collateral          = collateral,
            borrow_shares       = borrow_shares,
            total_borrow_assets = tba,
            total_borrow_shares = tbs,
            oracle_price        = oracle_price,
            seized_assets       = seized,
            estimated_repaid    = estimated_repaid,
            eth_price_usd       = self._eth_price,
            gas_price_wei       = gas_price,
        )

        logger.info(
            f"[{market_key}] LIQUIDATION CANDIDATE {borrower[:10]} "
            f"HF={hf:.4f} collateral={collateral/1e18:.4f} seize={seized/1e18:.4f}"
        )

        if self.executor:
            self.executor.execute(opp)
        else:
            logger.info("No executor configured — detection only")

    # ------------------------------------------------------------------
    # Multicall3 market state fetch
    # ------------------------------------------------------------------

    def _fetch_market_states(self) -> dict:
        """
        Batch-fetch (market_state, oracle_price, borrow_rate) for all markets.
        Returns dict: market_key → (oracle_price, market_data_dict, borrow_rate_per_sec)
        """
        calls = []
        keys  = []

        for market_key, params in MARKETS.items():
            mid = self._market_id(params)

            # market(id)
            calls.append({
                "target":       Web3.to_checksum_address(MORPHO_BLUE),
                "allowFailure": True,
                "callData":     self.morpho.encode_abi("market", args=[mid]),
            })
            keys.append((market_key, "market"))

            # oracle.price()
            oracle = self._oracle_contracts[market_key]
            calls.append({
                "target":       Web3.to_checksum_address(params["oracle"]),
                "allowFailure": True,
                "callData":     oracle.encode_abi("price", args=[]),
            })
            keys.append((market_key, "oracle"))

            # irm.borrowRateView(marketParams, market) — requires market data first;
            # for simplicity we skip IRM in multicall and call separately when needed.

        try:
            results = self.multicall.functions.aggregate3(calls).call()
        except Exception as e:
            logger.error(f"Multicall3 failed: {e}")
            return {}

        # Parse results
        raw: dict[str, dict] = {}
        for i, (market_key, kind) in enumerate(keys):
            success, data = results[i]
            if not success or not data:
                continue
            if market_key not in raw:
                raw[market_key] = {}
            raw[market_key][kind] = data

        out = {}
        for market_key, params in MARKETS.items():
            if market_key not in raw:
                continue
            try:
                m_data = self.w3.codec.decode(
                    ["uint128", "uint128", "uint128", "uint128", "uint128", "uint128"],
                    raw[market_key].get("market", b""),
                )
                o_data = self.w3.codec.decode(
                    ["uint256"],
                    raw[market_key].get("oracle", b""),
                )
                market_dict = {
                    "totalSupplyAssets": m_data[0],
                    "totalSupplyShares": m_data[1],
                    "totalBorrowAssets": m_data[2],
                    "totalBorrowShares": m_data[3],
                    "lastUpdate":        m_data[4],
                    "fee":               m_data[5],
                }
                oracle_price = o_data[0]

                # Fetch borrow rate separately (cheap single call, per-market)
                borrow_rate = self._fetch_borrow_rate(market_key, params, market_dict)

                out[market_key] = (oracle_price, market_dict, borrow_rate)
            except Exception as e:
                logger.debug(f"Parse error for {market_key}: {e}")

        return out

    def _fetch_positions(
        self,
        market_ids: dict,
        borrowers_by_market: dict,
    ) -> dict:
        """
        Batch-fetch position(market_id, borrower) for all (market, borrower) pairs
        via Multicall3. Returns {(market_key, borrower): (borrow_shares, collateral)}.
        Chunks calls to stay under per-tx gas limits.
        """
        calls = []
        keys  = []
        for market_key, mid in market_ids.items():
            for borrower in borrowers_by_market.get(market_key, set()):
                calls.append({
                    "target":       Web3.to_checksum_address(MORPHO_BLUE),
                    "allowFailure": True,
                    "callData":     self.morpho.encode_abi(
                        "position",
                        args=[mid, Web3.to_checksum_address(borrower)],
                    ),
                })
                keys.append((market_key, borrower))

        if not calls:
            return {}

        POS_CHUNK = 500
        out: dict = {}
        for i in range(0, len(calls), POS_CHUNK):
            chunk      = calls[i : i + POS_CHUNK]
            chunk_keys = keys [i : i + POS_CHUNK]
            try:
                results = self.multicall.functions.aggregate3(chunk).call()
            except Exception as e:
                logger.error(f"Multicall3 position chunk @{i} failed: {e}")
                continue
            for (mk, br), (success, data) in zip(chunk_keys, results):
                if not success or not data:
                    continue
                try:
                    _supply, borrow_shares, collateral = self.w3.codec.decode(
                        ["uint256", "uint128", "uint128"], data,
                    )
                    out[(mk, br)] = (borrow_shares, collateral)
                except Exception:
                    pass
        return out

    def _fetch_borrow_rate(self, market_key: str, params: dict, market_data: dict) -> int:
        try:
            market_params_tuple = (
                Web3.to_checksum_address(params["loan_token"]),
                Web3.to_checksum_address(params["collateral_token"]),
                Web3.to_checksum_address(params["oracle"]),
                Web3.to_checksum_address(params["irm"]),
                params["lltv"],
            )
            market_tuple = (
                market_data["totalSupplyAssets"],
                market_data["totalSupplyShares"],
                market_data["totalBorrowAssets"],
                market_data["totalBorrowShares"],
                market_data["lastUpdate"],
                market_data["fee"],
            )
            return self._irm_contracts[market_key].functions.borrowRateView(
                market_params_tuple, market_tuple
            ).call()
        except Exception:
            return 0

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------

    def _market_id(self, params: dict) -> bytes:
        from eth_abi import encode as eth_encode
        encoded = eth_encode(
            ["address", "address", "address", "address", "uint256"],
            [
                Web3.to_checksum_address(params["loan_token"]),
                Web3.to_checksum_address(params["collateral_token"]),
                Web3.to_checksum_address(params["oracle"]),
                Web3.to_checksum_address(params["irm"]),
                params["lltv"],
            ],
        )
        return Web3.keccak(encoded)

    def _estimate_eth_price(self, market_states: dict) -> float:
        """Read ETH/USD from Chainlink; fall back to oracle-derived price."""
        try:
            agg = self.w3.eth.contract(
                address=Web3.to_checksum_address(CHAINLINK_ETH_USD),
                abi=CHAINLINK_AGGREGATOR_ABI,
            )
            _, answer, _, updated_at, _ = agg.functions.latestRoundData().call()
            if answer > 0 and (time.time() - updated_at) < 3600:
                return float(answer) / 1e8  # Chainlink ETH/USD: 8 decimals
        except Exception as e:
            logger.warning(f"Chainlink ETH/USD read failed: {e}")

        # Fallback: derive from wstETH/USDC oracle (oracle_price / 1e24 ≈ USDC/wstETH)
        state = market_states.get("wstETH/USDC_86")
        if state:
            oracle_price, _, _ = state
            if oracle_price > 0:
                price = oracle_price / (10 ** 24)
                if 100 < price < 100_000:
                    return price / 1.05  # approximate ETH price from wstETH/USDC
        return 0.0

    def _load_liquidator_abi(self) -> list:
        if LIQUIDATOR_ABI_PATH.exists():
            with open(LIQUIDATOR_ABI_PATH) as f:
                artifact = json.load(f)
                return artifact.get("abi", [])
        logger.warning(f"Liquidator ABI not found at {LIQUIDATOR_ABI_PATH} — build with `forge build`")
        return []

    def _connect(self) -> Web3:
        for url in [RPC_URL, RPC_URL_FALLBACK]:
            if not url:
                continue
            try:
                w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 10}))
                if w3.is_connected():
                    logger.info(f"Connected to {url[:40]}...")
                    return w3
            except Exception:
                pass
        raise RuntimeError("Could not connect to any RPC endpoint")

    def _connect_logs(self) -> Web3:
        """
        Separate Web3 instance for eth_getLogs. Defaults to publicnode (50k
        block cap); main RPC (Alchemy) caps at 10 on free tier.
        Falls back to main w3 if LOGS_RPC unreachable.
        """
        if not LOGS_RPC:
            return self.w3
        try:
            w3 = Web3(Web3.HTTPProvider(LOGS_RPC, request_kwargs={"timeout": 10}))
            if w3.is_connected():
                logger.info(f"Connected logs RPC to {LOGS_RPC[:40]}...")
                return w3
        except Exception as e:
            logger.warning(f"LOGS_RPC unreachable ({e}); falling back to main RPC")
        return self.w3


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    bot = LiqBot()
    bot.start()
