"""
Unit tests for morpho_health.py — health factor math, interest accrual, profit estimates.
No web3, no network calls.
"""

import sys
import os
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from morpho_health import (
    WAD,
    mul_div_up,
    mul_div_down,
    w_mul_down,
    to_assets_up,
    to_assets_down,
    accrue_interest,
    compute_health_factor,
    is_liquidatable,
    compute_liquidation_incentive,
    compute_max_seizable_collateral,
    estimate_profit_usd,
)


# ---------------------------------------------------------------------------
# Fixed-point helpers
# ---------------------------------------------------------------------------

class TestMulDiv:
    def test_mul_div_up_exact(self):
        assert mul_div_up(10, 3, 5) == 6  # 30/5 = 6 exact

    def test_mul_div_up_ceiling(self):
        assert mul_div_up(10, 3, 7) == 5  # 30/7 = 4.28 → 5

    def test_mul_div_down_floor(self):
        assert mul_div_down(10, 3, 7) == 4  # 30/7 = 4.28 → 4

    def test_zero_divisor_raises(self):
        with pytest.raises(ZeroDivisionError):
            mul_div_up(1, 1, 0)

    def test_w_mul_down(self):
        # 1.5 WAD * 2 WAD / WAD = 3 WAD
        assert w_mul_down(15 * 10**17, 2 * WAD) == 3 * WAD


class TestShareConversion:
    def test_to_assets_up_empty_market(self):
        # 1:1 when no shares exist
        assert to_assets_up(100, 0, 0) == 100

    def test_to_assets_up_normal(self):
        # 100 shares out of 1000 total shares covering 1100 assets (with +1 virtual)
        # = ceil(100 * 1101 / (1000 + 1e18)) ≈ 0 because WAD dominates
        result = to_assets_up(100 * WAD, 1000 * WAD, 1000 * WAD)
        # With 1:1 ratio, 100 WAD shares should → ~100 WAD assets
        assert 99 * WAD <= result <= 101 * WAD

    def test_to_assets_down_zero_shares(self):
        assert to_assets_down(0, 1000, 1000) == 0


# ---------------------------------------------------------------------------
# Health factor
# ---------------------------------------------------------------------------

class TestHealthFactor:
    def _healthy_params(self):
        """A position that is healthy (HF > 1)."""
        # WETH(18) / USDC(6) market, LLTV=86%
        # oracle_price = price * 1e36 / 10^(collateralDec - loanDec + 18)
        #              = 3000 * 1e36 / 10^(18-6+18) = 3000 * 1e36 / 1e30 = 3000 * 1e6... wait
        # Actually: oracle gives loan_amount = collateral_amount * price / 1e36
        # 1 WETH (1e18) → 3000 USDC (3000e6) so price = 3000e6 * 1e36 / 1e18 = 3000 * 1e24
        lltv         = int(0.86 * WAD)
        oracle_price = 3000 * (10 ** 24)   # 3000 USDC per WETH, 1e36-scaled
        collateral   = 1 * WAD             # 1 WETH (18 dec)
        # max_borrow = wMulDown(1e18, 0.86e18) * 3000e24 / 1e36 = 0.86e18 * 3000e6 / 1e18 = 2580e6
        # borrow 2000 USDC raw → HF ≈ 2580/2000 = 1.29
        total_borrow_assets = 2000 * 10 ** 6  # 2000 USDC in raw units
        total_borrow_shares = total_borrow_assets * WAD
        borrow_shares       = total_borrow_assets * WAD
        return collateral, borrow_shares, total_borrow_assets, total_borrow_shares, oracle_price, lltv

    def test_healthy_position(self):
        params = self._healthy_params()
        hf = compute_health_factor(*params)
        assert hf > 1.0

    def test_liquidatable_position(self):
        collateral, borrow_shares, tba, tbs, oracle_price, lltv = self._healthy_params()
        # double the debt → HF ≈ 0.5
        hf = compute_health_factor(collateral, borrow_shares * 2, tba * 2, tbs * 2, oracle_price, lltv)
        assert hf < 1.0
        assert is_liquidatable(collateral, borrow_shares * 2, tba * 2, tbs * 2, oracle_price, lltv)

    def test_no_debt(self):
        _, _, tba, tbs, oracle_price, lltv = self._healthy_params()
        hf = compute_health_factor(1 * WAD, 0, tba, tbs, oracle_price, lltv)
        assert hf == float("inf")

    def test_price_drop_triggers_liquidation(self):
        collateral, borrow_shares, tba, tbs, oracle_price, lltv = self._healthy_params()
        # Drop oracle price by 40% → collateral worth less → should be liquidatable
        low_price = int(oracle_price * 0.6)
        assert is_liquidatable(collateral, borrow_shares, tba, tbs, low_price, lltv)

    def test_hf_boundary(self):
        # Exactly at boundary: max_borrow == borrowed → HF ≈ 1.0
        lltv = int(0.86 * WAD)
        oracle_price = 3000 * (10 ** 24)   # same scaling as _healthy_params
        collateral   = 1 * WAD
        # max_borrow calculation:
        # w_mul_down(collateral, lltv) = collateral * lltv / WAD
        # then * oracle_price / 1e36
        from morpho_health import mul_div_down, w_mul_down
        max_borrow = mul_div_down(w_mul_down(collateral, lltv), oracle_price, 10 ** 36)
        # set borrowed exactly equal to max_borrow
        total_borrow_assets = max_borrow
        total_borrow_shares = max_borrow * WAD
        borrow_shares       = max_borrow * WAD
        hf = compute_health_factor(collateral, borrow_shares, total_borrow_assets, total_borrow_shares, oracle_price, lltv)
        assert abs(hf - 1.0) < 0.01


