-include .env
export

.PHONY: build test test-fork fork deploy-fork deploy-sepolia deploy-mainnet bot bot-dry clean

# ── Foundry ──────────────────────────────────────────────────────────────────

build:
	forge build

test:
	python3 -m pytest tests/ -v

test-fork:
	forge test --fork-url $(RPC_URL) -vv

# Start a mainnet fork on port 8545 (12-second block time)
fork:
	anvil --fork-url $(RPC_URL) --block-time 12 --port 8545

deploy-fork:
	forge script script/DeployMorphoLiquidator.s.sol \
		--rpc-url http://localhost:8545 \
		--private-key 0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80 \
		--broadcast -vvv

deploy-sepolia:
	forge script script/DeployMorphoLiquidator.s.sol \
		--rpc-url $(SEPOLIA_RPC_URL) \
		--private-key $(PRIVATE_KEY) \
		--broadcast \
		--verify \
		--etherscan-api-key $(ETHERSCAN_API_KEY) \
		-vvv

deploy-mainnet:
	@echo "Deploying to MAINNET — confirm? [y/N]" && read ans && [ "$${ans}" = "y" ]
	forge script script/DeployMorphoLiquidator.s.sol \
		--rpc-url $(RPC_URL) \
		--private-key $(PRIVATE_KEY) \
		--broadcast \
		--verify \
		--etherscan-api-key $(ETHERSCAN_API_KEY) \
		-vvv

# ── Bot ───────────────────────────────────────────────────────────────────────

bot:
	python3 scripts/liq_bot.py

# Detect-only (no LIQUIDATOR_ADDRESS set → will log candidates but not execute)
bot-dry:
	LIQUIDATOR_ADDRESS="" python3 scripts/liq_bot.py

bot-fork:
	RPC_URL=http://localhost:8545 python3 scripts/liq_bot.py

# ── Misc ──────────────────────────────────────────────────────────────────────

clean:
	forge clean
	find . -name "__pycache__" -exec rm -rf {} + 2>/dev/null; true
	find . -name "*.pyc" -delete 2>/dev/null; true
