// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import {Test, console2} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {MorphoLiquidator, MarketParams} from "../contracts/MorphoLiquidator.sol";

// ---------------------------------------------------------------------------
// Interfaces for mainnet contracts we interact with in fork tests
// ---------------------------------------------------------------------------

interface IMorphoFull {
    struct Market {
        uint128 totalSupplyAssets;
        uint128 totalSupplyShares;
        uint128 totalBorrowAssets;
        uint128 totalBorrowShares;
        uint128 lastUpdate;
        uint128 fee;
    }

    struct Position {
        uint256 supplyShares;
        uint128 borrowShares;
        uint128 collateral;
    }

    function market(bytes32 id) external view returns (Market memory);
    function position(bytes32 id, address user) external view returns (Position memory);
    function liquidate(
        MarketParams calldata marketParams,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares,
        bytes calldata data
    ) external returns (uint256 assetsSeized, uint256 assetsRepaid);
    function flashLoan(address token, uint256 assets, bytes calldata data) external;
    function supply(
        MarketParams calldata marketParams,
        uint256 assets,
        uint256 shares,
        address onBehalf,
        bytes calldata data
    ) external returns (uint256, uint256);
    function supplyCollateral(
        MarketParams calldata marketParams,
        uint256 assets,
        address onBehalf,
        bytes calldata data
    ) external;
    function borrow(
        MarketParams calldata marketParams,
        uint256 assets,
        uint256 shares,
        address onBehalf,
        address receiver
    ) external returns (uint256, uint256);
}

interface IOracle {
    function price() external view returns (uint256);
}

// ---------------------------------------------------------------------------
// Test contract
// ---------------------------------------------------------------------------

