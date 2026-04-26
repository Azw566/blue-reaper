"""
Backtest Morpho Blue liquidations.

Scans all Liquidate events in a block range, prices each event at its block
via the market oracle (one eth_call/event), applies pessimistic slippage +
flat gas, and reports net P&L per market and per liquidator. Read-only;
needs an archive RPC for historical eth_call (Alchemy free tier works).

Usage:
    python scripts/backtest_liquidations.py START_BLOCK END_BLOCK [out.csv]

Env knobs:
    ETH_USD_BACKTEST   default 3500
    SLIPPAGE_PCT       default 1.5
    GAS_USD            default 40
"""

import csv
import os
import sys
from collections import defaultdict

from web3 import Web3

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from liq_config import (  # noqa: E402
    MORPHO_ABI,
    MORPHO_BLUE,
    MORPHO_EVENTS_ABI,
    ORACLE_ABI,
    RPC_URL,
    TOKEN_DECIMALS,
    TOKENS,
)

SLIPPAGE_PCT = float(os.getenv("SLIPPAGE_PCT", "1.5"))
GAS_USD      = float(os.getenv("GAS_USD",      "40"))
ETH_USD      = float(os.getenv("ETH_USD_BACKTEST", "3500"))
# Alchemy free tier caps eth_getLogs at 10 blocks; use a public RPC for log
# scanning and reserve the (archive-capable) primary RPC for historical
# oracle.price() eth_calls. Override with LOGS_RPC if needed.
LOGS_RPC     = os.getenv("LOGS_RPC", "https://ethereum-rpc.publicnode.com")
CHUNK        = 49_000  # publicnode caps at 50k blocks per request

# Per-loan-token USD price (collateral USD is derived via on-chain oracle,
# so we only need the loan-token side). Skip markets whose loan isn't here.
LOAN_USD = {"USDC": 1.0, "USDT": 1.0, "DAI": 1.0, "WETH": ETH_USD}

ADDR_TO_SYMBOL = {Web3.to_checksum_address(a): s for s, a in TOKENS.items()}