# ---------------------------------------------------------------------------
# Interest accrual
# ---------------------------------------------------------------------------

class TestAccrueInterest:
    def test_no_elapsed_time(self):
        tba, tbs, tsa, tss = accrue_interest(
            1000 * WAD, 1000 * WAD,
            1200 * WAD, 1200 * WAD,
            1_000_000, 0,
            158_549_000,   # ~5% APR per second in ray
            1_000_000,     # same timestamp → no elapsed
        )
        assert tba == 1000 * WAD
        assert tsa == 1200 * WAD

    def test_interest_increases_borrow(self):
        # 5% APR = 0.05 / 31536000 per second = ~1.585e-9 per second
        # in ray (1e27): 1.585e-9 * 1e27 = 1_585_489_599_000_000_000
        rate_per_sec = 1_585_489_599_000_000_000  # ~5% APR in ray
        tba0 = 1000 * WAD
        tba, _, _, _ = accrue_interest(
            tba0, 1000 * WAD,
            1200 * WAD, 1200 * WAD,
            0, 0,
            rate_per_sec,
            current_timestamp=365 * 24 * 3600,  # 1 year later
        )
        assert tba > tba0
        # ~5% growth: between 4% and 6%
        assert 1040 * WAD < tba < 1060 * WAD

    def test_zero_borrows(self):
        tba, tbs, tsa, tss = accrue_interest(
            0, 0, 500 * WAD, 500 * WAD,
            0, 0, 158_549_000, 3600,
        )
        assert tba == 0
        assert tsa == 500 * WAD


# ---------------------------------------------------------------------------
# Incentive factor
# ---------------------------------------------------------------------------

class TestLiquidationIncentive:
    def test_lltv_86_pct(self):
        lltv = int(0.86 * WAD)
        lif = compute_liquidation_incentive(lltv)
        # 1 / (1 - 0.3 * 0.14) = 1 / 0.958 ≈ 1.0438
        assert 1.04 < lif < 1.05

    def test_lltv_945_pct(self):
        lltv = int(0.945 * WAD)
        lif = compute_liquidation_incentive(lltv)
        # 1 / (1 - 0.3 * 0.055) = 1 / 0.9835 ≈ 1.0168
        assert 1.01 < lif < 1.02

    def test_capped_at_115(self):
        lltv = int(0.5 * WAD)  # low LLTV → large incentive
        lif = compute_liquidation_incentive(lltv)
        assert lif == 1.15


# ---------------------------------------------------------------------------
# Profit estimation
# ---------------------------------------------------------------------------

