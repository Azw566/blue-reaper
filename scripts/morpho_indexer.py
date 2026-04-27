"""
Morpho Blue position indexer.

Maintains an in-memory set of active borrower addresses per market by
subscribing to Morpho Blue events. On startup, backfills from the
CreateMarket block so no positions are missed.

Active position = any address that has ever borrowed and may still have debt.
We over-index (include addresses with fully repaid debt) — the health checker
will filter them out by reading on-chain state.
"""

import json
import logging
import time
from collections import defaultdict
from pathlib import Path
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

# How many blocks to fetch per getLogs call. publicnode caps at 50k; Alchemy
# free tier caps at 10. 500 fits both with margin and keeps response payloads
# small. CreateMarket lookback uses CREATE_MARKET_LOOKBACK below.
BACKFILL_CHUNK = 500
SNAPSHOT_FILE = Path("data/indexer_snapshot.json")
SNAPSHOT_INTERVAL = 100  # save to disk every N processed blocks
# How far back to scan for CreateMarket events. Morpho Blue deployed at
# block ~18883124 (Dec 2023). 5M is enough to cover deployment from any
# 2026 block. Done in BACKFILL_CHUNK windows.
CREATE_MARKET_LOOKBACK = 5_000_000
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

    def __init__(self, w3: Web3, logs_w3: Web3 | None = None, snapshot_path: Path = SNAPSHOT_FILE):
        # w3:      archive RPC for any future eth_call needs
        # logs_w3: separate endpoint for eth_getLogs (Alchemy free tier caps
        #          at 10 blocks; publicnode allows 50k). Falls back to w3 if
        #          not provided.
        self.w3 = w3
        self.logs_w3 = logs_w3 or w3
        self._snapshot_path = Path(snapshot_path)
        self._blocks_since_snapshot = 0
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
        Load a snapshot if one exists (avoids re-scanning from genesis), then
        poll from the checkpoint to current head. Falls back to full historical
        scan if no snapshot and from_block is not given.
        """
        current = self.w3.eth.block_number - CONFIRMATION_BLOCKS

        if from_block is None and self._load_snapshot():
            if current > self._last_processed_block:
                self._fetch_events_range(self._last_processed_block + 1, current)
                self._last_processed_block = current
                logger.info(f"Resumed from snapshot, polled to block {current}")
            return

        start = from_block if from_block is not None else self._find_earliest_market_block(current)
        logger.info(f"Backfilling from block {start} to {current} ...")
        self._fetch_events_range(start, current)
        self._last_processed_block = current
        logger.info(
            "Backfill complete. Tracked borrowers: "
            + ", ".join(f"{k}={len(v)}" for k, v in self._borrowers.items())
        )
        self.save_snapshot()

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
        prev = self._last_processed_block
        self._last_processed_block = block_number

        self._blocks_since_snapshot += block_number - prev
        if self._blocks_since_snapshot >= SNAPSHOT_INTERVAL:
            self.save_snapshot()
            self._blocks_since_snapshot = 0

        return new

    def save_snapshot(self) -> None:
        """Persist borrower set and last processed block to disk."""
        try:
            self._snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "last_block": self._last_processed_block,
                "borrowers": {k: list(v) for k, v in self._borrowers.items()},
            }
            self._snapshot_path.write_text(json.dumps(data))
            logger.debug(f"Snapshot saved @ block {self._last_processed_block}")
        except Exception as e:
            logger.warning(f"Failed to save snapshot: {e}")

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

    def _load_snapshot(self) -> bool:
        """Load borrower set and last block from disk. Returns True on success."""
        if not self._snapshot_path.exists():
            return False
        try:
            data = json.loads(self._snapshot_path.read_text())
            self._last_processed_block = int(data["last_block"])
            for k, addrs in data.get("borrowers", {}).items():
                self._borrowers[k] = set(addrs)
            logger.info(
                f"Loaded snapshot: {self.total_tracked()} borrowers @ block {self._last_processed_block}"
            )
            return True
        except Exception as e:
            logger.warning(f"Failed to load snapshot ({e}); falling back to full backfill")
            return False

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
        Scans CREATE_MARKET_LOOKBACK blocks in BACKFILL_CHUNK windows so it
        works on free-tier RPCs that cap getLogs ranges.
        Falls back to current_block - 200_000 if no events found.
        """
        earliest = current_block
        topic = self.morpho.events.CreateMarket().build_filter().topics[0]
        scan_from = max(0, current_block - CREATE_MARKET_LOOKBACK)

        chunk_start = scan_from
        while chunk_start <= current_block:
            chunk_end = min(chunk_start + BACKFILL_CHUNK - 1, current_block)
            try:
                logs = self.logs_w3.eth.get_logs({
                    "address":   MORPHO_BLUE,
                    "fromBlock": chunk_start,
                    "toBlock":   chunk_end,
                    "topics":    [topic],
                })
            except Exception as e:
                logger.debug(f"CreateMarket chunk [{chunk_start}-{chunk_end}] failed: {e}")
                chunk_start = chunk_end + 1
                continue

            for log in logs:
                try:
                    event = self.morpho.events.CreateMarket().process_log(log)
                except Exception:
                    continue
                mid = event["args"]["id"].hex()
                if mid in self._id_to_key:
                    blk = log["blockNumber"]
                    self._market_start_block[self._id_to_key[mid]] = blk
                    if blk < earliest:
                        earliest = blk

            chunk_start = chunk_end + 1

        if earliest == current_block:
            logger.warning(
                "No CreateMarket events found for any configured market; "
                "falling back to current_block - 200_000"
            )
            earliest = max(0, current_block - 200_000)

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
                logs = self.logs_w3.eth.get_logs({
                    "address":   MORPHO_BLUE,
                    "fromBlock": chunk_start,
                    "toBlock":   chunk_end,
                    "topics":    [[borrow_topic, collateral_topic]],
                })
                for log in logs:
                    new_count += self._process_log(log)
            except Exception as e:
                err = str(e)
                chunk_size = chunk_end - chunk_start + 1
                if "block range" in err.lower() and chunk_size > 9:
                    # Node caps getLogs range (e.g. Alchemy free tier via fork proxy).
                    # Retry this chunk in 9-block sub-slices without losing the data.
                    sub = chunk_start
                    while sub <= chunk_end:
                        sub_end = min(sub + 9, chunk_end)
                        try:
                            logs = self.logs_w3.eth.get_logs({
                                "address":   MORPHO_BLUE,
                                "fromBlock": sub,
                                "toBlock":   sub_end,
                                "topics":    [[borrow_topic, collateral_topic]],
                            })
                            for log in logs:
                                new_count += self._process_log(log)
                        except Exception as e2:
                            logger.error(f"getLogs retry failed [{sub}-{sub_end}]: {e2}")
                        sub = sub_end + 1
                else:
                    logger.error(f"getLogs failed [{chunk_start}-{chunk_end}]: {e}")
                    time.sleep(1)

            chunk_start = chunk_end + 1

        return new_count

    def _process_log(self, log: Any) -> int:
        """
        Parse one log entry and add the `onBehalf` address to the relevant market set.
        Returns 1 if a new address was added, 0 otherwise.
        """
        def _h(v: Any) -> str:
            return v.hex() if hasattr(v, "hex") else str(v)

        topic0     = _h(log["topics"][0])
        borrow_sig = _h(self.morpho.events.Borrow().build_filter().topics[0])
        collat_sig = _h(self.morpho.events.SupplyCollateral().build_filter().topics[0])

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
