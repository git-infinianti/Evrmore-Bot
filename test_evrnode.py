import json
import os
import socket
import threading
import unittest
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault('TOKEN', 'test-token')
os.environ.setdefault('PASSWORD', 'test-password')

import discord_bot
import evrnode
from evrnode import NodeClient, NodeError, RpcError

SECRET = 'hunter2-secret'


class FakeNode:
    """Answers every call with one fixed reply, the way an Evrmore node would.

    status None closes the connection without an answer.
    """

    def __init__(self, status, body=b'', content_type='text/html', delay=None):
        self.requests = []
        node = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body_in = self.rfile.read(int(self.headers['Content-Length']))
                node.requests.append((dict(self.headers), json.loads(body_in)))
                if delay:
                    delay.wait(5)
                if status is None or delay:
                    self.close_connection = True
                    return
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}'

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()


def reply(result=None, error=None):
    return json.dumps({'result': result, 'error': error, 'id': 'x'}).encode()


class NodeFailureTests(unittest.TestCase):
    def failure(self, node, **client):
        with node, self.assertRaises(NodeError) as caught:
            NodeClient(node.url, **client).getaddressutxos({'addresses': [SECRET]})
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertNotIn('http', caught.exception.user_message)
        return caught.exception

    def test_missing_login(self):
        error = self.failure(FakeNode(401))
        self.assertIn('HTTP 401', str(error))
        self.assertIn('Set RPC_USER and PASSWORD', str(error))
        self.assertEqual(error.user_message, evrnode.SETUP)

    def test_wrong_login(self):
        error = self.failure(FakeNode(401), user='me', password=SECRET)
        self.assertIn('refused the login', str(error))

    def test_address_not_allowed(self):
        self.assertIn('rpcallowip', str(self.failure(FakeNode(403))))

    def test_wrong_path(self):
        self.assertIn('HTTP 404', str(self.failure(FakeNode(404))))

    def test_queue_full(self):
        error = self.failure(FakeNode(500, b'Work queue depth exceeded'))
        self.assertEqual(error.user_message, evrnode.BUSY)
        self.assertFalse(error.maybe_delivered)

    def test_starting(self):
        body = reply(error={'code': -28, 'message': 'Loading block index...'})
        error = self.failure(FakeNode(500, body))
        self.assertEqual(error.user_message, evrnode.STARTING)

    def test_address_index_off(self):
        body = reply(error={'code': -5, 'message': 'No information available for address'})
        self.assertIn('addressindex=1', str(self.failure(FakeNode(500, body))))

    def test_other_answers_that_are_not_json_rpc(self):
        for status, body in ((200, b''), (200, b'<html>'), (200, b'[]'), (502, b'<html>'), (503, b'{"message": "x"}')):
            with self.subTest(status=status, body=body):
                self.assertIn(f'HTTP {status}', str(self.failure(FakeNode(status, body))))

    def test_dropped_connection(self):
        error = self.failure(FakeNode(None))
        self.assertIn('closed the connection without answering', str(error))
        self.assertTrue(error.maybe_delivered)

    def test_no_answer_in_time(self):
        release = threading.Event()
        node = FakeNode(200, delay=release)
        with node:
            with self.assertRaises(NodeError) as caught:
                NodeClient(node.url, timeout=0.2).getblockcount()
            release.set()
        self.assertIn('no answer within', str(caught.exception))
        self.assertTrue(caught.exception.maybe_delivered)

    def test_nothing_listening(self):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        with self.assertRaises(NodeError) as caught:
            NodeClient(f'http://127.0.0.1:{port}').getblockcount()
        self.assertIn('refused the connection', str(caught.exception))
        self.assertFalse(caught.exception.maybe_delivered)

    def test_bad_url_does_not_leak_its_login(self):
        for url in (f'me:{SECRET}@127.0.0.1:8819', f'http://me:{SECRET}@127.0.0.1:bad', '127.0.0.1:8819', ''):
            with self.subTest(url=url), self.assertRaises(NodeError) as caught:
                NodeClient(url).getblockcount()
            self.assertNotIn(SECRET, str(caught.exception))

    def test_node_error_reply_is_kept(self):
        with FakeNode(500, reply(error={'code': -8, 'message': 'bad amount'})) as node:
            with self.assertRaisesRegex(RpcError, 'bad amount'):
                NodeClient(node.url).getblockcount()

    def test_success(self):
        with FakeNode(200, reply(result=7)) as node:
            self.assertEqual(NodeClient(node.url).getblockcount(), 7)


