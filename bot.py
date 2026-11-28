"""Pool-restricted SOL / USDC / MUSHU spot trading CLI (Python 3.10+).

Install: py -m pip install solders==0.29.0 requests python-dotenv
MUSHU/USDC is quoted and simulated directly through the configured Solana RPC.
Create .env beside this file (or set process environment):
  SOLANA_RPC_URL=https://api.mainnet-beta.solana.com
  JUPITER_API_KEY=your-api-key
  SOLANA_PRIVATE_KEY=your-base58-64-byte-keypair
  # Optional for previews without a private key:
  SOLANA_PUBLIC_KEY=your-public-address

Examples: py bot.py buy MUSHU 0.01 SOL
          py bot.py sell 250 MUSHU SOL
          py bot.py burn MUSHU 10%
          py bot.py transfer USDC 80% RECIPIENT_WALLET
          py bot.py transfer 1 USDC RECIPIENT_WALLET
Review the quote and press y or Y to submit it. Any other key cancels.
The wallet's associated token accounts and native SOL fund swaps. For native
SOL input, 0.01 SOL is reserved for fees/rent. Keep .env private.
"""
import argparse
import base64
import struct
from dataclasses import dataclass, replace
from decimal import Decimal
import os
from pathlib import Path
import re
import sys
import time

import requests
from dotenv import load_dotenv
from solders.address_lookup_table_account import AddressLookupTableAccount
from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer as system_transfer
from solders.signature import Signature
from solders.transaction import VersionedTransaction

# Symbols in commands map to these mint addresses. The SOL mint identifies wrapped SOL in swap quotes.
MINT = {
    "SOL": "So11111111111111111111111111111111111111112",
    "USDC": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
    "MUSHU": "5Jr9hGmJgxBRjjF8XGcGgQzXUdsbpZNNMpigEv8Wpump",
}
DECIMALS = {"SOL": 9, "USDC": 6, "MUSHU": 6}
# A pair has the same preferred pool in both directions, so its key is an unordered set.
POOLS = {
    frozenset(("SOL", "USDC")): ("Meteora DLMM", "HTvjzsfX3yU6BUodCjZ5vZkUrAxMDTrBs3CJaq43ashR"),
    frozenset(("MUSHU", "USDC")): ("Meteora DAMM v2", "DZkCLv8m1Q25z82dsbVWjAw2Aexz4WhgEWgQ9dsYNokZ"),
    frozenset(("SOL", "MUSHU")): ("Raydium", "HXH2Wp1NQ2iCo2RV5hQzmcirh7tvjsGWYKchY8ZjbbR7"),
}
RAYDIUM_CLMM = "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK"
JUP = "https://api.jup.ag/swap"
RAY = "https://transaction-v1.raydium.io"
MAINNET = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"
TOKEN = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
ATA = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
U64 = 2**64 - 1
key = Pubkey.from_string


class TradeError(Exception):
    pass


@dataclass(frozen=True)
class Order:
    source: str
    dest: str
    exact_in: bool
    quantity: Decimal
    percentage: bool
    alternate_pool: str | None = None

    @property
    def pair(self):
        if self.alternate_pool:
            return "Raydium CLMM", self.alternate_pool
        return POOLS[frozenset((self.source, self.dest))]


def parse_quantity(number, percent):
    literal = number.removesuffix("%")
    if len(literal) > 45 or not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", literal, re.ASCII):
        raise TradeError("Use a positive decimal amount or balance percentage.")
    quantity = Decimal(literal)
    if quantity <= 0 or (percent and quantity > 100):
        raise TradeError("Amount must be positive. Percentages must be at most 100.")
    return quantity


def parse_order(side, first, second, last):
    first, second, last = (s.upper() for s in (first, second, last))
    token_first = first in MINT
    token, number = (first, second) if token_first else (second, first)
    if frozenset((token, last)) not in POOLS:
        raise TradeError("Choose two different tokens from SOL, USDC and MUSHU.")
    percent = number.endswith("%")
    if percent and not token_first:
        raise TradeError("Use TOKEN PERCENT% TOKEN for balance percentages.")
    quantity = parse_quantity(number, percent)
    # The source is the asset spent. For example, "buy MUSHU 1 USDC" fixes the input at 1 USDC,
    # whereas "buy 1 MUSHU USDC" fixes the output at 1 MUSHU. A percentage always fixes the input.
    src, dst = (last, token) if side == "buy" else (token, last)
    return Order(src, dst, percent or (token_first == (side == "buy")), quantity, percent)


