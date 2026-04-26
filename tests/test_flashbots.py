"""
Unit tests for LiqExecutor._send_flashbots_bundle — relay submission, header
signature, and accept/error/network-failure paths. All HTTP and web3 calls
mocked.
"""

import json
import sys
import os
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

# A throwaway 32-byte hex key — the relay auth key has no funds and signs
# only relay headers; rotating it has no on-chain effect.
AUTH_KEY = "0x" + "11" * 32


def _make_executor_with_auth():
    from eth_account import Account
    from liq_executor import LiqExecutor

    executor = LiqExecutor.__new__(LiqExecutor)
    executor.w3 = MagicMock()
    executor.flashbots_auth = Account.from_key(AUTH_KEY)
    executor._oracle_feeds_cache = {}
    return executor


def _signed_tx_stub():
    s = MagicMock()
    s.raw_transaction = bytes.fromhex("aa" * 8)
    s.hash = bytes.fromhex("bb" * 32)
    return s


class TestFlashbotsBundle:
    def test_returns_none_without_auth_key(self):
        from liq_executor import LiqExecutor
        executor = LiqExecutor.__new__(LiqExecutor)
        executor.flashbots_auth = None
        assert executor._send_flashbots_bundle(_signed_tx_stub(), [100]) is None

    def test_successful_submission_returns_tx_hash(self):
        executor = _make_executor_with_auth()
        signed = _signed_tx_stub()
        expected_hash = "0x" + signed.hash.hex()

        # eth_callBundle (sim) → empty results → treated as ok; then 2× eth_sendBundle
        sim_resp = MagicMock()
        sim_resp.json.return_value = {"result": {"results": [{"value": "0x"}]}}
        sim_resp.raise_for_status = MagicMock()

        send_resp = MagicMock()
        send_resp.json.return_value = {"result": {"bundleHash": "0xfeedface"}}
        send_resp.raise_for_status = MagicMock()

        with patch("liq_executor.requests.post", side_effect=[sim_resp, send_resp, send_resp]) as post:
            result = executor._send_flashbots_bundle(signed, [100, 101])

        assert result == expected_hash
        assert post.call_count == 3  # 1 sim + 2 send

    def test_sim_revert_aborts_submission(self):
        executor = _make_executor_with_auth()
        signed = _signed_tx_stub()

        sim_resp = MagicMock()
        sim_resp.json.return_value = {
            "result": {"results": [{"error": "execution reverted: profit below minimum"}]}
        }
        sim_resp.raise_for_status = MagicMock()

        with patch("liq_executor.requests.post", return_value=sim_resp) as post:
            result = executor._send_flashbots_bundle(signed, [100, 101])

        assert result is None
        assert post.call_count == 1  # only sim, no send

    def test_relay_error_response_returns_none(self):
        executor = _make_executor_with_auth()
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"error": {"code": -32000, "message": "bad"}}
        mock_resp.raise_for_status = MagicMock()

        with patch("liq_executor.requests.post", return_value=mock_resp):
            result = executor._send_flashbots_bundle(_signed_tx_stub(), [100])

        assert result is None

    def test_network_failure_returns_none(self):
        executor = _make_executor_with_auth()
        with patch("liq_executor.requests.post", side_effect=Exception("conn refused")):
            result = executor._send_flashbots_bundle(_signed_tx_stub(), [100])
        assert result is None

    def test_request_carries_signed_header_with_auth_address(self):
        executor = _make_executor_with_auth()
        captured = {}

        def fake_post(url, data=None, headers=None, timeout=None):
            captured["url"]     = url
            captured["data"]    = data
            captured["headers"] = headers
            r = MagicMock()
            r.json.return_value = {"result": {"bundleHash": "0x1"}}
            r.raise_for_status = MagicMock()
            return r

        with patch("liq_executor.requests.post", side_effect=fake_post):
            executor._send_flashbots_bundle(_signed_tx_stub(), [42])

        sig_header = captured["headers"]["X-Flashbots-Signature"]
        assert sig_header.startswith(executor.flashbots_auth.address + ":")
        assert ":0x" in sig_header

        body = json.loads(captured["data"])
        assert body["method"] == "eth_sendBundle"
        assert body["params"][0]["blockNumber"] == hex(42)
        assert body["params"][0]["txs"][0].startswith("0x")

    def test_partial_success_still_returns_tx_hash(self):
        """If one target block fails but another succeeds, return the tx hash."""
        executor = _make_executor_with_auth()
        signed = _signed_tx_stub()

        ok = MagicMock()
        ok.json.return_value = {"result": {"bundleHash": "0x1"}}
        ok.raise_for_status = MagicMock()

        bad = MagicMock()
        bad.json.return_value = {"error": {"message": "rejected"}}
        bad.raise_for_status = MagicMock()

        with patch("liq_executor.requests.post", side_effect=[bad, ok]):
            result = executor._send_flashbots_bundle(signed, [100, 101])

        assert result == "0x" + signed.hash.hex()
