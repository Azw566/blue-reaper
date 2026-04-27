// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import {Script, console2} from "forge-std/Script.sol";
import {MorphoLiquidator} from "../contracts/MorphoLiquidator.sol";

contract DeployMorphoLiquidator is Script {
    // Morpho Blue: same CREATE2 address on all chains
    address constant MORPHO          = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant MORPHO_SEPOLIA  = 0x64c7044050Ba0431252df24fEd4d9635a275CB41;

    // UniV3 SwapRouter02 — Base uses a different deployer, so different address
    address constant ROUTER_MAINNET  = 0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45;
    address constant ROUTER_BASE     = 0x2626664c2603336E57B271c5C0b26F421741e481;
    address constant ROUTER_SEPOLIA  = 0x3bFA4769FB09eefC5a80d6E87c3B9C650f7Ae48E;

    function run() external {
        address morpho;
        address router;

        if (block.chainid == 1) {
            morpho = MORPHO;
            router = ROUTER_MAINNET;
        } else if (block.chainid == 8453) {          // Base
            morpho = MORPHO;
            router = ROUTER_BASE;
        } else if (block.chainid == 42161) {         // Arbitrum
            morpho = MORPHO;
            router = ROUTER_MAINNET;                 // same address on Arbitrum
        } else if (block.chainid == 11155111) {
            morpho = MORPHO_SEPOLIA;
            router = ROUTER_SEPOLIA;
        } else {
            // Local fork / Anvil — fork pins mainnet state
            morpho = MORPHO;
            router = ROUTER_MAINNET;
        }

        vm.startBroadcast();
        MorphoLiquidator liquidator = new MorphoLiquidator(morpho, router);
        vm.stopBroadcast();

        console2.log("MorphoLiquidator deployed at:", address(liquidator));
        console2.log("  morpho:     ", morpho);
        console2.log("  swapRouter: ", router);
        console2.log("  owner:      ", liquidator.owner());
    }
}
