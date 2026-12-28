# Connecting the bot to your node

The bot works only with an Evrmore node you run. It uses no public server.

## Bot settings

Put these in `.env`:

```bash
RPC_URL=http://127.0.0.1:18819
RPC_USER=your-rpc-username
PASSWORD=your-rpc-password
```

Use port 8819 on mainnet and 18819 on testnet. If the node runs on another computer, use that
computer's address instead of `127.0.0.1`.

The bot takes the node's address from the first of these that is set: `RPC_URL` in `.env`,
`rpcurl` in `configuration.json`, then a node on its own computer. The address of a public
Evrmore server counts as not set.

`network` in `configuration.json` must match the node:

- `"testnet"`: addresses start with `m` or `n`
- `"mainnet"`: addresses start with `E`

## Node settings

In `evrmore.conf`:

```
server=1
txindex=1
assetindex=1
addressindex=1
rpcuser=your-rpc-username
rpcpassword=your-rpc-password
```

Add `testnet=1` for a testnet node. Turning on an index for an existing node needs one start
with `-reindex`. If the bot runs on another computer, the node also needs `rpcbind` and an
`rpcallowip` line with that computer's address. Never open the RPC port to the internet: private
keys are sent over it when the bot signs.

## Check it

When the bot starts, it prints one line that says whether the node answers and, if not, what to fix.

## Switching networks

Change `network` and `RPC_URL` together, then restart the bot. Each network has its own addresses,
so coins on one do not appear on the other.
