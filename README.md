# MUSHU Bot CLI for Solana

`bot.py` is a Python command-line tool for a Solana mainnet wallet. You can swap SOL, USDC, and MUSHU, send any of the three to another wallet, or permanently burn part of your MUSHU balance. Each command handles one transaction. You review the amount and press **y** or **Y** to submit. Any other key cancels.

## Disclaimer

This is not financial advise. I created this bot with the help of ChatGPT and tested it as thoroughly as possible, although this doesn't guarantee that it's foolproof; it's best to use it with small amounts. 

## Set up on Windows 11

1. Install Python 3.10 or newer. Download or clone the repository and open PowerShell in the folder containing `bot.py` and `requirements.txt`.
2. Create a virtual environment and install the dependencies. Using the environment's Python directly works even when PowerShell blocks activation scripts.

   ```powershell
   py -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   .\.venv\Scripts\python.exe bot.py --help
   ```

3. Create a file named `.env` beside `bot.py`. Start with the following settings and fill in your credentials **locally**.

   ```dotenv
   SOLANA_RPC_URL=https://api.mainnet-beta.solana.com
   SOLANA_PUBLIC_KEY=
   SOLANA_PRIVATE_KEY=
   JUPITER_API_KEY=
   ```

   | Variable | What to enter |
   | --- | --- |
   | `SOLANA_RPC_URL` | A Solana mainnet-beta RPC endpoint. Direct MUSHU/USDC quotes need transaction simulation with parsed inner instructions. |
   | `SOLANA_PUBLIC_KEY` | Your wallet address for previews. Optional when the private key is set. |
   | `SOLANA_PRIVATE_KEY` | A base58-encoded 64-byte Solana keypair for signing. If you set both wallet variables, they must identify the same wallet. |
   | `JUPITER_API_KEY` | Your Jupiter API key for SOL/USDC swaps, including the Raydium CLMM fallback. You can leave it blank for MUSHU swaps, transfers, and burns. |

**Try a preview.** With a funded wallet address configured, run the following command to preview spending 1 USDC on MUSHU. The bot shows the pool, expected output, and minimum received. Press **n** to finish the walkthrough. Direct pool simulation uses your wallet's actual balances, so it needs the input tokens and SOL for fees and any token-account creation, even for a preview.

```powershell
py bot.py buy MUSHU 1 USDC
```

## Set up in a Linux terminal

1. Open a Bash terminal in the repository folder containing `bot.py` and `requirements.txt`. Run `python3 --version` and check that it reports Python 3.10 or newer. On Ubuntu or Debian, if Python or the `venv` module is missing, install it with `sudo apt update` followed by `sudo apt install python3 python3-venv`.

