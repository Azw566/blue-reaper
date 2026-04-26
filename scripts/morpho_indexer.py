"""
Morpho Blue position indexer.

Maintains an in-memory set of active borrower addresses per market by
subscribing to Morpho Blue events. On startup, backfills from the
CreateMarket block so no positions are missed.

Active position = any address that has ever borrowed and may still have debt.
We over-index (include addresses with fully repaid debt) — the health checker
will filter them out by reading on-chain state.
"""

import logging
import time
from collections import defaultdict
from typing import Any

from web3 import Web3
from web3.contract import Contract

from liq_config import (
    MORPHO_BLUE,
    MORPHO_ABI,
    MORPHO_EVENTS_ABI,
    MARKETS,
)

logger = logging.getLogger(__name__)

# How many blocks to fetch per getLogs call (avoid RPC timeouts)
BACKFILL_CHUNK = 2_000
# How many blocks behind head to consider "safe" (avoid reorg noise)
CONFIRMATION_BLOCKS = 2


class MorphoIndexer:
    """
    Tracks active borrower positions across all configured Morpho Blue markets.

    Usage:
        indexer = MorphoIndexer(w3)
        indexer.backfill()          # one-time historical sync
        indexer.poll(block_number)  # call on every new block
        borrowers = indexer.get_borrowers(market_key)
    """

    def __init__(self, w3: Web3):
        self.w3 = w3
        self.morpho: Contract = w3.eth.contract(
            address=Web3.to_checksum_address(MORPHO_BLUE),
            abi=MORPHO_ABI + MORPHO_EVENTS_ABI,
        )

        # market_key → set of borrower addresses (lowercase)
        self._borrowers: dict[str, set[str]] = defaultdict(set)

        # market_key → block number of CreateMarket event (backfill start)
        self._market_start_block: dict[str, int] = {}

        # last block fully processed
        self._last_processed_block: int = 0

        # build market_id → market_key reverse map
        self._id_to_key: dict[str, str] = {}
        for key, params in MARKETS.items():
            market_id = self._compute_market_id(params)
            self._id_to_key[market_id] = key

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def backfill(self, from_block: int | None = None) -> None:
        """
        Fetch all historical Borrow / SupplyCollateral events from each
        market's CreateMarket block to the current head.

        If from_block is provided, use it as the start for all markets
        (useful for testing or resuming from a checkpoint).
        """
        current = self.w3.eth.block_number - CONFIRMATION_BLOCKS

        if from_block is not None:
            start = from_block
        else:
            start = self._find_earliest_market_block(current)

        logger.info(f"Backfilling from block {start} to {current} ...")
        self._fetch_events_range(start, current)
        self._last_processed_block = current
        logger.info(
            f"Backfill complete. Tracked borrowers: "
            + ", ".join(f"{k}={len(v)}" for k, v in self._borrowers.items())
        )

    def poll(self, block_number: int | None = None) -> int:
        """
        Fetch new events since last processed block.
        Returns number of new borrower addresses discovered.
        """
        if block_number is None:
            block_number = self.w3.eth.block_number - CONFIRMATION_BLOCKS

        if block_number <= self._last_processed_block:
            return 0

        new = self._fetch_events_range(self._last_processed_block + 1, block_number)
        self._last_processed_block = block_number
        return new

    def get_borrowers(self, market_key: str) -> set[str]:
        """Return the set of known borrower addresses for a market."""
        return self._borrowers.get(market_key, set())

    def get_all_borrowers(self) -> dict[str, set[str]]:
        """Return all borrowers across all markets."""
        return dict(self._borrowers)

    def total_tracked(self) -> int:
        return sum(len(v) for v in self._borrowers.values())

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _compute_market_id(self, market_params: dict) -> str:
        """
        Morpho Blue market ID = keccak256(abi.encode(MarketParams)).
        MarketParams: (loanToken, collateralToken, oracle, irm, lltv)
        """
        from eth_abi import encode
        encoded = encode(
            ["address", "address", "address", "address", "uint256"],
            [
                Web3.to_checksum_address(market_params["loan_token"]),
                Web3.to_checksum_address(market_params["collateral_token"]),
                Web3.to_checksum_address(market_params["oracle"]),
                Web3.to_checksum_address(market_params["irm"]),
                market_params["lltv"],
            ],
        )
        return Web3.keccak(encoded).hex()

    def _find_earliest_market_block(self, current_block: int) -> int:
        """
        Find the earliest CreateMarket block among all configured markets.
        Falls back to current_block - 1_000_000 if no events found.
        """
        earliest = current_block
        try:
            logs = self.w3.eth.get_logs({
                "address": MORPHO_BLUE,
                "fromBlock": max(0, current_block - 5_000_000),
                "toBlock":   current_block,
                "topics":    [self.morpho.events.CreateMarket().build_filter().topics[0]],
            })
            for log in logs:
                event = self.morpho.events.CreateMarket().process_log(log)
                mid = event["args"]["id"].hex()
                if mid in self._id_to_key:
                    blk = log["blockNumber"]
                    self._market_start_block[self._id_to_key[mid]] = blk
                    if blk < earliest:
                        earliest = blk
        except Exception as e:
            logger.warning(f"CreateMarket search failed: {e}; using current_block - 1_000_000")
            earliest = max(0, current_block - 1_000_000)

        return earliest

    def _fetch_events_range(self, from_block: int, to_block: int) -> int:
        """
        Fetch Borrow and SupplyCollateral events in [from_block, to_block].
        Processes in BACKFILL_CHUNK-sized windows. Returns new addresses added.
        """
        new_count = 0
        borrow_topic    = self.morpho.events.Borrow().build_filter().topics[0]
        collateral_topic = self.morpho.events.SupplyCollateral().build_filter().topics[0]

        chunk_start = from_block
        while chunk_start <= to_block:
            chunk_end = min(chunk_start + BACKFILL_CHUNK - 1, to_block)
            try:
                logs = self.w3.eth.get_logs({
                    "address":   MORPHO_BLUE,
                    "fromBlock": chunk_start,
                    "toBlock":   chunk_end,
                    "topics":    [[borrow_topic, collateral_topic]],
                })
                for log in logs:
                    new_count += self._process_log(log)
            except Exception as e:
                logger.error(f"getLogs failed [{chunk_start}-{chunk_end}]: {e}")
                time.sleep(1)

            chunk_start = chunk_end + 1

        return new_count

    def _process_log(self, log: Any) -> int:
        """
        Parse one log entry and add the `onBehalf` address to the relevant market set.
        Returns 1 if a new address was added, 0 otherwise.
        """
        topic0 = log["topics"][0].hex()
        borrow_sig    = self.morpho.events.Borrow().build_filter().topics[0].hex()
        collat_sig    = self.morpho.events.SupplyCollateral().build_filter().topics[0].hex()

        try:
            if topic0 == borrow_sig:
                event = self.morpho.events.Borrow().process_log(log)
            elif topic0 == collat_sig:
                event = self.morpho.events.SupplyCollateral().process_log(log)
            else:
                return 0

            market_id  = event["args"]["id"].hex()
            on_behalf  = event["args"]["onBehalf"].lower()
            market_key = self._id_to_key.get(market_id)

            if market_key is None:
                return 0  # market not in our watch list

            before = len(self._borrowers[market_key])
            self._borrowers[market_key].add(on_behalf)
            return 1 if len(self._borrowers[market_key]) > before else 0

        except Exception as e:
            logger.debug(f"Could not parse log {log['transactionHash'].hex()}: {e}")
            return 0