def token_units(quantity, percent, symbol, available=None):
    # Convert decimal text to a ratio so all subsequent calculations use integer base units.
    # A percentage rounds down; a fixed quantity must be exactly representable by the mint.
    numerator, denominator = quantity.as_integer_ratio()
    if percent:
        value = available * numerator // (100 * denominator)
    else:
        value, remainder = divmod(numerator * 10**DECIMALS[symbol], denominator)
        if remainder:
            raise TradeError(f"Too many decimal places for {symbol}.")
    if not 0 < value <= U64:
        raise TradeError("Amount is outside the positive token base-unit range.")
    return value


def raw_amount(order, available=None):
    symbol = order.source if order.exact_in else order.dest
    return token_units(order.quantity, order.percentage, symbol, available)


def env(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise TradeError(f"Set {name} in the environment or .env.")
    return value


class PoolRouteUnavailable(TradeError):
    pass


class NoJupiterRoute(PoolRouteUnavailable):
    pass


def fetch(method, url, **kwargs):
    try:
        resp = requests.request(method, url, timeout=(6, 20), allow_redirects=False, **kwargs)
        if resp.status_code != 200:
            # Never include the RPC URL, which may contain credentials.
            if url.startswith(JUP + "/") and resp.status_code == 400:
                error = resp.json()
                if error.get("error") == "No routes found" or error.get("errorCode") in (
                        "COULD_NOT_FIND_ANY_ROUTE", "NO_ROUTES_FOUND"):
                    raise NoJupiterRoute("Jupiter returned no routes.")
            detail = ""
            if url.startswith((JUP + "/", RAY + "/")):
                detail = ": " + resp.text[:240]
            raise TradeError(f"HTTP {resp.status_code}{detail}")
        return resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise TradeError(f"Network or response error ({type(exc).__name__}).") from None


def rpc(method, *params):
    result = fetch("POST", env("SOLANA_RPC_URL"), json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)})
    if "error" in result:
        raise TradeError(f"{method} rejected: {result['error'].get('code')} {result['error'].get('message', '')[:180]}")
    return result["result"]


def associated(owner, symbol):
    # The wallet, token program and mint determine the associated token account (ATA) address.
    seeds = [bytes(owner), bytes(key(TOKEN)), bytes(key(MINT[symbol]))]
    return str(Pubkey.find_program_address(seeds, key(ATA))[0])


def balance(owner, symbol):
    config = {"commitment": "confirmed"}
    if symbol == "SOL":
        # Leave 10 million lamports (0.01 SOL) available for transaction fees and account rent.
        return max(0, int(rpc("getBalance", str(owner), config)["value"]) - 10_000_000)
    info = rpc("getAccountInfo", associated(owner, symbol), dict(config, encoding="jsonParsed"))["value"]
    if info is None:
        return 0
    account = info["data"]["parsed"]["info"]
    if (info["owner"], account["mint"], account["owner"], account["state"]) != (
            TOKEN, MINT[symbol], str(owner), "initialized"):
        raise TradeError(f"Unexpected or frozen {symbol} associated token account.")
    return int(account["tokenAmount"]["amount"])


def check_quote(order, amount, slip, q):
    label, pool = order.pair
    ray = label == "Raydium"
    path = q["routePlan"]
    if len(path) != 1:
        raise PoolRouteUnavailable(f"Expected a single hop through {pool}. Provider returned {len(path)} hops.")
    hop = path[0] if ray else path[0]["swapInfo"]
    if hop["poolId" if ray else "ammKey"] != pool:
        raise PoolRouteUnavailable(f"Provider selected a different pool. Required {pool}.")
    pair = MINT[order.source], MINT[order.dest]
    for item in (q, hop):
        if (item["inputMint"], item["outputMint"]) != pair:
            raise TradeError("Quote mint direction differs from the command.")
    mode = ("BaseIn" if order.exact_in else "BaseOut") if ray else ("ExactIn" if order.exact_in else "ExactOut")
    if q["swapType" if ray else "swapMode"] != mode or int(q["slippageBps"]) != slip:
        raise TradeError("Provider changed the swap mode or slippage.")
    cost = int(q["inputAmount" if ray else "inAmount"])
    proceeds = int(q["outputAmount" if ray else "outAmount"])
    # Slippage bounds the variable side of the trade: minimum received for exact input,
    # maximum spent for exact output. All three amounts here are in token base units.
    limit = int(q["otherAmountThreshold"])
    if (cost if order.exact_in else proceeds) != amount or not all(0 < x <= U64 for x in (cost, proceeds, limit)):
        raise TradeError("Provider returned invalid amounts.")
    if order.exact_in:
        valid = proceeds * (10000-slip) // 10000 <= limit <= proceeds
    else:
        valid = cost <= limit <= (cost * (10000+slip) + 9999) // 10000
    if not valid:
        raise TradeError("Provider returned an inconsistent slippage threshold.")
    return cost, proceeds, limit


