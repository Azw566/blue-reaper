"""
Morpho Blue liquidation bot — configuration, ABIs, market definitions.
"""

import os
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# RPC / chain
# ---------------------------------------------------------------------------
RPC_URL          = os.getenv("RPC_URL", "")
RPC_URL_FALLBACK = os.getenv("RPC_URL_FALLBACK", "https://rpc.ankr.com/eth")
CHAIN_ID         = int(os.getenv("CHAIN_ID", "1"))
PRIVATE_KEY      = os.getenv("PRIVATE_KEY", "")

# ---------------------------------------------------------------------------
# Protocol addresses (mainnet)
# ---------------------------------------------------------------------------
MORPHO_BLUE      = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
MULTICALL3       = "0xcA11bde05977b3631167028862bE2a173976CA11"
SWAP_ROUTER02    = "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45"  # UniV3 SwapRouter02

# ---------------------------------------------------------------------------
# Flash loan providers (prefer Morpho — free; Aave as fallback — 0.05% fee)
# ---------------------------------------------------------------------------
AAVE_V3_POOL     = "0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2"
AAVE_FLASH_FEE   = 0.0005  # 0.05 %

# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------
# Floor = GAS_LIMIT (800k) × 50 gwei × $3500/ETH ÷ 1e18 × 1.3 margin ≈ $182 → round to $200.
# Covers competitive-window gas (~50 gwei) plus 30 % headroom; bumped further if priority fees escalate.
MIN_NET_PROFIT_USD   = 200.0  # skip opportunities below this
MAX_SLIPPAGE_PCT     = 1.0    # max acceptable swap slippage %
GAS_LIMIT_LIQUIDATE  = 800_000
PRIORITY_FEE_GWEI    = 2.0    # base priority tip; scaled up under competition
# Conservative global default. ETH/USD and BTC/USD use 3600s on mainnet; stable
# feeds (USDC/USDT/stETH) use 86400s — this is therefore strict for stables but
# catches stalled volatile feeds. Per-market override can come later.
ORACLE_HEARTBEAT_SECONDS = 3600

# ---------------------------------------------------------------------------
# Flashbots — private bundle submission to avoid public-mempool sandwich risk
# ---------------------------------------------------------------------------
# USE_FLASHBOTS:        True → route via relay (mainnet); False → public mempool.
# FLASHBOTS_AUTH_KEY:   ECDSA key used ONLY to sign relay headers; not the wallet.
#                       Any random key works; keep it stable to build relay reputation.
# FLASHBOTS_FALLBACK_PUBLIC: if relay submission fails, fall back to public mempool.
#                       Default False — silent fallback defeats the point of using Flashbots.
# FLASHBOTS_TARGET_BLOCKS: submit the same bundle to N consecutive future blocks to
#                       maximise inclusion probability. 2 is a sensible default.
USE_FLASHBOTS              = os.getenv("USE_FLASHBOTS", "1" if CHAIN_ID == 1 else "0") == "1"
FLASHBOTS_AUTH_KEY         = os.getenv("FLASHBOTS_AUTH_KEY", "")
FLASHBOTS_RELAY_URL        = os.getenv("FLASHBOTS_RELAY_URL", "https://relay.flashbots.net")
FLASHBOTS_FALLBACK_PUBLIC  = os.getenv("FLASHBOTS_FALLBACK_PUBLIC", "0") == "1"
FLASHBOTS_TARGET_BLOCKS    = int(os.getenv("FLASHBOTS_TARGET_BLOCKS", "2"))

# ---------------------------------------------------------------------------
# Uniswap V3 — used by the executor to quote swap output before sizing the
# liquidation, so we don't seize more collateral than the pool can absorb
# without the swap reverting on amountOutMinimum.
# ---------------------------------------------------------------------------
UNIV3_QUOTER_V2          = "0x61fFE014bA17989E743c5F6cB21bF9697530B21e"
SWAP_DEPTH_SAFETY_BPS    = 150   # require quote_out ≥ flash_amount × 1.015 (1.5%)

# ---------------------------------------------------------------------------
# Morpho Blue incentive constants (from Morpho's ConstantsLib.sol)
# ---------------------------------------------------------------------------
LIF_CURSOR = 0.3       # liquidation incentive factor cursor
MAX_LIF    = 1.15      # max liquidation incentive factor (115%)
WAD        = 10 ** 18

