import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('TOKEN', 'test-token')
os.environ.setdefault('PASSWORD', 'test-password')

import discord_bot

OLD_TABLE = '''
    CREATE TABLE address_cache (
        user_id TEXT,
        account INTEGER DEFAULT 0,
        addr_index INTEGER DEFAULT 0,
        is_change INTEGER DEFAULT 0,
        address TEXT NOT NULL,
        wif TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, account, addr_index, is_change)
    )
'''


class WalletNetworkTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)

    def query(self, sql, *args):
        conn = sqlite3.connect('wallet.db')
        try:
            with conn:
                return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def wallet(self, network, user_id=5):
        patcher = patch.object(discord_bot, 'NETWORK', network)
        patcher.start()
        self.addCleanup(patcher.stop)
        return discord_bot.HDWalletManager(user_id)

    def old_database(self, *rows):
        """A database from before the network was stored. Rows: user, index, is_change, address, key."""
        self.query('DROP TABLE IF EXISTS address_cache')
        self.query(OLD_TABLE)
        for row in rows:
            self.query(
                'INSERT INTO address_cache (user_id, addr_index, is_change, address, wif, created_at) '
                "VALUES (?, ?, ?, ?, ?, '2026-01-02 03:04:05')", *row,
            )

    def rows(self, columns='user_id, account, addr_index, is_change, address, wif, created_at'):
        return self.query(f'SELECT {columns} FROM address_cache ORDER BY user_id, addr_index, is_change')

    def test_each_network_has_its_own_address_and_key(self):
        discord_bot.init_wallet_db()
        found = {}
        for network, prefixes in (('testnet', 'mn'), ('mainnet', 'E'), ('testnet', 'mn'), ('mainnet', 'E')):
            wallet = self.wallet(network)
            pair = (wallet.get_address(), wallet.get_wif())
            derived = wallet._derive_address()
            # assertTrue, so that a failure never prints a key.
            self.assertTrue(pair == (derived.address(), derived.wif()))
            self.assertTrue(found.setdefault(network, pair) == pair)
            self.assertIn(pair[0][0], prefixes)
            self.assertEqual(wallet.get_all_addresses(), [pair[0]])
            self.assertTrue(wallet.get_all_wifs() == [pair[1]])
        self.assertEqual(len(self.rows()), 2)

    def test_old_rows_are_kept_and_used_on_their_own_network(self):
        discord_bot.init_wallet_db()
        test_address = self.wallet('testnet').get_address()
        main_address = self.wallet('mainnet').get_address(index=1)
        # The keys are made up, to see that rows are read back and not derived again.
        self.old_database(
            ('5', 0, 0, test_address, 'key-a'), ('5', 1, 0, main_address, 'key-b'),
            ('5', 2, 0, 'not an address', 'key-c'), ('5', 0, 1, test_address, 'key-d'),
        )
        before = self.rows()
        for _ in range(2):
            discord_bot.init_wallet_db()
            self.assertEqual(self.rows(), before)
        self.assertEqual(
            [row[0] for row in self.rows('network')], ['testnet', 'testnet', 'mainnet', 'unknown'],
        )
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name = 'address_cache_old'"), [])

        wallet = self.wallet('testnet')
        self.assertEqual((wallet.get_address(), wallet.get_wif()), (test_address, 'key-a'))
        self.assertEqual(wallet.get_all_addresses(), [test_address])
        wallet = self.wallet('mainnet')
        self.assertEqual((wallet.get_address(index=1), wallet.get_wif(index=1)), (main_address, 'key-b'))
        self.assertEqual(wallet.get_address()[0], 'E')
        self.assertEqual(wallet.get_all_addresses(), [wallet.get_address(), main_address])
        # Nothing was replaced on the way.
        self.assertTrue(set(before) <= set(self.rows()))

    def test_a_failed_migration_changes_nothing(self):
        self.old_database(('5', 0, 0, 'x', 'key-a'), ('6', 0, 0, 'y', 'key-b'))
        before = self.rows()
        with patch.object(discord_bot, 'address_network', side_effect=RuntimeError('broken')):
            with self.assertRaises(sqlite3.OperationalError):
                discord_bot.init_wallet_db()
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name = 'address_cache_old'"), [])
        discord_bot.init_wallet_db()
        self.assertEqual(self.rows(), before)

    def test_prefix_tells_the_network(self):
        for prefix, network in ((0x21, 'mainnet'), (0x6f, 'testnet'), (0x00, 'unknown')):
            address = discord_bot.b58encode_check(bytes([prefix]) + bytes(20)).decode()
            self.assertEqual(discord_bot.address_network(address), network)
        for address in ('', '0OIl', 'mbroken'):
            self.assertEqual(discord_bot.address_network(address), 'unknown')


if __name__ == '__main__':
    unittest.main()
