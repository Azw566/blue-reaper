"""
Unit tests for LiqExecutor._check_oracle_freshness — Chainlink feed staleness guard.
All web3 calls mocked.
"""

import sys
import os
import time
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))


ZERO = "0x0000000000000000000000000000000000000000"
FRESH_FEED = "0x000000000000000000000000000000000000FEED"
STALE_FEED = "0x0000000000000000000000000000000000000DEAD"


def _make_executor():
    from liq_executor import LiqExecutor
    w3 = MagicMock()
    # Patch the constructor's checksum + contract usage
    with patch("liq_executor.Web3.to_checksum_address", side_effect=lambda a: a):
        # Avoid invoking the real LiquidatorAddress contract setup
        executor = LiqExecutor.__new__(LiqExecutor)
        executor.w3 = w3
        executor._oracle_feeds_cache = {}
    return executor, w3


def _aggregator_returning(updated_at: int):
    contract = MagicMock()
    contract.functions.latestRoundData.return_value.call.return_value = (
        1, 100, updated_at - 5, updated_at, 1,
    )
    return contract


class TestOracleFreshness:
    def test_no_feeds_skips_check(self):
        executor, _ = _make_executor()
        executor._oracle_feeds_cache["0xoracle"] = []
        with patch("liq_executor.Web3.to_checksum_address", side_effect=lambda a: a):
            ok, reason = executor._check_oracle_freshness({"oracle": "0xoracle"})
        assert ok is True
        assert "no chainlink" in reason

    def test_stale_feed_blocks(self):
        executor, w3 = _make_executor()
        # Pre-populate cache so we skip discovery
        executor._oracle_feeds_cache["0xoracle"] = [STALE_FEED]
        # Aggregator reports an `updatedAt` from 2 hours ago — older than 3600s heartbeat
        stale_ts = int(time.time()) - 7200
        w3.eth.contract.return_value = _aggregator_returning(stale_ts)
        with patch("liq_executor.Web3.to_checksum_address", side_effect=lambda a: a):
            ok, reason = executor._check_oracle_freshness({"oracle": "0xoracle"})
        assert ok is False
        assert "stale" in reason

    def test_fresh_feed_passes(self):
        executor, w3 = _make_executor()
        executor._oracle_feeds_cache["0xoracle"] = [FRESH_FEED]
        fresh_ts = int(time.time()) - 60  # 1 min ago
        w3.eth.contract.return_value = _aggregator_returning(fresh_ts)
        with patch("liq_executor.Web3.to_checksum_address", side_effect=lambda a: a):
            ok, reason = executor._check_oracle_freshness({"oracle": "0xoracle"})
        assert ok is True
        assert reason == "ok"

    def test_one_stale_among_many_blocks(self):
        executor, w3 = _make_executor()
        executor._oracle_feeds_cache["0xoracle"] = [FRESH_FEED, STALE_FEED]
        fresh_ts = int(time.time()) - 60
        stale_ts = int(time.time()) - 7200

        # Return fresh for first call, stale for second
        contracts = [_aggregator_returning(fresh_ts), _aggregator_returning(stale_ts)]
        w3.eth.contract.side_effect = contracts
        with patch("liq_executor.Web3.to_checksum_address", side_effect=lambda a: a):
            ok, reason = executor._check_oracle_freshness({"oracle": "0xoracle"})
        assert ok is False
        assert "stale" in reason

    def test_rpc_failure_treated_as_stale(self):
        executor, w3 = _make_executor()
        executor._oracle_feeds_cache["0xoracle"] = [STALE_FEED]
        bad = MagicMock()
        bad.functions.latestRoundData.return_value.call.side_effect = Exception("revert")
        w3.eth.contract.return_value = bad
        with patch("liq_executor.Web3.to_checksum_address", side_effect=lambda a: a):
            ok, reason = executor._check_oracle_freshness({"oracle": "0xoracle"})
        assert ok is False
        assert "failed" in reason

    def test_discover_filters_zero_addresses(self):
        executor, w3 = _make_executor()
        # Build a fake oracle contract whose feed getters return: addr, 0x0, addr, 0x0
        oracle = MagicMock()
        getter_returns = {
            "BASE_FEED_1":  FRESH_FEED,
            "BASE_FEED_2":  ZERO,
            "QUOTE_FEED_1": STALE_FEED,
            "QUOTE_FEED_2": ZERO,
        }
        def make_fn(name):
            fn = MagicMock()
            fn.return_value.call.return_value = getter_returns[name]
            return fn
        oracle.functions = {n: make_fn(n) for n in getter_returns}
        w3.eth.contract.return_value = oracle
        with patch("liq_executor.Web3.to_checksum_address", side_effect=lambda a: a):
            feeds = executor._discover_oracle_feeds("0xoracle")
        assert feeds == [FRESH_FEED, STALE_FEED]