contract MorphoLiquidatorTest is Test {
    // Mainnet addresses
    address constant MORPHO       = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant SWAP_ROUTER  = 0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45;
    address constant WETH         = 0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2;
    address constant USDC         = 0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48;
    address constant wstETH       = 0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0;

    // wstETH/USDC 86% LLTV market
    MarketParams wstEthUsdcParams = MarketParams({
        loanToken:       USDC,
        collateralToken: wstETH,
        oracle:          0x48F7E36EB6B826B2dF4B2E630B62Cd25e89E40e2,
        irm:             0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC,
        lltv:            860_000_000_000_000_000
    });

    MorphoLiquidator liquidator;
    address owner = address(this);

    // -----------------------------------------------------------------------
    // Setup
    // -----------------------------------------------------------------------

    function setUp() public {
        // Fork mainnet — requires RPC_URL env var
        // Run with: forge test --fork-url $RPC_URL -vv
        string memory rpcUrl = vm.envOr("RPC_URL", string(""));
        if (bytes(rpcUrl).length == 0) {
            // No RPC URL — skip fork tests gracefully
            return;
        }
        vm.createSelectFork(rpcUrl);

        liquidator = new MorphoLiquidator(MORPHO, SWAP_ROUTER);
    }

    // -----------------------------------------------------------------------
    // Unit: deployment sanity
    // -----------------------------------------------------------------------

    function test_deployment() public {
        if (address(liquidator) == address(0)) return; // no fork
        assertEq(liquidator.morpho(),      MORPHO);
        assertEq(liquidator.swapRouter(),  SWAP_ROUTER);
        assertEq(liquidator.owner(),       owner);
    }

    // -----------------------------------------------------------------------
    // Unit: access control
    // -----------------------------------------------------------------------

    function test_liquidate_reverts_non_owner() public {
        if (address(liquidator) == address(0)) return;
        vm.prank(address(0xdead));
        vm.expectRevert();
        liquidator.liquidate(
            wstEthUsdcParams,
            address(0xbad),
            1e18,
            0,
            1e6,
            "",
            0
        );
    }

    function test_callback_reverts_non_morpho() public {
        if (address(liquidator) == address(0)) return;
        vm.prank(address(0xdead));
        vm.expectRevert("caller not morpho");
        liquidator.onMorphoFlashLoan(1e18, "");
    }

    function test_liquidate_reverts_both_params_nonzero() public {
        if (address(liquidator) == address(0)) return;
        vm.expectRevert("exactly one of seizedAssets/repaidShares");
        liquidator.liquidate(
            wstEthUsdcParams,
            address(0xbad),
            1e18,
            1e18, // both non-zero → revert
            1e6,
            "",
            0
        );
    }

    // -----------------------------------------------------------------------
    // Fork: create an underwater position, then liquidate it
    // -----------------------------------------------------------------------

    function test_fork_liquidate_underwater_position() public {
        if (address(liquidator) == address(0)) return; // no fork

        IMorphoFull morpho = IMorphoFull(MORPHO);

        // ---- 1. Create a borrower position ----
        address borrower = makeAddr("borrower");

        // Give borrower 10 wstETH
        deal(wstETH, borrower, 10e18);

        vm.startPrank(borrower);
        IERC20(wstETH).approve(MORPHO, type(uint256).max);

        // Supply 10 wstETH as collateral
        morpho.supplyCollateral(wstEthUsdcParams, 10e18, borrower, "");

        // Borrow 80% of LLTV — healthy position
        // Need to know oracle price to compute max borrow
        uint256 oraclePrice = IOracle(wstEthUsdcParams.oracle).price();
        // max_borrow_usdc = 10e18 * 0.86 * oracle_price / 1e36
        uint256 maxBorrow = 10e18 * 86 / 100 * oraclePrice / 1e36;
        uint256 borrowAmount = maxBorrow * 80 / 100; // borrow 80% of max → HF = 1.075

        // Ensure Morpho has enough USDC liquidity (supply some as a whale)
        vm.stopPrank();
        address whale = makeAddr("whale");
        deal(USDC, whale, borrowAmount * 2);
        vm.startPrank(whale);
        IERC20(USDC).approve(MORPHO, type(uint256).max);
        morpho.supply(wstEthUsdcParams, borrowAmount * 2, 0, whale, "");
        vm.stopPrank();

        vm.startPrank(borrower);
        morpho.borrow(wstEthUsdcParams, borrowAmount, 0, borrower, borrower);
        vm.stopPrank();

        // ---- 2. Crash oracle price to make position underwater ----
        // Mock oracle.price() to return 60% of current → collateral value drops 40%
        // New HF = 0.8 * 0.6 / 0.86 ≈ 0.558 → liquidatable
        uint256 crashedPrice = oraclePrice * 60 / 100;
        vm.mockCall(
            wstEthUsdcParams.oracle,
            abi.encodeWithSelector(IOracle.price.selector),
            abi.encode(crashedPrice)
        );

        // Verify position is now liquidatable
        // collateral * crashedPrice * 0.86 / 1e36 < borrowedAssets
        uint256 collateralValueAtCrash = 10e18 * 86 / 100 * crashedPrice / 1e36;
        assertTrue(collateralValueAtCrash < borrowAmount, "position should be underwater");

        // ---- 3. Build swap path: wstETH → WETH (0.01%) → USDC (0.05%) ----
        bytes memory swapPath = abi.encodePacked(
            wstETH,
            uint24(100),   // 0.01% wstETH/WETH pool
            WETH,
            uint24(500),   // 0.05% WETH/USDC pool
            USDC
        );

        // ---- 4. Liquidate: seize all 10 wstETH ----
        bytes32 marketId = keccak256(abi.encode(wstEthUsdcParams));
        IMorphoFull.Position memory pos = morpho.position(marketId, borrower);
        uint256 seize = uint256(pos.collateral);

        // Compute flashAmount: expected debt repaid = seize * crashedPrice / lif.
        // Must be ≥ actual repaid (else liquidate reverts) and ≤ swap proceeds (else swap reverts).
        // LIF for 86% LLTV is ~1.044, so a small (0.5%) buffer is safe.
        uint256 cursor   = 3e17; // 0.3 in WAD
        uint256 denomLif = 1e18 - cursor * (1e18 - wstEthUsdcParams.lltv) / 1e18;
        uint256 lifWad   = 1e18 * 1e18 / denomLif;
        if (lifWad > 115e16) lifWad = 115e16;
        uint256 expectedRepaid = seize * crashedPrice / 1e36 * 1e18 / lifWad;
        uint256 flashAmt = expectedRepaid * 1005 / 1000; // 0.5% buffer

        uint256 profitFloor = 0; // accept any profit for the test

        liquidator.liquidate(
            wstEthUsdcParams,
            borrower,
            seize,
            0,
            flashAmt,
            swapPath,
            profitFloor
        );

        // ---- 5. Assertions ----
        // Borrower collateral should be 0
        IMorphoFull.Position memory posAfter = morpho.position(marketId, borrower);
        assertEq(posAfter.collateral, 0, "collateral not fully seized");

        // Liquidator sent all profit to owner (this contract)
        uint256 ownerBalance = IERC20(USDC).balanceOf(owner);
        console2.log("USDC profit:", ownerBalance);
        assertTrue(ownerBalance > 0, "no profit received");
    }

    // -----------------------------------------------------------------------
    // Fork: sweep function works
    // -----------------------------------------------------------------------

    function test_sweep() public {
        if (address(liquidator) == address(0)) return;
        deal(USDC, address(liquidator), 1000e6);
        uint256 before = IERC20(USDC).balanceOf(owner);
        liquidator.sweep(USDC, owner);
        assertEq(IERC20(USDC).balanceOf(owner), before + 1000e6);
    }
}