def ray_envelope(response):
    if response.get("success") is not True:
        raise TradeError("Raydium: " + str(response.get("msg", "request rejected")))
    return response["data"]


DAMM_PROGRAM = "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG"
DAMM_PAIR = frozenset(("MUSHU", "USDC"))

def simulate_direct(message, trace=False):
    # A placeholder signature permits read-only simulation for a public wallet.
    tx = VersionedTransaction.populate(message, [Signature.default()])
    result = rpc("simulateTransaction", base64.b64encode(bytes(tx)).decode(), {
        "encoding": "base64", "sigVerify": False, "innerInstructions": trace,
        "commitment": "confirmed"})["value"]
    if result["err"] is not None:
        logs = "\n".join(result.get("logs") or [])
        raise TradeError(f"Meteora simulation failed: {result['err']}\n{logs}")
    return result


def direct_quote(order, amount, slip, owner):
    if owner is None:
        raise TradeError("Set SOLANA_PUBLIC_KEY or SOLANA_PRIVATE_KEY for direct pool simulation.")
    check_network()
    pool = key(order.pair[1])
    program = key(DAMM_PROGRAM)
    account = rpc("getAccountInfo", str(pool), {"encoding": "base64", "commitment": "confirmed"})["value"]
    if not account or account["owner"] != DAMM_PROGRAM:
        raise TradeError("Expected a Meteora DAMM v2 pool account.")
    raw = base64.b64decode(account["data"][0], validate=True)
    if len(raw) < 296 or raw[:8] != bytes.fromhex("f19a6d0411b16dbc"):
        raise TradeError("Unexpected DAMM v2 Pool layout.")
    # The pool's serialized state stores its two mints followed by their vaults.
    mint_a, mint_b, vault_a, vault_b = [Pubkey.from_bytes(raw[i:i+32]) for i in (168, 200, 232, 264)]
    inp, out = key(MINT[order.source]), key(MINT[order.dest])
    if {inp, out} != {mint_a, mint_b}:
        raise TradeError("Pool mints differ from the requested pair.")
    source = key(associated(owner, order.source))
    dest = key(associated(owner, order.dest))
    authority = key("HLnpSz9h2S4hiLQ43rnSD9XkcUThA7B8hQMKmDaiTLcC")
    event = Pubkey.find_program_address([b"__event_authority"], program)[0]

    def ro(address):
        return AccountMeta(address, False, False)

    def rw(address):
        return AccountMeta(address, False, True)

    token = key(TOKEN)
    create_dest = Instruction(key(ATA), bytes([1]), [AccountMeta(owner, True, True), rw(dest),
                              ro(owner), ro(out), ro(Pubkey.default()), ro(token)])
    accounts = [ro(authority), rw(pool), rw(source), rw(dest), rw(vault_a), rw(vault_b),
                ro(mint_a), ro(mint_b), AccountMeta(owner, True, False), ro(token), ro(token),
                ro(program), ro(event), ro(program), ro(key("Sysvar1nstructions1111111111111111111111111"))]

    def message(bound):
        # ExactIn (0) protects the minimum received; ExactOut (2) caps the amount spent.
        data = bytes.fromhex("414b3f4ceb5b5b88") + struct.pack("<QQB", amount, bound, 0 if order.exact_in else 2)
        swap = Instruction(program, data, accounts)
        block = rpc("getLatestBlockhash", {"commitment": "confirmed"})["value"]["blockhash"]
        return MessageV0.try_compile(owner, [set_compute_unit_limit(400_000), create_dest, swap],
                                     [], Hash.from_string(block))

    # Only the protected message below can reach signing. Measure the variable leg
    # using SPL transfers performed by the simulated swap instruction (index 2).
    probe = simulate_direct(message(1 if order.exact_in else U64), trace=True)
    in_vault, out_vault = (vault_a, vault_b) if inp == mint_a else (vault_b, vault_a)
    transfers = {}
    for group in probe.get("innerInstructions") or []:
        if group["index"] != 2:
            continue
        for ix in group["instructions"]:
            parsed = ix.get("parsed", {})
            if ix.get("programId") != TOKEN or parsed.get("type") not in ("transfer", "transferChecked"):
                continue
            info = parsed["info"]
            units = int(info["amount"] if parsed["type"] == "transfer" else info["tokenAmount"]["amount"])
            leg = (info["source"], info["destination"])
            transfers[leg] = transfers.get(leg, 0) + units
    cost = transfers.get((str(source), str(in_vault)), 0)
    proceeds = transfers.get((str(out_vault), str(dest)), 0)
    if not (0 < cost <= U64 and 0 < proceeds <= U64) or (cost if order.exact_in else proceeds) != amount:
        raise TradeError("Simulation did not report the expected wallet-to-vault and vault-to-wallet transfers.")
    limit = (max(1, proceeds * (10000-slip) // 10000) if order.exact_in
             else min(U64, (cost * (10000+slip) + 9999) // 10000))
    final = message(limit)
    simulate_direct(final)
    return order, final, (cost, proceeds, limit)


def quote(order, amount, slip, owner, *, dex=None):
    label, _ = order.pair
    p = dict(inputMint=MINT[order.source], outputMint=MINT[order.dest], amount=str(amount), slippageBps=slip)
    if label == "Raydium":
        endpoint = "swap-base-in" if order.exact_in else "swap-base-out"
        result = fetch("GET", f"{RAY}/compute/{endpoint}", params=dict(p, txVersion="LEGACY"))
        return ray_envelope(result), result
    headers = {"x-api-key": env("JUPITER_API_KEY")}
    # The DEX filter narrows the search. check_quote separately verifies the actual pool in the response.
    p["dexes"] = dex or label
    if order.exact_in:
        result = fetch("GET", JUP + "/v2/build", headers=headers, params=dict(p, taker=str(owner)))
    else:
        result = fetch("GET", JUP + "/v1/quote", headers=headers,
                       params=dict(p, swapMode="ExactOut", onlyDirectRoutes="true", asLegacyTransaction="true"))
    return result, result


def routed_quote(order, amount, slip, owner, force_clmm):
    if frozenset((order.source, order.dest)) == DAMM_PAIR:
        print(f"Direct Meteora DAMM v2 pool {order.pair[1]}. Simulating swap...", flush=True)
        return direct_quote(order, amount, slip, owner)
    # Try the preferred pool first. For SOL/USDC, an unavailable pool route triggers the CLMM fallback.
    if not force_clmm:
        try:
            q, payload = quote(order, amount, slip, owner)
            return order, payload, check_quote(order, amount, slip, q)
        except PoolRouteUnavailable as exc:
            if {order.source, order.dest} != {"SOL", "USDC"}:
                raise
            print(f"{exc} Trying Raydium CLMM for SOL/USDC.")

    q, payload = quote(order, amount, slip, owner, dex="Raydium CLMM")
    route = q["routePlan"]
    if len(route) != 1:
        raise TradeError("Expected one direct Raydium CLMM hop.")
    hop = route[0]["swapInfo"]
    if hop["label"] != "Raydium CLMM":
        raise TradeError("Unexpected DEX in the alternate quote.")
    # Raydium PoolState begins with discriminator, bump, config and owner,
    # followed by the two 32-byte token mint addresses at offsets 73 and 105.
    account = rpc("getAccountInfo", hop["ammKey"], {
        "encoding": "base64", "commitment": "confirmed", "dataSlice": {"offset": 73, "length": 64}
    })["value"]
    if not account or account["owner"] != RAYDIUM_CLMM:
        raise TradeError("Alternate pool is not owned by the Raydium CLMM program.")
    mints = base64.b64decode(account["data"][0], validate=True)
    if len(mints) != 64 or {mints[:32], mints[32:]} != {bytes(key(MINT["SOL"])), bytes(key(MINT["USDC"]))}:
        raise TradeError("Alternate pool mint addresses do not match SOL/USDC.")
    selected = replace(order, alternate_pool=hop["ammKey"])
    return selected, payload, check_quote(selected, amount, slip, q)


def api_ix(obj):
    accounts = [AccountMeta(key(a["pubkey"]), a["isSigner"], a["isWritable"]) for a in obj["accounts"]]
    return Instruction(key(obj["programId"]), base64.b64decode(obj["data"], validate=True), accounts)


def ray_message(rows, owner, pool):
    """Combine Raydium's legacy setup, swap and cleanup into one atomic message."""
    budget = "ComputeBudget111111111111111111111111111111"
    amm = "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8"
    router = "routeUGWgWzqBWFcrCfv8tritsqukccJPu3q5GPP3xS"
    setup_programs = {ATA, TOKEN, "11111111111111111111111111111111"}
    instructions = [set_compute_unit_limit(600_000), set_compute_unit_price(1000)]
    swaps = 0
    blockhash = None
    for row in rows:
        msg = VersionedTransaction.from_bytes(base64.b64decode(row["transaction"], validate=True)).message
        if getattr(msg, "address_table_lookups", []) or msg.header.num_required_signatures != 1 or msg.account_keys[0] != owner:
            raise TradeError("Unexpected Raydium signer or lookup table.")
        blockhash = msg.recent_blockhash
        writable_end = len(msg.account_keys) - msg.header.num_readonly_unsigned_accounts
        for ix in msg.instructions:
            program = msg.account_keys[ix.program_id_index]
            if str(program) == budget:
                continue
            metas = [AccountMeta(msg.account_keys[i], i == 0, i < writable_end) for i in ix.accounts]
            if str(program) in (amm, router):
                if not any(a.pubkey == key(pool) and a.is_writable for a in metas):
                    raise TradeError("Raydium swap instruction is missing the required writable pool.")
                swaps += 1
            elif str(program) not in setup_programs:
                raise TradeError(f"Unexpected Raydium instruction program {program}.")
            instructions.append(Instruction(program, bytes(ix.data), metas))
    if swaps != 1:
        raise TradeError("Expected exactly one Raydium swap instruction.")
    return MessageV0.try_compile(owner, instructions, [], blockhash)


def build_message(order, payload, owner):
    if isinstance(payload, MessageV0):
        # The direct-pool path already simulated this exact slippage-protected message.
        return payload
    label, pool = order.pair
    if label == "Raydium":
        endpoint = "swap-base-in" if order.exact_in else "swap-base-out"
        args = dict(wallet=str(owner), swapResponse=payload, txVersion="LEGACY",
                    computeUnitPriceMicroLamports="1000", wrapSol=order.source == "SOL",
                    unwrapSol=order.dest == "SOL")
        if order.source != "SOL":
            args["inputAccount"] = associated(owner, order.source)
        data = ray_envelope(fetch("POST", f"{RAY}/transaction/{endpoint}", json=args))
        rows = data if isinstance(data, list) else [data]
        return ray_message(rows, owner, pool)
    elif not order.exact_in:
        data = fetch("POST", JUP + "/v1/swap", headers={"x-api-key": env("JUPITER_API_KEY")},
                     json=dict(userPublicKey=str(owner), quoteResponse=payload, asLegacyTransaction=True,
                               wrapAndUnwrapSol=True, dynamicComputeUnitLimit=True))
        wire = data["swapTransaction"]
    else:
        swap = api_ix(payload["swapInstruction"])
        if swap.program_id != key("JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4") or not any(
                a.pubkey == key(pool) and a.is_writable for a in swap.accounts):
            raise TradeError("Jupiter swap instruction does not reference the required writable pool.")
        instructions = [api_ix(x) for x in payload["computeBudgetInstructions"]]
        if not any(bytes(x.data)[:1] == b"\x02" for x in instructions):
            instructions.insert(0, set_compute_unit_limit(1_400_000))
        instructions.extend(api_ix(x) for x in payload["setupInstructions"])
        instructions.append(swap)
        if payload.get("cleanupInstruction"):
            instructions.append(api_ix(payload["cleanupInstruction"]))
        instructions.extend(api_ix(x) for x in payload.get("otherInstructions", []))
        # Lookup tables let the versioned message refer to pool accounts by index, reducing transaction size.
        tables = [AddressLookupTableAccount(key(k), [key(s) for s in v])
                  for k, v in (payload.get("addressesByLookupTableAddress") or {}).items()]
        blockhash = Hash.from_bytes(bytes(payload["blockhashWithMetadata"]["blockhash"]))
        return MessageV0.try_compile(owner, instructions, tables, blockhash)
    msg = VersionedTransaction.from_bytes(base64.b64decode(wire, validate=True)).message
    if getattr(msg, "address_table_lookups", []):
        raise TradeError("Expected an inline pool account in the requested legacy transaction.")
    jupiter_program = key("JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4")
    if not any(msg.account_keys[ix.program_id_index] == jupiter_program and
               key(pool) in (msg.account_keys[i] for i in ix.accounts) for ix in msg.instructions):
        raise TradeError("Built transaction is missing the approved pool.")
    return msg


def execute(message, signer):
    if message.header.num_required_signatures != 1 or message.account_keys[0] != signer.pubkey():
        raise TradeError("Unexpected fee payer or required signers.")
    tx = VersionedTransaction(message, [signer])
    raw = bytes(tx)
    if len(raw) > 1232:
        raise TradeError("Transaction exceeds the Solana packet limit.")
    encoded = base64.b64encode(raw).decode()
    signature = str(tx.signatures[0])
    print(f"Submitting {signature}", flush=True)
    # On transport failure the RPC might already have accepted the transaction.
    # Report the precomputed signature; never rebuild/re-sign on ambiguous delivery.
    returned = rpc("sendTransaction", encoded, dict(encoding="base64", skipPreflight=False,
                   preflightCommitment="confirmed", maxRetries=3))
    if returned != signature:
        raise TradeError(f"RPC signature mismatch. Check {signature} before another trade.")
    # Submission returns a signature. Poll that signature for an on-chain result before reporting success.
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        status = rpc("getSignatureStatuses", [signature], {"searchTransactionHistory": True})["value"][0]
        if status:
            if status["err"] is not None:
                raise TradeError(f"On-chain failure: {status['err']}")
            if status.get("confirmationStatus") in ("confirmed", "finalized"):
                print(f"Confirmed {signature}")
                return
        time.sleep(2)
    raise TradeError(f"Confirmation pending or unknown. Check {signature} before retrying.")


def display(value, symbol):
    return f"{Decimal(value).scaleb(-DECIMALS[symbol]):f} {symbol}"


def confirm_trade(prompt="Execute this quoted trade?"):
    print(f"{prompt} [y/n] ", end="", flush=True)
    answer = ""
    try:
        # Read a single key from the interactive terminal. Redirected input cannot approve a transaction.
        if sys.stdin.isatty():
            if os.name == "nt":
                import msvcrt
                answer = msvcrt.getwch()
            else:
                import termios
                import tty
                fd = sys.stdin.fileno()
                settings = termios.tcgetattr(fd)
                try:
                    tty.setcbreak(fd, termios.TCSANOW)
                    answer = sys.stdin.read(1)
                finally:
                    termios.tcsetattr(fd, termios.TCSADRAIN, settings)
    except (EOFError, KeyboardInterrupt, OSError):
        pass
    print(answer if answer.lower() in ("y", "n") else "")
    return answer.lower() == "y"


def check_network():
    genesis = rpc("getGenesisHash")
    if genesis != MAINNET:
        raise TradeError(f"SOLANA_RPC_URL returned genesis hash {genesis!r}. "
                         f"These pools require mainnet-beta ({MAINNET}).")


def load_wallet():
    # Existing environment variables take precedence over values in the .env beside this script.
    load_dotenv(Path(__file__).with_name(".env"), override=False)
    signer = None
    if os.getenv("SOLANA_PRIVATE_KEY"):
        try:
            signer = Keypair.from_base58_string(env("SOLANA_PRIVATE_KEY"))
        except ValueError:
            raise TradeError("SOLANA_PRIVATE_KEY must encode a 64-byte Solana keypair in base58.") from None
    owner = signer.pubkey() if signer else None
    if os.getenv("SOLANA_PUBLIC_KEY"):
        public = key(env("SOLANA_PUBLIC_KEY"))
        if owner and owner != public:
            raise TradeError("Public and private keys identify different wallets.")
        owner = public
    return owner, signer


def burn_mushu(percent):
    owner, signer = load_wallet()
    if owner is None:
        raise TradeError("Set SOLANA_PUBLIC_KEY or SOLANA_PRIVATE_KEY to view the burn amount.")
    check_network()
    available = balance(owner, "MUSHU")
    numerator, denominator = percent.as_integer_ratio()
    amount = available * numerator // (100 * denominator)
    if not 0 < amount <= U64:
        raise TradeError("Burn amount is zero or outside the token base-unit range.")
    source = key(associated(owner, "MUSHU"))
    print(f"MUSHU token account: {source}")
    print(f"Available: {display(available, 'MUSHU')}")
    print(f"Permanent burn ({percent}%): {display(amount, 'MUSHU')}")
    print(f"Remaining after burn: {display(available - amount, 'MUSHU')}")
    if not confirm_trade("Confirm this permanent MUSHU burn?"):
        print("Burn cancelled.")
        return
    if signer is None:
        raise TradeError("Set SOLANA_PRIVATE_KEY locally to execute the burn.")
    # The percentage was calculated before confirmation. Ask for a new preview if the balance changed.
    if balance(owner, "MUSHU") != available:
        raise TradeError("MUSHU balance changed. Run the command again to confirm the new amount.")
    # SPL Token BurnChecked: opcode 15, little-endian u64 amount, mint decimals.
    ix = Instruction(key(TOKEN), struct.pack("<BQB", 15, amount, DECIMALS["MUSHU"]), [
        AccountMeta(source, False, True), AccountMeta(key(MINT["MUSHU"]), False, True),
        AccountMeta(owner, True, False),
    ])
    block = rpc("getLatestBlockhash", {"commitment": "confirmed"})["value"]["blockhash"]
    # The message contains only BurnChecked, so even a 100% burn leaves the token account open.
    execute(MessageV0.try_compile(owner, [ix], [], Hash.from_string(block)), signer)


def transfer_asset(first, second, address):
    # Commands accept either "USDC 80%" or "1 USDC" before the recipient.
    symbol, number = (first.upper(), second) if first.upper() in MINT else (second.upper(), first)
    if symbol not in MINT:
        raise TradeError("Transfer asset must be SOL, USDC or MUSHU.")
    percent = number.endswith("%")
    quantity = parse_quantity(number, percent)
    try:
        recipient = key(address)
    except ValueError:
        raise TradeError("Enter the recipient wallet's base58 address without angle brackets.") from None
    owner, signer = load_wallet()
    if owner is None:
        raise TradeError("Set SOLANA_PUBLIC_KEY or SOLANA_PRIVATE_KEY to preview the transfer.")
    if recipient in (owner, Pubkey.default()):
        raise TradeError("Enter another wallet's address.")
    check_network()
    info = rpc("getAccountInfo", address, {"encoding": "base64", "commitment": "confirmed",
                                          "dataSlice": {"offset": 0, "length": 0}})["value"]
    if info and (info["executable"] or info["owner"] in
                 (TOKEN, "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")):
        raise TradeError("Enter the recipient wallet address, not a program, mint or token account.")

    available = balance(owner, symbol)
    amount = token_units(quantity, percent, symbol, available)
    if amount > available:
        raise TradeError(f"Insufficient spendable {symbol}. Available: {display(available, symbol)}.")
    if symbol == "SOL":
        instructions = [system_transfer(TransferParams(from_pubkey=owner, to_pubkey=recipient,
                                                        lamports=amount))]
    else:
        mint, token = key(MINT[symbol]), key(TOKEN)
        source, dest = (key(associated(wallet, symbol)) for wallet in (owner, recipient))
        # Idempotent ATA creation and TransferChecked run atomically. The sender
        # pays account rent only when the recipient's token account needs creation.
        create_dest = Instruction(key(ATA), bytes([1]), [
            AccountMeta(owner, True, True), AccountMeta(dest, False, True),
            AccountMeta(recipient, False, False), AccountMeta(mint, False, False),
            AccountMeta(Pubkey.default(), False, False), AccountMeta(token, False, False)])
        checked = Instruction(token, struct.pack("<BQB", 12, amount, DECIMALS[symbol]), [
            AccountMeta(source, False, True), AccountMeta(mint, False, False),
            AccountMeta(dest, False, True), AccountMeta(owner, True, False)])
        instructions = [create_dest, checked]

    print(f"From wallet: {owner}\nRecipient wallet: {recipient}")
    print(f"Transfer: {display(amount, symbol)}" + (f" ({quantity}% of spendable balance)" if percent else ""))
    if symbol == "SOL":
        print("Spendable SOL excludes the bot's 0.01 SOL fee reserve.")
    else:
        print(f"Recipient {symbol} token account: {dest}. Sender pays rent if creation is needed.")
    if not confirm_trade("Send this transfer?"):
        print("Transfer cancelled.")
        return
    if signer is None:
        raise TradeError("Set SOLANA_PRIVATE_KEY locally to send the transfer.")
    if percent and balance(owner, symbol) != available:
        raise TradeError("Balance changed. Run the command again to confirm the new amount.")
    block = rpc("getLatestBlockhash", {"commitment": "confirmed"})["value"]["blockhash"]
    execute(MessageV0.try_compile(owner, instructions, [], Hash.from_string(block)), signer)


def main(argv=None):
    p = argparse.ArgumentParser(description="Swap, transfer SOL/USDC/MUSHU, or burn MUSHU.")
    p.add_argument("side", choices=["buy", "sell", "burn", "transfer"])
    p.add_argument("first", help="token symbol or quantity")
    p.add_argument("second", help="quantity, percentage, or token symbol")
    p.add_argument("last", nargs="?", help="counter-token symbol for swaps or recipient wallet for transfers")
    p.add_argument("--execute", action="store_true", help="compatibility flag; confirmation is still required")
    p.add_argument("--slippage-bps", type=int, default=50, help="1 to 1000 (default 50 = 0.5%%)")
    p.add_argument("--raydium-clmm", action="store_true",
                   help="go directly to Raydium CLMM for SOL/USDC, skipping the preferred pool")
    args = p.parse_args(argv)
    if args.side == "transfer":
        if not args.last or args.raydium_clmm:
            p.error("Usage: transfer TOKEN PERCENT% WALLET or transfer AMOUNT TOKEN WALLET")
        transfer_asset(args.first, args.second, args.last)
        return
    if args.side == "burn":
        if args.first.upper() != "MUSHU" or not args.second.endswith("%") or args.last is not None:
            p.error("Burn syntax: burn MUSHU PERCENT%")
        if args.raydium_clmm:
            p.error("--raydium-clmm applies only to swaps.")
        burn_mushu(parse_quantity(args.second, True))
        return
    if args.last is None:
        p.error("Buy and sell commands require a counter-token symbol.")
    order = parse_order(args.side, args.first, args.second, args.last)
    if args.raydium_clmm and {order.source, order.dest} != {"SOL", "USDC"}:
        p.error("--raydium-clmm requires a SOL/USDC order.")
    if not 1 <= args.slippage_bps <= 1000:
        raise TradeError("Slippage must be between 1 and 1000 basis points.")
    owner, signer = load_wallet()
    if owner is None and (order.percentage or (order.exact_in and order.pair[0] != "Raydium")):
        raise TradeError("Set SOLANA_PUBLIC_KEY for a preview or SOLANA_PRIVATE_KEY for execution.")
    available = None
    if order.percentage:
        check_network()
        available = balance(owner, order.source)
    amount = raw_amount(order, available)
    # Keep the selected pool and its quote payload together until the user reviews the amounts.
    order, payload, (cost, proceeds, limit) = routed_quote(
        order, amount, args.slippage_bps, owner, args.raydium_clmm)
    print(f"{order.pair[0]} | pool {order.pair[1]}")
    print(f"Quoted {display(cost, order.source)} -> {display(proceeds, order.dest)}")
    if order.exact_in:
        print("Minimum received:", display(limit, order.dest))
    else:
        print("Maximum spent:", display(limit, order.source))
    if not confirm_trade():
        print("Trade cancelled.")
        return
    if signer is None:
        raise TradeError("Set SOLANA_PRIVATE_KEY locally to execute trades.")
    if not order.percentage:
        check_network()
    if balance(owner, order.source) < (cost if order.exact_in else limit):
        raise TradeError("Insufficient spendable balance for the quoted trade.")
    # Build from the reviewed payload so confirmation applies to the same swap and slippage limit.
    execute(build_message(order, payload, owner), signer)


if __name__ == "__main__":
    try:
        main()
    except (TradeError, ValueError, KeyError, TypeError, IndexError) as error:
        sys.exit(f"Trade stopped: {error}")