# ---------------------------------------------------------------------------
# Token addresses (mainnet)
# ---------------------------------------------------------------------------
TOKENS = {
    "WETH":  "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
    "WBTC":  "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599",
    "USDC":  "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
    "USDT":  "0xdAC17F958D2ee523a2206206994597C13D831ec7",
    "DAI":   "0x6B175474E89094C44Da98b954EedeAC495271d0F",
    "wstETH":"0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0",
    "cbETH": "0xBe9895146f7AF43049ca1c1AE358B0541Ea49704",
    "rETH":  "0xae78736Cd615f374D3085123A210448E74Fc6393",
}

TOKEN_DECIMALS = {
    "WETH":   18,
    "WBTC":    8,
    "USDC":    6,
    "USDT":    6,
    "DAI":    18,
    "wstETH": 18,
    "cbETH":  18,
    "rETH":   18,
}

# ---------------------------------------------------------------------------
# Morpho Blue market definitions
# Each market_id is the keccak256 of the MarketParams struct.
# loan_decimals / collateral_decimals needed for oracle price scaling.
# ---------------------------------------------------------------------------
# Swap paths: list of (token_in, fee, token_out) hops for UniV3 exactInput
# ---------------------------------------------------------------------------
MARKETS = {
    "WBTC/USDC_86": {
        "label":            "WBTC/USDC 86% LLTV",
        "loan_token":       TOKENS["USDC"],
        "collateral_token": TOKENS["WBTC"],
        "oracle":           "0xDddd770BADd886dF3864029e4B377B5F6a2B6b83",
        "irm":              "0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC",
        "lltv":             860_000_000_000_000_000,  # 0.86e18
        "loan_decimals":    6,
        "collateral_decimals": 8,
        "swap_path":        [(TOKENS["WBTC"], 3000, TOKENS["WETH"]),
                             (TOKENS["WETH"], 500,  TOKENS["USDC"])],
    },
    "wstETH/USDC_86": {
        "label":            "wstETH/USDC 86% LLTV",
        "loan_token":       TOKENS["USDC"],
        "collateral_token": TOKENS["wstETH"],
        "oracle":           "0x48F7E36EB6B826B2dF4B2E630B62Cd25e89E40e2",
        "irm":              "0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC",
        "lltv":             860_000_000_000_000_000,
        "loan_decimals":    6,
        "collateral_decimals": 18,
        "swap_path":        [(TOKENS["wstETH"], 100,  TOKENS["WETH"]),
                             (TOKENS["WETH"],   500,  TOKENS["USDC"])],
    },
    "cbETH/USDC_86": {
        "label":            "cbETH/USDC 86% LLTV",
        "loan_token":       TOKENS["USDC"],
        "collateral_token": TOKENS["cbETH"],
        "oracle":           "0x1C0b4537f13E2b5Ebf977aE7b74d7f2e1326c69E",
        "irm":              "0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC",
        "lltv":             860_000_000_000_000_000,
        "loan_decimals":    6,
        "collateral_decimals": 18,
        "swap_path":        [(TOKENS["cbETH"], 500, TOKENS["WETH"]),
                             (TOKENS["WETH"],  500, TOKENS["USDC"])],
    },
    "USDC/WETH_915": {
        "label":            "USDC/WETH 91.5% LLTV",
        "loan_token":       TOKENS["WETH"],
        "collateral_token": TOKENS["USDC"],
        "oracle":           "0x48F7E36EB6B826B2dF4B2b18bF4bF3b8F1CcC1Ba",
        "irm":              "0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC",
        "lltv":             915_000_000_000_000_000,  # 0.915e18
        "loan_decimals":    18,
        "collateral_decimals": 6,
        "swap_path":        [(TOKENS["USDC"], 500, TOKENS["WETH"])],
    },
    "wstETH/WETH_945": {
        "label":            "wstETH/WETH 94.5% LLTV",
        "loan_token":       TOKENS["WETH"],
        "collateral_token": TOKENS["wstETH"],
        "oracle":           "0xbD60A6770b27E084E8617335ddE769241B0e71D8",
        "irm":              "0x870aC11D48B15DB9a138Cf899d20F13F79Ba00BC",
        "lltv":             945_000_000_000_000_000,  # 0.945e18
        "loan_decimals":    18,
        "collateral_decimals": 18,
        "swap_path":        [(TOKENS["wstETH"], 100, TOKENS["WETH"])],
    },
}

