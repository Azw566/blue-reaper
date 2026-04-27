-include .env
export

.PHONY: build test test-fork fork deploy-fork deploy-sepolia deploy-mainnet deploy-base deploy-arb bot bot-dry bot-fork bot-base bot-arb clean

# ── Foundry ──────────────────────────────────────────────────────────────────

build:
	forge build

test:
	python3 -m pytest tests/ -v

test-fork:
	forge test --fork-url $(RPC_URL) -vv

# Start a mainnet fork on port 8545 (12-second block time)
fork:
	anvil --fork-url $(RPC_URL) --block-time 12 --port 8545 2>&1 | grep --line-buffered -E "Block|Listening|Error|revert"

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

deploy-base:
	@echo "Deploying to BASE — confirm? [y/N]" && read ans && [ "$${ans}" = "y" ]
	forge script script/DeployMorphoLiquidator.s.sol \
		--rpc-url $(BASE_RPC_URL) \
		--private-key $(PRIVATE_KEY) \
		--broadcast \
		--verify \
		--etherscan-api-key $(BASESCAN_API_KEY) \
		-vvv

deploy-arb:
	@echo "Deploying to ARBITRUM — confirm? [y/N]" && read ans && [ "$${ans}" = "y" ]
	forge script script/DeployMorphoLiquidator.s.sol \
		--rpc-url $(ARB_RPC_URL) \
		--private-key $(PRIVATE_KEY) \
		--broadcast \
		--verify \
		--etherscan-api-key $(ARBISCAN_API_KEY) \
		-vvv

# ── Bot ───────────────────────────────────────────────────────────────────────

bot:
	python3 scripts/liq_bot.py

# Detect-only (no LIQUIDATOR_ADDRESS set → will log candidates but not execute)
bot-dry:
	LIQUIDATOR_ADDRESS="" python3 scripts/liq_bot.py

bot-fork:
	python3 -c "import json,sys; from web3 import Web3; w3=Web3(Web3.HTTPProvider('http://localhost:8545')); json.dump({'last_block':w3.eth.block_number,'borrowers':{}},open('data/indexer_snapshot.json','w')); print(f'Snapshot reset to block {w3.eth.block_number}')"
	RPC_URL=http://localhost:8545 LOGS_RPC=http://localhost:8545 USE_FLASHBOTS=0 python3 scripts/liq_bot.py

bot-base:
	CHAIN_ID=8453 RPC_URL=$(BASE_RPC_URL) LIQUIDATOR_ADDRESS=$(BASE_LIQUIDATOR_ADDRESS) \
		USE_FLASHBOTS=0 python3 scripts/liq_bot.py

bot-arb:
	CHAIN_ID=42161 RPC_URL=$(ARB_RPC_URL) LIQUIDATOR_ADDRESS=$(ARB_LIQUIDATOR_ADDRESS) \
		USE_FLASHBOTS=0 python3 scripts/liq_bot.py

# ── Misc ──────────────────────────────────────────────────────────────────────

clean:
	forge clean
	find . -name "__pycache__" -exec rm -rf {} + 2>/dev/null; true
	find . -name "*.pyc" -delete 2>/dev/null; true
