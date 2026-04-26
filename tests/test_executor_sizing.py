"""
Unit tests for LiqExecutor._cap_seize_by_pool_depth — UniV3 quoter-based
partial liquidation sizing. All web3 calls mocked.
"""

import sys
import os
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from liq_config import WAD


def _make_executor():
    from liq_executor import LiqExecutor
    executor = LiqExecutor.__new__(LiqExecutor)
    executor.w3 = MagicMock()
    return executor


def _quoter_returning(amount_out: int):
    """Builds a mock contract whose quoteExactInput returns `amount_out`."""
    contract = MagicMock()
    # quoteExactInput returns (amountOut, [], [], gasEstimate)
    contract.functions.quoteExactInput.return_value.call.return_value = (
        amount_out, [], [], 200_000,
    )
    return contract


# Realistic-ish numbers: WBTC/USDC market.
# Morpho oracle price is scaled by 1e36 / 10^(coll_dec - loan_dec + 18).
# WBTC=8dec, USDC=6dec → scale exponent = 36 - (8-6+18) = 16, but the in-code
# math uses `seize * price / 1e36` to get loan-token raw units. For
# 1 WBTC (1e8) = $60_000 USDC (6e10 raw) → price = 6e10 * 1e36 / 1e8 = 6e38.
WBTC_PRICE = 6 * 10**38
LIF_WAD    = 1_044_000_000_000_000_000  # ≈ 1.044 (LLTV 86 %)
SEIZE      = 10**8                       # 1 WBTC
# At SEIZE=1e8: flash_amount ≈ 5.78e10 raw USDC ($57.8k); required-with-1.5%-
# safety ≈ 5.86e10.


class TestCapSeizeByPoolDepth:
    def test_pool_deep_enough_returns_original(self):
        ex = _make_executor()
        with patch("liq_executor.Web3.to_checksum_address", side_effect=lambda a: a):
            ex.w3.eth.contract.return_value = _quoter_returning(70_000 * 10**6)
            result = ex._cap_seize_by_pool_depth(
                SEIZE, WBTC_PRICE, LIF_WAD,
                {"label": "WBTC/USDC"}, swap_path=b"\x01" * 43,
            )
        assert result == SEIZE

    def test_shallow_pool_scales_down(self):
        ex = _make_executor()
        # Pool returns 40k regardless of input — simulates a hard depth cap.
        # The loop scales the seize until the (linearly-shrinking) flash
        # requirement fits under 40k, then returns the converged size.
        with patch("liq_executor.Web3.to_checksum_address", side_effect=lambda a: a):
            ex.w3.eth.contract.return_value = _quoter_returning(40_000 * 10**6)
            result = ex._cap_seize_by_pool_depth(
                SEIZE, WBTC_PRICE, LIF_WAD,
                {"label": "WBTC/USDC"}, swap_path=b"\x01" * 43,
            )
        assert 0 < result < SEIZE

    def test_zero_depth_pool_returns_zero(self):
        ex = _make_executor()
        with patch("liq_executor.Web3.to_checksum_address", side_effect=lambda a: a):
            ex.w3.eth.contract.return_value = _quoter_returning(0)
            result = ex._cap_seize_by_pool_depth(
                SEIZE, WBTC_PRICE, LIF_WAD,
                {"label": "WBTC/USDC"}, swap_path=b"\x01" * 43,
            )
        assert result == 0

    def test_quoter_failure_proceeds_with_original(self):
        ex = _make_executor()
        bad_quoter = MagicMock()
        bad_quoter.functions.quoteExactInput.return_value.call.side_effect = Exception("rpc down")
        with patch("liq_executor.Web3.to_checksum_address", side_effect=lambda a: a):
            ex.w3.eth.contract.return_value = bad_quoter
            result = ex._cap_seize_by_pool_depth(
                SEIZE, WBTC_PRICE, LIF_WAD,
                {"label": "WBTC/USDC"}, swap_path=b"\x01" * 43,
            )
        assert result == SEIZE  # don't block on quoter failure

    def test_empty_path_returns_original(self):
        ex = _make_executor()
        result = ex._cap_seize_by_pool_depth(
            SEIZE, WBTC_PRICE, LIF_WAD,
            {"label": "WBTC/USDC"}, swap_path=b"",
        )
        assert result == SEIZE
