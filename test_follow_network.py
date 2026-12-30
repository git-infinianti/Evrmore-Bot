import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault('TOKEN', 'test-token')
os.environ.setdefault('PASSWORD', 'test-password')

import discord_bot
from defitome import TomeClient, TomeError
from evrnode import NodeError


class ChoosingTests(unittest.TestCase):
    def test_the_site_decides_and_the_bot_waits_for_its_answer(self):
        site = Mock(enabled=True)
        site.site_network.side_effect = [TomeError('unavailable', 'down')] * 3 + [('mainnet', True)]
        with patch.object(discord_bot.time, 'sleep') as sleep, patch('builtins.print') as shown:
            self.assertEqual(discord_bot.choose_network(site, 'testnet'), 'mainnet')
        self.assertEqual(sleep.call_count, 3)
        self.assertEqual(shown.call_count, 1)

    def test_without_a_site_the_configuration_decides(self):
        self.assertEqual(discord_bot.choose_network(TomeClient('', '', 'x'), 'mainnet'), 'mainnet')

    def test_an_unclear_answer_is_no_network(self):
        client = TomeClient('http://site.example', 'key', 'testnet')
        for body in ({}, {'network': 'other', 'can_send': True}, {'network': 'mainnet'}):
            with self.subTest(body), patch.object(client, '_request', return_value=body):
                self.assertRaises(TomeError, client.site_network)

    def test_each_network_has_its_own_node(self):
        both = {
            'RPC_TESTNET_URL': 'http://t:1', 'RPC_MAINNET_URL': 'http://m:1', 'RPC_URL': 'http://old:1',
            'RPC_USER': 'u', 'PASSWORD': 'p', 'RPC_MAINNET_USER': 'mu', 'RPC_MAINNET_PASSWORD': 'mp',
        }
        choose = discord_bot.node_settings
        self.assertEqual(choose(both, {}, 'testnet', 'testnet'), {'url': 'http://t:1', 'user': 'u', 'password': 'p'})
        self.assertEqual(choose(both, {}, 'mainnet', 'testnet'), {'url': 'http://m:1', 'user': 'mu', 'password': 'mp'})
        # A single address belongs to the network in configuration.json, never to the other one.
        old, config = {'RPC_URL': 'http://old:1'}, {'rpcurl': 'http://conf:1'}
        self.assertEqual(choose(old, config, 'testnet', 'testnet')['url'], 'http://old:1')
        self.assertEqual(choose(old, config, 'mainnet', 'testnet')['url'], 'http://127.0.0.1:8819')


class SendGuardTests(unittest.TestCase):
    def setUp(self):
        self.tome, self.rpc = Mock(enabled=True), Mock(address='http://node')
        self.rpc.getblockchaininfo.return_value = {'chain': 'main'}
        self.rpc.testmempoolaccept.return_value = [{'allowed': True}]
        self.rpc.signrawtransaction.return_value = {'complete': True, 'hex': '00'}
        for name, value in (('tome', self.tome), ('rpc', self.rpc), ('NETWORK', 'mainnet')):
            patcher = patch.object(discord_bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_sends_while_everything_agrees(self):
        self.tome.site_network.return_value = ('mainnet', True)
        discord_bot.sign_raw_transaction('00', ['key'])
        discord_bot.broadcast_transaction('00')
        self.rpc.sendrawtransaction.assert_called_once_with('00')

    def test_nothing_is_signed_or_sent_when_in_doubt(self):
        for answer, chain, expected in (
            (('testnet', True), 'main', 'switched to Testnet'),
            (('mainnet', False), 'main', 'switched off'),
            (TomeError('unavailable', 'down'), 'main', "can't reach DeFi Tome"),
            (('mainnet', True), 'test', "isn't set up right"),
        ):
            with self.subTest(expected):
                self.tome.site_network.side_effect = [answer, answer]
                self.rpc.getblockchaininfo.return_value = {'chain': chain}
                for act in (lambda: discord_bot.sign_raw_transaction('00', ['key']),
                            lambda: discord_bot.broadcast_transaction('00')):
                    with self.assertRaises(NodeError) as caught:
                        act()
                    self.assertIn(expected, caught.exception.user_message)
                    self.assertFalse(caught.exception.maybe_delivered)
        self.rpc.signrawtransaction.assert_not_called()
        self.rpc.sendrawtransaction.assert_not_called()

    def test_a_switch_between_signing_and_sending_is_noticed(self):
        self.tome.site_network.side_effect = [('mainnet', True), ('testnet', True)]
        signed = discord_bot.sign_raw_transaction('00', ['key'])
        self.assertRaises(NodeError, discord_bot.broadcast_transaction, signed)
        self.rpc.sendrawtransaction.assert_not_called()


class FollowTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_bot_closes_once_when_the_site_switches(self):
        tome, bot = Mock(), Mock(close=AsyncMock())
        with patch.object(discord_bot, 'tome', tome), patch.object(discord_bot, 'bot', bot), \
                patch.object(discord_bot, 'NETWORK', 'testnet'), patch.object(discord_bot, 'restart_wanted', False), \
                patch.object(discord_bot.asyncio, 'sleep', AsyncMock()), patch('builtins.print'), \
                patch.object(discord_bot.os, 'execv') as execv:
            tome.site_network.return_value = ('testnet', True)
            await discord_bot.network_loop.coro()
            discord_bot.main()
            execv.assert_not_called()
            tome.site_network.side_effect = TomeError('unavailable', 'down')
            await discord_bot.network_loop.coro()
            bot.close.assert_not_awaited()
            tome.site_network.side_effect = None
            tome.site_network.return_value = ('mainnet', True)
            await discord_bot.network_loop.coro()
            await discord_bot.network_loop.coro()
            bot.close.assert_awaited_once()
            discord_bot.main()
            execv.assert_called_once()


if __name__ == '__main__':
    unittest.main()
