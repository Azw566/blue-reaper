// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {Ownable} from "@openzeppelin/contracts/access/Ownable.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";

// ---------------------------------------------------------------------------
// Morpho Blue interfaces (minimal)
// ---------------------------------------------------------------------------

struct MarketParams {
    address loanToken;
    address collateralToken;
    address oracle;
    address irm;
    uint256 lltv;
}

interface IMorpho {
    function liquidate(
        MarketParams calldata marketParams,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares,
        bytes calldata data
    ) external returns (uint256 assetsSeized, uint256 assetsRepaid);

    function flashLoan(address token, uint256 assets, bytes calldata data) external;
}

interface IMorphoFlashLoanCallback {
    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external;
}

// ---------------------------------------------------------------------------
// UniswapV3 SwapRouter02 interface (exactInput multi-hop)
// ---------------------------------------------------------------------------

interface ISwapRouter02 {
    struct ExactInputParams {
        bytes   path;
        address recipient;
        uint256 amountIn;
        uint256 amountOutMinimum;
    }

    function exactInput(ExactInputParams calldata params) external payable returns (uint256 amountOut);
}

// ---------------------------------------------------------------------------
// MorphoLiquidator
// ---------------------------------------------------------------------------

contract MorphoLiquidator is Ownable, ReentrancyGuard, IMorphoFlashLoanCallback {
    using SafeERC20 for IERC20;

    address public immutable morpho;
    address public immutable swapRouter;

    // Transient state for the flash loan callback — set before flashLoan, cleared after.
    // Only valid within a single transaction; reentrancy guard prevents re-entry.
    address private _cbLoanToken;
    address private _cbCollateralToken;
    address private _cbBorrower;
    uint256 private _cbSeizedAssets;   // non-zero in seizedAssets mode
    uint256 private _cbRepaidShares;   // non-zero in repaidShares mode
    bytes   private _cbSwapPath;
    uint256 private _cbMinProfit;
    MarketParams private _cbMarketParams;

    event Liquidated(
        address indexed borrower,
        address indexed loanToken,
        address indexed collateralToken,
        uint256 repaidAssets,
        uint256 seizedAssets,
        uint256 profit
    );

    constructor(address _morpho, address _swapRouter) Ownable(msg.sender) {
        require(_morpho     != address(0), "zero morpho");
        require(_swapRouter != address(0), "zero router");
        morpho     = _morpho;
        swapRouter = _swapRouter;
    }

    // -----------------------------------------------------------------------
    // Main entry point — called by the off-chain keeper
    // -----------------------------------------------------------------------

    /**
     * @notice Liquidate a Morpho Blue position using a Morpho flash loan.
     *
     * @param params          MarketParams for the target market.
     * @param borrower        Address of the under-collateralised borrower.
     * @param seizedAssets    Collateral to seize (use 0 to pass repaidShares instead).
     * @param repaidShares    Borrow shares to repay (use 0 when seizedAssets > 0).
     *                        Exactly one of seizedAssets / repaidShares must be non-zero.
     * @param flashAmount     Exact amount of loanToken to flash-borrow (computed off-chain).
     *                        = repaid_debt_in_loan_token (not collateral units).
     * @param swapPath        ABI-encoded UniV3 multi-hop path: token0 + fee + token1 [+ fee + token2 …]
     *                        Must route collateralToken → loanToken.
     * @param minProfit       Minimum net profit in loanToken raw units; reverts if not met.
     */
    function liquidate(
        MarketParams calldata params,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares,
        uint256 flashAmount,
        bytes   calldata swapPath,
        uint256 minProfit
    ) external onlyOwner nonReentrant {
        require(
            (seizedAssets > 0) != (repaidShares > 0),
            "exactly one of seizedAssets/repaidShares"
        );
        require(flashAmount > 0, "zero flash amount");

        // Store callback state
        _cbMarketParams      = params;
        _cbLoanToken         = params.loanToken;
        _cbCollateralToken   = params.collateralToken;
        _cbBorrower          = borrower;
        _cbSeizedAssets      = seizedAssets;
        _cbRepaidShares      = repaidShares;
        _cbSwapPath          = swapPath;
        _cbMinProfit         = minProfit;

        // Trigger Morpho flash loan → onMorphoFlashLoan callback
        IMorpho(morpho).flashLoan(params.loanToken, flashAmount, "");

        // All surplus loanToken goes to owner
        uint256 remaining = IERC20(params.loanToken).balanceOf(address(this));
        if (remaining > 0) {
            IERC20(params.loanToken).safeTransfer(owner(), remaining);
        }
    }

    // -----------------------------------------------------------------------
    // Morpho flash loan callback
    // -----------------------------------------------------------------------

    function onMorphoFlashLoan(uint256 assets, bytes calldata /*data*/) external override {
        require(msg.sender == morpho, "caller not morpho");

        MarketParams memory params    = _cbMarketParams;
        address loanToken             = _cbLoanToken;
        address collateralToken       = _cbCollateralToken;
        address borrower              = _cbBorrower;
        uint256 seizedAssetsTarget    = _cbSeizedAssets;
        bytes   memory swapPath       = _cbSwapPath;
        uint256 minProfit             = _cbMinProfit;

        // loanToken balance before flash repayment — used to sanity-check profit

        // 1. Approve Morpho to pull loanToken for repayment
        IERC20(loanToken).safeIncreaseAllowance(morpho, assets);

        // 2. Liquidate — receive collateralToken
        // Exactly one of seizedAssetsTarget / _cbRepaidShares is non-zero (enforced in liquidate())
        (uint256 actualSeized, uint256 actualRepaid) = IMorpho(morpho).liquidate(
            params,
            borrower,
            seizedAssetsTarget,
            _cbRepaidShares,
            ""
        );

        require(actualSeized > 0, "nothing seized");

        // 3. Reset any remaining loanToken allowance on Morpho
        _resetAllowance(loanToken, morpho);

        // 4. Swap collateral → loanToken via UniV3
        _swap(collateralToken, actualSeized, swapPath, assets);

        // 5. Check profit (swap proceeds minus flash loan principal = gross profit)
        uint256 loanBalanceAfter = IERC20(loanToken).balanceOf(address(this));
        // profit = balance_after - balance_before_flash_repay
        // Morpho will debit `assets` (flash principal) from this contract after callback returns.
        // So net = loanBalanceAfter - assets
        require(loanBalanceAfter >= assets, "cannot repay flash loan");
        uint256 profit = loanBalanceAfter - assets;
        require(profit >= minProfit, "profit below minimum");

        // 6. Approve Morpho to pull flash loan repayment (principal, no fee)
        IERC20(loanToken).safeIncreaseAllowance(morpho, assets);

        emit Liquidated(borrower, loanToken, collateralToken, actualRepaid, actualSeized, profit);

        // Clear callback state to save gas on refund
        delete _cbMarketParams;
        delete _cbLoanToken;
        delete _cbCollateralToken;
        delete _cbBorrower;
        delete _cbSeizedAssets;
        delete _cbRepaidShares;
        delete _cbSwapPath;
        delete _cbMinProfit;
    }

    // -----------------------------------------------------------------------
    // Internal helpers
    // -----------------------------------------------------------------------

    function _swap(
        address tokenIn,
        uint256 amountIn,
        bytes memory path,
        uint256 minAmountOut
    ) internal returns (uint256 amountOut) {
        IERC20(tokenIn).safeIncreaseAllowance(swapRouter, amountIn);

        amountOut = ISwapRouter02(swapRouter).exactInput(
            ISwapRouter02.ExactInputParams({
                path:             path,
                recipient:        address(this),
                amountIn:         amountIn,
                amountOutMinimum: minAmountOut
            })
        );

        _resetAllowance(tokenIn, swapRouter);
    }

    function _resetAllowance(address token, address spender) internal {
        uint256 remaining = IERC20(token).allowance(address(this), spender);
        if (remaining > 0) {
            IERC20(token).safeDecreaseAllowance(spender, remaining);
        }
    }

    // -----------------------------------------------------------------------
    // Emergency: sweep tokens stuck in contract (e.g. after partial failure)
    // -----------------------------------------------------------------------

    function sweep(address token, address to) external onlyOwner {
        uint256 bal = IERC20(token).balanceOf(address(this));
        if (bal > 0) IERC20(token).safeTransfer(to, bal);
    }

    function sweepETH(address payable to) external onlyOwner {
        uint256 bal = address(this).balance;
        if (bal > 0) to.transfer(bal);
    }

    receive() external payable {}
}