class SettingsTests(unittest.TestCase):
    def test_env_url_wins(self):
        url = discord_bot.choose_rpc_url('http://a:1', {'rpc-url': 'http://b:1'}, 'testnet')
        self.assertEqual(url, 'http://a:1')

    def test_public_servers_in_old_settings_are_ignored(self):
        public = 'https://evr-rpc-testnet.evrmorecoin.org/rpc'
        for config in ({}, {'rpcurl': public}, {'rpc-url': public}):
            with self.subTest(config=config):
                self.assertEqual(discord_bot.choose_rpc_url(public, config, 'testnet'), 'http://127.0.0.1:18819')
                self.assertEqual(discord_bot.choose_rpc_url(None, config, 'mainnet'), 'http://127.0.0.1:8819')
        own = {'rpcurl': 'http://192.0.2.7:18819'}
        self.assertEqual(discord_bot.choose_rpc_url(public, own, 'testnet'), 'http://192.0.2.7:18819')
        self.assertTrue(discord_bot.is_public_server('evr-rpc-mainnet.evrmorecoin.org/rpc'))

    def test_own_node_in_rpcurl_is_used(self):
        config = {'rpcurl': 'http://127.0.0.1:18819'}
        self.assertEqual(discord_bot.choose_rpc_url(None, config, 'testnet'), 'http://127.0.0.1:18819')


def fake_interaction():
    interaction = Mock()
    interaction.user.id = 1
    interaction.user.mention = '<@1>'
    done = {'value': False}

    async def answer(*args, **kwargs):
        done['value'] = True

    interaction.response.is_done = Mock(side_effect=lambda: done['value'])
    interaction.response.defer = AsyncMock(side_effect=answer)
    interaction.response.send_message = AsyncMock(side_effect=answer)
    interaction.followup.send = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    return interaction


class MenuTests(unittest.IsolatedAsyncioTestCase):
    async def press(self, node, button, addresses=('addr',)):
        wallet = Mock()
        wallet.get_all_addresses.return_value = list(addresses)
        wallet.get_address.return_value = addresses[0]
        with node, patch.object(discord_bot, 'HDWalletManager', return_value=wallet), \
                patch.object(discord_bot, 'rpc', NodeClient(node.url)):
            menu = fake_interaction()
            await discord_bot.menu_slash.callback(menu)
            view = menu.response.send_message.call_args.kwargs['view']
            press = fake_interaction()
            await next(c for c in view.children if c.label == button).callback(press)
        press.response.defer.assert_awaited()
        press.followup.send.assert_awaited_once()
        return press.followup.send.call_args.kwargs['embed'].description

    async def test_every_button_explains_a_node_failure(self):
        for button in ('Balance Check', 'Asset Vault', 'Transactions'):
            with self.subTest(button=button):
                node = FakeNode(401)
                self.assertEqual(await self.press(node, button), evrnode.SETUP)
                self.assertEqual(len(node.requests), 1, 'a dead node is asked once')

    async def test_balance_adds_up_addresses(self):
        body = reply(result=[{'assetName': 'EVR', 'satoshis': 150000000}])
        self.assertIn('3', await self.press(FakeNode(200, body), 'Balance Check', ('a', 'b')))

    async def test_send_menu_explains_a_node_failure(self):
        wallet = Mock()
        wallet.get_all_addresses.return_value = ['addr']
        wallet.get_address.return_value = 'addr'
        interaction = fake_interaction()
        with FakeNode(None) as node, patch.object(discord_bot, 'HDWalletManager', return_value=wallet), \
                patch.object(discord_bot, 'rpc', NodeClient(node.url)):
            await discord_bot.send_slash.callback(interaction)
        shown = interaction.followup.send.call_args.kwargs['embed'].description
        self.assertEqual(shown, evrnode.UNAVAILABLE)

    async def test_transaction_page_explains_a_node_failure(self):
        with FakeNode(503) as node, patch.object(discord_bot, 'rpc', NodeClient(node.url)):
            view = discord_bot.TransactionsView(1, ['addr'], ['txid'])
            interaction = fake_interaction()
            await view.update_message(interaction)
        interaction.edit_original_response.assert_not_awaited()
        shown = interaction.followup.send.call_args.kwargs['embed'].description
        self.assertEqual(shown, evrnode.UNAVAILABLE)


class SendTests(unittest.TestCase):
    def test_lost_answer_warns_that_the_send_may_have_gone_through(self):
        rpc = Mock()
        rpc.testmempoolaccept.return_value = [{'allowed': True}]
        rpc.sendrawtransaction.side_effect = NodeError('lost', maybe_delivered=True)
        with patch.object(discord_bot, 'rpc', rpc), self.assertRaises(NodeError) as caught:
            discord_bot.broadcast_transaction('00')
        self.assertIn('before you send again', caught.exception.user_message)

    def test_unreachable_precheck_sends_nothing(self):
        rpc = Mock()
        rpc.testmempoolaccept.side_effect = NodeError('down', maybe_delivered=True)
        with patch.object(discord_bot, 'rpc', rpc), self.assertRaises(NodeError):
            discord_bot.broadcast_transaction('00')
        rpc.sendrawtransaction.assert_not_called()

    def test_first_error_survives_the_list_fallback(self):
        method = Mock(side_effect=[RpcError('real reason'), RpcError('Invalid address')])
        with self.assertRaisesRegex(RpcError, 'real reason'):
            discord_bot.call_with_addresses(method, {'addresses': ['a']})


if __name__ == '__main__':
    unittest.main()
