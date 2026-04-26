"""
Unit tests for morpho_indexer.py — all web3 calls are mocked.
"""

import sys
import os
import pytest
from unittest.mock import MagicMock, patch, PropertyMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))


# ---------------------------------------------------------------------------
# Helpers to build fake log objects
# ---------------------------------------------------------------------------

def _make_log(topic0_hex: str, market_id_hex: str, on_behalf: str, tx_hash: str = "0xabc") -> MagicMock:
    log = MagicMock()
    log["topics"] = [bytes.fromhex(topic0_hex.lstrip("0x"))]
    log["blockNumber"] = 1000
    log["transactionHash"] = bytes.fromhex(tx_hash.lstrip("0x").zfill(64))
    return log


def _make_w3(block_number: int = 20_000_000) -> MagicMock:
    w3 = MagicMock()
    w3.eth.block_number = block_number
    w3.eth.get_logs.return_value = []
    return w3


# ---------------------------------------------------------------------------
# Patch the heavy imports so tests run without a node
# ---------------------------------------------------------------------------

# We patch Web3.to_checksum_address to be a no-op
# and Web3.keccak to return deterministic bytes

import hashlib


def _fake_keccak(data: bytes) -> bytes:
    digest = hashlib.sha256(data).digest()
    result = MagicMock()
    result.hex.return_value = "0x" + digest.hex()
    return result


def _fake_checksum(addr: str) -> str:
    return addr  # identity, good enough for tests


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestMorphoIndexerInit:
    def test_instantiation(self):
        from morpho_indexer import MorphoIndexer
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3()
            indexer = MorphoIndexer(w3)
            assert indexer.total_tracked() == 0

    def test_get_borrowers_empty_market(self):
        from morpho_indexer import MorphoIndexer
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3()
            indexer = MorphoIndexer(w3)
            result = indexer.get_borrowers("WBTC/USDC_86")
            assert isinstance(result, set)
            assert len(result) == 0


class TestPollAndBackfill:
    def _make_indexer(self, block_number=20_000_000):
        from morpho_indexer import MorphoIndexer
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3(block_number)
            return MorphoIndexer(w3), w3

    def test_poll_no_new_blocks(self):
        from morpho_indexer import MorphoIndexer
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3(20_000_000)
            indexer = MorphoIndexer(w3)
            indexer._last_processed_block = 20_000_000 - 2  # already at head
            result = indexer.poll(20_000_000 - 2)
            assert result == 0

    def test_poll_advances_last_block(self):
        from morpho_indexer import MorphoIndexer
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3(20_000_010)
            w3.eth.get_logs.return_value = []
            indexer = MorphoIndexer(w3)
            indexer._last_processed_block = 20_000_000
            indexer.poll(20_000_008)
            assert indexer._last_processed_block == 20_000_008

    def test_backfill_sets_last_block(self):
        from morpho_indexer import MorphoIndexer
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3(20_000_100)
            w3.eth.get_logs.return_value = []
            indexer = MorphoIndexer(w3)
            indexer.backfill(from_block=20_000_000)
            # head - CONFIRMATION_BLOCKS = 20_000_098
            assert indexer._last_processed_block == 20_000_098


class TestMarketIdComputation:
    def test_market_id_is_deterministic(self):
        from morpho_indexer import MorphoIndexer
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3()
            indexer = MorphoIndexer(w3)
            from liq_config import MARKETS
            params = MARKETS["WBTC/USDC_86"]
            id1 = indexer._compute_market_id(params)
            id2 = indexer._compute_market_id(params)
            assert id1 == id2

    def test_different_markets_different_ids(self):
        from morpho_indexer import MorphoIndexer
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3()
            indexer = MorphoIndexer(w3)
            from liq_config import MARKETS
            id1 = indexer._compute_market_id(MARKETS["WBTC/USDC_86"])
            id2 = indexer._compute_market_id(MARKETS["wstETH/USDC_86"])
            assert id1 != id2


class TestProcessLog:
    def _indexer_with_known_market(self, market_id_hex: str):
        from morpho_indexer import MorphoIndexer
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3()
            indexer = MorphoIndexer(w3)
            # inject a known market_id → key mapping
            indexer._id_to_key[market_id_hex] = "WBTC/USDC_86"
            return indexer

    def test_unknown_market_ignored(self):
        from morpho_indexer import MorphoIndexer
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3()
            indexer = MorphoIndexer(w3)

            # Build a fake Borrow event for an unknown market
            fake_event_args = MagicMock()
            fake_market_id = MagicMock()
            fake_market_id.hex.return_value = "0x" + "00" * 32
            fake_event_args.id = fake_market_id
            fake_event_args.onBehalf = "0xBorrower1"

            fake_event = MagicMock()
            fake_event.__getitem__ = lambda self, key: fake_event_args if key == "args" else None

            log = MagicMock()
            borrow_topic = indexer.morpho.events.Borrow().build_filter().topics[0]
            log.__getitem__ = lambda self, key: (
                [borrow_topic] if key == "topics"
                else bytes(32) if key == "transactionHash"
                else None
            )

            with patch.object(
                indexer.morpho.events.Borrow(), "process_log",
                return_value=fake_event
            ):
                result = indexer._process_log(log)

            # Should add 0 — unknown market
            assert indexer.total_tracked() == 0

    def test_get_all_borrowers_structure(self):
        from morpho_indexer import MorphoIndexer
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3()
            indexer = MorphoIndexer(w3)
            # Manually inject some borrowers
            indexer._borrowers["WBTC/USDC_86"].add("0xaaa")
            indexer._borrowers["WBTC/USDC_86"].add("0xbbb")
            indexer._borrowers["wstETH/USDC_86"].add("0xccc")

            all_b = indexer.get_all_borrowers()
            assert len(all_b["WBTC/USDC_86"]) == 2
            assert len(all_b["wstETH/USDC_86"]) == 1
            assert indexer.total_tracked() == 3


class TestChunkBehavior:
    def test_large_range_splits_into_chunks(self):
        from morpho_indexer import MorphoIndexer, BACKFILL_CHUNK
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3(20_010_000)
            w3.eth.get_logs.return_value = []
            indexer = MorphoIndexer(w3)

            span = 5 * BACKFILL_CHUNK
            indexer._fetch_events_range(20_000_000, 20_000_000 + span)
            # Should have called get_logs at least 5 times
            assert w3.eth.get_logs.call_count >= 5

    def test_rpc_error_does_not_crash(self):
        from morpho_indexer import MorphoIndexer
        with patch("morpho_indexer.Web3.to_checksum_address", side_effect=_fake_checksum), \
             patch("morpho_indexer.Web3.keccak", side_effect=_fake_keccak):
            w3 = _make_w3()
            w3.eth.get_logs.side_effect = Exception("RPC timeout")
            indexer = MorphoIndexer(w3)
            # Should not raise — just log the error
            result = indexer._fetch_events_range(20_000_000, 20_000_100)
            assert result == 0
