"""
Morpho Blue health factor computation.

Morpho's liquidation condition (from _isHealthy):
  borrowed * price < collateral * LLTV

where:
  borrowed  = borrowShares.toAssetsUp(totalBorrowAssets, totalBorrowShares)  [with accrued interest]
  price     = oracle.price()  — scaled by 1e36 / 10^(collateralDecimals - loanDecimals + 18)
  collateral = position.collateral  (in collateral token units, 18 dec for most)

We express this as HF = (collateral * price * LLTV) / (borrowed * 1e36 * WAD)
so HF < 1.0 means liquidatable.
"""

import math
import time

WAD = 10 ** 18


# ---------------------------------------------------------------------------
# Fixed-point helpers (mirror Morpho's MathLib)
# ---------------------------------------------------------------------------

def mul_div_up(x: int, y: int, d: int) -> int:
    """Ceiling integer division: ceil(x * y / d)."""
    if d == 0:
        raise ZeroDivisionError
    return (x * y + d - 1) // d


def mul_div_down(x: int, y: int, d: int) -> int:
    """Floor integer division: floor(x * y / d)."""
    if d == 0:
        raise ZeroDivisionError
    return (x * y) // d


def w_mul_down(x: int, y: int) -> int:
    """WAD multiply, floor: floor(x * y / WAD)."""
    return mul_div_down(x, y, WAD)


def to_assets_up(shares: int, total_assets: int, total_shares: int) -> int:
    """Convert borrow shares → assets, ceiling (conservative for borrower)."""
    if total_shares == 0:
        return shares  # 1:1 if market is empty
    return mul_div_up(shares, total_assets + 1, total_shares + WAD)


def to_assets_down(shares: int, total_assets: int, total_shares: int) -> int:
    """Convert supply shares → assets, floor."""
    if total_shares == 0:
        return 0
    return mul_div_down(shares, total_assets + 1, total_shares + WAD)


# ---------------------------------------------------------------------------
# Interest accrual (replicate AdaptiveCurveIRM off-chain)
# ---------------------------------------------------------------------------

def accrue_interest(
    total_borrow_assets: int,
    total_borrow_shares: int,
    total_supply_assets: int,
    total_supply_shares: int,
    last_update: int,
    fee: int,
    borrow_rate_per_second: int,
    current_timestamp: int | None = None,
) -> tuple[int, int, int, int]:
    """
    Apply interest accrual to market state.

    Returns (totalBorrowAssets, totalBorrowShares, totalSupplyAssets, totalSupplyShares)
    after interest for elapsed time.

    borrow_rate_per_second: from IRM.borrowRateView(), in ray (1e27 per second).
    """
    if current_timestamp is None:
        current_timestamp = int(time.time())

    elapsed = current_timestamp - last_update
    if elapsed <= 0 or total_borrow_assets == 0:
        return total_borrow_assets, total_borrow_shares, total_supply_assets, total_supply_shares

    # interest = totalBorrowAssets * rate * elapsed / 1e27 (ray)
    interest = mul_div_down(total_borrow_assets, borrow_rate_per_second * elapsed, 10 ** 27)

    new_total_borrow_assets = total_borrow_assets + interest
    new_total_supply_assets = total_supply_assets + interest

    # Protocol fee shares (if fee > 0)
    if fee > 0 and total_supply_shares > 0:
        fee_assets = w_mul_down(interest, fee)
        # shares minted to fee recipient — we don't need the exact count,
        # but supply shares increase proportionally
        fee_shares = mul_div_down(fee_assets, total_supply_shares, new_total_supply_assets - fee_assets)
        new_total_supply_shares = total_supply_shares + fee_shares
    else:
        new_total_supply_shares = total_supply_shares

    return new_total_borrow_assets, total_borrow_shares, new_total_supply_assets, new_total_supply_shares


# ---------------------------------------------------------------------------
# Health factor
# ---------------------------------------------------------------------------