# ---------------------------------------------------------------------------
# ABIs (minimal — only functions we call)
# ---------------------------------------------------------------------------

MORPHO_ABI = [
    {
        "name": "market",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "id", "type": "bytes32"}],
        "outputs": [
            {"name": "totalSupplyAssets", "type": "uint128"},
            {"name": "totalSupplyShares", "type": "uint128"},
            {"name": "totalBorrowAssets", "type": "uint128"},
            {"name": "totalBorrowShares", "type": "uint128"},
            {"name": "lastUpdate",        "type": "uint128"},
            {"name": "fee",               "type": "uint128"},
        ],
    },
    {
        "name": "position",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "id",      "type": "bytes32"},
            {"name": "user",    "type": "address"},
        ],
        "outputs": [
            {"name": "supplyShares",   "type": "uint256"},
            {"name": "borrowShares",   "type": "uint128"},
            {"name": "collateral",     "type": "uint128"},
        ],
    },
    {
        "name": "liquidate",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "marketParams", "type": "tuple", "components": [
                {"name": "loanToken",       "type": "address"},
                {"name": "collateralToken", "type": "address"},
                {"name": "oracle",          "type": "address"},
                {"name": "irm",             "type": "address"},
                {"name": "lltv",            "type": "uint256"},
            ]},
            {"name": "borrower",       "type": "address"},
            {"name": "seizedAssets",   "type": "uint256"},
            {"name": "repaidShares",   "type": "uint256"},
            {"name": "data",           "type": "bytes"},
        ],
        "outputs": [
            {"name": "assetsSeized",  "type": "uint256"},
            {"name": "assetsRepaid",  "type": "uint256"},
        ],
    },
    {
        "name": "flashLoan",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "token",  "type": "address"},
            {"name": "assets", "type": "uint256"},
            {"name": "data",   "type": "bytes"},
        ],
        "outputs": [],
    },
    {
        "name": "idToMarketParams",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "id", "type": "bytes32"}],
        "outputs": [
            {"name": "loanToken",       "type": "address"},
            {"name": "collateralToken", "type": "address"},
            {"name": "oracle",          "type": "address"},
            {"name": "irm",             "type": "address"},
            {"name": "lltv",            "type": "uint256"},
        ],
    },
]

ORACLE_ABI = [
    {
        "name": "price",
        "type": "function",
        "stateMutability": "view",
        "inputs":  [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]

# MorphoChainlinkOracleV2 exposes up to 4 underlying Chainlink aggregators (any may be address(0)).
MORPHO_ORACLE_FEEDS_ABI = [
    {"name": n, "type": "function", "stateMutability": "view",
     "inputs": [], "outputs": [{"name": "", "type": "address"}]}
    for n in ("BASE_FEED_1", "BASE_FEED_2", "QUOTE_FEED_1", "QUOTE_FEED_2")
]

CHAINLINK_AGGREGATOR_ABI = [
    {
        "name": "latestRoundData",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [
            {"name": "roundId",         "type": "uint80"},
            {"name": "answer",          "type": "int256"},
            {"name": "startedAt",       "type": "uint256"},
            {"name": "updatedAt",       "type": "uint256"},
            {"name": "answeredInRound", "type": "uint80"},
        ],
    },
]

# QuoterV2 is technically nonpayable (it reverts internally to return the
# quote) but eth_call returns the decoded outputs as expected.
UNIV3_QUOTER_ABI = [
    {
        "name": "quoteExactInput",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "path",     "type": "bytes"},
            {"name": "amountIn", "type": "uint256"},
        ],
        "outputs": [
            {"name": "amountOut",                   "type": "uint256"},
            {"name": "sqrtPriceX96AfterList",       "type": "uint160[]"},
            {"name": "initializedTicksCrossedList", "type": "uint32[]"},
            {"name": "gasEstimate",                 "type": "uint256"},
        ],
    },
]

