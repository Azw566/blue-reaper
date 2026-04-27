"""
Liquidation executor.

Receives a candidate liquidation opportunity, pre-simulates it via eth_call,
estimates profit, and submits via Flashbots (or public mempool as fallback).
"""

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Optional

import requests
from web3 import Web3
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_abi import encode

from liq_config import (
    PRIVATE_KEY,
    GAS_LIMIT_LIQUIDATE,
    PRIORITY_FEE_GWEI,
    MIN_NET_PROFIT_USD,
    ORACLE_HEARTBEAT_SECONDS,
    MARKETS,
    TOKENS,
    TOKEN_DECIMALS,
    MORPHO_ORACLE_FEEDS_ABI,
    CHAINLINK_AGGREGATOR_ABI,
    USE_FLASHBOTS,
    FLASHBOTS_AUTH_KEY,
    FLASHBOTS_RELAY_URL,
    FLASHBOTS_FALLBACK_PUBLIC,
    FLASHBOTS_TARGET_BLOCKS,
    UNIV3_QUOTER_V2,
    UNIV3_QUOTER_ABI,
    SWAP_DEPTH_SAFETY_BPS,
)
from morpho_health import estimate_profit_usd, compute_liquidation_incentive, to_assets_up

logger = logging.getLogger(__name__)

WAD = 10 ** 18


@dataclass
class LiqOpportunity:
    market_key: str
    borrower:   str
    collateral: int          # raw collateral units
    borrow_shares: int
    total_borrow_assets: int
    total_borrow_shares: int
    oracle_price: int        # 1e36-scaled
    seized_assets: int       # computed by caller
    estimated_repaid: int    # approximate debt in loan token raw units
    eth_price_usd: float
    gas_price_wei: int


@dataclass
class PendingBundle:
    tx_hash:            str   # 0x-prefixed
    target_blocks:      list  # blocks the bundle was submitted for
    submitted_at_block: int
    market_key:         str
    borrower:           str


