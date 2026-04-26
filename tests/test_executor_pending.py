"""
Unit tests for LiqExecutor.check_pending_bundles — bundle inclusion / miss
classification. All web3 calls mocked.
"""

import sys
import os
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))


def _make_executor():
    from liq_executor import LiqExecutor
    executor = LiqExecutor.__new__(LiqExecutor)
    executor.w3 = MagicMock()
    executor._pending = []
    return executor


def _bundle(tx_hash, target_blocks, market="MK", borrower="0xabc"):
    from liq_executor import PendingBundle
    return PendingBundle(
        tx_hash=tx_hash, target_blocks=target_blocks,
        submitted_at_block=target_blocks[0] - 1,
        market_key=market, borrower=borrower,
    )


class TestCheckPendingBundles:
    def test_mined_success_is_classified_and_removed(self):
        ex = _make_executor()
        ex._pending = [_bundle("0xa", [100, 101])]
        ex.w3.eth.get_transaction_receipt.return_value = {"status": 1, "blockNumber": 100}
        result = ex.check_pending_bundles(current_block=100)
        assert result == {"mined": 1, "missed": 0, "pending": 0}
        assert ex._pending == []

    def test_reverted_is_still_counted_as_mined(self):
        ex = _make_executor()
        ex._pending = [_bundle("0xb", [100])]
        ex.w3.eth.get_transaction_receipt.return_value = {"status": 0, "blockNumber": 100}
        result = ex.check_pending_bundles(current_block=100)
        # We classify on "is it on-chain", not "did it succeed"
        assert result["mined"] == 1
        assert ex._pending == []

    def test_missed_after_grace_window(self):
        ex = _make_executor()
        ex._pending = [_bundle("0xc", [100, 101])]
        # No receipt + we're past max(target_blocks)+1
        ex.w3.eth.get_transaction_receipt.side_effect = Exception("not found")
        result = ex.check_pending_bundles(current_block=103)
        assert result == {"mined": 0, "missed": 1, "pending": 0}
        assert ex._pending == []

    def test_still_pending_within_window(self):
        ex = _make_executor()
        ex._pending = [_bundle("0xd", [100, 101])]
        ex.w3.eth.get_transaction_receipt.side_effect = Exception("not found")
        # Within grace: max(target)+1 = 102, current=101
        result = ex.check_pending_bundles(current_block=101)
        assert result == {"mined": 0, "missed": 0, "pending": 1}
        assert len(ex._pending) == 1

    def test_mixed_population(self):
        ex = _make_executor()
        ex._pending = [
            _bundle("0xMINE", [100]),
            _bundle("0xMISS", [100]),
            _bundle("0xWAIT", [105]),
        ]
        receipts = {"0xMINE": {"status": 1, "blockNumber": 100}}
        def fake_receipt(h):
            if h in receipts:
                return receipts[h]
            raise Exception("not found")
        ex.w3.eth.get_transaction_receipt.side_effect = fake_receipt
        result = ex.check_pending_bundles(current_block=103)
        assert result == {"mined": 1, "missed": 1, "pending": 1}
        assert [p.tx_hash for p in ex._pending] == ["0xWAIT"]
