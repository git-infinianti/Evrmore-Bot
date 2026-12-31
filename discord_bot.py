import os
import math
import asyncio
import logging
import sqlite3
import hashlib
import struct
import re
import sys
import threading
import time
from urllib.parse import urlsplit
from typing import Dict, List, Optional, Set
from json import load
from datetime import datetime
from decimal import Decimal, ROUND_DOWN, ROUND_UP, InvalidOperation
from dotenv import load_dotenv
import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.ui import View, Modal, TextInput
from base58 import b58decode_check, b58encode_check, b58decode, b58encode
from hdwallet import HDWallet, cryptocurrencies
from hdwallet.entropies import BIP39Entropy
from hdwallet.mnemonics import BIP39Mnemonic
from hdwallet.derivations import BIP44Derivation, CHANGES
from collections import OrderedDict
from defitome import TomeClient, TomeError
from evrnode import SETUP, NodeClient, NodeError, RpcError

# ============================================================================
# CONFIGURATION & LOGGING
# ============================================================================

load_dotenv()
TOKEN = os.environ['TOKEN']
PASSWORD = os.environ['PASSWORD']

with open('configuration.json') as file:
    data = load(file)

ALLOWED_CHANNEL_IDS = data.get('allowed-channel-ids', [])
# Make channel locks optional - only enforce if list is non-empty
CHANNEL_LOCK_ENABLED = len(ALLOWED_CHANNEL_IDS) > 0
ALLOWED_CHANNEL_MENTIONS = ', '.join(f'<#{cid}>' for cid in ALLOWED_CHANNEL_IDS) if ALLOWED_CHANNEL_IDS else 'all channels'

BOTNAME = data['prefix']
BOTUUIDS = data['bot-uuids']


LOG_FILE = data['log']
PERMISSIONS = data['permissions-integer']
CONFIGURED_NETWORK = data.get('network', 'testnet').lower()

# DeFi Tome companion API. Stays off until both the URL and the key are set.
tome = TomeClient(
    url=os.environ.get('DEFITOME_URL') or data.get('defitome-url', ''),
    api_url=os.environ.get('DEFITOME_API_URL', ''),
    key=os.environ.get('DEFITOME_BOT_KEY', ''),
    network=CONFIGURED_NETWORK,
)
NETWORK_RETRY_SECONDS = 15

def choose_network(site, configured):
    """The network DeFi Tome is on. Without DeFi Tome, the one in configuration.json.

    Waits until the site answers: a guess could show or send real coins as if they were test coins.
    """
    reported = None
    while site.enabled:
        try:
            return site.site_network()[0]
        except TomeError as exc:
            if exc.code != reported:
                reported = exc.code
                hint = ' Update DeFi Tome first.' if exc.code == 'not_supported' else ''
                print(f'Waiting for DeFi Tome to say which network it is on ({exc.code}): {exc}.{hint}', flush=True)
            time.sleep(NETWORK_RETRY_SECONDS)
    return configured

# One network for as long as the bot runs, so nothing started on one can finish on the other.
# When the site switches, the bot restarts (network_loop).
NETWORK = tome.network = choose_network(tome, CONFIGURED_NETWORK)
if NETWORK not in ('testnet', 'mainnet'):
    sys.exit(f'network in configuration.json must be testnet or mainnet, not {NETWORK}')
ALLOW_MENTIONS = data.get('allow_mentions', True)  # Configurable mention support
TXFEE = Decimal('0.01')
TXFEE_PER_KB_FLOOR = Decimal(str(data.get('tx-fee-per-kb', '0')))
EVR_TXFEE_PER_KB_STEP = Decimal('0.01025')
EVR_TXFEE_MAX_STEPS = 10
ASSET_TXFEE_PER_KB_STEP = Decimal('0.01025')
ASSET_TXFEE_MAX_STEPS = 10
HOUSE = 'House'
RED = discord.Color.red()
GREEN = discord.Color.green()
PURPLE = discord.Color.purple()
QR = lambda qr: f'https://chart.apis.google.com/chart?cht=qr&chs=300x300&chl={qr}&choe=UTF-8&chld=L'
INVITE_URL = discord.utils.oauth_url(
    BOTUUIDS[0],
    permissions=discord.Permissions(PERMISSIONS),
    scopes=('bot', 'applications.commands')
)

SATOSHIS_PER_EVR = Decimal('100000000')
DUST_THRESHOLD_SATS = 546
DEFAULT_FEE_CONF_TARGET = 2
DEFAULT_FEE_ESTIMATE_MODE = 'CONSERVATIVE'

fh = logging.FileHandler(LOG_FILE)
fh.setLevel(logging.INFO)
ft = logging.Formatter('%(asctime)-15s - %(message)s')
fh.setFormatter(ft)

logger = logging.getLogger(BOTNAME)
logger.setLevel(logging.INFO)
logger.addHandler(fh)

async def acknowledge_interaction(interaction):
    """Defer an interaction and report whether followups are safe to use."""
    if interaction.response.is_done():
        return True

    try:
        await interaction.response.defer(thinking=True, ephemeral=True)
        return True
    except discord.InteractionResponded:
        return True
    except (discord.HTTPException, aiohttp.ClientError) as exc:
        logger.warning(f'Failed to acknowledge interaction {interaction.id}: {exc}')
        return False

# ============================================================================
# DATABASE INITIALIZATION
# ============================================================================

ADDRESS_CACHE_TABLE = '''
    CREATE TABLE IF NOT EXISTS address_cache (
        user_id TEXT,
        network TEXT NOT NULL,
        account INTEGER DEFAULT 0,
        addr_index INTEGER DEFAULT 0,
        is_change INTEGER DEFAULT 0,
        address TEXT NOT NULL,
        wif TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, network, account, addr_index, is_change)
    )
'''

def address_network(address):
    """The network an address belongs to, from its prefix."""
    try:
        prefix = b58decode_check(address)[0]
    except (ValueError, IndexError):
        return 'unknown'
    return {0x21: 'mainnet', 0x6f: 'testnet'}.get(prefix, 'unknown')

def add_network_to_address_cache(conn):
    """Older databases do not say which network a cached address is for. Keeps every row, or changes nothing."""
    def is_old():
        columns = [row[1] for row in conn.execute('PRAGMA table_info(address_cache)')]
        return bool(columns) and 'network' not in columns

    if not is_old():
        return
    # The lock keeps a second bot from migrating at the same time, so look again once it is held.
    conn.execute('BEGIN IMMEDIATE')
    with conn:
        if not is_old():
            return
        conn.create_function('address_network', 1, address_network)
        conn.execute('ALTER TABLE address_cache RENAME TO address_cache_old')
        conn.execute(ADDRESS_CACHE_TABLE)
        conn.execute('''
            INSERT INTO address_cache
                (user_id, network, account, addr_index, is_change, address, wif, created_at)
            SELECT user_id, address_network(address), account, addr_index, is_change, address, wif, created_at
            FROM address_cache_old
        ''')
        before, after = (
            conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
            for table in ('address_cache_old', 'address_cache')
        )
        if before != after:
            raise RuntimeError(f'Only {after} of {before} cached addresses could be moved, so nothing was changed')
        conn.execute('DROP TABLE address_cache_old')
    logger.info(f'Added the network to {after} cached addresses')