class LiqExecutor:
    """
    Handles pre-simulation, profit check, and transaction submission for one
    liquidation opportunity.
    """

    def __init__(self, w3: Web3, liquidator_address: str, liquidator_abi: list):
        self.w3 = w3
        self.liquidator_address = Web3.to_checksum_address(liquidator_address)
        self.contract = w3.eth.contract(
            address=self.liquidator_address,
            abi=liquidator_abi,
        )
        self.account = Account.from_key(PRIVATE_KEY) if PRIVATE_KEY else None
        # Flashbots auth key is ONLY for signing relay headers — not for moving funds.
        # Keep it stable across restarts to build searcher reputation.
        self.flashbots_auth = (
            Account.from_key(FLASHBOTS_AUTH_KEY) if FLASHBOTS_AUTH_KEY else None
        )
        if USE_FLASHBOTS and not self.flashbots_auth:
            logger.warning(
                "USE_FLASHBOTS=1 but FLASHBOTS_AUTH_KEY is unset — "
                "bundle submission will refuse and fall back per FLASHBOTS_FALLBACK_PUBLIC."
            )
        # oracle address (lower) → (feeds, recognized) where recognized=True if oracle
        # exposes BASE_FEED_1/2 / QUOTE_FEED_1/2 (i.e. is a MorphoChainlinkOracleV2)
        self._oracle_feeds_cache: dict[str, tuple[list[str], bool]] = {}
        # Pending bundles awaiting inclusion. Bot calls check_pending_bundles() each block.
        self._pending: list[PendingBundle] = []
        # In-process nonce cache: increment on every signed tx, reset on confirmation/error
        self._nonce: Optional[int] = None

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def execute(self, opp: LiqOpportunity) -> Optional[str]:
        """
        Attempt to execute a liquidation.
        Returns the transaction hash if submitted, None if skipped.
        """
        market = MARKETS[opp.market_key]

        # 1. Build swap path bytes
        swap_path = self._encode_swap_path(market["swap_path"])

        # 2. Estimate profit — skip if below threshold
        profit = self._estimate_profit(opp, market)
        if profit < MIN_NET_PROFIT_USD:
            logger.debug(
                f"[{opp.market_key}] Skip {opp.borrower[:10]}: "
                f"estimated profit ${profit:.2f} < ${MIN_NET_PROFIT_USD}"
            )
            return None

        # 3. Build calldata
        market_params_tuple = (
            Web3.to_checksum_address(market["loan_token"]),
            Web3.to_checksum_address(market["collateral_token"]),
            Web3.to_checksum_address(market["oracle"]),
            Web3.to_checksum_address(market["irm"]),
            market["lltv"],
        )
        min_profit_raw = self._usd_to_raw(
            MIN_NET_PROFIT_USD,
            market["loan_token"],
            market["loan_decimals"],
            opp.eth_price_usd,
        )

        # 3.3. Guard against zero-collateral positions (already liquidated / bad-debt
        # where Morpho has zeroed out collateral). seize=0 would trigger InconsistentInput.
        if opp.seized_assets <= 0 or opp.collateral <= 0:
            logger.warning(
                f"[{opp.market_key}] Skip {opp.borrower[:10]}: zero collateral or seize"
            )
            return None

        # Detect bad-debt (collateral value < total borrowed). LIF ensures swap_out > repaid,
        # so the flash loan still repays. Log for visibility; do not skip.
        collat_loan_val = opp.collateral * opp.oracle_price // (10 ** 36)
        borrowed_now = to_assets_up(
            opp.borrow_shares, opp.total_borrow_assets, opp.total_borrow_shares
        )
        if collat_loan_val < borrowed_now:
            logger.info(
                f"[{opp.market_key}] Bad-debt position {opp.borrower[:10]}: "
                f"collat_loan_val={collat_loan_val} borrowed={borrowed_now} (proceeding)"
            )

        # 3.4. Cap seize by UniV3 pool depth so the swap can repay the flash loan.
        # If the pool can't absorb the requested seize, scale down; if even the
        # scaled-down version doesn't cover, give up rather than guess.
        lif_wad = self._compute_lif_wad(market["lltv"])
        capped_seize = self._cap_seize_by_pool_depth(
            opp.seized_assets, opp.oracle_price, lif_wad, market, swap_path,
        )
        if capped_seize <= 0:
            logger.warning(
                f"[{opp.market_key}] Skip {opp.borrower[:10]}: pool depth insufficient"
            )
            return None
        if capped_seize < opp.seized_assets:
            logger.info(
                f"[{opp.market_key}] Capped seize {opp.seized_assets} → {capped_seize} (pool depth)"
            )
        seize = capped_seize

        # Flash amount = expected repaid debt in loan token + 0.5% buffer for accrual.
        # Must be ≥ actual_repaid (else liquidate() reverts) and ≤ swap_proceeds
        # (else swap reverts). LIF (~1.04 at 86% LLTV) gives the headroom.
        expected_repaid = seize * opp.oracle_price * WAD // (10 ** 36) // lif_wad
        flash_amount = expected_repaid * 1005 // 1000

        # 3.5. Refuse to act on a stale oracle — we'd otherwise liquidate at a price
        # the swap pool no longer agrees with and eat the loss after the swap.
        fresh, reason = self._check_oracle_freshness(market)
        if not fresh:
            logger.warning(
                f"[{opp.market_key}] Skip {opp.borrower[:10]}: stale oracle ({reason})"
            )
            return None

        # 4. Pre-simulate via eth_call
        try:
            self.contract.functions.liquidate(
                market_params_tuple,
                Web3.to_checksum_address(opp.borrower),
                seize,
                0,
                flash_amount,
                swap_path,
                min_profit_raw,
            ).call({"from": self.account.address if self.account else self.liquidator_address})
        except Exception as e:
            logger.warning(f"[{opp.market_key}] Pre-sim failed for {opp.borrower[:10]}: {e}")
            return None

        # 5. Submit transaction
        if not self.account:
            logger.warning("No PRIVATE_KEY set — dry run only")
            return None

        tx_hash = self._send_transaction(
            market_params_tuple,
            opp,
            seize,
            flash_amount,
            swap_path,
            min_profit_raw,
        )
        if tx_hash:
            logger.info(
                f"[{opp.market_key}] Liquidated {opp.borrower[:10]} | "
                f"est. profit ${profit:.2f} | tx {tx_hash}"
            )
        return tx_hash

    def check_pending_bundles(self, current_block: int) -> dict:
        """
        Inspect bundles submitted earlier. Bot is expected to call this once
        per block. Returns a counts summary so the bot can log/metric per-tick.
        """
        mined = []
        missed = []
        still_pending = []
        for p in self._pending:
            try:
                receipt = self.w3.eth.get_transaction_receipt(p.tx_hash)
            except Exception:
                receipt = None
            if receipt is not None:
                ok = receipt.get("status", 0) == 1
                logger.info(
                    f"Bundle {p.tx_hash[:10]} {'MINED' if ok else 'REVERTED'} "
                    f"at block {receipt.get('blockNumber')} "
                    f"for {p.market_key}/{p.borrower[:10]}"
                )
                # Nonce cache is now stale (chain advanced or tx reverted)
                self._nonce = None
                mined.append(p)
            elif current_block > max(p.target_blocks) + 1:
                logger.warning(
                    f"Bundle {p.tx_hash[:10]} MISSED for "
                    f"{p.market_key}/{p.borrower[:10]} "
                    f"(target_blocks={p.target_blocks}, now={current_block})"
                )
                missed.append(p)
            else:
                still_pending.append(p)
        self._pending = still_pending
        return {"mined": len(mined), "missed": len(missed), "pending": len(still_pending)}

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _estimate_profit(self, opp: LiqOpportunity, market: dict) -> float:
        loan_sym = self._addr_to_symbol(market["loan_token"])
        loan_price = self._token_price_usd(loan_sym, opp.eth_price_usd)

        # Derive collateral USD price from oracle rather than hardcoded ratios.
        # oracle_price converts collateral_raw → loan_raw via: val = collat * oracle / 1e36.
        # So 1 collateral token (10^collat_dec raw) = oracle/1e36 * 10^collat_dec loan_raw
        #   = oracle/1e36 * 10^collat_dec / 10^loan_dec loan tokens * loan_price_usd.
        if loan_price > 0 and opp.oracle_price > 0:
            collat_price = (
                opp.oracle_price
                * (10 ** market["collateral_decimals"])
                / (10 ** 36)
                / (10 ** market["loan_decimals"])
                * loan_price
            )
        else:
            collat_sym = self._addr_to_symbol(market["collateral_token"])
            collat_price = self._token_price_usd(collat_sym, opp.eth_price_usd)

        gas_usd = (opp.gas_price_wei * GAS_LIMIT_LIQUIDATE / 1e18) * opp.eth_price_usd

        profit = estimate_profit_usd(
            seized_collateral    = opp.seized_assets,
            collateral_price_usd = collat_price,
            collateral_decimals  = market["collateral_decimals"],
            repaid_debt          = opp.estimated_repaid,
            loan_token_price_usd = loan_price,
            loan_decimals        = market["loan_decimals"],
            swap_slippage_pct    = 0.5,
            flash_loan_fee_pct   = 0.0,
            gas_cost_usd         = gas_usd,
        )

        # Flashbots searchers bid ~30% of gross profit to builders via coinbase.transfer.
        # Subtract that budget so we gate on net-of-bid profit, not gross.
        if USE_FLASHBOTS:
            profit *= 0.7

        return profit

    def _send_transaction(
        self,
        market_params_tuple: tuple,
        opp: LiqOpportunity,
        seize: int,
        flash_amount: int,
        swap_path: bytes,
        min_profit_raw: int,
    ) -> Optional[str]:
        try:
            latest = self.w3.eth.get_block("latest")
            base_fee = latest["baseFeePerGas"]
            priority_fee = Web3.to_wei(PRIORITY_FEE_GWEI, "gwei")
            max_fee = base_fee * 2 + priority_fee
            required_wei = max_fee * GAS_LIMIT_LIQUIDATE
            balance = self.w3.eth.get_balance(self.account.address)
            if balance < required_wei:
                logger.warning(
                    f"Insufficient ETH: have {balance / 1e18:.4f} ETH, "
                    f"need {required_wei / 1e18:.4f} ETH for gas — skipping"
                )
                return None
        except Exception as e:
            logger.warning(f"Balance check failed ({e}); proceeding anyway")

        try:
            signed, current_block = self._build_signed_tx(
                market_params_tuple, opp, seize, flash_amount, swap_path, min_profit_raw
            )
        except Exception as e:
            logger.error(f"Transaction build failed: {e}")
            return None

        if USE_FLASHBOTS and self.flashbots_auth:
            target_blocks = list(range(current_block + 1, current_block + 1 + FLASHBOTS_TARGET_BLOCKS))
            tx_hash = self._send_flashbots_bundle(signed, target_blocks)
            if tx_hash:
                self._pending.append(PendingBundle(
                    tx_hash            = tx_hash,
                    target_blocks      = target_blocks,
                    submitted_at_block = current_block,
                    market_key         = opp.market_key,
                    borrower           = opp.borrower,
                ))
                return tx_hash
            if not FLASHBOTS_FALLBACK_PUBLIC:
                logger.warning("Flashbots submission failed; not falling back to public mempool")
                return None
            logger.warning("Flashbots submission failed; falling back to public mempool")

        # Public-mempool path (sandwich-prone — only when explicitly chosen)
        try:
            tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
            return tx_hash.hex()
        except Exception as e:
            logger.error(f"Public mempool send failed: {e}")
            return None

    def _dynamic_priority_fee_wei(self) -> int:
        """p90 of last 20 blocks' priority tips; floor at PRIORITY_FEE_GWEI config."""
        floor = Web3.to_wei(PRIORITY_FEE_GWEI, "gwei")
        try:
            history = self.w3.eth.fee_history(20, "latest", [90])
            rewards = [r[0] for r in (history.get("reward") or []) if r and r[0] > 0]
            if rewards:
                p90 = sorted(rewards)[int(len(rewards) * 0.9)]
                return max(floor, p90)
        except Exception:
            pass
        return floor

    def _build_signed_tx(
        self,
        market_params_tuple: tuple,
        opp: LiqOpportunity,
        seize: int,
        flash_amount: int,
        swap_path: bytes,
        min_profit_raw: int,
    ):
        if self._nonce is None:
            self._nonce = self.w3.eth.get_transaction_count(self.account.address, "pending")
        nonce = self._nonce
        self._nonce += 1

        latest = self.w3.eth.get_block("latest")
        base_fee = latest["baseFeePerGas"]
        priority_fee = self._dynamic_priority_fee_wei()
        max_fee = base_fee * 2 + priority_fee

        tx = self.contract.functions.liquidate(
            market_params_tuple,
            Web3.to_checksum_address(opp.borrower),
            seize,
            0,
            flash_amount,
            swap_path,
            min_profit_raw,
        ).build_transaction({
            "from":                 self.account.address,
            "nonce":                nonce,
            "gas":                  GAS_LIMIT_LIQUIDATE,
            "maxFeePerGas":         max_fee,
            "maxPriorityFeePerGas": priority_fee,
            "chainId":              self.w3.eth.chain_id,
        })

        signed = self.account.sign_transaction(tx)
        return signed, latest["number"]

    def _send_flashbots_bundle(self, signed_tx, target_blocks: list[int]) -> Optional[str]:
        """
        Submit the signed liquidation as a single-tx Flashbots bundle to each
        target block. Returns the tx hash if at least one submission was
        accepted by the relay (no inclusion guarantee — caller monitors mined
        receipt separately).

        Before submission, runs eth_callBundle against the relay using the
        first target block — this catches reverts the public-mempool-style
        eth_call at `latest` would miss (e.g. base-fee-related failures or
        nonce ordering issues).
        """
        if not self.flashbots_auth:
            logger.error("FLASHBOTS_AUTH_KEY missing; cannot sign relay headers")
            return None

        raw_tx_hex = "0x" + signed_tx.raw_transaction.hex()
        tx_hash_hex = "0x" + signed_tx.hash.hex()

        # Higher-fidelity sim than .call() at latest — uses next-block context.
        sim_ok, sim_reason = self._simulate_bundle_via_relay(raw_tx_hex, target_blocks[0])
        if not sim_ok:
            logger.warning(f"eth_callBundle rejected tx {tx_hash_hex}: {sim_reason}")
            return None

        # Submit to ALL target blocks intentionally (multi-block coverage).
        # A liquidation opportunity that exists now is likely valid for the next
        # FLASHBOTS_TARGET_BLOCKS blocks; submitting to each maximises inclusion
        # probability without meaningful extra cost (the relay deduplicates).
        accepted_any = False
        for target in target_blocks:
            params = {"txs": [raw_tx_hex], "blockNumber": hex(target)}
            resp, err = self._relay_request("eth_sendBundle", params)
            if err:
                logger.error(f"eth_sendBundle (block {target}): {err}")
                continue
            bundle_hash = resp.get("result", {}).get("bundleHash", "?")
            logger.info(f"Bundle submitted: bundle={bundle_hash} target_block={target} tx={tx_hash_hex}")
            accepted_any = True

        return tx_hash_hex if accepted_any else None

    def _simulate_bundle_via_relay(self, raw_tx_hex: str, target_block: int) -> tuple[bool, str]:
        """eth_callBundle: relay-side simulation against next-block state."""
        params = {
            "txs":              [raw_tx_hex],
            "blockNumber":      hex(target_block),
            "stateBlockNumber": "latest",
        }
        resp, err = self._relay_request("eth_callBundle", params)
        if err:
            # Treat relay/network errors as "unknown" — fall through to send and let
            # the relay reject if it really wants to. (Don't fail-closed here, or
            # transient relay issues during sim would block all liquidations.)
            logger.warning(f"eth_callBundle network/relay error (treating as ok): {err}")
            return True, "sim skipped"

        results = resp.get("result", {}).get("results", [])
        if not results:
            return True, "sim returned no results (treating as ok)"
        first = results[0]
        if "error" in first or first.get("revert"):
            return False, str(first.get("error") or first.get("revert"))
        return True, "ok"

    def _relay_request(self, method: str, params: dict) -> tuple[dict, Optional[str]]:
        """Post a single JSON-RPC request to the Flashbots relay with auth header."""
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": [params]}
        # Body bytes that we POST must match the bytes we hash for the
        # signature, so serialize once and reuse.
        body_bytes = json.dumps(body, separators=(",", ":")).encode()
        digest = "0x" + Web3.keccak(body_bytes).hex()
        signed_msg = self.flashbots_auth.sign_message(encode_defunct(text=digest))
        sig_hex = "0x" + signed_msg.signature.hex().lstrip("0x")
        header = f"{self.flashbots_auth.address}:{sig_hex}"

        try:
            r = requests.post(
                FLASHBOTS_RELAY_URL,
                data=body_bytes,
                headers={
                    "Content-Type":          "application/json",
                    "X-Flashbots-Signature": header,
                },
                timeout=10,
            )
            r.raise_for_status()
            resp = r.json()
        except Exception as e:
            return {}, f"POST failed: {e}"

        if "error" in resp:
            return resp, str(resp["error"])
        return resp, None

    def _cap_seize_by_pool_depth(
        self,
        seized_assets: int,
        oracle_price: int,
        lif_wad: int,
        market: dict,
        swap_path: bytes,
    ) -> int:
        """
        Quote the swap of `seized_assets` collateral → loan token via UniV3
        QuoterV2 and reduce the seize until the quote covers the flash loan
        plus a safety margin. Returns 0 if no profitable seize fits.

        We bisect downward at most 4 times because the quote curve is
        non-linear (deeper liquidity at smaller sizes); a few rounds
        converges in practice without burning RPC quota.
        """
        if not swap_path:
            return seized_assets  # nothing to quote

        quoter = self.w3.eth.contract(
            address=Web3.to_checksum_address(UNIV3_QUOTER_V2),
            abi=UNIV3_QUOTER_ABI,
        )
        seize = seized_assets
        for _ in range(4):
            flash_amount = (
                seize * oracle_price * WAD // (10 ** 36) // lif_wad
            ) * 1005 // 1000
            required_out = flash_amount * (10_000 + SWAP_DEPTH_SAFETY_BPS) // 10_000
            try:
                out = quoter.functions.quoteExactInput(swap_path, seize).call()
                quote_out = out[0] if isinstance(out, (tuple, list)) else int(out)
            except Exception as e:
                logger.warning(
                    f"Quoter unavailable for {market.get('label', '?')} ({e}); "
                    f"proceeding with original seize"
                )
                return seized_assets
            if quote_out >= required_out:
                return seize
            if required_out == 0:
                return 0
            # Scale down using the quote/required ratio plus an extra 5 %
            # cushion to account for the curve steepening at the new size.
            new_seize = seize * quote_out // required_out * 95 // 100
            if new_seize <= 0 or new_seize >= seize:
                return 0
            seize = new_seize
        return 0

    def _check_oracle_freshness(self, market: dict) -> tuple[bool, str]:
        oracle_addr = Web3.to_checksum_address(market["oracle"])
        cached = self._oracle_feeds_cache.get(oracle_addr.lower())
        if cached is None:
            feeds, recognized = self._discover_oracle_feeds(oracle_addr)
            self._oracle_feeds_cache[oracle_addr.lower()] = (feeds, recognized)
        else:
            feeds, recognized = cached

        if not recognized:
            # Oracle type unknown (not a MorphoChainlinkOracleV2): fail-closed.
            return False, "unrecognized oracle type — cannot verify freshness"

        if not feeds:
            # Recognised oracle with all-zero feed addresses (e.g. a constant-price oracle).
            return True, "all chainlink feeds zero-address"

        now = int(time.time())
        cutoff = now - ORACLE_HEARTBEAT_SECONDS
        for feed_addr in feeds:
            try:
                aggregator = self.w3.eth.contract(address=feed_addr, abi=CHAINLINK_AGGREGATOR_ABI)
                _, _, _, updated_at, _ = aggregator.functions.latestRoundData().call()
            except Exception as e:
                return False, f"feed {feed_addr[:10]} latestRoundData failed: {e}"
            if updated_at <= cutoff:
                age = now - int(updated_at)
                return False, f"feed {feed_addr[:10]} stale: age {age}s > {ORACLE_HEARTBEAT_SECONDS}s"
        return True, "ok"

    def _discover_oracle_feeds(self, oracle_addr: str) -> tuple[list[str], bool]:
        """
        Returns (feeds, recognized) where recognized=True iff at least one
        BASE_FEED_*/QUOTE_FEED_* getter succeeded (i.e. it's a MorphoChainlinkOracleV2).
        """
        oracle = self.w3.eth.contract(address=oracle_addr, abi=MORPHO_ORACLE_FEEDS_ABI)
        feeds: list[str] = []
        recognized = False
        for getter in ("BASE_FEED_1", "BASE_FEED_2", "QUOTE_FEED_1", "QUOTE_FEED_2"):
            try:
                addr = oracle.functions[getter]().call()
                recognized = True
                if int(addr, 16) != 0:
                    feeds.append(Web3.to_checksum_address(addr))
            except Exception:
                continue
        return feeds, recognized

    @staticmethod
    def _compute_lif_wad(lltv: int) -> int:
        """Liquidation Incentive Factor (WAD): WAD^2 / (WAD - 0.3 * (WAD - lltv)), capped at 1.15e18."""
        cursor = 3 * 10 ** 17  # 0.3 in WAD
        denom  = WAD - cursor * (WAD - lltv) // WAD
        lif    = WAD * WAD // denom
        cap    = 115 * 10 ** 16  # 1.15 in WAD
        return min(lif, cap)

    @staticmethod
    def _encode_swap_path(hops: list[tuple]) -> bytes:
        """
        Encode a UniV3 multi-hop path: [(tokenIn, fee, tokenOut), ...] → bytes.
        For a single hop: tokenIn + fee (3 bytes) + tokenOut.
        """
        if not hops:
            return b""
        path = bytes.fromhex(hops[0][0].lstrip("0x").zfill(40))
        for _, fee, token_out in hops:
            path += fee.to_bytes(3, "big")
            path += bytes.fromhex(token_out.lstrip("0x").zfill(40))
        return path

    @staticmethod
    def _addr_to_symbol(addr: str) -> str:
        addr_lower = addr.lower()
        for sym, a in TOKENS.items():
            if a.lower() == addr_lower:
                return sym
        return "UNKNOWN"

    @staticmethod
    def _token_price_usd(symbol: str, eth_price: float) -> float:
        stablecoins = {"USDC", "USDT", "DAI", "FRAX", "LUSD", "crvUSD"}
        if symbol in stablecoins:
            return 1.0
        if symbol in ("WETH", "ETH"):
            return eth_price
        # For LSTs we approximate with ETH price (slight under-estimate)
        if symbol in ("wstETH", "cbETH", "rETH"):
            return eth_price * 1.05  # rough LST premium
        if symbol == "WBTC":
            return eth_price * 15.0  # rough BTC/ETH ratio placeholder
        return 0.0

    @staticmethod
    def _usd_to_raw(usd: float, token_addr: str, decimals: int, eth_price: float) -> int:
        sym = LiqExecutor._addr_to_symbol(token_addr)
        price = LiqExecutor._token_price_usd(sym, eth_price)
        if price <= 0:
            return 0
        return int(usd / price * (10 ** decimals))