2. Create and activate the virtual environment, install the dependencies, and check the CLI. The help command works before you configure a wallet.

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install -r requirements.txt
   python bot.py --help
   ```

3. Create or edit `.env` beside `bot.py`. These commands preserve any existing settings and restrict file access to your Linux user. Use your preferred text editor if `nano` is unavailable.

   ```bash
   touch .env
   chmod 600 .env
   nano .env
   ```

   Set `SOLANA_RPC_URL` and `SOLANA_PUBLIC_KEY` for a wallet preview. Use the variable names and values in the [configuration table above](#set-up-on-windows-11). Add `SOLANA_PRIVATE_KEY` locally when you want to sign transactions. Only SOL/USDC swaps require `JUPITER_API_KEY`. Keep `.env` out of Git.

4. With a funded wallet, preview spending 1 USDC on MUSHU. The simulation needs USDC for the swap and SOL for fees and any required token-account creation. Review the pool and quoted amounts, then press **n** to cancel.

   ```bash
   python bot.py buy MUSHU 1 USDC
   ```

In a new Bash session, return to the repository folder and run `source .venv/bin/activate` again. You can also run `./.venv/bin/python bot.py --help` directly. Type `deactivate` to leave an active virtual environment.

## Commands and examples

On Linux with the virtual environment active, run each example after `python bot.py`. On Windows, run it after `.\.venv\Scripts\python.exe bot.py` or `py bot.py`. Command names are lowercase. Token symbols are case-insensitive. For transfers, replace `WALLET_ADDRESS` with the recipient's actual Solana wallet address, without angle brackets.

### Buy and sell

**The position of the number matters.** In `buy MUSHU 1 USDC`, the number sets how much USDC to spend. In `buy 1 MUSHU USDC`, it sets how much MUSHU to receive. A percentage always applies to the asset you spend.

| Command arguments | What you are confirming |
| --- | --- |
| `buy MUSHU 1 USDC` | Spend exactly 1 USDC to buy MUSHU. |
| `buy MUSHU 25% USDC` | Spend 25% of the available USDC on MUSHU. |
| `buy 100 MUSHU USDC` | Receive exactly 100 MUSHU, up to the displayed maximum USDC cost. |
| `sell 100 MUSHU USDC` | Sell exactly 100 MUSHU for USDC. |
| `sell MUSHU 50% USDC` | Sell half the available MUSHU for USDC. |
| `sell MUSHU 1 USDC` | Sell enough MUSHU to receive exactly 1 USDC. |
| `buy 0.01 SOL USDC` | Receive exactly 0.01 SOL and pay in USDC. |
| `buy MUSHU 0.01 SOL` | Spend exactly 0.01 SOL on MUSHU through the Raydium pool. |

The same forms work in either direction for each listed pair. **Minimum received** is the output floor for a fixed input. **Maximum spent** is the input ceiling for a fixed output.

| Swap option | Example | Behavior |
| --- | --- | --- |
| `--slippage-bps` | `buy MUSHU 1 USDC --slippage-bps 25` | Sets the slippage tolerance. 25 basis points = 0.25%. Default 50, accepted range 1–1000. |
| `--raydium-clmm` | `buy 0.01 SOL USDC --raydium-clmm` | For SOL/USDC only. Skips the preferred pool and requests Raydium CLMM through Jupiter. |
| `--execute` | `buy MUSHU 1 USDC --execute` | Optional compatibility flag. The same confirmation prompt appears with or without it. |

### Transfer

| Command arguments | Result |
| --- | --- |
| `transfer MUSHU 100% WALLET_ADDRESS` | Send all MUSHU in your associated token account. The account stays open. |
| `transfer USDC 80% WALLET_ADDRESS` | Send 80% of your available USDC. |
| `transfer 1 USDC WALLET_ADDRESS` | Send exactly 1 USDC. |
| `transfer 0.01 SOL WALLET_ADDRESS` | Send 0.01 native SOL. |

Check the full recipient wallet and amount at the prompt. For MUSHU and USDC, the bot also displays the receiving token account. It creates that account if needed, with rent paid by the sender. For SOL, the bot reserves 0.01 SOL when calculating the spendable balance. For example, a wallet with 0.50 SOL has 0.49 SOL available to a `100%` transfer before the transaction fee.

### Burn MUSHU

```powershell
py bot.py burn MUSHU 10%
```

The bot displays the balance, the exact amount to burn, and the expected remainder. **A confirmed burn is permanent.** Percentages above zero through 100% are supported if they produce at least one token base unit. Even a 100% burn leaves the MUSHU token account open.

## Liquidity pools and Jupiter API usage

A pool is where a swap exchanges one asset for the other. A routing service can find that pool and prepare swap instructions. This distinction matters for SOL/USDC: the alternate pool belongs to Raydium, but the bot still obtains the route through Jupiter.

| Pair | Pool used | How the bot reaches it | Jupiter key? |
| --- | --- | --- | --- |
| MUSHU ↔ USDC | Meteora DAMM v2 · `DZkCLv8m1Q25z82dsbVWjAw2Aexz4WhgEWgQ9dsYNokZ` | Builds and simulates the swap directly through the configured Solana RPC. | No |
| MUSHU ↔ SOL | Raydium Standard · `HXH2Wp1NQ2iCo2RV5hQzmcirh7tvjsGWYKchY8ZjbbR7` | Raydium Transaction API. The quote must use this pool in a single hop. | No |
| SOL ↔ USDC, preferred | Meteora DLMM · `HTvjzsfX3yU6BUodCjZ5vZkUrAxMDTrBs3CJaq43ashR` | Jupiter is asked for a Meteora DLMM route. The bot checks the returned pool address. | Yes |
| SOL ↔ USDC, fallback | Raydium CLMM · pool selected per quote | Jupiter selects a single-hop pool. The bot checks its on-chain program owner and both mints, then displays its address. | Yes |

Transfers and burns use Solana instructions directly. They use no liquidity pool or Jupiter API key.

## Brief explanation of the code

The program lives in `bot.py`. First, it reads your command and works out which asset and amount you mean. For a swap, it requests a quote or simulates a direct pool swap. For a transfer or burn, it reads the wallet balance and calculates the amount locally. It shows you the details, waits for a keypress, and signs locally after approval. Once the RPC accepts the submission, the bot checks its signature and prints `Confirmed` when the network reports confirmation.

## Detailed explanation of the code

### 1. Parse the command and calculate the amount

`main()` uses `argparse` to dispatch `buy`, `sell`, `transfer`, and `burn`. For swaps, `parse_order()` creates an `Order` with the input asset, output asset, and whether the input or output quantity is fixed. `parse_quantity()` reads decimal text and validates percentages. `token_units()` converts quantities to integers using the mint precision: nine decimal places for SOL and six for MUSHU and USDC. Percentage calculations round down. A fixed amount that cannot be represented exactly is rejected.

### 2. Identify the wallet, network, and spendable balance

`load_wallet()` reads the local `.env`, respecting values already set in the process environment. It can derive the public address from the private key. `check_network()` compares the RPC genesis hash to mainnet-beta. For native SOL, `balance()` reads the lamport balance and applies the reserve. For SPL tokens, `associated()` derives the wallet's associated token account, and `balance()` checks its program, mint, wallet owner, and initialized state. The bot uses this account for token balances rather than summing separate accounts holding the same mint.

### 3. Quote and simulate the direct MUSHU/USDC swap

`routed_quote()` sends this pair to `direct_quote()`. The bot reads the exact pool, verifies its DAMM v2 owner and account layout, and extracts the mints and vaults. It builds an unsigned Meteora `swap2` probe and calls `simulateTransaction`. From the simulated SPL transfers between the wallet and the vaults, it measures the input spent and output received and verifies the fixed side of the order.

The bot then applies the requested slippage, builds a second message containing the minimum output or maximum input, and simulates it. This second message is the one retained for confirmation. The first probe is never submitted. If the RPC omits the required transfer details or the simulation fails, the command stops before signing.

### 4. Quote and build Raydium and Jupiter swaps

For MUSHU/SOL, `quote()` requests Raydium's `swap-base-in` or `swap-base-out` quote. `check_quote()` checks the pool, direction, fixed quantity, and slippage threshold. `ray_message()` combines the provider's setup, swap, and cleanup into one transaction, checking the payer and the swap's pool account.

For SOL/USDC, exact-input orders use Jupiter `GET /swap/v2/build`. Exact-output orders use `GET /swap/v1/quote` with `ExactOut`, then `POST /swap/v1/swap` to obtain the transaction. If the preferred route is unavailable, uses another pool, or contains multiple hops, `routed_quote()` can try Raydium CLMM. Authentication errors, balance failures, and submission errors do not trigger this pool fallback. `build_message()` checks that the Jupiter swap instruction references the approved pool.

### 5. Build transfers and burns

`transfer_asset()` builds a System Program transfer for SOL. For MUSHU and USDC it combines an idempotent recipient-account creation instruction with SPL `TransferChecked`, using the configured mint decimals. `burn_mushu()` creates a single `BurnChecked` instruction for the sender's MUSHU account. Percentage transfers and burns recheck the balance after approval. If the balance changed, rerun the command to review the new amount.

### 6. Confirm, sign, and track the result

`confirm_trade()` reads a single key from an interactive terminal. Only `y` or `Y` approves. `execute()` checks the fee payer and required signers, signs the message, prints the transaction signature, and sends the signed bytes with RPC preflight enabled. It polls for confirmed or finalized status for up to about 90 seconds. If the status is unknown, check the printed signature before retrying: a timeout can occur after the RPC has accepted the transaction.
