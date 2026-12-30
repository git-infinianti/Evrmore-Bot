# Evrmore Bot

A Discord bot for the [Evrmore](https://evrmore.com) blockchain. It runs a custodial wallet inside your Discord server, letting members deposit, withdraw, tip, trade, and mint NFTs with $EVR and Evrmore assets — all through slash commands.

---

## Features

- Companion to [DeFi Tome](https://github.com/git-infinianti/DeFi-Tome): see your account, swaps, and markets, and top up your wallet
- Custodial $EVR and asset wallets per Discord user
- Deposit addresses with QR codes
- $EVR and asset withdrawals to external addresses
- User-to-user tips and asset transfers
- Server-wide rain and shower (airdrop to all online members)
- On-chain asset search and detail viewer with IPFS image rendering
- `SHOP#` NFT minting at 5 $EVR
- Message signing and signature verification
- Buy order placement and tracking (SQLite)
- Live $EVR price via CoinGecko
- Transaction history viewer
- Admin commands: house wallet balance, bot invite link
- Channel-locked command routing
- Full file-based logging

---

## Requirements

- Python 3.10+
- A running **Evrmore full node** with RPC enabled
- A **Discord bot token** (from the [Discord Developer Portal](https://discord.com/developers/applications))
- Linux (Ubuntu/Debian, Arch, or SteamOS via distrobox)

### Evrmore Node RPC Configuration

In your `evrmore.conf`:

```ini
server=1
rpcuser=your-rpc-username
rpcpassword=your-rpc-password
rpcport=8819
txindex=1
addressindex=1
assetindex=1
timestampindex=1
spentindex=1
zmqpubrawtx=tcp://127.0.0.1:29332
zmqpubhashblock=tcp://127.0.0.1:29332
```

---

## Installation

```bash
git clone https://github.com/your-username/EvrmoreBot.git
cd EvrmoreBot
```

### 1. Configure the bot

Copy the example configuration and edit it:

```bash
cp example-configuration.json configuration.json
```

| Field | Description |
|---|---|
| `default-address` | Your bot's hot wallet EVR address |
| `prefix` | Bot display name (e.g. `"Evrmore Bot"`) |
| `user` | Evrmore RPC username |
| `port` | Evrmore RPC port (default `8819`) |
| `defitome-url` | Address of your DeFi Tome site; empty switches the companion commands off |
| `leaderboard-channel-id` | Channel for a weekly post of last week's card game winners in the DeFi Tome arcade; leave it out for no post |
| `log` | Log file path (e.g. `"evr.log"`) |
| `tx-fee` | Transaction fee in $EVR (default `0.01`) |
| `permissions-integer` | Discord permissions integer |
| `bot-uuids` | Array of bot Discord user IDs |
| `allowed-channel-ids` | Channel IDs where commands are permitted |
| `admin-id` | Discord user ID of the server admin |
| `evr-id` | Discord role or user ID for EVR-related gating |
| `unoff-id` | Unofficial/secondary role or user ID |

### 2. Create the `.env` file

```bash
TOKEN=your_discord_bot_token
PASSWORD=your_evrmore_rpc_password
```

### 3. Connect DeFi Tome (optional)

1. Pick one random key and set it as `COMPANION_BOT_KEY` in DeFi Tome's `.env` and as `DEFITOME_BOT_KEY` in the bot's `.env`.
2. Set `defitome-url` in `configuration.json` to the address people use to open DeFi Tome, for example `https://tome.example.com`. Use HTTPS unless both run on the same machine.
3. Restart both. The bot then uses the network DeFi Tome is on, whatever `network` in `configuration.json` says. When an admin switches the site, the bot restarts itself on the other network within a minute. Set a node for each network, as shown below.

The bot asks the site right before it signs and again right before it sends. It sends nothing when the site is on the other network, does not answer, or does not allow sending there. If the site does not answer when the bot starts, the bot waits for it and stays offline in Discord. The site has to be new enough to answer `/api/v1/companion/network/`.

Members then open **Settings > Discord Companion** on DeFi Tome, get a code, and run `/link` in Discord. If either value is missing, the DeFi Tome commands say the link is off and the rest of the bot works as usual, on the network in `configuration.json`.

To post last week's card game winners in the arcade every Monday, set `leaderboard-channel-id` in `configuration.json`, or `LEADERBOARD_CHANNEL_ID` in `.env`, to a channel the bot can write in. Weeks end on Sunday at midnight UTC. Weeks without a winner are skipped, and players who hid themselves on DeFi Tome are left out. The post names winners by wallet address, never by username. The bot remembers posted weeks in `wallet.db`.

A server can also give a role to people with a DeFi Tome account. The bot tells Discord what such a role can ask for each time it starts. See DeFi Tome's [guide](https://github.com/git-infinianti/DeFi-Tome/blob/main/.github/docs/DISCORD_COMPANION.md#linked-roles) for the rest.

Set `DEFITOME_API_URL` in `.env` if the bot reaches DeFi Tome at another address than people do.

### Connect your own node (required)

The bot works only with a node you run. It uses no public server, and it ignores the address of
one in older settings. It asks the node to sign, which sends it the private keys of the wallet that
is spending. Add these to `.env`:

```bash
RPC_URL=http://127.0.0.1:18819
RPC_USER=your-rpc-username
PASSWORD=your_evrmore_rpc_password
```

With DeFi Tome connected, set one node for each network instead. The names are the same as in
DeFi Tome's `.env`. `RPC_TESTNET_USER`, `RPC_TESTNET_PASSWORD` and their `MAINNET` forms are only
needed when the two logins differ:

```bash
RPC_TESTNET_URL=http://127.0.0.1:18819
RPC_MAINNET_URL=http://127.0.0.1:8819
```

If the node runs on another computer, put that computer's address in `RPC_URL`. Without `RPC_URL`
the bot looks for a node on its own computer.

Use the RPC port (8819 on mainnet, 18819 on testnet), not the peer port (8820 or 18820), and set
`network` in `configuration.json` to the same network as `RPC_URL`. The node needs `addressindex=1`.

When the bot starts, it prints one line that says whether the node answers. If it does not, the line
says what to fix. With DeFi Tome connected, a second line says whether the site answers and is on the
same network. Later failures go to the log file (`evr.log`) with the HTTP status and the reason.

### Run it with DeFi Tome

DeFi Tome's test site can start this bot with everything it needs, using the `Dockerfile` here.
See its [guide](https://github.com/git-infinianti/DeFi-Tome/blob/main/.github/docs/TEST_SITE.md).

### 4. Run the installer

```bash
chmod +x install.sh
./install.sh
```

The installer auto-detects your OS (Ubuntu/Debian, Arch, SteamOS) and:

- Installs system dependencies
- Creates a Python virtual environment at `~/.Evrmore-Bot/venv/`
- Installs all Python dependencies (including native `coincurve` build)
- Copies bot files to `~/.Evrmore-Bot/`

> **SteamOS note:** The installer runs inside a `distrobox` container to keep the host filesystem untouched. `distrobox` and a container engine (podman or docker) are required.

---

## Usage

```bash
./start.sh   # start the bot in the background
./stop.sh    # stop the running bot
./update.sh  # pull latest changes and restart
./uninstall.sh # remove the bot and all installed files
```

`start.sh` detects distrobox installations automatically and runs the bot inside the container when appropriate.

---

## Commands

### Wallet

| Command | Description |
|---|---|
| `/menu` | Open the interactive control panel |
| `/balance` | Check your $EVR vault balance |
| `/asset` | Check your on-chain asset balances |
| `/deposit` | Get your deposit address and QR code |
| `/withdraw [address] [amount]` | Send $EVR to an external address |
| `/redeem [asset] [address] [amount]` | Send an asset to an external address |
| `/transactions` | View your full transaction history |

### DeFi Tome

| Command | Description |
|---|---|
| `/link [code]` | Link your DeFi Tome account with a one-time code from the site |
| `/unlink` | Disconnect your DeFi Tome account |
| `/tome` | See your DeFi Tome balance, assets, and open trades, and top up from your Discord wallet |
| `/swaps` | See what is up for swap |
| `/markets` | See markets and last prices |
| `/bitcoin` | See what you can buy with Bitcoin, with a link to each item's page |
| `/news` | See news from the creators of what you own or follow |
| `/leaderboard` | See who wins the most card games in the arcade |

The bot also sends a direct message when an item someone follows on DeFi Tome has news. It checks every two minutes. People choose what to follow on the site.

`/bitcoin` lists items sold for Bitcoin over the Lightning Network, a fast way to pay with Bitcoin. To buy one, open its page and scan the code there with a Lightning wallet. The bot never pays or holds anything. On the main network this is real bitcoin, and on the test network it is test bitcoin. An older DeFi Tome site has to be updated before the command works.

The bot can only read from DeFi Tome. Accepting a swap or spending from a DeFi Tome wallet always happens on the site.

### Social

| Command | Description |
|---|---|
| `/tip [user] [amount]` | Slide another member some $EVR |
| `/send [user] [amount] [asset]` | Send an asset to another member |
| `/rain [amount]` | Distribute $EVR equally to all online members |
| `/shower [amount] [asset]` | Distribute an asset equally to all online members |

### Trading

| Command | Description |
|---|---|
| `/buy [asset] [amount] [price]` | Place a buy order (holds $EVR in escrow) |
| `/orders` | View your open and historical buy orders |

### Assets & NFTs

| Command | Description |
|---|---|
| `/nft [asset] [ipfs]` | Mint a `SHOP#` NFT for 5 $EVR |
| `/view [asset]` | View asset details and IPFS artwork |
| `/search [name]` | Search the blockchain for assets by name prefix |

### Crypto Utilities

| Command | Description |
|---|---|
| `/sign [message]` | Sign a message with your deposit address |
| `/verify [signature] [message]` | Verify a signed message |
| `/price` | Get the current $EVR market price |
| `/time` | Get the current UTC time |

### Info

| Command | Description |
|---|---|
| `/help` | List all commands |
| `/info` | Command formats and important disclaimers |

### Admin Only

| Command | Description |
|---|---|
| `/wallet_balance` | Check the house wallet $EVR balance |
| `/invite` | Get the bot's OAuth2 invite link |

---

## Architecture

```
discord_bot.py        — Main bot: commands, RPC calls, embed builders
defitome.py           — Client for the DeFi Tome companion API
evrnode.py            — Client for the Evrmore node, and what its failures mean
configuration.json    — Runtime configuration (non-secret values)
.env                  — Secrets: Discord TOKEN, RPC PASSWORD
buy.db                — SQLite database for open buy orders (auto-created)
evr.log               — Rotating log file (path set in configuration.json)
```

The bot uses a single [Evrmore RPC](https://evrmore.com) connection and manages one labeled account per Discord user ID. Assets are tracked by scanning all addresses associated with a user's account.

---

## Security Notes

- **This is a custodial wallet.** The bot's node holds the private keys. Users trust the operator.
- The default transaction fee is `0.01 $EVR`. This covers on-chain fees and is collected by the house account.
- Deposits are intended for active use — not long-term storage (recommended range: 1–100,000 $EVR).
- The bot does not read or log what people write in servers. The log file holds Discord IDs, sends and errors.
- Commands are restricted to explicitly configured channel IDs. Attempts in other channels are silently rejected with an ephemeral response.
- The RPC password is loaded exclusively from the `.env` file and never logged or embedded in code.
- Always triple-check destination addresses before withdrawing. Transactions are irreversible.

**Use at your own risk.**

---

## Dependencies

| Package | Purpose |
|---|---|
| `discord.py` | Discord API |
| `python-dotenv` | `.env` secret loading |
| `requests` | HTTP (RPC + CoinGecko price feed) |
| `evrmore-rpc` | Evrmore node RPC helpers |
| `hdwallet` | HD wallet utilities |
| `coincurve` | Elliptic curve cryptography (native build) |
| `aiohttp` | Async HTTP |
| `beautifulsoup4` | HTML parsing |

---

## License

See [LICENSE](LICENSE).