def init_wallet_db():
    """Initialize SQLite database for HD wallet entropy storage"""
    conn = sqlite3.connect('wallet.db')
    add_network_to_address_cache(conn)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS user_wallets (
            user_id TEXT PRIMARY KEY,
            entropy TEXT NOT NULL,
            passphrase TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cursor.execute(ADDRESS_CACHE_TABLE)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS leaderboard_posts (
            channel_id TEXT,
            week TEXT,
            PRIMARY KEY (channel_id, week)
        )
    ''')
    conn.commit()
    conn.close()

init_wallet_db()

# ============================================================================
# RPC CLIENT
# ============================================================================

LOCAL_RPC_PORTS = {'mainnet': 8819, 'testnet': 18819}

def is_public_server(url):
    """Evrmore's public servers. Older settings name them, but the bot no longer uses them."""
    try:
        host = urlsplit(url if '//' in url else f'//{url}').hostname or ''
    except ValueError:
        return False
    return host == 'evrmorecoin.org' or host.endswith('.evrmorecoin.org')

def choose_rpc_url(env_url, config, network):
    """Pick your node: RPC_URL in .env, then configuration.json, then a node on this computer."""
    for url in (env_url, config.get('rpc-url'), config.get('rpcurl')):
        if url and not is_public_server(url.strip()):
            return url
    return f"http://127.0.0.1:{LOCAL_RPC_PORTS.get(network, LOCAL_RPC_PORTS['testnet'])}"

def node_settings(env, config, network, configured):
    """Address and login of the node for a network.

    RPC_TESTNET_* and RPC_MAINNET_* name one node each, as in DeFi Tome's .env. RPC_URL and rpcurl
    are for the network in configuration.json only. A login of its own is optional.
    """
    prefix = f'RPC_{network.upper()}_'
    own = network == configured
    url = choose_rpc_url(
        env.get(f'{prefix}URL') or (env.get('RPC_URL') if own else None), config if own else {}, network,
    )
    return {
        'url': url,
        'user': env.get(f'{prefix}USER') or env.get('RPC_USER'),
        'password': env.get(f'{prefix}PASSWORD') or env.get('PASSWORD'),
    }

rpc = NodeClient(timeout=30, **node_settings(os.environ, data, NETWORK, CONFIGURED_NETWORK))

# Sends run in threads. One at a time, so that two sends never pick the same coins.
SEND_LOCK = threading.Lock()

def check_can_send():
    """Raise NodeError unless the site is still on this network and allows sending, and the node is on it too."""
    if tome.enabled:
        try:
            network, can_send = tome.site_network()
        except TomeError as exc:
            raise NodeError(
                f'Nothing was sent, because DeFi Tome did not say which network it is on ({exc.code}): {exc}',
                "I can't reach DeFi Tome to check which network it is on, so I sent nothing. "
                'Try again in a few minutes.',
            ) from None
        if network != NETWORK:
            raise NodeError(
                f'Nothing was sent, because DeFi Tome is on {network} now',
                f'DeFi Tome just switched to {network.title()}, so I sent nothing. '
                "I'm restarting to follow it. Try again in a minute.",
            )
        if not can_send:
            raise NodeError(
                f'Nothing was sent, because DeFi Tome does not allow sending on {NETWORK}',
                f'Sending on {NETWORK.title()} is switched off on DeFi Tome right now, so I sent nothing.',
            )
    chain = rpc.getblockchaininfo().get('chain')
    if (NETWORK == 'mainnet') != (chain == 'main'):
        raise NodeError(
            f'{rpc.address} is on the network "{chain}", but this bot is on {NETWORK}. Check the RPC settings.', SETUP,
        )
    return True

# Channel for the weekly arcade leaderboard. Empty means no weekly post.
LEADERBOARD_CHANNEL_ID = int(
    os.environ.get('LEADERBOARD_CHANNEL_ID') or data.get('leaderboard-channel-id') or 0
)

# ============================================================================
# HD WALLET MANAGEMENT
# ============================================================================

class HDWalletManager:
    """Manages HD wallet derivation with secure SQLite entropy storage"""
    
    def __init__(self, user_id):
        self.user_id = str(user_id)
        self.entropy = None
        self.passphrase = ''
        self._load_or_create_wallet()
    
    def _load_or_create_wallet(self):
        """Load existing wallet or create new one with fresh entropy"""
        conn = sqlite3.connect('wallet.db')
        cursor = conn.cursor()
        
        cursor.execute('SELECT entropy, passphrase FROM user_wallets WHERE user_id = ?', (self.user_id,))
        row = cursor.fetchone()
        
        if row:
            self.entropy = row[0]
            self.passphrase = row[1] or ''
        else:
            # Generate new 128-bit entropy (12 words)
            self.entropy = hashlib.sha256(os.urandom(32)).hexdigest()[:32]
            cursor.execute(
                'INSERT INTO user_wallets (user_id, entropy, passphrase) VALUES (?, ?, ?)',
                (self.user_id, self.entropy, self.passphrase)
            )
            conn.commit()
            logger.info(f'Created new HD wallet for user {self.user_id}')
        
        conn.close()
    
    def _get_hd_wallet(self):
        """Create HDWallet instance from stored entropy"""
        mnemonic_str = BIP39Mnemonic.from_entropy(BIP39Entropy(self.entropy), language='english')
        mnemonic_obj = BIP39Mnemonic(mnemonic_str)
        return HDWallet(
            cryptocurrency=cryptocurrencies.Evrmore,
            passphrase=self.passphrase,
            network=NETWORK
        ).from_mnemonic(mnemonic_obj)
    
    def _derive_address(self, account=0, index=0, is_change=False):
        """Derive address at specified path"""
        change_chain = CHANGES.INTERNAL_CHAIN if is_change else CHANGES.EXTERNAL_CHAIN
        derivation = BIP44Derivation(
            cryptocurrencies.Evrmore.COIN_TYPE,
            account,
            change_chain,
            index
        )
        return self._get_hd_wallet().from_derivation(derivation)
    
    def _receive_key(self, account, index):
        """Return (address, wif) on the configured network. Derived from the entropy the first time."""
        conn = sqlite3.connect('wallet.db')
        try:
            row = conn.execute(
                'SELECT address, wif FROM address_cache '
                'WHERE user_id=? AND network=? AND account=? AND addr_index=? AND is_change=0',
                (self.user_id, NETWORK, account, index)
            ).fetchone()
            if row:
                return row
            derived = self._derive_address(account, index, is_change=False)
            row = (derived.address(), derived.wif())
            with conn:
                conn.execute(
                    'INSERT OR IGNORE INTO address_cache '
                    '(user_id, network, account, addr_index, is_change, address, wif) VALUES (?, ?, ?, ?, 0, ?, ?)',
                    (self.user_id, NETWORK, account, index, *row)
                )
            return row
        finally:
            conn.close()

    def get_address(self, account=0, index=0):
        """Get receive address on the configured network"""
        return self._receive_key(account, index)[0]

    def get_wif(self, account=0, index=0):
        """Get WIF for signing on the configured network"""
        return self._receive_key(account, index)[1]

    def get_all_addresses(self, account=0, max_index=50):
        """Get all cached addresses for a user"""
        conn = sqlite3.connect('wallet.db')
        cursor = conn.cursor()
        cursor.execute(
            'SELECT address FROM address_cache '
            'WHERE user_id=? AND network=? AND account=? AND is_change=0 ORDER BY addr_index',
            (self.user_id, NETWORK, account)
        )
        addresses = [row[0] for row in cursor.fetchall()]
        conn.close()
        return addresses

    def get_all_wifs(self, account=0):
        """Get signing keys for all cached external addresses in an account."""
        conn = sqlite3.connect('wallet.db')
        cursor = conn.cursor()
        cursor.execute(
            'SELECT wif FROM address_cache '
            'WHERE user_id=? AND network=? AND account=? AND is_change=0 ORDER BY addr_index',
            (self.user_id, NETWORK, account)
        )
        wifs = [row[0] for row in cursor.fetchall()]
        conn.close()
        return wifs
    
    def get_backup_phrase(self):
        """Return mnemonic phrase for backup"""
        mnemonic_str = BIP39Mnemonic.from_entropy(BIP39Entropy(self.entropy), language='english')
        return mnemonic_str

# ============================================================================
# RAW TRANSACTION HELPERS (DeFi-Tome Patterns)
# ============================================================================

def to_satoshis(amount):
    """Convert EVR to satoshis"""
    return int(Decimal(str(amount)) * SATOSHIS_PER_EVR)

def to_evr(satoshis):
    """Convert satoshis to EVR"""
    return Decimal(satoshis) / SATOSHIS_PER_EVR

def evr_output_value(amount):
    """Format EVR amount for raw transaction output"""
    return format(Decimal(str(amount)).quantize(Decimal('0.00000001'), rounding=ROUND_DOWN), 'f')

def p2pkh_script_pubkey(address):
    """Create P2PKH scriptPubKey"""
    decoded = b58decode_check(str(address))
    if len(decoded) != 21:
        raise Exception(f'Invalid P2PKH address: {address}')
    return b'\x76\xa9\x14' + decoded[1:] + b'\x88\xac'

def compact_size(value):
    """Encode CompactSize integer"""
    number = int(value)
    if number < 253:
        return bytes((number,))
    if number <= 0xFFFF:
        return b'\xfd' + struct.pack('<H', number)
    if number <= 0xFFFFFFFF:
        return b'\xfe' + struct.pack('<I', number)
    return b'\xff' + struct.pack('<Q', number)

def push_script_data(payload):
    """Push data onto script stack"""
    size = len(payload)
    if size < 76:
        return bytes((size,)) + payload
    if size <= 0xFF:
        return b'\x4c' + bytes((size,)) + payload
    if size <= 0xFFFF:
        return b'\x4d' + struct.pack('<H', size) + payload
    raise ValueError('Payload exceeds supported script size')

def create_raw_transaction(inputs, outputs, locktime=0):
    """Create raw transaction hex from inputs and outputs"""
    tx = b'\x02\x00\x00\x00'  # Version 2
    
    # Inputs
    tx += compact_size(len(inputs))
    for inp in inputs:
        tx += bytes.fromhex(inp['txid'])[::-1]
        tx += struct.pack('<I', inp['vout'])
        tx += b'\x00'  # scriptSig length
        tx += struct.pack('<I', inp.get('sequence', 0xFFFFFFFF))
    
    # Outputs
    tx += compact_size(len(outputs))
    for addr, amount in outputs.items():
        sat_amount = to_satoshis(amount)
        tx += struct.pack('<q', sat_amount)
        script = p2pkh_script_pubkey(addr)
        tx += compact_size(len(script)) + script
    
    # Locktime
    tx += struct.pack('<I', locktime)
    
    return tx.hex()

def call_with_addresses(method, request_obj):
    """Call an address index method. Some providers want a plain list, not an object."""
    try:
        return method(request_obj)
    except RpcError as exc:
        try:
            return method(request_obj['addresses'])
        except RpcError:
            # Evrmore nodes reject the list form, so the first error is the real one.
            raise exc from None

def normalize_asset_name(value):
    """The name as the chain spells it, the same as in DeFi Tome.

    Names are upper case, but the tag of a unique asset (ROOT#tag) or message channel (ROOT~tag)
    is case-sensitive: ROOT#abc and ROOT#ABC are different assets.
    """
    name = str(value or '').strip()
    for marker in ('#', '~'):
        root, _, tag = name.partition(marker)
        if root and tag:
            return f'{root.upper()}{marker}{tag}'
    return name.upper()

def get_address_utxos(address, asset_name=None):
    """Get UTXOs for an address"""
    request_obj = {'addresses': [address]}
    if asset_name:
        request_obj['assetName'] = str(asset_name)
    
    utxos = call_with_addresses(rpc.getaddressutxos, request_obj)
    if not isinstance(utxos, list):
        logger.warning(f'Unexpected UTXO response type: {type(utxos)}')
        return []
    return utxos

def select_evr_inputs(address, required_satoshis, locktime=0):
    """Select EVR UTXOs to fund a transaction"""
    utxos = get_address_utxos(address)
    selected = []
    total = 0

    def utxo_satoshis(utxo):
        # Some endpoints return `satoshis`, others return EVR in `amount`.
        if 'satoshis' in utxo and utxo.get('satoshis') is not None:
            return int(Decimal(str(utxo.get('satoshis', 0))))
        return to_satoshis(utxo.get('amount', 0))
    
    # Keep EVR UTXOs (some nodes set assetName='EVR', others omit it).
    evr_utxos = [u for u in utxos if (not u.get('assetName')) or u.get('assetName') == 'EVR']
    
    for utxo in sorted(evr_utxos, key=utxo_satoshis, reverse=True):
        if total >= required_satoshis:
            break
        txid = utxo.get('txid')
        vout = utxo.get('outputIndex', utxo.get('vout'))
        if txid and vout is not None:
            selected.append({
                'txid': txid,
                'vout': int(vout),
                'sequence': 0xFFFFFFFE if locktime else 0xFFFFFFFF
            })
            total += utxo_satoshis(utxo)
    
    if total < required_satoshis:
        # Get actual balance for better error message
        try:
            balance_result = rpc.getaddressbalance({'addresses': [address]})
            actual_balance = balance_result.get('balance', 0)
            raise Exception(f'Insufficient balance: need {required_satoshis} sats, have {actual_balance}')
        except:
            raise Exception(f'Insufficient balance: need {required_satoshis} sats, have {total}')
    
    return selected, total

def get_network_fee_rate():
    """Return the network-appropriate EVR/kB fee rate."""
    fee_per_kb = Decimal('0.01025')

    if NETWORK == 'mainnet':
        try:
            estimate = rpc.estimatesmartfee(6)
            if isinstance(estimate, dict) and estimate.get('feerate') is not None:
                estimated_rate = Decimal(str(estimate['feerate']))
                if estimated_rate > 0:
                    fee_per_kb = estimated_rate
        except Exception as exc:
            logger.warning(f'Mainnet smart fee estimate unavailable; using {fee_per_kb} EVR/kB: {exc}')

    # Respect network/mempool minimum relay fee floors.
    try:
        mempool_info = rpc.getmempoolinfo()
        if isinstance(mempool_info, dict) and 'mempoolminfee' in mempool_info:
            fee_per_kb = max(fee_per_kb, Decimal(str(mempool_info['mempoolminfee'])))
    except Exception:
        pass

    try:
        network_info = rpc.getnetworkinfo()
        if isinstance(network_info, dict) and 'relayfee' in network_info:
            fee_per_kb = max(fee_per_kb, Decimal(str(network_info['relayfee'])))
    except Exception:
        pass

    return fee_per_kb

def estimate_fee(input_count, output_count, conf_target=6):
    """Estimate transaction fee."""
    fee_per_kb = get_network_fee_rate()
    
    # Approximate tx size: 10 + 148*inputs + 34*outputs
    size_bytes = 10 + (input_count * 148) + (output_count * 34)
    size_kb = Decimal(size_bytes) / Decimal('1000')
    fee = (fee_per_kb * size_kb).quantize(Decimal('0.00000001'), rounding=ROUND_UP)
    
    # Honor configured operational fee floor to avoid strict relay policy rejections.
    min_fee = max(Decimal('0.001'), TXFEE)
    return max(fee, min_fee)

def estimate_fee_for_raw_tx(raw_tx_hex, input_count, conf_target=2, fee_per_kb_floor=None, minimum_fee=None, fee_per_kb_override=None):
    """Estimate fee from the actual raw tx size, plus expected P2PKH signatures."""
    fee_per_kb = (
        Decimal(str(fee_per_kb_override))
        if fee_per_kb_override is not None
        else get_network_fee_rate()
    )

    if fee_per_kb_floor is None and fee_per_kb_override is None:
        fee_per_kb_floor = TXFEE_PER_KB_FLOOR
    if fee_per_kb_floor is not None and fee_per_kb_floor > 0:
        fee_per_kb = max(fee_per_kb, fee_per_kb_floor)

    raw_size_bytes = Decimal(len(raw_tx_hex) // 2)
    estimated_signed_size = raw_size_bytes + (Decimal(input_count) * Decimal('108'))
    size_kb = estimated_signed_size / Decimal('1000')
    fee = (fee_per_kb * size_kb).quantize(Decimal('0.00000001'), rounding=ROUND_UP)

    min_fee = max(Decimal('0'), TXFEE if minimum_fee is None else Decimal(str(minimum_fee)))
    return max(fee, min_fee)

def sign_raw_transaction(raw_tx_hex, wif_keys):
    """Sign raw transaction with provided WIF keys"""
    check_can_send()
    try:
        signed = rpc.signrawtransaction(raw_tx_hex, [], wif_keys, 'ALL')
    except RpcError:
        signed = rpc.signrawtransaction(raw_tx_hex, None, wif_keys)
    
    if isinstance(signed, dict):
        if not signed.get('complete', True):
            errors = signed.get('errors', [])
            raise Exception(f'Signing incomplete: {errors}')
        return signed.get('hex')
    return str(signed)

def broadcast_transaction(signed_hex, diagnostic_context=None):
    """Broadcast signed transaction"""
    # Test mempool acceptance first
    try:
        accept_result = rpc.testmempoolaccept([signed_hex])
        if diagnostic_context is not None:
            signed_size_bytes = len(signed_hex) // 2
            input_evr_sats = int(diagnostic_context['input_evr_sats'])
            output_evr_sats = int(diagnostic_context['output_evr_sats'])
            actual_fee_sats = input_evr_sats - output_evr_sats
            effective_evr_per_kb = (
                Decimal(actual_fee_sats) * Decimal('1000')
                / (SATOSHIS_PER_EVR * Decimal(signed_size_bytes))
            )
            logger.info(
                '%s testmempoolaccept fee_rate_evr_per_kb=%s signed_bytes=%d '
                'input_evr_sats=%d output_evr_sats=%d actual_fee_sats=%d '
                'target_fee_sats=%d effective_evr_per_kb=%s response=%r',
                diagnostic_context.get('transaction_type', 'Transaction'),
                diagnostic_context['fee_rate_evr_per_kb'],
                signed_size_bytes,
                input_evr_sats,
                output_evr_sats,
                actual_fee_sats,
                diagnostic_context['target_fee_sats'],
                effective_evr_per_kb,
                accept_result,
            )
        if isinstance(accept_result, list) and len(accept_result) > 0:
            result = accept_result[0]
            if not result.get('allowed', False):
                reason = result.get('reject-reason') or result.get('reject_reason') or 'rejected'
                raise Exception(f'Transaction rejected: {reason}')
    except NodeError:
        # Nothing was sent yet, so stop here.
        raise
    except Exception as e:
        # If mempool test explicitly rejects the tx, surface it.
        if 'Transaction rejected:' in str(e):
            raise
        # Otherwise only skip when the precheck endpoint itself is unavailable.
        logger.warning(f'Mempool test skipped: {e}')
    
    # Last moment to notice that an admin switched the site to the other network.
    check_can_send()
    try:
        return rpc.sendrawtransaction(signed_hex)
    except NodeError as exc:
        if not exc.maybe_delivered:
            raise
        raise NodeError(
            f'The transaction may have been sent. {exc}',
            'The network took too long to confirm this send, so it may have gone through. '
            'Check **Transactions** in `/menu` before you send again.',
            maybe_delivered=True,
        ) from None

def create_and_send_evr(from_address, to_address, amount_evr, wif_keys):
    """Create, sign, and broadcast EVR transaction using raw workflow"""
    amount_sats = to_satoshis(amount_evr)
    last_error = None
    base_fee_rate = get_network_fee_rate()

    for fee_step in range(EVR_TXFEE_MAX_STEPS):
        fee_rate_evr_per_kb = base_fee_rate + (EVR_TXFEE_PER_KB_STEP * fee_step)
        try:
            estimated_size_bytes = 10 + 148 + (2 * 34)
            fee = (
                fee_rate_evr_per_kb * Decimal(estimated_size_bytes) / Decimal('1000')
            ).quantize(Decimal('0.00000001'), rounding=ROUND_UP)

            # Recompute fee after input selection since tx size depends on real input count.
            # Retry a few times if a higher fee requires more inputs.
            inputs = []
            total = 0
            for _ in range(3):
                fee_sats = to_satoshis(fee)
                required = amount_sats + fee_sats
                inputs, total = select_evr_inputs(from_address, required)

                # Assume change output first, then recompute if it would be dust.
                fee_with_change = (
                    fee_rate_evr_per_kb * Decimal(10 + (len(inputs) * 148) + (2 * 34)) / Decimal('1000')
                ).quantize(Decimal('0.00000001'), rounding=ROUND_UP)
                fee_without_change = (
                    fee_rate_evr_per_kb * Decimal(10 + (len(inputs) * 148) + 34) / Decimal('1000')
                ).quantize(Decimal('0.00000001'), rounding=ROUND_UP)
                change_with_change = total - amount_sats - to_satoshis(fee_with_change)

                if change_with_change >= DUST_THRESHOLD_SATS:
                    fee = fee_with_change
                    final_required = amount_sats + to_satoshis(fee)
                    if total >= final_required:
                        break
                else:
                    fee = fee_without_change
                    final_required = amount_sats + to_satoshis(fee)
                    if total >= final_required:
                        break

            fee_sats = to_satoshis(fee)
            outputs = OrderedDict()
            outputs[to_address] = evr_output_value(amount_evr)

            # Change back to sender
            change_sats = total - amount_sats - fee_sats
            if change_sats >= DUST_THRESHOLD_SATS:
                outputs[from_address] = evr_output_value(to_evr(change_sats))

            raw_tx = create_raw_transaction(inputs, outputs)
            signed_tx = sign_raw_transaction(raw_tx, wif_keys)
            output_evr_sats = sum(to_satoshis(value) for value in outputs.values())
            txid = broadcast_transaction(signed_tx, {
                'transaction_type': 'EVR',
                'fee_rate_evr_per_kb': fee_rate_evr_per_kb,
                'input_evr_sats': total,
                'output_evr_sats': output_evr_sats,
                'target_fee_sats': fee_sats,
            })

            return {
                'txid': txid,
                'raw_tx': raw_tx,
                'signed_tx': signed_tx,
                'inputs': inputs,
                'outputs': dict(outputs)
            }
        except Exception as e:
            last_error = e
            if 'min relay fee not met' in str(e).lower():
                logger.warning(f'EVR fee retry at {fee_rate_evr_per_kb} EVR/kB failed: {e}')
                continue
            raise

    if last_error:
        raise last_error
    raise Exception('Failed to create transaction')

def _normalize_utxo_satoshis(utxo):
    """Return integer satoshi/raw-unit amount from a UTXO-like object."""
    if 'satoshis' in utxo and utxo.get('satoshis') is not None:
        return int(Decimal(str(utxo.get('satoshis', 0))))
    return to_satoshis(utxo.get('amount', 0))

def _asset_decimal_places(value):
    text = format(Decimal(str(value)).normalize(), 'f')
    if '.' not in text:
        return 0
    return len(text.rsplit('.', 1)[1].rstrip('0'))

def _asset_utxo_display_amount(utxo, asset_name, asset_units):
    """Extract display-unit asset amount from a UTXO by preferring decoded chain data."""
    txid = utxo.get('txid')
    vout = utxo.get('outputIndex', utxo.get('vout'))

    if txid and vout is not None:
        try:
            tx = rpc.getrawtransaction(txid, True)
            if isinstance(tx, dict):
                for out in tx.get('vout', []):
                    if int(out.get('n', -1)) != int(vout):
                        continue
                    script = out.get('scriptPubKey', {})
                    asset_obj = script.get('asset', {})
                    decoded_name = normalize_asset_name(asset_obj.get('name'))
                    decoded_amount = asset_obj.get('amount')
                    if decoded_name == normalize_asset_name(asset_name) and decoded_amount is not None:
                        return Decimal(str(decoded_amount))
        except NodeError:
            raise
        except Exception:
            pass

    for field_name in ('amount', 'assetAmount', 'assetamount', 'asset_quantity', 'quantity'):
        if field_name not in utxo or utxo.get(field_name) is None:
            continue
        value = Decimal(str(utxo.get(field_name)))
        # If decimals exceed asset units, treat this as raw units and scale down.
        if _asset_decimal_places(value) > int(asset_units):
            scale = Decimal(10) ** int(asset_units)
            return value / scale
        return value

    if 'satoshis' in utxo and utxo.get('satoshis') is not None:
        scale = Decimal(10) ** int(asset_units)
        return Decimal(str(utxo.get('satoshis', 0))) / scale

    raise Exception('Unable to parse asset display amount from UTXO')

def _asset_utxo_evr_sats(utxo):
    """Extract EVR satoshis carried by an asset UTXO for fee funding."""
    txid = utxo.get('txid')
    vout = utxo.get('outputIndex', utxo.get('vout'))
    if not txid or vout is None:
        return 0

    try:
        tx = rpc.getrawtransaction(txid, True)
        if isinstance(tx, dict):
            for output in tx.get('vout', []):
                if int(output.get('n', -1)) == int(vout):
                    return to_satoshis(output.get('value', 0))
    except NodeError:
        raise
    except Exception as exc:
        logger.warning(f'Unable to read EVR value for asset UTXO {txid}:{vout}: {exc}')
    return 0

def select_asset_inputs(addresses, asset_name, required_amount, locktime=0):
    """Select asset UTXOs for the requested display-unit quantity."""
    target_asset = normalize_asset_name(asset_name)
    asset_units = get_asset_units(target_asset)
    gathered = []

    for address in addresses:
        utxos = get_address_utxos(address, asset_name=target_asset)
        for utxo in utxos:
            name = normalize_asset_name(utxo.get('assetName'))
            if name != target_asset:
                continue
            txid = utxo.get('txid')
            vout = utxo.get('outputIndex', utxo.get('vout'))
            if not txid or vout is None:
                continue
            gathered.append({
                'txid': txid,
                'vout': int(vout),
                'sequence': 0xFFFFFFFE if locktime else 0xFFFFFFFF,
                'asset_amount': _asset_utxo_display_amount(utxo, target_asset, asset_units),
                'evr_sats': _asset_utxo_evr_sats(utxo),
            })

    selected = []
    total_asset_amount = Decimal('0')
    total_evr_sats = 0
    for utxo in sorted(gathered, key=lambda u: u['asset_amount'], reverse=True):
        if total_asset_amount >= required_amount:
            break
        selected.append(utxo)
        total_asset_amount += utxo['asset_amount']
        total_evr_sats += utxo['evr_sats']

    if total_asset_amount < required_amount:
        raise Exception(f'Insufficient {target_asset} balance: need {required_amount}, have {total_asset_amount}')

    return selected, total_asset_amount, total_evr_sats

def select_evr_inputs_from_addresses(addresses, required_satoshis, excluded_outpoints=None, locktime=0):
    """Select EVR UTXOs across many addresses for fee funding."""
    excluded = excluded_outpoints or set()
    candidates = []

    for address in addresses:
        utxos = get_address_utxos(address)
        for utxo in utxos:
            asset_name = str(utxo.get('assetName', '')).upper()
            if asset_name not in ('', 'EVR'):
                continue
            txid = utxo.get('txid')
            vout = utxo.get('outputIndex', utxo.get('vout'))
            if not txid or vout is None:
                continue
            outpoint = (txid, int(vout))
            if outpoint in excluded:
                continue
            candidates.append({
                'txid': txid,
                'vout': int(vout),
                'sequence': 0xFFFFFFFE if locktime else 0xFFFFFFFF,
                'satoshis': _normalize_utxo_satoshis(utxo),
            })

    selected = []
    total = 0
    for utxo in sorted(candidates, key=lambda u: u['satoshis'], reverse=True):
        if total >= required_satoshis:
            break
        selected.append(utxo)
        total += utxo['satoshis']

    if total < required_satoshis:
        raise Exception(f'Insufficient EVR for fees: need {required_satoshis} sats, have {total}')

    return selected, total

def get_asset_units(asset_name):
    """Get asset precision (units) from chain metadata."""
    data = rpc.getassetdata(normalize_asset_name(asset_name))
    if not isinstance(data, dict):
        raise Exception(f'Invalid getassetdata response for {asset_name}')
    units = int(data.get('units', 0))
    if units < 0 or units > 8:
        raise Exception(f'Invalid units for {asset_name}: {units}')
    return units

def normalize_asset_amount(asset_name, amount_decimal):
    """Normalize a display-unit asset amount to declared asset precision."""
    units = get_asset_units(asset_name)
    normalized = amount_decimal.quantize(Decimal(10) ** -units)
    if normalized != amount_decimal:
        raise Exception(f'Amount precision exceeds {units} decimal places for {asset_name}')
    return normalized

def create_and_send_asset_raw(from_addresses, asset_change_address, evr_change_address, to_address, asset_name, amount_decimal, wif_keys):
    """Create, sign, and broadcast an asset transfer using raw-transaction RPC only."""
    normalized_asset = normalize_asset_name(asset_name)
    amount_normalized = normalize_asset_amount(normalized_asset, amount_decimal)
    if amount_normalized <= 0:
        raise Exception('Asset amount must be greater than zero')
    if evr_change_address in (asset_change_address, to_address):
        raise Exception('EVR change address must be distinct from asset output addresses')

    asset_inputs, total_asset_amount, total_input_sats = select_asset_inputs(
        from_addresses,
        normalized_asset,
        amount_normalized,
    )

    asset_change_amount = total_asset_amount - amount_normalized
    last_error = None
    base_fee_rate = get_network_fee_rate()

    for fee_step in range(ASSET_TXFEE_MAX_STEPS):
        fee_rate_evr_per_kb = base_fee_rate + (ASSET_TXFEE_PER_KB_STEP * fee_step)
        try:
            selected_inputs = list(asset_inputs)
            selected_sats = int(total_input_sats)

            for _ in range(4):
                transfer_map = OrderedDict()
                if asset_change_amount > 0:
                    transfer_map[asset_change_address] = Decimal(str(asset_change_amount))
                transfer_map[to_address] = Decimal(str(transfer_map.get(to_address, Decimal('0')))) + amount_normalized

                tentative_outputs = OrderedDict()
                if selected_sats >= DUST_THRESHOLD_SATS:
                    tentative_outputs[evr_change_address] = evr_output_value(to_evr(selected_sats))
                for address, asset_amount in transfer_map.items():
                    tentative_outputs[address] = {'transfer': {normalized_asset: float(asset_amount)}}

                rpc_inputs = [{'txid': u['txid'], 'vout': u['vout'], 'sequence': u['sequence']} for u in selected_inputs]
                tentative_raw_tx = rpc.createrawtransaction(rpc_inputs, tentative_outputs)
                fee_sats = to_satoshis(
                    estimate_fee_for_raw_tx(
                        tentative_raw_tx,
                        len(selected_inputs),
                        minimum_fee=Decimal('0'),
                        fee_per_kb_override=fee_rate_evr_per_kb,
                    )
                )
                if selected_sats >= fee_sats:
                    break

                required_extra = fee_sats - selected_sats
                excluded = {(u['txid'], u['vout']) for u in selected_inputs}
                extra_inputs, extra_total = select_evr_inputs_from_addresses(from_addresses, required_extra, excluded_outpoints=excluded)
                selected_inputs.extend(extra_inputs)
                selected_sats += int(extra_total)
            else:
                raise Exception('Unable to fund EVR fee for asset transfer')

            transfer_map = OrderedDict()
            if asset_change_amount > 0:
                transfer_map[asset_change_address] = Decimal(str(asset_change_amount))
            transfer_map[to_address] = Decimal(str(transfer_map.get(to_address, Decimal('0')))) + amount_normalized

            outputs = OrderedDict()
            if selected_sats > 0:
                outputs[evr_change_address] = evr_output_value(to_evr(selected_sats))

            for address, asset_amount in transfer_map.items():
                outputs[address] = {'transfer': {normalized_asset: float(asset_amount)}}

            rpc_inputs = [{'txid': u['txid'], 'vout': u['vout'], 'sequence': u['sequence']} for u in selected_inputs]
            raw_tx = rpc.createrawtransaction(rpc_inputs, outputs)
            fee_sats = to_satoshis(
                estimate_fee_for_raw_tx(
                    raw_tx,
                    len(selected_inputs),
                    minimum_fee=Decimal('0'),
                    fee_per_kb_override=fee_rate_evr_per_kb,
                )
            )
            if selected_sats < fee_sats:
                raise Exception(f'Insufficient EVR for fees: need {fee_sats} sats, have {selected_sats}')

            evr_change_sats = selected_sats - fee_sats
            outputs = OrderedDict()
            if evr_change_sats >= DUST_THRESHOLD_SATS:
                outputs[evr_change_address] = evr_output_value(to_evr(evr_change_sats))
            for address, asset_amount in transfer_map.items():
                outputs[address] = {'transfer': {normalized_asset: float(asset_amount)}}

            raw_tx = rpc.createrawtransaction(rpc_inputs, outputs)
            signed_tx = sign_raw_transaction(raw_tx, wif_keys)
            output_evr_sats = sum(
                to_satoshis(value)
                for value in outputs.values()
                if not isinstance(value, dict)
            )
            txid = broadcast_transaction(signed_tx, {
                'fee_rate_evr_per_kb': fee_rate_evr_per_kb,
                'input_evr_sats': selected_sats,
                'output_evr_sats': output_evr_sats,
                'target_fee_sats': fee_sats,
            })

            return {
                'txid': txid,
                'raw_tx': raw_tx,
                'signed_tx': signed_tx,
                'fee_sats': fee_sats,
                'asset_amount': str(amount_normalized),
            }
        except Exception as e:
            last_error = e
            if 'min relay fee not met' in str(e).lower():
                logger.warning(f'Asset fee retry at {fee_rate_evr_per_kb} EVR/kB failed: {e}')
                continue
            raise

    if last_error:
        raise last_error
    raise Exception('Failed to create asset transfer transaction')

# ============================================================================
# DISCORD BOT SETUP
# ============================================================================

class ChannelLockedTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # Channel lock is optional - only enforce if CHANNEL_LOCK_ENABLED is True
        if not CHANNEL_LOCK_ENABLED or interaction.channel_id in ALLOWED_CHANNEL_IDS:
            return True
        msg = f"Wrong room for that one — bring your commands to {ALLOWED_CHANNEL_MENTIONS}."
        await interaction.response.send_message(embed=embed_message('🚪 WRONG CHANNEL', msg, RED), ephemeral=True)
        return False

intents = discord.Intents.all()
# Everything works with slash commands, so what people write is none of the bot's business.
intents.message_content = False
bot = commands.Bot(command_prefix=commands.when_mentioned, intents=intents, tree_cls=ChannelLockedTree)

# ============================================================================
# HELPER FUNCTIONS
# ============================================================================

NETWORK_NOTE = {
    'mainnet': 'Mainnet: these coins are real.',
    'testnet': 'Testnet: free coins, only for testing.',
}

def network_embed(name, value, color):
    """An embed about coins, which says whether they are real."""
    return embed_message(name, value, color).set_footer(text=NETWORK_NOTE[NETWORK])

def embed_message(name, value, color):
    """Create Discord embed"""
    return discord.Embed(title=name, description=value, color=color)

async def show_error(interaction, title, msg):
    """Show an error whether or not the interaction was answered already."""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed_message(title, msg, RED), ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed_message(title, msg, RED), ephemeral=True)
    except (discord.HTTPException, aiohttp.ClientError) as exc:
        logger.warning(f'Could not show an error for interaction {interaction.id}: {exc}')

async def node_request(interaction, function, *args):
    """Run a function that calls the node off the event loop. Returns None once an error was shown."""
    try:
        return await asyncio.to_thread(function, *args)
    except NodeError as exc:
        logger.error(f'Node request failed. {exc}')
        await show_error(interaction, '⚠️ EVRMORE NETWORK', exc.user_message)
        return None

def get_total_balance(addresses):
    """Get the spendable EVR balance of several addresses together."""
    return sum((get_address_balance(address) for address in addresses), Decimal('0'))

def send_one_at_a_time(send, *args):
    with SEND_LOCK:
        return send(*args)

def get_address_balance(address):
    """Get the spendable native EVR balance for an address."""
    utxos = call_with_addresses(rpc.getaddressutxos, {'addresses': [address]})

    if not isinstance(utxos, list):
        raise Exception(f'Unexpected UTXO response for {address}: {type(utxos).__name__}')

    balance_sats = sum(
        _normalize_utxo_satoshis(utxo)
        for utxo in utxos
        if str(utxo.get('assetName', '')).upper() in ('', 'EVR')
    )
    return to_evr(balance_sats)

def get_asset_balances(addresses):
    """Get asset balances for a list of addresses using listassetbalancesbyaddress"""
    balances = {}
    failed_addresses = []

    for address in addresses:
        try:
            # Evrmore RPC expects a single address argument for this method.
            result = rpc.listassetbalancesbyaddress(address)

            if isinstance(result, dict):
                # Documented shape: {"ASSET": qty, ...}
                for asset_name, amount in result.items():
                    if asset_name is None:
                        continue
                    amount_decimal = Decimal(str(amount))
                    if amount_decimal > 0:
                        balances[asset_name] = balances.get(asset_name, Decimal('0')) + amount_decimal
            elif isinstance(result, list):
                # Backward-compat: some providers may return a list of objects.
                for item in result:
                    asset_name = item.get('name') or item.get('assetName')
                    amount_decimal = Decimal(str(item.get('amount', 0)))
                    if asset_name and amount_decimal > 0:
                        balances[asset_name] = balances.get(asset_name, Decimal('0')) + amount_decimal
        except NodeError:
            raise
        except Exception as e:
            logger.debug(f'Error getting asset balances for {address}: {e}')
            failed_addresses.append(address)

    if not failed_addresses:
        return balances

    # Recover only addresses whose asset-balance RPC failed.
    asset_units_cache = {}
    for address in failed_addresses:
        try:
            utxos = get_address_utxos(address, asset_name='*')
            for utxo in utxos:
                asset_name = utxo.get('assetName')
                if not asset_name or asset_name == 'EVR':
                    continue

                if asset_name not in asset_units_cache:
                    asset_units_cache[asset_name] = get_asset_units(asset_name)
                amount_decimal = _asset_utxo_display_amount(
                    utxo,
                    asset_name,
                    asset_units_cache[asset_name],
                )

                if amount_decimal > 0:
                    balances[asset_name] = balances.get(asset_name, Decimal('0')) + amount_decimal
        except NodeError:
            # An unreachable node must not look like an empty vault.
            raise
        except Exception as fallback_error:
            logger.debug(f'Fallback error for {address}: {fallback_error}')
            continue
    
    return balances

def is_valid_address(address):
    """Validate EVR address"""
    try:
        result = rpc.validateaddress(address)
        return result.get('isvalid', False)
    except NodeError:
        raise
    except Exception:
        return False

def is_valid_amount(amount):
    """Validate amount"""
    return isinstance(amount, (int, float)) and math.isfinite(amount) and amount > 0

def current_time():
    """Get current UTC time"""
    return datetime.utcnow().strftime('%a, %b/%d/%Y - %H:%M:%S UTC')

def extract_discord_user_id(value):
    """Extract Discord user ID from <@id>, <@!id>, or raw numeric ID."""
    if value is None:
        return None

    text = str(value).strip()
    mention_match = re.fullmatch(r'<@!?(\d+)>', text)
    if mention_match:
        return mention_match.group(1)

    if text.isdigit():
        return text

    return None

def is_proxy_whitelist_error(error_obj):
    """Detect rpc-proxy whitelist denial errors."""
    if error_obj is None:
        return False
    return 'not in whitelist' in str(error_obj).lower()

def extract_vout_addresses(vout_entry):
    """Extract destination addresses from a verbose tx vout entry."""
    script = vout_entry.get('scriptPubKey', {}) if isinstance(vout_entry, dict) else {}
    addresses = []

    single = script.get('address')
    if isinstance(single, str) and single:
        addresses.append(single)

    many = script.get('addresses')
    if isinstance(many, list):
        addresses.extend([a for a in many if isinstance(a, str) and a])

    # Preserve order while removing duplicates.
    return list(dict.fromkeys(addresses))

def get_address_txids(addresses):
    """Fetch transaction IDs for a set of addresses (newest first)."""
    result = call_with_addresses(rpc.getaddresstxids, {'addresses': addresses})

    if not isinstance(result, list):
        return []

    txids = []
    for item in result:
        if isinstance(item, str):
            txids.append(item)
        elif isinstance(item, dict):
            txid = item.get('txid')
            if isinstance(txid, str):
                txids.append(txid)

    # Most nodes return oldest -> newest for this endpoint; normalize to newest first.
    txids = list(dict.fromkeys(txids))
    txids.reverse()
    return txids

def format_tx_time(tx):
    """Render tx time in UTC if available."""
    stamp = tx.get('blocktime') or tx.get('time')
    if not stamp:
        return 'Unknown'
    try:
        return datetime.utcfromtimestamp(int(stamp)).strftime('%Y-%m-%d %H:%M:%S UTC')
    except Exception:
        return 'Unknown'

def summarize_transaction(txid, address_set, tx_cache, prev_tx_cache):
    """Build a summary for a transaction relative to a user's address set."""
    if txid in tx_cache:
        tx = tx_cache[txid]
    else:
        tx = rpc.getrawtransaction(txid, True)
        tx_cache[txid] = tx

    received = Decimal('0')
    sent = Decimal('0')

    for vout in tx.get('vout', []):
        vout_addrs = extract_vout_addresses(vout)
        if any(addr in address_set for addr in vout_addrs):
            received += Decimal(str(vout.get('value', 0)))

    for vin in tx.get('vin', []):
        prev_txid = vin.get('txid')
        prev_vout_index = vin.get('vout')
        if not prev_txid or prev_vout_index is None:
            continue

        if prev_txid in prev_tx_cache:
            prev_tx = prev_tx_cache[prev_txid]
        else:
            prev_tx = rpc.getrawtransaction(prev_txid, True)
            prev_tx_cache[prev_txid] = prev_tx

        prev_outputs = prev_tx.get('vout', [])
        if not isinstance(prev_outputs, list) or prev_vout_index >= len(prev_outputs):
            continue

        spent_output = prev_outputs[prev_vout_index]
        spent_addrs = extract_vout_addresses(spent_output)
        if any(addr in address_set for addr in spent_addrs):
            sent += Decimal(str(spent_output.get('value', 0)))

    net = received - sent
    if net > 0:
        direction = 'IN'
        amount = net
    elif net < 0:
        direction = 'OUT'
        amount = -net
    else:
        direction = 'SELF'
        amount = Decimal('0')

    reported_confirmations = int(tx.get('confirmations', 0) or 0)
    if reported_confirmations < 0:
        confirmations = reported_confirmations
        status = 'CONFLICTED'
    elif reported_confirmations > 0 and tx.get('blockhash'):
        confirmations = reported_confirmations
        status = 'CONFIRMED'
    else:
        confirmations = 0
        status = 'PENDING'

    return {
        'txid': txid,
        'direction': direction,
        'amount': amount,
        'confirmations': confirmations,
        'status': status,
        'time': format_tx_time(tx),
    }

class TransactionsPageSelect(discord.ui.Select):
    def __init__(self, parent_view):
        self.parent_view = parent_view
        super().__init__(
            placeholder='Jump to page...',
            min_values=1,
            max_values=1,
            options=self._build_options(parent_view)
        )

    @staticmethod
    def _build_options(parent_view):
        total_pages = parent_view.total_pages
        active_page = parent_view.page_index
        total_txs = len(parent_view.txids)
        options = []
        for i in range(min(total_pages, 25)):
            start = (i * 5) + 1
            end = min((i + 1) * 5, total_txs)
            label = f'Page {i + 1}'
            description = f'Transactions {start}-{end}'
            options.append(discord.SelectOption(
                label=label,
                description=description,
                value=str(i),
                default=(i == active_page)
            ))
        return options

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.parent_view.owner_id:
            msg = 'This transaction view belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return

        self.parent_view.page_index = int(self.values[0])
        self.parent_view.refresh_select_options()
        await self.parent_view.update_message(interaction)

class TransactionsView(View):
    def __init__(self, owner_id, addresses, txids):
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.addresses = addresses
        self.address_set: Set[str] = set(addresses)
        self.txids = txids
        self.page_size = 5
        self.page_index = 0
        self.total_pages = max(1, math.ceil(len(self.txids) / self.page_size))
        self.tx_cache: Dict[str, dict] = {}
        self.prev_tx_cache: Dict[str, dict] = {}
        self.message: Optional[discord.Message] = None

        self.page_select = TransactionsPageSelect(self)
        self.add_item(self.page_select)
        self._sync_button_state()

    def refresh_select_options(self):
        self.page_select.options = self.page_select._build_options(self)

    def _slice_for_page(self):
        start = self.page_index * self.page_size
        end = start + self.page_size
        return self.txids[start:end]

    def _sync_button_state(self):
        first_page = self.page_index <= 0
        last_page = self.page_index >= (self.total_pages - 1)
        self.first.disabled = first_page
        self.prev.disabled = first_page
        self.next.disabled = last_page
        self.last.disabled = last_page

    async def build_embed(self):
        embed = discord.Embed(
            title='📜 TRANSACTION HISTORY',
            color=PURPLE,
            description=f'Address scope: `{len(self.addresses)}` tracked addresses'
        )

        page_txids = self._slice_for_page()
        if not page_txids:
            embed.description = 'No transactions found yet for your wallet.'
            return embed

        for txid in page_txids:
            try:
                tx = await asyncio.to_thread(
                    summarize_transaction, txid, self.address_set, self.tx_cache, self.prev_tx_cache
                )
                amount_str = f"{tx['amount'].quantize(Decimal('0.00000001'), rounding=ROUND_DOWN)} EVR"
                line1 = f"{tx['direction']} • {amount_str} • {tx['status']} ({tx['confirmations']} conf)"
                line2 = f"{tx['time']}"
                line3 = f"`{txid}`"
                value = f'{line1}\n{line2}\n{line3}'
            except NodeError:
                raise
            except Exception as e:
                logger.error(f'Failed to summarize tx {txid}: {e}')
                value = f'Could not decode transaction details.\n`{txid}`'

            embed.add_field(name='Transaction', value=value, inline=False)

        total_txs = len(self.txids)
        start = (self.page_index * self.page_size) + 1
        end = min((self.page_index + 1) * self.page_size, total_txs)
        embed.set_footer(text=f'Page {self.page_index + 1}/{self.total_pages} • Showing {start}-{end} of {total_txs}')
        return embed

    async def update_message(self, interaction: discord.Interaction):
        # Discord waits three seconds for an answer, and the node can take longer.
        if not interaction.response.is_done():
            await interaction.response.defer()
        self._sync_button_state()
        try:
            embed = await self.build_embed()
        except NodeError as exc:
            logger.error(f'Transaction page failed. {exc}')
            await show_error(interaction, '⚠️ EVRMORE NETWORK', exc.user_message)
            return
        await interaction.edit_original_response(embed=embed, view=self)

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass

    @discord.ui.button(label='Newest', style=discord.ButtonStyle.secondary, row=1)
    async def first(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            msg = 'This transaction view belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return
        self.page_index = 0
        self.refresh_select_options()
        await self.update_message(interaction)

    @discord.ui.button(label='Prev', style=discord.ButtonStyle.primary, row=1)
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            msg = 'This transaction view belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return
        self.page_index = max(0, self.page_index - 1)
        self.refresh_select_options()
        await self.update_message(interaction)

    @discord.ui.button(label='Next', style=discord.ButtonStyle.primary, row=1)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            msg = 'This transaction view belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return
        self.page_index = min(self.total_pages - 1, self.page_index + 1)
        self.refresh_select_options()
        await self.update_message(interaction)

    @discord.ui.button(label='Oldest', style=discord.ButtonStyle.secondary, row=1)
    async def last(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            msg = 'This transaction view belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return
        self.page_index = self.total_pages - 1
        self.refresh_select_options()
        await self.update_message(interaction)

    @discord.ui.button(label='Refresh', style=discord.ButtonStyle.success, row=1)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            msg = 'This transaction view belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return

        await interaction.response.defer()
        txids = await node_request(interaction, get_address_txids, self.addresses)
        if txids is None:
            return
        self.txids = txids
        self.total_pages = max(1, math.ceil(len(self.txids) / self.page_size))
        self.page_index = min(self.page_index, self.total_pages - 1)
        self.refresh_select_options()
        await self.update_message(interaction)

async def open_transactions_panel(interaction: discord.Interaction, user: discord.abc.User):
    """Load and render the paginated transaction history panel."""
    wallet = HDWalletManager(user.id)
    addresses = wallet.get_all_addresses()

    # Ensure we always include the primary receive address.
    primary = wallet.get_address()
    if primary not in addresses:
        addresses.insert(0, primary)

    txids = await node_request(interaction, get_address_txids, addresses)
    if txids is None:
        return
    if not txids:
        msg = f'{user.mention}, no transactions found yet for your wallet.'
        await interaction.followup.send(embed=embed_message('📭 NO TRANSACTIONS', msg, RED), ephemeral=True)
        return

    view = TransactionsView(owner_id=user.id, addresses=addresses, txids=txids)
    embed = await view.build_embed()
    sent_message = await interaction.followup.send(embed=embed, view=view, ephemeral=True)
    view.message = sent_message

# ============================================================================
# DISCORD COMMANDS
# ============================================================================

@bot.tree.command(name='menu', description='Open the interactive control panel')
async def menu_slash(interaction: discord.Interaction):
    user = interaction.user
    uuid = user.id
    wallet = HDWalletManager(uuid)
    
    class MenuView(View):
        @discord.ui.button(label='Balance Check', emoji='💰', style=discord.ButtonStyle.primary)
        async def balance(self, interaction: discord.Interaction, button: discord.ui.button):
            # Get all user addresses
            addresses = wallet.get_all_addresses()
            if not addresses:
                msg = 'No addresses found. Try /deposit first!'
                await interaction.response.send_message(embed=embed_message('⚠️ ERROR', msg, RED), ephemeral=True)
                return
            
            if not await acknowledge_interaction(interaction):
                return

            try:
                total_balance = await node_request(interaction, get_total_balance, addresses)
                if total_balance is None:
                    return
                msg = f'{user.mention}, your vault is sitting at **{total_balance} $EVR**. Not bad.'
                await interaction.followup.send(embed=network_embed('💰 BALANCE', msg, GREEN), ephemeral=True)
            except Exception as e:
                logger.error(f'Balance check error: {e}', exc_info=True)
                msg = 'Something glitched in the vault. Try again in a moment!'
                await show_error(interaction, '⚠️ ERROR', msg)
        
        @discord.ui.button(label='Asset Vault', emoji='🎒', style=discord.ButtonStyle.primary)
        async def asset_balance(self, interaction: discord.Interaction, button: discord.ui.button):
            addresses = wallet.get_all_addresses()
            if not addresses:
                msg = 'No addresses found. Try /deposit first!'
                await interaction.response.send_message(embed=embed_message('⚠️ ERROR', msg, RED), ephemeral=True)
                return
            
            if not await acknowledge_interaction(interaction):
                return

            asset_balances = await node_request(interaction, get_asset_balances, addresses)
            if asset_balances is None:
                return
            logger.debug(f'Asset balances found: {asset_balances}')
            
            # Filter out EVR from asset balances - only show non-EVR assets
            non_evr_assets = {asset: balance for asset, balance in asset_balances.items() if asset != 'EVR'}
            
            if non_evr_assets and len(non_evr_assets) > 0:
                embeds = []
                label = asset_labeler(non_evr_assets)
                for asset, balance in non_evr_assets.items():
                    msg = f'{label(asset)} — **{balance}**'
                    embeds.append(embed_message('🎒 ASSET VAULT', msg, GREEN))
                # Discord takes at most ten embeds in a message.
                for start in range(0, len(embeds), 10):
                    await interaction.followup.send(embeds=embeds[start:start + 10], ephemeral=True)
            else:
                msg = f'{user.mention}, your vault is empty for now — time to change that.'
                await interaction.followup.send(embed=embed_message('🎒 ASSET VAULT', msg, RED), ephemeral=True)
        
        @discord.ui.button(label='Deposit', emoji='📥', style=discord.ButtonStyle.secondary)
        async def deposit(self, interaction: discord.Interaction, button: discord.ui.button):
            address = wallet.get_address()
            msg = f'{user.mention}, this is your door in. Send $EVR or assets straight here:'
            embed = discord.Embed(color=PURPLE)
            embed.add_field(name='📥 DEPOSIT ADDRESS', value=f'`{address}`', inline=False)
            embed.set_image(url=QR(address))
            embed.set_footer(text=f'{address}\n{NETWORK_NOTE[NETWORK]}')
            await interaction.response.send_message(content=msg, embed=embed, ephemeral=True)

        @discord.ui.button(label='Transactions', emoji='📜', style=discord.ButtonStyle.secondary)
        async def transactions(self, interaction: discord.Interaction, button: discord.ui.button):
            if not await acknowledge_interaction(interaction):
                return

            try:
                await open_transactions_panel(interaction, interaction.user)
            except NodeError as exc:
                logger.error(f'Transactions menu button failed. {exc}')
                await show_error(interaction, '⚠️ EVRMORE NETWORK', exc.user_message)
            except Exception as e:
                logger.error(f'Transactions menu button error: {e}', exc_info=True)
                msg = 'Could not load transaction history right now. Try again in a moment.'
                await interaction.followup.send(embed=embed_message('⚠️ ERROR', msg, RED), ephemeral=True)

        @discord.ui.button(label='DeFi Tome', emoji='📗', style=discord.ButtonStyle.success)
        async def defi_tome(self, interaction: discord.Interaction, button: discord.ui.button):
            await open_tome_panel(interaction)
    
    view = MenuView()
    intro = discord.Embed(
        title='⚡ EVRMORE BOT — CONTROL PANEL',
        description=f'{user.mention}, you\'ve got the keys. Pick a move below and let\'s go.',
        color=PURPLE
    )
    await interaction.response.send_message(embed=intro, view=view, ephemeral=True)

@bot.tree.command(name='deposit', description='Get your deposit address for $EVR and assets')
async def deposit_slash(interaction: discord.Interaction):
    user = interaction.user
    wallet = HDWalletManager(user.id)
    address = wallet.get_address()
    msg = f'{user.mention}, this is your door in. Send $EVR or assets straight here:'
    embed = discord.Embed(color=PURPLE)
    embed.add_field(name='📥 DEPOSIT ADDRESS', value=f'`{address}`', inline=False)
    embed.set_image(url=QR(address))
    embed.set_footer(text=f'{address}\n{NETWORK_NOTE[NETWORK]}')
    await interaction.response.send_message(content=msg, embed=embed, ephemeral=True)

@bot.tree.command(name='backup', description='Get your wallet backup phrase (KEEP THIS SECRET!)')
async def backup_slash(interaction: discord.Interaction):
    user = interaction.user

    wallet = HDWalletManager(user.id)
    mnemonic = wallet.get_backup_phrase()
    msg = f'**⚠️ KEEP THIS SECRET ⚠️**\n\nYour backup phrase:\n```\n{mnemonic}\n```\n\nNever share this with anyone!'
    await interaction.response.send_message(embed=embed_message('🔐 WALLET BACKUP', msg, RED), ephemeral=True)

class SendEvrModal(Modal, title='Send EVR'):
    destination = TextInput(
        label='Destination Address',
        placeholder='EVR address',
        required=True,
        max_length=128,
    )
    amount = TextInput(
        label='Amount (EVR)',
        placeholder='10.0',
        required=True,
        max_length=32,
    )

    def __init__(self, owner_id):
        super().__init__()
        self.owner_id = int(owner_id)

    async def on_submit(self, interaction: discord.Interaction):
        user = interaction.user
        if user.id != self.owner_id:
            msg = 'This send form belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return

        raw_destination = str(self.destination.value).strip()
        raw_amount = str(self.amount.value).strip()

        try:
            amount = float(raw_amount)
        except ValueError:
            msg = 'Amount must be a valid number.'
            await interaction.response.send_message(embed=embed_message('ERROR', msg, RED), ephemeral=True)
            return

        if not is_valid_amount(amount):
            msg = 'Give me a real amount to work with!'
            await interaction.response.send_message(embed=embed_message('ERROR', msg, RED), ephemeral=True)
            return

        if not await acknowledge_interaction(interaction):
            return

        to_address = raw_destination

        address_ok = await node_request(interaction, is_valid_address, to_address)
        if address_ok is None:
            return
        if not address_ok:
            msg = "That address doesn't look right — give it another look!"
            await interaction.followup.send(embed=embed_message('ERROR', msg, RED), ephemeral=True)
            return

        wallet = HDWalletManager(user.id)
        from_address = wallet.get_address()
        wif = wallet.get_wif()

        try:
            result = await node_request(
                interaction, send_one_at_a_time, create_and_send_evr, from_address, to_address, amount, [wif]
            )
            if result is None:
                return
            txid = result['txid']
            logger.info(f'{user.name}#{user.id} sent {amount} EVR to {to_address} TX: {txid}')
            recipient_display = f'`{to_address}`'
            msg = f'{user.mention} just sent `{amount}` $EVR to {recipient_display}.\nTXID: `{txid}`'
            await interaction.followup.send(embed=network_embed('💸 SEND COMPLETE', msg, GREEN), ephemeral=True)
        except Exception as e:
            logger.error(f'Send error: {e}', exc_info=True)
            msg = f'Something snapped: {str(e)}'
            await interaction.followup.send(embed=embed_message('ERROR', msg, RED), ephemeral=True)

class SendEvrToUserModal(Modal, title='Send EVR to User'):
    def __init__(self, owner_id, recipient_user_id, recipient_display, destination_address):
        super().__init__()
        self.owner_id = int(owner_id)
        self.recipient_user_id = str(recipient_user_id)
        self.recipient_display = str(recipient_display)
        self.destination_address = str(destination_address).strip()

        self.destination = TextInput(
            label='Destination Address (Auto-Filled)',
            default=self.destination_address,
            required=True,
            max_length=128,
        )
        self.amount = TextInput(
            label='Amount (EVR)',
            placeholder='10.0',
            required=True,
            max_length=32,
        )
        self.add_item(self.destination)
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction):
        user = interaction.user
        if user.id != self.owner_id:
            msg = 'This send form belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return

        raw_amount = str(self.amount.value).strip()
        try:
            amount = float(raw_amount)
        except ValueError:
            msg = 'Amount must be a valid number.'
            await interaction.response.send_message(embed=embed_message('ERROR', msg, RED), ephemeral=True)
            return

        if not is_valid_amount(amount):
            msg = 'Give me a real amount to work with!'
            await interaction.response.send_message(embed=embed_message('ERROR', msg, RED), ephemeral=True)
            return

        if not await acknowledge_interaction(interaction):
            return

        to_address = self.destination_address

        wallet = HDWalletManager(user.id)
        from_address = wallet.get_address()
        wif = wallet.get_wif()

        try:
            result = await node_request(
                interaction, send_one_at_a_time, create_and_send_evr, from_address, to_address, amount, [wif]
            )
            if result is None:
                return
            txid = result['txid']
            logger.info(f'{user.name}#{user.id} sent {amount} EVR to {to_address} TX: {txid}')
            msg = f"{user.mention} just sent `{amount}` $EVR to {self.recipient_display}.\nTXID: `{txid}`"
            await interaction.followup.send(embed=network_embed('💸 SEND COMPLETE', msg, GREEN), ephemeral=True)
        except Exception as e:
            logger.error(f'Send error: {e}', exc_info=True)
            msg = f'Something snapped: {str(e)}'
            await interaction.followup.send(embed=embed_message('ERROR', msg, RED), ephemeral=True)

class SendEvrUserSelect(discord.ui.UserSelect):
    def __init__(self, owner_id):
        self.owner_id = int(owner_id)
        super().__init__(placeholder='Choose a user to send EVR to...', min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            msg = 'This send menu belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return

        selected_user = self.values[0]
        recipient_display = f'<@{selected_user.id}>'
        try:
            target_wallet = HDWalletManager(selected_user.id)
            to_address = target_wallet.get_address()
        except Exception as e:
            logger.error(f'Failed to resolve selected user {selected_user.id}: {e}')
            msg = "Couldn't generate a vault address for that user right now. Try again in a moment!"
            await interaction.response.send_message(embed=embed_message('ERROR', msg, RED), ephemeral=True)
            return

        await interaction.response.send_modal(
            SendEvrToUserModal(self.owner_id, selected_user.id, recipient_display, to_address)
        )

class SendEvrRecipientView(View):
    def __init__(self, owner_id):
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.add_item(SendEvrUserSelect(owner_id))

    @discord.ui.button(label='Use Address Instead', emoji='🏷️', style=discord.ButtonStyle.secondary)
    async def manual_address(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            msg = 'This send menu belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return
        await interaction.response.send_modal(SendEvrModal(self.owner_id))

# Names of assets. TOME0808/SUB is shown as SUB with its type beside it, the same as on DeFi Tome.
# Only for display: sending and links always use the full name.
def read_asset_name(full):
    """The short name, the type and what the asset belongs to. EVR has no type."""
    full = str(full or '').strip()
    *above, last = full.rstrip('!').split('/')
    last = last.lstrip('$#')
    sign = '#' if '#' in last else '~'
    owner, _, tag = last.partition(sign)
    if full.upper() == 'EVR':
        kind = ''
    elif full.endswith('!'):
        kind = 'Control'
    elif full.startswith('$'):
        kind = 'Restricted'
    elif full.startswith('#'):
        kind = 'Sub tag' if above else 'Tag'
    elif tag:
        kind = 'Channel' if sign == '~' else 'Unique'
    else:
        kind = 'Sub' if above else 'Main'
    name = last
    if tag:
        above.append(owner)
        # GALLERY#1 would only leave "1", which says nothing.
        name = tag if any(letter.isalpha() for letter in tag) else f'{owner} #{tag}'
    return name, kind, ' › '.join(part.lstrip('$#') for part in above)

def asset_labeler(shown=()):
    """A function that writes asset names for one message.

    shown: every full name in that message. Two different assets can share a short name, and then
    each also says what it belongs to.
    """
    short_names = [read_asset_name(full)[0] for full in {*shown}]

    def label(*names, code=True):
        """One name, or the two names of a market."""
        parts = [read_asset_name(full) for full in names]
        places = [(name, f'in {under}') for name, _, under in parts if under and short_names.count(name) > 1]
        if len({place for _, place in places}) > 1:
            notes = [f'{name} {place}' for name, place in places]
        else:
            notes = [place for _, place in places[:1]]
        about = ', '.join(filter(None, [' / '.join(kind for _, kind, _ in parts if kind), *notes]))
        text = '/'.join(name for name, _, _ in parts)
        return (f'`{text}`' if code else text) + (f' ({about})' if about else '')

    return label

def full_name_note(full):
    """The full name, for where people send something. Empty when the short name is all there is."""
    return '' if read_asset_name(full)[0] == full else f'\nFull name: `{full}`'

class SendAssetModal(Modal, title='Send Asset'):
    destination = TextInput(
        label='Destination Address',
        placeholder='EVR address',
        required=True,
        max_length=128,
    )
    amount = TextInput(
        label='Amount (asset units)',
        placeholder='1.0',
        required=True,
        max_length=32,
    )

    def __init__(self, owner_id, asset_name):
        super().__init__()
        self.owner_id = int(owner_id)
        self.asset_name = normalize_asset_name(asset_name)

    async def on_submit(self, interaction: discord.Interaction):
        user = interaction.user
        if user.id != self.owner_id:
            msg = 'This send form belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return

        raw_destination = str(self.destination.value).strip()
        raw_amount = str(self.amount.value).strip()

        if not self.asset_name:
            await interaction.response.send_message(embed=embed_message('ERROR', 'Asset name is required.', RED), ephemeral=True)
            return

        try:
            amount_decimal = Decimal(raw_amount)
        except InvalidOperation:
            await interaction.response.send_message(embed=embed_message('ERROR', 'Amount must be a valid number.', RED), ephemeral=True)
            return

        if amount_decimal <= 0:
            await interaction.response.send_message(embed=embed_message('ERROR', 'Amount must be greater than zero.', RED), ephemeral=True)
            return

        if not await acknowledge_interaction(interaction):
            return

        to_address = raw_destination

        address_ok = await node_request(interaction, is_valid_address, to_address)
        if address_ok is None:
            return
        if not address_ok:
            await interaction.followup.send(embed=embed_message('ERROR', "That address doesn't look right — give it another look!", RED), ephemeral=True)
            return

        wallet = HDWalletManager(user.id)
        from_addresses = wallet.get_all_addresses()
        primary = wallet.get_address()
        if primary not in from_addresses:
            from_addresses.insert(0, primary)
        if not from_addresses:
            from_addresses = [primary]

        # Fast balance sanity check before RPC submit.
        balances = await node_request(interaction, get_asset_balances, from_addresses)
        if balances is None:
            return
        available = Decimal(str(balances.get(self.asset_name, Decimal('0'))))
        if available < amount_decimal:
            msg = f'Insufficient {asset_labeler()(self.asset_name)} balance. Need {amount_decimal}, have {available}.'
            await interaction.followup.send(embed=embed_message('ERROR', msg, RED), ephemeral=True)
            return

        try:
            evr_change_index = 1 if wallet.get_address(index=1) != to_address else 2
            evr_change_address = wallet.get_address(index=evr_change_index)
            result = await node_request(
                interaction,
                send_one_at_a_time,
                create_and_send_asset_raw,
                from_addresses,
                primary,
                evr_change_address,
                to_address,
                self.asset_name,
                amount_decimal,
                wallet.get_all_wifs(),
            )
            if result is None:
                return
            txid = result['txid']
        except Exception as e:
            logger.error(f'Asset send error ({self.asset_name}): {e}')
            if is_proxy_whitelist_error(e):
                msg = (
                    f'Asset raw-transaction workflow is blocked by this RPC proxy whitelist for {self.asset_name}. '
                    'Ask the proxy operator to allow raw transaction methods '
                    '(getaddressutxos, getassetdata, createrawtransaction, signrawtransaction, sendrawtransaction).'
                )
            else:
                msg = (
                    f'Asset raw-transaction send failed for {self.asset_name}: {e}'
                )
            await interaction.followup.send(embed=embed_message('ERROR', msg, RED), ephemeral=True)
            return

        logger.info(f'{user.name}#{user.id} sent {amount_decimal} {self.asset_name} to {to_address} TX: {txid}')
        recipient_display = f'`{to_address}`'
        msg = f'{user.mention} just sent `{amount_decimal}` {asset_labeler()(self.asset_name)} to {recipient_display}.{full_name_note(self.asset_name)}\nTXID: `{txid}`'
        await interaction.followup.send(embed=network_embed('✅ ASSET SEND COMPLETE', msg, GREEN), ephemeral=True)

class SendAssetToUserModal(Modal, title='Send Asset to User'):
    def __init__(self, owner_id, asset_name, recipient_display, destination_address):
        super().__init__()
        self.owner_id = int(owner_id)
        self.asset_name = normalize_asset_name(asset_name)
        self.recipient_display = str(recipient_display)
        self.destination_address = str(destination_address).strip()

        self.destination = TextInput(
            label='Destination Address (Auto-Filled)',
            default=self.destination_address,
            required=True,
            max_length=128,
        )
        self.amount = TextInput(
            label='Amount (asset units)',
            placeholder='1.0',
            required=True,
            max_length=32,
        )
        self.add_item(self.destination)
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction):
        user = interaction.user
        if user.id != self.owner_id:
            msg = 'This send form belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return

        raw_amount = str(self.amount.value).strip()

        if not self.asset_name:
            await interaction.response.send_message(embed=embed_message('ERROR', 'Asset name is required.', RED), ephemeral=True)
            return

        try:
            amount_decimal = Decimal(raw_amount)
        except InvalidOperation:
            await interaction.response.send_message(embed=embed_message('ERROR', 'Amount must be a valid number.', RED), ephemeral=True)
            return

        if amount_decimal <= 0:
            await interaction.response.send_message(embed=embed_message('ERROR', 'Amount must be greater than zero.', RED), ephemeral=True)
            return

        if not await acknowledge_interaction(interaction):
            return

        to_address = self.destination_address
        address_ok = await node_request(interaction, is_valid_address, to_address)
        if address_ok is None:
            return
        if not address_ok:
            await interaction.followup.send(embed=embed_message('ERROR', "That address doesn't look right — give it another look!", RED), ephemeral=True)
            return

        wallet = HDWalletManager(user.id)
        from_addresses = wallet.get_all_addresses()
        primary = wallet.get_address()
        if primary not in from_addresses:
            from_addresses.insert(0, primary)
        if not from_addresses:
            from_addresses = [primary]

        balances = await node_request(interaction, get_asset_balances, from_addresses)
        if balances is None:
            return
        available = Decimal(str(balances.get(self.asset_name, Decimal('0'))))
        if available < amount_decimal:
            msg = f'Insufficient {asset_labeler()(self.asset_name)} balance. Need {amount_decimal}, have {available}.'
            await interaction.followup.send(embed=embed_message('ERROR', msg, RED), ephemeral=True)
            return

        try:
            evr_change_index = 1 if wallet.get_address(index=1) != to_address else 2
            evr_change_address = wallet.get_address(index=evr_change_index)
            result = await node_request(
                interaction,
                send_one_at_a_time,
                create_and_send_asset_raw,
                from_addresses,
                primary,
                evr_change_address,
                to_address,
                self.asset_name,
                amount_decimal,
                wallet.get_all_wifs(),
            )
            if result is None:
                return
            txid = result['txid']
        except Exception as e:
            logger.error(f'Asset send error ({self.asset_name}): {e}')
            if is_proxy_whitelist_error(e):
                msg = (
                    f'Asset raw-transaction workflow is blocked by this RPC proxy whitelist for {self.asset_name}. '
                    'Ask the proxy operator to allow raw transaction methods '
                    '(getaddressutxos, getassetdata, createrawtransaction, signrawtransaction, sendrawtransaction).'
                )
            else:
                msg = (
                    f'Asset raw-transaction send failed for {self.asset_name}: {e}'
                )
            await interaction.followup.send(embed=embed_message('ERROR', msg, RED), ephemeral=True)
            return

        logger.info(f'{user.name}#{user.id} sent {amount_decimal} {self.asset_name} to {to_address} TX: {txid}')
        msg = f'{user.mention} just sent `{amount_decimal}` {asset_labeler()(self.asset_name)} to {self.recipient_display}.{full_name_note(self.asset_name)}\nTXID: `{txid}`'
        await interaction.followup.send(embed=network_embed('✅ ASSET SEND COMPLETE', msg, GREEN), ephemeral=True)

class SendAssetUserSelect(discord.ui.UserSelect):
    def __init__(self, owner_id, asset_name):
        self.owner_id = int(owner_id)
        self.asset_name = normalize_asset_name(asset_name)
        super().__init__(placeholder='Choose a user to send this asset to...', min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            msg = 'This send menu belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return

        selected_user = self.values[0]
        recipient_display = f'<@{selected_user.id}>'
        try:
            target_wallet = HDWalletManager(selected_user.id)
            to_address = target_wallet.get_address()
        except Exception as e:
            logger.error(f'Failed to resolve selected user {selected_user.id}: {e}')
            msg = "Couldn't generate a vault address for that user right now. Try again in a moment!"
            await interaction.response.send_message(embed=embed_message('ERROR', msg, RED), ephemeral=True)
            return

        await interaction.response.send_modal(
            SendAssetToUserModal(self.owner_id, self.asset_name, recipient_display, to_address)
        )

class SendAssetRecipientView(View):
    def __init__(self, owner_id, asset_name):
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.asset_name = normalize_asset_name(asset_name)
        self.add_item(SendAssetUserSelect(owner_id, asset_name))

    @discord.ui.button(label='Use Address Instead', emoji='🏷️', style=discord.ButtonStyle.secondary)
    async def manual_address(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            msg = 'This send menu belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return
        await interaction.response.send_modal(SendAssetModal(self.owner_id, self.asset_name))

class SendAssetSelect(discord.ui.Select):
    def __init__(self, owner_id, asset_balances):
        self.owner_id = int(owner_id)
        sorted_assets = sorted(asset_balances.items(), key=lambda item: item[0])
        options = []
        label = asset_labeler(asset_balances)
        for asset_name, balance in sorted_assets[:25]:
            balance_str = str(Decimal(str(balance)).quantize(Decimal('0.00000001'), rounding=ROUND_DOWN))
            options.append(discord.SelectOption(
                label=label(asset_name, code=False)[:100],
                description=(f'Balance: {balance_str}' + full_name_note(asset_name).replace('\n', '. ').replace('`', ''))[:100],
                value=asset_name,
            ))

        super().__init__(
            placeholder='Select an asset to send...',
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            msg = 'This send menu belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return
        asset_name = self.values[0]
        msg = f'Pick a recipient for {asset_labeler()(asset_name)}, or choose address mode.{full_name_note(asset_name)}'
        await interaction.response.send_message(
            embed=embed_message('🧪 SEND ASSET', msg, PURPLE),
            view=SendAssetRecipientView(self.owner_id, asset_name),
            ephemeral=True,
        )

class SendAssetSelectView(View):
    def __init__(self, owner_id, asset_balances):
        super().__init__(timeout=300)
        self.add_item(SendAssetSelect(owner_id, asset_balances))

class SendMenuView(View):
    def __init__(self, owner_id):
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    @discord.ui.button(label='EVR', emoji='💸', style=discord.ButtonStyle.primary)
    async def send_evr(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            msg = 'This send menu belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return
        msg = 'Pick a recipient from the user picker, or choose address mode.'
        await interaction.response.send_message(
            embed=embed_message('💸 SEND EVR', msg, PURPLE),
            view=SendEvrRecipientView(self.owner_id),
            ephemeral=True,
        )

    @discord.ui.button(label='Asset', emoji='🧪', style=discord.ButtonStyle.secondary)
    async def send_asset(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            msg = 'This send menu belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return

        if not await acknowledge_interaction(interaction):
            return

        wallet = HDWalletManager(interaction.user.id)
        addresses = wallet.get_all_addresses()
        primary = wallet.get_address()
        if primary not in addresses:
            addresses.insert(0, primary)

        balances = await node_request(interaction, get_asset_balances, addresses)
        if balances is None:
            return
        asset_balances = {
            name: amount
            for name, amount in balances.items()
            if name and name != 'EVR' and Decimal(str(amount)) > 0
        }

        if not asset_balances:
            msg = 'No non-EVR assets found in your wallet yet.'
            await interaction.followup.send(embed=embed_message('🎒 NO ASSETS', msg, RED), ephemeral=True)
            return

        total_assets = len(asset_balances)
        description = 'Choose an asset to continue.'
        if total_assets > 25:
            description += f' Showing first 25 of {total_assets} assets.'

        embed = embed_message('🧪 ASSET SEND', description, PURPLE)
        await interaction.followup.send(
            embed=embed,
            view=SendAssetSelectView(self.owner_id, asset_balances),
            ephemeral=True,
        )

@bot.tree.command(name='send', description='Open send menu for EVR and assets')
async def send_slash(interaction: discord.Interaction):
    user = interaction.user

    if not await acknowledge_interaction(interaction):
        return

    try:
        # Said here, so that nobody fills in a form for nothing.
        if await node_request(interaction, check_can_send) is None:
            return
        wallet = HDWalletManager(user.id)
        addresses = wallet.get_all_addresses()
        primary = wallet.get_address()
        if primary not in addresses:
            addresses.insert(0, primary)

        total_balance = await node_request(interaction, get_total_balance, addresses)
        if total_balance is None:
            return

        balance_text = total_balance.quantize(Decimal('0.00000001'), rounding=ROUND_DOWN)
        intro = discord.Embed(
            title='💸 SEND PANEL',
            description=(
                f'{user.mention}, pick what you want to send.\n'
                f'Current EVR balance: **{balance_text} EVR**'
            ),
            color=PURPLE,
        )
        intro.set_footer(text=f'{NETWORK_NOTE[NETWORK]}\nEVR and Asset buttons open forms for destination and amount.')

        await interaction.followup.send(embed=intro, view=SendMenuView(user.id), ephemeral=True)
    except Exception as e:
        logger.error(f'Send menu error: {e}', exc_info=True)
        msg = 'Could not open the send panel right now. Try again in a moment.'
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed_message('ERROR', msg, RED), ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed_message('ERROR', msg, RED), ephemeral=True)
        except (discord.HTTPException, aiohttp.ClientError):
            pass

# ============================================================================
# DEFI TOME COMPANION
# ============================================================================

restart_wanted = False

async def follow_site_network():
    """Stop the bot when the site is on the other network. main() then starts it again on that one."""
    global restart_wanted
    network, _can_send = await asyncio.to_thread(tome.site_network)
    if network == NETWORK or restart_wanted:
        return
    restart_wanted = True
    print(f'DeFi Tome switched from {NETWORK} to {network}. Restarting to follow it.', flush=True)
    logger.info(f'Restarting, because DeFi Tome switched from {NETWORK} to {network}')
    # Let a send that already passed its checks finish and tell its sender. New ones are refused.
    await asyncio.to_thread(send_one_at_a_time, lambda: None)
    await asyncio.sleep(2)
    await bot.close()

@tasks.loop(seconds=NETWORK_RETRY_SECONDS)
async def network_loop():
    try:
        await follow_site_network()
    except TomeError as exc:
        # Sends check for themselves, so until the site answers nothing can go wrong.
        logger.warning(f'Could not ask DeFi Tome for its network ({exc.code}): {exc}')
    except Exception:
        # An error that escapes would end the loop until the next restart.
        logger.exception('Following the network of DeFi Tome failed')

TOME_ERRORS = {
    'not_configured': 'DeFi Tome is not hooked up to this bot yet. The bot owner has to switch it on.',
    'invalid_code': 'That code is wrong or has expired. Grab a fresh one on DeFi Tome and try again.',
    'already_linked': (
        'Your Discord is already linked to a different DeFi Tome account. '
        'Run `/unlink` first, then use a new code.'
    ),
    'not_supported': 'This DeFi Tome site does not have this yet. Its owner has to update the site first.',
}

def tome_networks():
    """The network DeFi Tome is on and the one this bot is set to, when they differ."""
    return ('Testnet', 'Mainnet') if NETWORK == 'mainnet' else ('Mainnet', 'Testnet')

def tome_error_embed(error):
    if error.code == 'not_linked':
        msg = (
            'Your DeFi Tome account is not linked yet.\n\n'
            f'1. Open the [companion page]({tome.link_url("/companion/")}) and get a code.\n'
            '2. Come back and run `/link` with it.'
        )
        return embed_message('🔗 LINK YOUR ACCOUNT', msg, PURPLE)
    if error.code == 'other_network':
        site, own = tome_networks()
        about = {'Mainnet': 'where coins are real', 'Testnet': 'where coins are free and only for testing'}
        msg = (
            f'DeFi Tome just switched from {own} to **{site}**, {about[site]}. '
            "I'm restarting to follow it. Try again in a minute.\n\n"
            f'Your coins on {own} are not affected.'
        )
        return embed_message('🔀 SWITCHING NETWORKS', msg, PURPLE)
    msg = TOME_ERRORS.get(error.code, 'DeFi Tome is not answering right now. Try again in a moment.')
    return embed_message('⚠️ DEFI TOME', msg, RED)

async def tome_request(interaction, method, *args):
    """Call DeFi Tome off the event loop. Returns None once an error was shown."""
    if not await acknowledge_interaction(interaction):
        return None
    try:
        return await asyncio.to_thread(method, *args)
    except TomeError as exc:
        logger.warning(f'DeFi Tome request failed ({exc.code}): {exc}')
        await interaction.followup.send(embed=tome_error_embed(exc), ephemeral=True)
        return None

tome_on_other_network = False

def tome_network_report():
    site, own = tome_networks()
    return f'DeFi Tome is on {site}, but this bot is on {own}. It restarts by itself to follow.'

async def poll_tome(method, *args):
    """Call DeFi Tome in the background. Returns None while it is on the other network, logged once."""
    global tome_on_other_network
    try:
        answer = await asyncio.to_thread(method, *args)
    except TomeError as exc:
        if exc.code != 'other_network':
            raise
        if not tome_on_other_network:
            tome_on_other_network = True
            logger.warning(tome_network_report())
        return None
    if tome_on_other_network:
        tome_on_other_network = False
        logger.info('DeFi Tome is on the same network as this bot again.')
    return answer

def build_tome_account_embed(account):
    network = account['network'].capitalize()
    wallet = account['wallet']
    embed = embed_message(
        '📗 YOUR DEFI TOME',
        f'Signed in as **{discord.utils.escape_markdown(account["username"])}** on {network}.',
        GREEN,
    )
    if wallet:
        balance = f'**{wallet["evr_balance"]} EVR**'
        if wallet['balance_updated_at']:
            updated = int(datetime.fromisoformat(wallet['balance_updated_at']).timestamp())
            balance += f'\nChecked <t:{updated}:R>'
        else:
            balance += '\nNot checked yet. Open your portfolio to refresh it.'
    else:
        balance = 'No wallet yet. Open your portfolio to create one.'
    embed.add_field(name='💰 Balance', value=balance, inline=False)

    if account['assets']:
        label = asset_labeler(asset['symbol'] for asset in account['assets'])
        lines = [f'{label(asset["symbol"])} {asset["quantity"]}' for asset in account['assets']]
        hidden = account['asset_count'] - len(lines)
        if hidden > 0:
            lines.append(f'and {hidden} more')
        embed.add_field(name='🎒 Assets', value='\n'.join(lines)[:1024], inline=False)

    paths = account['paths']
    embed.add_field(
        name='🤝 Open trades',
        value=(
            f'[Swap offers]({tome.link_url(paths["offers"])}): {account["open_offers"]}\n'
            f'[Market orders]({tome.link_url(paths["orders"])}): {account["open_orders"]}\n'
            f'[Open portfolio]({tome.link_url(paths["portfolio"])})'
        ),
        inline=False,
    )
    return embed

def build_tome_offers_embed(listing):
    offers = listing['offers']
    more = f'[See all on DeFi Tome]({tome.link_url(listing["path"])})'
    if not offers:
        return embed_message('🤝 SWAPS', f'Nothing up for swap right now. `/bitcoin` shows what is for sale for bitcoin. {more}', PURPLE)
    label = asset_labeler(offer[side] for offer in offers for side in ('offer_token', 'request_token'))
    lines = []
    for offer in offers:
        ends = 'Stays until it is taken down'
        if offer['expires_at']:
            ends = f"Ends <t:{int(datetime.fromisoformat(offer['expires_at']).timestamp())}:R>"
        lines.append(
            f'**{offer["offer_amount"]}** {label(offer["offer_token"])} for '
            f'**{offer["request_amount"]}** {label(offer["request_token"])}\n'
            f'{ends}. {"This one is yours. [Your offers]" if offer.get("is_own") else "[View swap]"}'
            f'({tome.link_url(offer["path"])})'
        )
    return tome_list_embed('🤝 SWAPS', lines, listing['total'], more)

def build_tome_markets_embed(listing):
    markets = listing['markets']
    more = f'[See all on DeFi Tome]({tome.link_url(listing["path"])})'
    if not markets:
        return embed_message('📈 MARKETS', f'No markets are open yet. {more}', PURPLE)
    # A sub asset has a / in its name too, so only the known second name says where the pair splits.
    pairs = [(market['pair'][:-len(market['quote_token']) - 1], market['quote_token']) for market in markets]
    label = asset_labeler(name for pair in pairs for name in pair)
    lines = []
    for market, pair in zip(markets, pairs):
        price = (
            f'**{market["last_price"]}** `{read_asset_name(market["quote_token"])[0]}`'
            if market['last_price'] else 'no trades yet'
        )
        lines.append(f'{label(*pair)} {price}. [Trade]({tome.link_url(market["path"])})')
    return tome_list_embed('📈 MARKETS', lines, listing['total'], more)

def build_tome_bitcoin_embed(listing):
    title = '⚡ FOR SALE FOR BITCOIN'
    more = f'[See all on DeFi Tome]({tome.link_url(listing["path"])})'
    if not listing['offers']:
        return embed_message(title, f'Nothing is for sale for Bitcoin right now. {more}', PURPLE)
    label = asset_labeler(offer['asset'] for offer in listing['offers'])
    lines = []
    for offer in listing['offers']:
        fewest, most = offer['min_quantity'], offer['max_quantity']
        amount = f'{fewest:,}' if fewest == most else f'{fewest:,} to {most:,}'
        line = (
            f'{label(offer["asset"])} **{offer["price_sats"]:,} sats** each, {amount} at a time\n'
            f'Sold by {escape_text(offer["seller"])}'
        )
        # One line, so a note cannot look like another offer.
        note = ' '.join(offer['note'].split())
        if note:
            line += f'\nNote from the seller: {escape_text(note)}'
        lines.append(f'{line}\n[Open to buy]({tome.link_url(offer["path"])})')
    embed = tome_list_embed(title, lines, listing['total'], more)
    kind = (
        'This is real bitcoin, and a payment cannot be undone. ' if listing['network'] == 'mainnet'
        else 'This is a test network: use test bitcoin, never real bitcoin. '
    )
    embed.set_footer(text=(
        'Open an offer and scan the code there with a Bitcoin Lightning wallet to pay. '
        f'Sats are tiny parts of a bitcoin. {kind}'
        'Sellers write their own notes, so only pay on the DeFi Tome page.'
    ))
    return embed

def format_announcement(item, length):
    """Creators write this text, so none of it may act as Discord formatting."""
    message = item['message']
    if len(message) > length:
        message = message[:length].rstrip() + '…'
    lines = [
        f'**{discord.utils.escape_markdown(item["title"])}**',
        discord.utils.escape_markdown(message),
    ]
    if item['link']:
        lines.append(item['link'])
    return '\n'.join(lines)

def build_tome_news_embed(listing):
    more = f'[See all on DeFi Tome]({tome.link_url(listing["path"])})'
    if not listing['announcements']:
        return embed_message('📣 NEWS', f'No news about anything you own or follow. {more}', PURPLE)
    label = asset_labeler(item['asset'] for item in listing['announcements'])
    lines = []
    for item in listing['announcements']:
        posted = int(datetime.fromisoformat(item['created_at']).timestamp())
        lines.append(
            f'{label(item["asset"])} <t:{posted}:R>\n{format_announcement(item, 300)}\n'
            f'[Open]({tome.link_url(item["path"])})'
        )
    return tome_list_embed('📣 NEWS', lines, listing['total'], more)

def build_announcement_embed(item):
    page = tome.link_url(item['path'])
    embed = embed_message(
        f'📣 {asset_labeler()(item["asset"], code=False)}',
        f'{format_announcement(item, 1500)}\n\n[Read it on DeFi Tome]({page})',
        GREEN,
    )
    embed.set_footer(text=(
        'From whoever controls this item. Nobody checked what it says. '
        'You follow it on DeFi Tome and can stop there.'
        + full_name_note(item['asset']).replace('`', '')
    ))
    return embed

async def deliver_announcements():
    """Send waiting announcements to the people who follow them on DeFi Tome."""
    waiting = await poll_tome(tome.deliveries)
    if waiting is None:
        return
    postponed = set()
    for delivery in waiting['deliveries']:
        user_id, item = delivery['discord_user_id'], delivery['announcement']
        # Keep the order: a person's next message waits until the failed one got through.
        if user_id in postponed:
            continue
        try:
            user = bot.get_user(int(user_id)) or await bot.fetch_user(int(user_id))
            await user.send(embed=build_announcement_embed(item))
        except (discord.Forbidden, discord.NotFound):
            logger.info(f'{user_id} does not accept direct messages, skipping announcement {item["id"]}')
        except (discord.HTTPException, aiohttp.ClientError) as exc:
            logger.warning(f'Announcement {item["id"]} for {user_id} will be retried: {exc}')
            postponed.add(user_id)
            continue
        await asyncio.to_thread(tome.mark_delivered, user_id, item['id'])

@tasks.loop(minutes=2)
async def announcement_loop():
    try:
        await deliver_announcements()
    except TomeError as exc:
        logger.warning(f'Could not deliver announcements ({exc.code}): {exc}')
    except Exception:
        # An error that escapes would end the loop until the next restart.
        logger.exception('Delivering announcements failed')

def escape_text(text):
    """People choose this text, so it may not format the message or ping anyone."""
    return discord.utils.escape_mentions(discord.utils.escape_markdown(text))

def build_leaderboard_embed(board, title, closing, by_address=False):
    """by_address: name players by wallet address, never by username. For posts that everyone can read."""
    embed = embed_message(title, closing, GREEN)
    for heading, unit, key in (
        ('🃏 Against the dealer', 'hand', 'dealer'),
        ("♠️ Hold'em", 'game', 'holdem'),
    ):
        lines = []
        for row in board[key]:
            if by_address:
                # An older DeFi Tome sends no address. The username must not stand in for it.
                who = f'`{row["address"]}`' if row.get('address') else 'A player'
            else:
                who = f'**{escape_text(row["name"])}**'
            line = (
                f'{row["place"]}. {who} won {row["won"]} '
                f'{unit}{"" if row["won"] == 1 else "s"}'
            )
            if row.get('paid_won'):
                line += f' ({row["paid_won"]} paid)'
            # Embed fields stop at 1024 characters.
            if len('\n'.join([*lines, line])) > 1024:
                break
            lines.append(line)
        embed.add_field(name=heading, value='\n'.join(lines) or 'No wins yet.', inline=False)
    return embed

def claim_leaderboard_week(channel_id, week):
    """Remember that a week is posted. Returns False when it already was."""
    conn = sqlite3.connect('wallet.db')
    try:
        with conn:
            return conn.execute(
                'INSERT OR IGNORE INTO leaderboard_posts (channel_id, week) VALUES (?, ?)',
                (str(channel_id), week),
            ).rowcount == 1
    finally:
        conn.close()

def release_leaderboard_week(channel_id, week):
    conn = sqlite3.connect('wallet.db')
    try:
        with conn:
            conn.execute(
                'DELETE FROM leaderboard_posts WHERE channel_id = ? AND week = ?', (str(channel_id), week),
            )
    finally:
        conn.close()

async def post_weekly_leaderboard():
    """Post last week's winners to the configured channel, once."""
    board = await poll_tome(tome.leaderboard, 'last_week')
    if board is None or not board['dealer'] and not board['holdem']:
        return
    channel = bot.get_channel(LEADERBOARD_CHANNEL_ID) or await bot.fetch_channel(LEADERBOARD_CHANNEL_ID)
    week = board['starts_at'][:10]
    first_day = datetime.fromisoformat(board['starts_at'])
    embed = build_leaderboard_embed(
        board,
        f'🕹️ ARCADE WINNERS OF THE WEEK FROM {first_day:%B} {first_day.day}',
        f'[See the leaderboard in the DeFi Tome arcade]({tome.link_url(board["path"])})',
        by_address=True,
    )
    embed.set_footer(text='Players can leave this list on the Leaderboard page.')
    # Claim first: if the answer from Discord gets lost, a missing post is better than two.
    if not claim_leaderboard_week(LEADERBOARD_CHANNEL_ID, week):
        return
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as exc:
        # Discord refused these for certain, so nothing was posted and it can be tried again.
        if 400 <= exc.status < 500:
            release_leaderboard_week(LEADERBOARD_CHANNEL_ID, week)
        raise

@tasks.loop(hours=1)
async def leaderboard_loop():
    try:
        await post_weekly_leaderboard()
    except TomeError as exc:
        logger.warning(f'Could not read the leaderboard ({exc.code}): {exc}')
    except (discord.HTTPException, aiohttp.ClientError) as exc:
        logger.warning(f'Could not post the leaderboard to channel {LEADERBOARD_CHANNEL_ID}: {exc}')
    except Exception:
        # An error that escapes would end the loop until the next restart.
        logger.exception('Posting the leaderboard failed')

def tome_list_embed(title, lines, total, more):
    # Embed descriptions stop at 4096 characters; drop whole lines, not half links.
    shown = []
    for line in lines:
        if len('\n\n'.join([*shown, line])) > 3500:
            break
        shown.append(line)
    if total > len(shown):
        shown.append(f'Showing {len(shown)} of {total}.')
    return embed_message(title, '\n\n'.join([*shown, more]), GREEN)

class TomeTopUpView(View):
    """Sends EVR from the Discord wallet to the owner's DeFi Tome wallet."""

    def __init__(self, owner_id, username, address):
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.username = username
        self.address = address

    @discord.ui.button(label='Top up from Discord wallet', emoji='💸', style=discord.ButtonStyle.primary)
    async def top_up(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            msg = 'This panel belongs to someone else.'
            await interaction.response.send_message(embed=embed_message('🔒 ACCESS DENIED', msg, RED), ephemeral=True)
            return
        recipient = f'the DeFi Tome wallet of **{discord.utils.escape_markdown(self.username)}**'
        await interaction.response.send_modal(
            SendEvrToUserModal(self.owner_id, self.owner_id, recipient, self.address)
        )

async def open_tome_panel(interaction):
    account = await tome_request(interaction, tome.account, interaction.user.id)
    if account is None:
        return
    options = {}
    if account['wallet'] and account['wallet']['address']:
        options['view'] = TomeTopUpView(
            interaction.user.id, account['username'], account['wallet']['address'],
        )
    await interaction.followup.send(embed=build_tome_account_embed(account), ephemeral=True, **options)

@bot.tree.command(name='link', description='Link your DeFi Tome account with a code from the site')
@app_commands.describe(code='The code from the Discord companion page on DeFi Tome')
async def link_slash(interaction: discord.Interaction, code: app_commands.Range[str, 1, 32]):
    user = interaction.user
    result = await tome_request(interaction, tome.link, code, user.id, user.name)
    if result is None:
        return
    logger.info(f'{user.id} linked a DeFi Tome account')
    msg = (
        f'You are now linked to **{discord.utils.escape_markdown(result["username"])}** on DeFi Tome.\n\n'
        'Not your account? Someone gave you their code. Run `/unlink` right away.\n\n'
        'Run `/tome` to see your account.'
    )
    await interaction.followup.send(embed=embed_message('🔗 LINKED', msg, GREEN), ephemeral=True)

@bot.tree.command(name='unlink', description='Disconnect your DeFi Tome account')
async def unlink_slash(interaction: discord.Interaction):
    if await tome_request(interaction, tome.unlink, interaction.user.id) is None:
        return
    msg = 'Your DeFi Tome account is disconnected. Your wallets are untouched.'
    await interaction.followup.send(embed=embed_message('🔗 UNLINKED', msg, GREEN), ephemeral=True)

@bot.tree.command(name='tome', description='See your DeFi Tome account and top it up')
async def tome_slash(interaction: discord.Interaction):
    await open_tome_panel(interaction)

@bot.tree.command(name='swaps', description='See what is up for swap on DeFi Tome')
async def swaps_slash(interaction: discord.Interaction):
    listing = await tome_request(interaction, tome.offers, interaction.user.id)
    if listing is not None:
        await interaction.followup.send(embed=build_tome_offers_embed(listing), ephemeral=True)

@bot.tree.command(name='markets', description='See DeFi Tome markets and their last prices')
async def markets_slash(interaction: discord.Interaction):
    listing = await tome_request(interaction, tome.markets)
    if listing is not None:
        await interaction.followup.send(embed=build_tome_markets_embed(listing), ephemeral=True)

@bot.tree.command(name='bitcoin', description='See what you can buy with Bitcoin on DeFi Tome')
async def bitcoin_slash(interaction: discord.Interaction):
    listing = await tome_request(interaction, tome.bitcoin_offers)
    if listing is not None:
        await interaction.followup.send(
            embed=build_tome_bitcoin_embed(listing),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

@bot.tree.command(name='news', description='See news from the creators of what you own on DeFi Tome')
async def news_slash(interaction: discord.Interaction):
    listing = await tome_request(interaction, tome.announcements, interaction.user.id)
    if listing is not None:
        await interaction.followup.send(embed=build_tome_news_embed(listing), ephemeral=True)

@bot.tree.command(name='leaderboard', description='See who wins the most card games in the DeFi Tome arcade')
@app_commands.describe(period='Which wins to count')
@app_commands.choices(period=[
    app_commands.Choice(name='This week', value='week'),
    app_commands.Choice(name='Last week', value='last_week'),
    app_commands.Choice(name='All time', value='all'),
])
async def leaderboard_slash(interaction: discord.Interaction, period: str = 'week'):
    board = await tome_request(interaction, tome.leaderboard, period)
    if board is None:
        return
    title = {'week': 'THIS WEEK', 'last_week': 'LAST WEEK', 'all': 'ALL TIME'}[period]
    more = f'[See more in the DeFi Tome arcade]({tome.link_url(board["path"])})'
    await interaction.followup.send(
        embed=build_leaderboard_embed(board, f'🕹️ ARCADE LEADERBOARD, {title}', more), ephemeral=True,
    )

@bot.tree.command(name='info', description='Learn about the bot')
async def info_slash(interaction: discord.Interaction):
    msg = f"""
        This bot uses HD wallet technology with secure SQLite storage.
        
        **Key Features:**
        - BIP39/BIP44 HD wallet derivation
        - Entropy securely stored in SQLite
        - Raw transaction workflow (no local RPC wallet reliance)
        - MemPool acceptance testing before broadcast
        
        **Commands:**
        `/deposit` - Get your deposit address
        `/backup` - Get your wallet backup phrase
        `/send` - Open the send menu (user picker or direct address mode)
        `/menu` - Open control panel (includes transaction history browser)
        `/link` - Link your DeFi Tome account
        `/unlink` - Disconnect it
        `/tome` - See your DeFi Tome account and top it up
        `/swaps` - See what is up for swap on DeFi Tome
        `/markets` - See DeFi Tome markets
        `/bitcoin` - See what you can buy with Bitcoin on DeFi Tome
        `/news` - See news from the creators of what you own
        `/leaderboard` - See who wins the most card games in the DeFi Tome arcade
        
        *USE ME AT YOUR OWN RISK*
    """
    await interaction.response.send_message(embed=embed_message('📖 INFO', msg, GREEN), ephemeral=True)

def check_node():
    """Say at startup whether the node answers, so setup mistakes show before anyone uses the bot."""
    try:
        height = rpc.getblockcount()
        return True, f'Evrmore node OK: {rpc.address} is at block {height} (network setting: {NETWORK})'
    except (NodeError, RpcError) as exc:
        return False, f'Evrmore node problem: {exc}'

async def check_tome():
    """Say at startup whether DeFi Tome answers and is on the network of this bot."""
    try:
        if await poll_tome(tome.markets) is None:
            return f'DeFi Tome problem: {tome_network_report()}'
    except TomeError as exc:
        report = f'DeFi Tome problem ({exc.code}): {exc}'
        logger.error(report)
        return report
    report = f'DeFi Tome OK: {tome.url} is on the same network as this bot ({NETWORK})'
    logger.info(report)
    return report

# What a server can ask for before it gives someone a role. DeFi Tome sends these facts about a
# person under the same keys (User/social_views.py there).
ROLE_FACTS = [
    {
        'type': 7,  # yes or no
        'key': 'email_confirmed',
        'name': 'Email confirmed',
        'description': 'Has a DeFi Tome account with a confirmed email address',
    },
    {
        'type': 6,  # a date, compared as at least so many days ago
        'key': 'member_since',
        'name': 'Days on DeFi Tome',
        'description': 'Days since the DeFi Tome account was opened',
    },
]

async def register_role_facts():
    """Tell Discord which facts exist. Without this, a role can't ask for a DeFi Tome account."""
    route = discord.http.Route(
        'PUT', '/applications/{application_id}/role-connections/metadata', application_id=bot.application_id,
    )
    try:
        await bot.http.request(route, json=ROLE_FACTS)
    except (discord.HTTPException, aiohttp.ClientError) as exc:
        logger.warning(f'Discord did not take the facts for linked roles: {exc}')

commands_registered = False

async def register_commands():
    """Tell Discord which commands exist, once for all servers.

    Older versions also registered them for each server. Discord keeps both and shows each command twice, so what is
    left of that is removed.
    """
    global commands_registered
    if commands_registered:
        return
    try:
        await bot.tree.sync()
    except (discord.HTTPException, aiohttp.ClientError) as exc:
        # The copies in the servers may be all that works now, so they stay until the next try.
        logger.error(f'Discord did not take the commands: {exc}')
        return
    commands_registered = True
    for guild in bot.guilds:
        try:
            if await bot.tree.fetch_commands(guild=guild):
                # Nothing is registered for single servers here, so this sends an empty list.
                await bot.tree.sync(guild=guild)
                logger.info(f'Removed the second copy of every command from server {guild.id}.')
        except (discord.HTTPException, aiohttp.ClientError) as exc:
            commands_registered = False
            logger.warning(f'Could not remove the second copy of the commands from server {guild.id}: {exc}')

node_checked = False

@bot.event
async def on_ready():
    global node_checked
    if not node_checked:
        node_checked = True
        ok, report = await asyncio.to_thread(check_node)
        logger.log(logging.INFO if ok else logging.ERROR, report)
        print(report)
        if tome.enabled:
            print(await check_tome())
            await register_role_facts()
    # on_ready runs again after a reconnect.
    if tome.enabled and not network_loop.is_running():
        network_loop.start()
    if tome.enabled and not announcement_loop.is_running():
        announcement_loop.start()
    if tome.enabled and LEADERBOARD_CHANNEL_ID and not leaderboard_loop.is_running():
        leaderboard_loop.start()
    await register_commands()
    print('Bot is ready for use!')

@bot.event
async def on_message(message):
    """Ignore messages. The site's privacy policy says that the bot does not keep them."""

@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    logger.error(f'Command "{interaction.command.name if interaction.command else "?"}" blew up: {error}', exc_info=error)
    msg = "Something snapped in the vault's wiring. Give it a beat and try again."
    embed = embed_message('⚠️ SYSTEM ERROR', msg, RED)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except (discord.HTTPException, aiohttp.ClientError):
        pass

def main():
    bot.run(TOKEN)
    if restart_wanted:
        # The same process with the same settings, so start.sh, stop.sh and Docker notice nothing.
        os.execv(sys.executable, [sys.executable, *sys.argv])

if __name__ == '__main__':
    main()