def main(start: int, end: int, out_path: str | None = None) -> None:
    w3 = Web3(Web3.HTTPProvider(RPC_URL, request_kwargs={"timeout": 30}))
    assert w3.is_connected(), f"RPC not connected: {RPC_URL}"

    w3_logs = Web3(Web3.HTTPProvider(LOGS_RPC, request_kwargs={"timeout": 60}))
    assert w3_logs.is_connected(), f"LOGS_RPC not connected: {LOGS_RPC}"

    morpho = w3.eth.contract(
        address=Web3.to_checksum_address(MORPHO_BLUE),
        abi=MORPHO_ABI + MORPHO_EVENTS_ABI,
    )
    morpho_logs = w3_logs.eth.contract(
        address=Web3.to_checksum_address(MORPHO_BLUE),
        abi=MORPHO_ABI + MORPHO_EVENTS_ABI,
    )

    # ---- 1. Pull Liquidate events in chunks ----
    events = []
    for from_blk in range(start, end + 1, CHUNK):
        to_blk = min(from_blk + CHUNK - 1, end)
        chunk = morpho_logs.events.Liquidate.get_logs(
            from_block=from_blk, to_block=to_blk
        )
        events.extend(chunk)
        print(f"  {from_blk}-{to_blk}: {len(chunk)} liquidations", flush=True)
    print(f"\nTotal: {len(events)} liquidations in [{start}, {end}]\n")

    # ---- 2. Resolve unique market ids -> params ----
    market_cache: dict[bytes, dict | None] = {}
    for ev in events:
        mid = ev["args"]["id"]
        if mid in market_cache:
            continue
        try:
            loan, coll, oracle, _irm, _lltv = morpho.functions.idToMarketParams(mid).call()
            market_cache[mid] = {
                "loan":   Web3.to_checksum_address(loan),
                "coll":   Web3.to_checksum_address(coll),
                "oracle": Web3.to_checksum_address(oracle),
            }
        except Exception as e:
            print(f"  ! idToMarketParams({mid.hex()}) failed: {e}")
            market_cache[mid] = None

    # ---- 3. Price each event at its block ----
    rows = []
    by_market = defaultdict(lambda: {"n": 0, "gross": 0.0, "net": 0.0})
    by_caller = defaultdict(lambda: {"n": 0, "net": 0.0})
    block_caller_counts = defaultdict(set)  # block -> set of callers

    for ev in events:
        mid = ev["args"]["id"]
        m = market_cache.get(mid)
        if m is None:
            continue

        loan_sym = ADDR_TO_SYMBOL.get(m["loan"], "?")
        coll_sym = ADDR_TO_SYMBOL.get(m["coll"], "?")
        if loan_sym not in LOAN_USD:
            continue  # market we don't know how to price in USD

        loan_dec = TOKEN_DECIMALS.get(loan_sym, 18)
        repaid   = ev["args"]["repaidAssets"]
        seized   = ev["args"]["seizedAssets"]
        bad_debt = ev["args"]["badDebtAssets"]
        block    = ev["blockNumber"]
        caller   = ev["args"]["caller"]

        # Morpho oracle returns price scaled by 1e36 so that
        # collateral_in_loan = seized * price / 1e36 (in loan-token base units)
        try:
            oracle_c = w3.eth.contract(address=m["oracle"], abi=ORACLE_ABI)
            price = oracle_c.functions.price().call(block_identifier=block)
        except Exception as e:
            print(f"  ! oracle@{block}: {e}")
            continue

        seized_in_loan = seized * price // (10 ** 36)
        seized_usd = (seized_in_loan / 10 ** loan_dec) * LOAN_USD[loan_sym]
        repaid_usd = (repaid         / 10 ** loan_dec) * LOAN_USD[loan_sym]

        gross = seized_usd - repaid_usd
        net   = gross * (1 - SLIPPAGE_PCT / 100.0) - GAS_USD

        key = f"{coll_sym}/{loan_sym}"
        by_market[key]["n"]     += 1
        by_market[key]["gross"] += gross
        by_market[key]["net"]   += net
        by_caller[caller]["n"]   += 1
        by_caller[caller]["net"] += net
        block_caller_counts[block].add(caller)

        rows.append({
            "block":      block,
            "tx":         ev["transactionHash"].hex(),
            "market":     key,
            "borrower":   ev["args"]["borrower"],
            "caller":     caller,
            "repaid_usd": round(repaid_usd, 2),
            "seized_usd": round(seized_usd, 2),
            "gross_usd":  round(gross, 2),
            "net_usd":    round(net, 2),
            "bad_debt":   bad_debt,
        })

    # ---- 4. Reports ----
    print(f"\n{'market':<22} {'count':>6} {'gross $':>14} {'net $':>14}")
    print("-" * 60)
    tot = {"n": 0, "gross": 0.0, "net": 0.0}
    for k, v in sorted(by_market.items(), key=lambda kv: -kv[1]["net"]):
        print(f"{k:<22} {v['n']:>6} {v['gross']:>14,.0f} {v['net']:>14,.0f}")
        for f in tot:
            tot[f] += v[f]
    print("-" * 60)
    print(f"{'TOTAL':<22} {tot['n']:>6} {tot['gross']:>14,.0f} {tot['net']:>14,.0f}")

    print(f"\nTop liquidators (by net $):")
    top = sorted(by_caller.items(), key=lambda kv: -kv[1]["net"])[:10]
    for addr, v in top:
        share = v["net"] / tot["net"] * 100 if tot["net"] else 0
        print(f"  {addr}  n={v['n']:>4}  net=${v['net']:>11,.0f}  ({share:>5.1f}%)")

    contested = sum(1 for cs in block_caller_counts.values() if len(cs) > 1)
    print(f"\nBlocks with >1 distinct liquidator: {contested}/{len(block_caller_counts)}")

    if out_path and rows:
        with open(out_path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=rows[0].keys())
            w.writeheader()
            w.writerows(rows)
        print(f"\nPer-event CSV: {out_path}")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    main(int(sys.argv[1]), int(sys.argv[2]),
         sys.argv[3] if len(sys.argv) > 3 else None)