def compute_health_factor(
    collateral: int,       # position.collateral (raw, collateral token units)
    borrow_shares: int,    # position.borrowShares
    total_borrow_assets: int,  # market.totalBorrowAssets (after accrual)
    total_borrow_shares: int,  # market.totalBorrowShares (after accrual)
    oracle_price: int,         # oracle.price() — 1e36-scaled
    lltv: int,                 # market LLTV in WAD (e.g. 0.86e18)
) -> float:
    """
    Returns health factor as a float. HF < 1.0 → liquidatable.

    Formula mirrors Morpho's _isHealthy:
      borrowed  = borrowShares.toAssetsUp(totalBorrowAssets, totalBorrowShares)
      healthy   = collateral * price / 1e36 * LLTV / WAD >= borrowed
      HF        = (collateral * price / 1e36 * LLTV / WAD) / borrowed
    """
    if borrow_shares == 0:
        return float("inf")

    borrowed = to_assets_up(borrow_shares, total_borrow_assets, total_borrow_shares)
    if borrowed == 0:
        return float("inf")

    # collateral value in loan token units, scaled by oracle (1e36)
    # then apply LLTV (WAD)
    max_borrow = mul_div_down(
        w_mul_down(collateral, lltv),
        oracle_price,
        10 ** 36,
    )

    return max_borrow / borrowed


def is_liquidatable(
    collateral: int,
    borrow_shares: int,
    total_borrow_assets: int,
    total_borrow_shares: int,
    oracle_price: int,
    lltv: int,
) -> bool:
    """Returns True if the position can be liquidated (HF < 1.0)."""
    return compute_health_factor(
        collateral, borrow_shares,
        total_borrow_assets, total_borrow_shares,
        oracle_price, lltv,
    ) < 1.0


# ---------------------------------------------------------------------------
# Liquidation sizing
# ---------------------------------------------------------------------------

def compute_liquidation_incentive(lltv: int) -> float:
    """
    Morpho Blue incentive factor: min(MAX_LIF, WAD / (WAD - LIF_CURSOR * (WAD - LLTV)))
    where LIF_CURSOR = 0.3, MAX_LIF = 1.15.
    Returns a float multiplier (e.g. 1.08 = 8% bonus).
    """
    lltv_f = lltv / WAD
    denominator = 1.0 - 0.3 * (1.0 - lltv_f)
    if denominator <= 0:
        return 1.15
    return min(1.15, 1.0 / denominator)


def compute_max_seizable_collateral(
    collateral: int,
    borrow_shares: int,
    total_borrow_assets: int,
    total_borrow_shares: int,
    oracle_price: int,
    lltv: int,
) -> int:
    """
    Optimal collateral to seize to bring the position to HF≈1.0, capped at
    full collateral (bad-debt case). Returns 0 for healthy positions.

    Derivation: set post-liquidation HF = 1.0 and solve for seize s:
      (collateral - s) * oracle/1e36 * lltv/WAD = borrowed - s * oracle/1e36 / lif
      => s = excess / (oracle/1e36 * (1/lif - lltv/WAD))
    where excess = borrowed - collateral_capacity.
    """
    if borrow_shares == 0 or oracle_price == 0 or collateral == 0:
        return 0

    borrowed = to_assets_up(borrow_shares, total_borrow_assets, total_borrow_shares)
    if borrowed == 0:
        return 0

    lif = compute_liquidation_incentive(lltv)
    collateral_capacity = mul_div_down(
        w_mul_down(collateral, lltv),
        oracle_price,
        10 ** 36,
    )
    if collateral_capacity >= borrowed:
        return 0  # position is healthy

    excess = borrowed - collateral_capacity
    denom_f = oracle_price / (10 ** 36) * (1.0 / lif - lltv / WAD)
    if denom_f <= 0:
        return collateral  # deep bad-debt: lif too small to restore HF, seize all
    return min(int(excess / denom_f), collateral)


def estimate_profit_usd(
    seized_collateral: int,
    collateral_price_usd: float,
    collateral_decimals: int,
    repaid_debt: int,
    loan_token_price_usd: float,
    loan_decimals: int,
    swap_slippage_pct: float = 0.5,
    flash_loan_fee_pct: float = 0.0,  # Morpho flash loans are free
    gas_cost_usd: float = 30.0,
) -> float:
    """
    Rough profit estimate before sending a transaction.

    seized_value  = seized_collateral * collateral_price_usd / 10^collateral_decimals
    repaid_value  = repaid_debt * loan_token_price_usd / 10^loan_decimals
    swap_cost     = seized_value * swap_slippage_pct / 100
    flash_cost    = repaid_value * flash_loan_fee_pct / 100
    profit        = seized_value - repaid_value - swap_cost - flash_cost - gas_cost
    """
    seized_value = seized_collateral * collateral_price_usd / (10 ** collateral_decimals)
    repaid_value = repaid_debt * loan_token_price_usd / (10 ** loan_decimals)
    swap_cost    = seized_value * swap_slippage_pct / 100.0
    flash_cost   = repaid_value * flash_loan_fee_pct / 100.0
    return seized_value - repaid_value - swap_cost - flash_cost - gas_cost_usd