IRM_ABI = [
    {
        "name": "borrowRateView",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "marketParams", "type": "tuple", "components": [
                {"name": "loanToken",       "type": "address"},
                {"name": "collateralToken", "type": "address"},
                {"name": "oracle",          "type": "address"},
                {"name": "irm",             "type": "address"},
                {"name": "lltv",            "type": "uint256"},
            ]},
            {"name": "market", "type": "tuple", "components": [
                {"name": "totalSupplyAssets", "type": "uint128"},
                {"name": "totalSupplyShares", "type": "uint128"},
                {"name": "totalBorrowAssets", "type": "uint128"},
                {"name": "totalBorrowShares", "type": "uint128"},
                {"name": "lastUpdate",        "type": "uint128"},
                {"name": "fee",               "type": "uint128"},
            ]},
        ],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]

ERC20_ABI = [
    {
        "name": "balanceOf",
        "type": "function",
        "stateMutability": "view",
        "inputs":  [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "name": "decimals",
        "type": "function",
        "stateMutability": "view",
        "inputs":  [],
        "outputs": [{"name": "", "type": "uint8"}],
    },
]

MORPHO_EVENTS_ABI = [
    {"name": "SupplyCollateral", "type": "event", "anonymous": False, "inputs": [
        {"name": "id",       "type": "bytes32",  "indexed": True},
        {"name": "caller",   "type": "address",  "indexed": True},
        {"name": "onBehalf", "type": "address",  "indexed": True},
        {"name": "assets",   "type": "uint256",  "indexed": False},
    ]},
    {"name": "WithdrawCollateral", "type": "event", "anonymous": False, "inputs": [
        {"name": "id",       "type": "bytes32",  "indexed": True},
        {"name": "caller",   "type": "address",  "indexed": True},
        {"name": "onBehalf", "type": "address",  "indexed": True},
        {"name": "receiver", "type": "address",  "indexed": True},
        {"name": "assets",   "type": "uint256",  "indexed": False},
    ]},
    {"name": "Borrow", "type": "event", "anonymous": False, "inputs": [
        {"name": "id",          "type": "bytes32",  "indexed": True},
        {"name": "caller",      "type": "address",  "indexed": True},
        {"name": "onBehalf",    "type": "address",  "indexed": True},
        {"name": "receiver",    "type": "address",  "indexed": True},
        {"name": "assets",      "type": "uint256",  "indexed": False},
        {"name": "shares",      "type": "uint256",  "indexed": False},
    ]},
    {"name": "Repay", "type": "event", "anonymous": False, "inputs": [
        {"name": "id",       "type": "bytes32",  "indexed": True},
        {"name": "caller",   "type": "address",  "indexed": True},
        {"name": "onBehalf", "type": "address",  "indexed": True},
        {"name": "assets",   "type": "uint256",  "indexed": False},
        {"name": "shares",   "type": "uint256",  "indexed": False},
    ]},
    {"name": "Liquidate", "type": "event", "anonymous": False, "inputs": [
        {"name": "id",                    "type": "bytes32",  "indexed": True},
        {"name": "caller",                "type": "address",  "indexed": True},
        {"name": "borrower",              "type": "address",  "indexed": True},
        {"name": "repaidAssets",          "type": "uint256",  "indexed": False},
        {"name": "repaidShares",          "type": "uint256",  "indexed": False},
        {"name": "seizedAssets",          "type": "uint256",  "indexed": False},
        {"name": "badDebtAssets",         "type": "uint256",  "indexed": False},
        {"name": "badDebtShares",         "type": "uint256",  "indexed": False},
    ]},
    {"name": "AccrueInterest", "type": "event", "anonymous": False, "inputs": [
        {"name": "id",           "type": "bytes32",  "indexed": True},
        {"name": "prevBorrowRate","type": "uint256",  "indexed": False},
        {"name": "interest",     "type": "uint256",  "indexed": False},
        {"name": "feeShares",    "type": "uint256",  "indexed": False},
    ]},
    {"name": "CreateMarket", "type": "event", "anonymous": False, "inputs": [
        {"name": "id",           "type": "bytes32",  "indexed": True},
        {"name": "marketParams", "type": "tuple",    "indexed": False, "components": [
            {"name": "loanToken",       "type": "address"},
            {"name": "collateralToken", "type": "address"},
            {"name": "oracle",          "type": "address"},
            {"name": "irm",             "type": "address"},
            {"name": "lltv",            "type": "uint256"},
        ]},
    ]},
]