class TestEstimateProfit:
    def test_basic_profit(self):
        # seize 1 WETH ($3000) to repay $2500 USDC, 0.5% slippage, $30 gas
        profit = estimate_profit_usd(
            seized_collateral    = 1 * 10**18,
            collateral_price_usd = 3000.0,
            collateral_decimals  = 18,
            repaid_debt          = 2500 * 10**6,
            loan_token_price_usd = 1.0,
            loan_decimals        = 6,
            swap_slippage_pct    = 0.5,
            flash_loan_fee_pct   = 0.0,
            gas_cost_usd         = 30.0,
        )
        # seized_value=3000, repaid=2500, swap_cost=15, gas=30 → 455
        assert 450 < profit < 460

    def test_unprofitable(self):
        # seize barely above repaid value
        profit = estimate_profit_usd(
            seized_collateral    = 1 * 10**18,
            collateral_price_usd = 2505.0,
            collateral_decimals  = 18,
            repaid_debt          = 2500 * 10**6,
            loan_token_price_usd = 1.0,
            loan_decimals        = 6,
            swap_slippage_pct    = 0.5,
            gas_cost_usd         = 30.0,
        )
        assert profit < 0


# ---------------------------------------------------------------------------
# Liquidation sizing — compute_max_seizable_collateral
# ---------------------------------------------------------------------------

class TestMaxSeizableCollateral:
    # wstETH/USDC 86%: 1 wstETH = 3000 USDC
    # oracle = 3000e6 * 1e36 / 1e18 = 3000 * 1e24
    LLTV     = int(0.86 * WAD)
    ORACLE   = 3000 * 10 ** 24
    COLLAT   = 1 * WAD  # 1 wstETH (18 dec)
    MAX_BORR = int(0.86 * 3000 * 10 ** 6)  # max borrowable: 2580 USDC raw

    def _params(self, borrowed_raw: int):
        shares = borrowed_raw * WAD
        return (self.COLLAT, shares, borrowed_raw, shares, self.ORACLE, self.LLTV)

    def test_healthy_position_returns_zero(self):
        # Borrow 2000 USDC — well below max 2580, HF ≈ 1.29
        result = compute_max_seizable_collateral(*self._params(2000 * 10 ** 6))
        assert result == 0

    def test_slightly_liquidatable_seizes_partial(self):
        # HF ≈ 0.95 → borrowed = 2580/0.95 ≈ 2716 USDC
        borrowed = int(self.MAX_BORR / 0.95)
        result = compute_max_seizable_collateral(*self._params(borrowed))
        assert 0 < result < self.COLLAT

    def test_deep_bad_debt_seizes_all(self):
        # HF ≈ 0.80 → borrowed = 2580/0.80 = 3225 USDC
        # lif at 86% ≈ 1.044 → optimal seize > collateral → cap to collateral
        borrowed = int(self.MAX_BORR / 0.80)
        result = compute_max_seizable_collateral(*self._params(borrowed))
        assert result == self.COLLAT

    def test_no_borrow_shares_returns_zero(self):
        result = compute_max_seizable_collateral(self.COLLAT, 0, 0, 0, self.ORACLE, self.LLTV)
        assert result == 0

    def test_zero_collateral_returns_zero(self):
        result = compute_max_seizable_collateral(0, WAD, WAD, WAD, self.ORACLE, self.LLTV)
        assert result == 0

    def test_optimal_seize_restores_hf(self):
        # At HF=0.95, verify post-seize HF is approximately 1.0
        borrowed = int(self.MAX_BORR / 0.95)
        seize = compute_max_seizable_collateral(*self._params(borrowed))
        assert seize > 0
        # Post-seize state
        from morpho_health import compute_liquidation_incentive, compute_health_factor, mul_div_down, w_mul_down
        lif = compute_liquidation_incentive(self.LLTV)
        repaid = int(seize * self.ORACLE / 1e36 / lif)
        remaining_collat = self.COLLAT - seize
        remaining_shares = (borrowed - repaid) * WAD
        remaining_tba = borrowed - repaid
        hf_after = compute_health_factor(
            remaining_collat, remaining_shares, remaining_tba, remaining_shares,
            self.ORACLE, self.LLTV,
        )
        assert 0.98 < hf_after < 1.05
