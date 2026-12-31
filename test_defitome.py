import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault('TOKEN', 'test-token')
os.environ.setdefault('PASSWORD', 'test-password')

import discord_bot
from defitome import TomeClient, TomeError

ACCOUNT = {
    'success': True,
    'username': 'alice_x',
    'network': 'testnet',
    'wallet': {'address': 'mTomeAddress', 'evr_balance': '12.5', 'balance_updated_at': None},
    'assets': [{'symbol': 'GOLD', 'quantity': '100'}],
    'asset_count': 3,
    'open_offers': 1,
    'open_orders': 2,
    'paths': {'portfolio': '/wallet/portfolio/', 'offers': '/offers/', 'orders': '/orders/'},
}


ANNOUNCEMENT = {
    'id': 5, 'asset': 'GOLD', 'title': '**Big** news', 'message': 'See [here](https://bad.example)',
    'link': 'https://gold.example/a', 'created_at': '2026-12-27T00:00:00+00:00', 'path': '/explorer/asset/GOLD/',
}


class ClientTests(unittest.TestCase):
    """Runs the client against a real local HTTP server."""

    def setUp(self):
        test = self
        test.seen = []
        test.reply = (200, {'success': True})

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                size = int(self.headers.get('Content-Length') or 0)
                test.seen.append((self.command, self.path, self.headers, self.rfile.read(size)))
                status, body = test.reply
                payload = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                if status == 302:
                    self.send_header('Location', '/elsewhere')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = handle_request

            def log_message(self, *args):
                pass

        server = HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.client = TomeClient(f'http://127.0.0.1:{server.server_port}/', 'the-key', 'testnet')

    def test_requests_use_the_private_address_and_links_the_public_one(self):
        private = self.client.url
        client = TomeClient('https://tome.example', 'key', 'testnet', api_url=private)
        client.markets()
        self.assertEqual(self.seen[0][1], '/api/v1/companion/markets/?network=testnet')
        self.assertEqual(client.link_url('/defi/'), 'https://tome.example/defi/')

    def test_the_node_login_is_sent_with_each_call(self):
        self.reply = (200, {'result': 7, 'error': None})
        node = discord_bot.NodeClient(self.client.url, user='bot', password='secret')
        self.assertEqual(node.getblockcount(), 7)
        self.assertEqual(self.seen[0][2]['Authorization'], 'Basic Ym90OnNlY3JldA==')

    def test_requests_carry_key_network_and_body(self):
        self.client.offers(42)
        self.client.link('ABCD-2345', 42, 'alice')
        method, path, headers, _body = self.seen[0]
        self.assertEqual((method, path), (
            'GET', '/api/v1/companion/offers/?network=testnet&discord_user_id=42',
        ))
        self.assertEqual(headers['X-Companion-Key'], 'the-key')
        self.assertEqual(json.loads(self.seen[1][3]), {
            'code': 'ABCD-2345', 'discord_user_id': '42', 'discord_username': 'alice',
        })

    def assert_error(self, code):
        with self.assertRaises(TomeError) as caught:
            self.client.account(42)
        self.assertEqual(caught.exception.code, code)

    def test_api_errors_keep_their_code(self):
        self.reply = (404, {'success': False, 'code': 'not_linked', 'error': 'no'})
        self.assert_error('not_linked')

    def test_an_older_site_without_the_address_is_recognised(self):
        self.reply = (404, b'<h1>Not Found</h1>')
        with self.assertRaises(TomeError) as caught:
            self.client.bitcoin_offers()
        self.assertEqual(caught.exception.code, 'not_supported')
        self.assertEqual(self.seen[0][1], '/api/v1/companion/bitcoin-offers/?network=testnet')

    def test_bad_answers_and_redirects_become_unavailable(self):
        for reply in ((502, b'<html>'), (200, []), (302, b'')):
            with self.subTest(reply=reply):
                self.seen.clear()
                self.reply = reply
                self.assert_error('unavailable')
                self.assertEqual(len(self.seen), 1)

    def test_unreachable_site_and_missing_settings(self):
        self.client.api_url = 'http://127.0.0.1:1'
        self.assert_error('unavailable')
        self.client = TomeClient('', 'the-key', 'testnet')
        self.assert_error('not_configured')


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tome = Mock()
        self.tome.link_url.side_effect = lambda path: f'https://tome.example{path}'
        patcher = patch.object(discord_bot, 'tome', self.tome)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.interaction = Mock()
        self.interaction.user.id = 42
        self.interaction.user.name = 'alice'
        self.interaction.response.is_done.return_value = False
        self.interaction.response.defer = AsyncMock()
        self.interaction.response.send_modal = AsyncMock()
        self.interaction.response.send_message = AsyncMock()
        self.interaction.followup.send = AsyncMock()

    def sent(self):
        self.interaction.followup.send.assert_awaited_once()
        kwargs = self.interaction.followup.send.await_args.kwargs
        self.assertTrue(kwargs['ephemeral'])
        return kwargs

    async def test_tome_shows_account_and_top_up_goes_to_the_tome_wallet(self):
        self.tome.account.return_value = ACCOUNT
        await discord_bot.tome_slash.callback(self.interaction)
        sent = self.sent()
        text = str(sent['embed'].to_dict())
        for expected in ('12.5 EVR', '`GOLD` (Main) 100', 'and 2 more', 'https://tome.example/wallet/portfolio/'):
            self.assertIn(expected, text)

        await sent['view'].top_up.callback(self.interaction)
        modal = self.interaction.response.send_modal.await_args.args[0]
        modal.amount._value = '2'
        wallet = Mock()
        wallet.get_address.return_value = 'mBotAddress'
        wallet.get_wif.return_value = 'wif'
        self.interaction.followup.send.reset_mock()
        with (
            patch.object(discord_bot, 'HDWalletManager', return_value=wallet),
            patch.object(discord_bot, 'create_and_send_evr', return_value={'txid': 'tx'}) as send,
        ):
            await modal.on_submit(self.interaction)
        send.assert_called_once_with('mBotAddress', 'mTomeAddress', 2.0, ['wif'])
        self.assertIn('DeFi Tome wallet', self.sent()['embed'].description)

    async def test_top_up_is_refused_for_anyone_else(self):
        view = discord_bot.TomeTopUpView(7, 'bob', 'mTomeAddress')
        await view.top_up.callback(self.interaction)
        self.interaction.response.send_modal.assert_not_awaited()

    async def test_no_top_up_without_an_address(self):
        self.tome.account.return_value = {**ACCOUNT, 'wallet': None}
        await discord_bot.tome_slash.callback(self.interaction)
        self.assertNotIn('view', self.sent())

    async def test_link_names_the_account(self):
        self.tome.link.return_value = {'username': 'alice_x'}
        await discord_bot.link_slash.callback(self.interaction, 'ABCD-2345')
        self.tome.link.assert_called_once_with('ABCD-2345', 42, 'alice')
        self.assertIn(r'alice\_x', self.sent()['embed'].description)

    async def test_errors_explain_what_to_do(self):
        for code, expected in (
            ('not_linked', 'https://tome.example/companion/'),
            ('not_configured', 'bot owner'),
            ('bad_key', 'not answering'),
            ('not_supported', 'update the site'),
        ):
            with self.subTest(code=code):
                self.interaction.followup.send.reset_mock()
                self.tome.account.side_effect = TomeError(code, 'internal detail')
                await discord_bot.tome_slash.callback(self.interaction)
                description = self.sent()['embed'].description
                self.assertIn(expected, description)
                self.assertNotIn('internal detail', description)

    async def test_other_network_says_which_is_which_in_every_command(self):
        error = TomeError('other_network', 'internal detail')
        for command, method in (
            ('tome', 'account'), ('swaps', 'offers'), ('markets', 'markets'), ('bitcoin', 'bitcoin_offers'),
            ('news', 'announcements'), ('leaderboard', 'leaderboard'),
        ):
            getattr(self.tome, method).side_effect = error
            for own, site in (('testnet', 'Mainnet'), ('mainnet', 'Testnet')):
                with self.subTest(command=command, own=own), patch.object(discord_bot, 'NETWORK', own):
                    self.interaction.followup.send.reset_mock()
                    await getattr(discord_bot, f'{command}_slash').callback(self.interaction)
                    description = self.sent()['embed'].description
                    self.assertIn(f'switched from {own.title()} to **{site}**', description)
                    self.assertNotIn('internal detail', description)

    async def test_long_lists_stay_inside_the_discord_limit(self):
        offer = {
            'offer_token': 'A' * 200, 'offer_amount': '1', 'request_token': 'B' * 200,
            'request_amount': '2', 'expires_at': '2027-01-01T00:00:00+00:00', 'path': '/x/',
        }
        self.tome.offers.return_value = {'offers': [offer] * 10, 'total': 40, 'path': '/all/'}
        await discord_bot.swaps_slash.callback(self.interaction)
        description = self.sent()['embed'].description
        self.assertLessEqual(len(description), 4096)
        self.assertIn('of 40.', description)
        self.assertIn('https://tome.example/all/', description)

    async def test_a_swap_can_stand_without_an_end(self):
        offer = {
            'offer_token': 'ART#One', 'offer_amount': '1', 'request_token': 'EVR',
            'request_amount': '2', 'expires_at': None, 'path': '/x/',
        }
        dated = {**offer, 'expires_at': '2027-01-01T00:00:00+00:00'}
        self.tome.offers.return_value = {'offers': [offer, dated], 'total': 2, 'path': '/all/'}
        await discord_bot.swaps_slash.callback(self.interaction)
        description = self.sent()['embed'].description
        self.assertIn('Stays until it is taken down. [View swap]', description)
        self.assertIn('Ends <t:1798761600:R>. [View swap]', description)

    async def test_your_own_swap_says_so(self):
        offer = {
            'offer_token': 'ART#One', 'offer_amount': '1', 'request_token': 'EVR', 'request_amount': '2',
            'expires_at': None, 'is_own': True, 'path': '/mine/',
        }
        self.tome.offers.return_value = {'offers': [offer], 'total': 1, 'path': '/all/'}
        await discord_bot.swaps_slash.callback(self.interaction)
        self.assertIn('This one is yours. [Your offers](https://tome.example/mine/)', self.sent()['embed'].description)

    async def test_markets_and_empty_lists(self):
        self.tome.markets.return_value = {'total': 1, 'path': '/m/', 'markets': [
            {'pair': 'GOLD/EVR', 'quote_token': 'EVR', 'last_price': None, 'path': '/m/gold-evr/'},
        ]}
        await discord_bot.markets_slash.callback(self.interaction)
        self.assertIn('no trades yet', self.sent()['embed'].description)
        self.interaction.followup.send.reset_mock()
        self.tome.offers.return_value = {'offers': [], 'total': 0, 'path': '/all/'}
        await discord_bot.swaps_slash.callback(self.interaction)
        self.assertIn('Nothing up for swap', self.sent()['embed'].description)

    async def test_long_names_are_short_and_carry_their_type(self):
        self.tome.markets.return_value = {'total': 3, 'path': '/m/', 'markets': [
            {'pair': pair, 'quote_token': quote, 'last_price': '2', 'path': '/m/x/'}
            for pair, quote in (
                ('TOME0808/SUB/TOME0808/DEFITOME', 'TOME0808/DEFITOME'), ('OTHER/SUB/EVR', 'EVR'), ('KURO/EVR', 'EVR'),
            )
        ]}
        await discord_bot.markets_slash.callback(self.interaction)
        description = self.sent()['embed'].description
        for expected in (
            '`SUB/DEFITOME` (Sub / Sub, in TOME0808) **2** `DEFITOME`', '`SUB/EVR` (Sub, in OTHER) **2** `EVR`',
            '`KURO/EVR` (Main) **2** `EVR`',
        ):
            self.assertIn(expected, description)

    def test_every_kind_of_name(self):
        for full, expected in {
            'EVR': '`EVR`', 'GOLD': '`GOLD` (Main)', 'A.B/C/SUB': '`SUB` (Sub)', 'ART/CATS#Tabby': '`Tabby` (Unique)',
            'GALLERY#1': '`GALLERY #1` (Unique)', 'TOME~NEWS': '`NEWS` (Channel)', '$EQUITY': '`EQUITY` (Restricted)',
            'TOME/SUB!': '`SUB` (Control)', '#KYC': '`KYC` (Tag)', '#KYC/#US': '`US` (Sub tag)',
        }.items():
            self.assertEqual(discord_bot.asset_labeler([full])(full), expected)

    async def test_the_full_name_stays_where_an_asset_is_sent(self):
        view = discord_bot.SendAssetSelectView(1, {'TOME/SUB': 120, 'OTHER/SUB': 7, 'GOLD': 1})
        options = {option.value: option for option in view.children[0].options}
        self.assertEqual(options['TOME/SUB'].label, 'SUB (Sub, in TOME)')
        self.assertIn('Full name: TOME/SUB', options['TOME/SUB'].description)
        self.assertEqual((options['GOLD'].label, options['GOLD'].description), ('GOLD (Main)', 'Balance: 1.00000000'))

    def bitcoin_listing(self, *offers, **extra):
        return {'network': 'testnet', 'total': len(offers), 'offers': list(offers), 'path': '/lightning/', **extra}

    async def bitcoin(self, listing):
        self.interaction.followup.send.reset_mock()
        self.tome.bitcoin_offers.return_value = listing
        await discord_bot.bitcoin_slash.callback(self.interaction)
        sent = self.sent()
        self.assertFalse(sent['allowed_mentions'].everyone)
        self.assertLessEqual(len(sent['embed'].description), 4096)
        return sent['embed']

    async def test_bitcoin_links_each_offer_and_shows_seller_text_plainly(self):
        offer = {
            'asset': 'GOLD', 'price_sats': 2500, 'min_quantity': 1, 'max_quantity': 5, 'seller': '__bob__',
            'note': '**Hi** @everyone\n[free](https://bad.example)', 'path': '/lightning/abc/',
        }
        embed = await self.bitcoin(self.bitcoin_listing(offer, {**offer, 'max_quantity': 1, 'note': ''}))
        for expected in (
            '`GOLD` (Main) **2,500 sats** each, 1 to 5 at a time', 'each, 1 at a time', r'\_\_bob\_\_', r'\*\*Hi',
            '[Open to buy](https://tome.example/lightning/abc/)',
        ):
            self.assertIn(expected, embed.description)
        self.assertNotIn('@everyone', embed.description)
        self.assertNotIn(' [free](', embed.description)
        self.assertEqual(embed.description.count('Note from the seller'), 1)
        self.assertIn('never real bitcoin', embed.footer.text)

        many = [{**offer, 'note': '*' * 280}] * 10
        self.assertIn('of 40.', (await self.bitcoin(self.bitcoin_listing(*many, total=40))).description)

    async def test_bitcoin_with_nothing_for_sale(self):
        self.assertIn('Nothing is for sale', (await self.bitcoin(self.bitcoin_listing())).description)

    async def test_real_bitcoin_is_named(self):
        offer = {
            'asset': 'GOLD', 'price_sats': 2500, 'min_quantity': 1, 'max_quantity': 1, 'seller': 'bob', 'note': '',
            'path': '/lightning/abc/',
        }
        embed = await self.bitcoin(self.bitcoin_listing(offer, network='mainnet'))
        self.assertIn('`GOLD`', embed.description)
        self.assertIn('This is real bitcoin', embed.footer.text)
        self.assertNotIn('test', embed.footer.text)

    async def test_news_lists_announcements(self):
        self.tome.announcements.return_value = {
            'total': 1, 'announcements': [ANNOUNCEMENT], 'path': '/announcements/',
        }
        await discord_bot.news_slash.callback(self.interaction)
        description = self.sent()['embed'].description
        self.assertIn('`GOLD`', description)
        self.assertIn('https://tome.example/explorer/asset/GOLD/', description)
        self.assertNotIn(' [here](', description)


class LeaderboardTests(unittest.IsolatedAsyncioTestCase):
    BOARD = {
        'period': 'last_week', 'starts_at': '2026-12-14T00:00:00+00:00', 'path': '/arcade/leaderboard/',
        'dealer': [{'place': 1, 'name': '@everyone', 'won': 1, 'played': 4}],
        'holdem': [{'place': 1, 'name': '__bob__', 'won': 3, 'paid_won': 2, 'played': 5}],
    }

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(folder.name)
        discord_bot.init_wallet_db()
        self.tome = Mock()
        self.tome.link_url.side_effect = lambda path: f'https://tome.example{path}'
        self.tome.leaderboard.return_value = self.BOARD
        self.channel = Mock(send=AsyncMock())
        self.bot = Mock()
        self.bot.get_channel.return_value = self.channel
        for name, value in (
            ('tome', self.tome), ('bot', self.bot), ('LEADERBOARD_CHANNEL_ID', 77),
            ('tome_on_other_network', False),
        ):
            patcher = patch.object(discord_bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_command_shows_names_as_plain_text(self):
        interaction = Mock()
        interaction.response.is_done.return_value = True
        interaction.followup.send = AsyncMock()
        await discord_bot.leaderboard_slash.callback(interaction, 'all')
        self.tome.leaderboard.assert_called_once_with('all')
        sent = interaction.followup.send.await_args.kwargs
        self.assertTrue(sent['ephemeral'])
        dealer, holdem = (field.value for field in sent['embed'].fields)
        self.assertNotIn('@everyone', dealer)
        self.assertIn('won 1 hand', dealer)
        self.assertNotIn('hands', dealer)
        self.assertIn(r'\_\_bob\_\_', holdem)
        self.assertIn('won 3 games (2 paid)', holdem)
        self.assertIn('https://tome.example/arcade/leaderboard/', sent['embed'].description)

    async def test_command_works_the_same_on_mainnet(self):
        self.tome.leaderboard.return_value = {**self.BOARD, 'network': 'mainnet'}
        interaction = Mock()
        interaction.response.is_done.return_value = True
        interaction.followup.send = AsyncMock()
        await discord_bot.leaderboard_slash.callback(interaction)
        embed = interaction.followup.send.await_args.kwargs['embed']
        self.assertIn('https://tome.example/arcade/leaderboard/', embed.description)
        self.assertIn('won 1 hand', embed.fields[0].value)

    async def test_each_week_is_posted_once(self):
        for _ in range(2):
            await discord_bot.post_weekly_leaderboard()
        self.channel.send.assert_awaited_once()
        self.assertIn('DECEMBER 14', self.channel.send.await_args.kwargs['embed'].title.upper())
        self.assertFalse(self.channel.send.await_args.kwargs['allowed_mentions'].everyone)
        self.tome.leaderboard.return_value = {**self.BOARD, 'starts_at': '2026-12-21T00:00:00+00:00'}
        await discord_bot.post_weekly_leaderboard()
        self.assertEqual(self.channel.send.await_count, 2)

    async def test_the_weekly_post_names_players_by_wallet_address(self):
        self.tome.leaderboard.return_value = {
            **self.BOARD, 'dealer': [{**self.BOARD['dealer'][0], 'address': 'mfWxJ45yp2SFn7UciZyNpvDKrzbhyfKrY8'}],
        }
        await discord_bot.post_weekly_leaderboard()
        dealer, holdem = (field.value for field in self.channel.send.await_args.kwargs['embed'].fields)
        self.assertIn('1. `mfWxJ45yp2SFn7UciZyNpvDKrzbhyfKrY8` won 1 hand', dealer)
        self.assertNotIn('everyone', dealer)
        # A DeFi Tome from before this sends no address.
        self.assertIn('1. A player won 3 games', holdem)
        self.assertNotIn('bob', holdem)

    async def test_refused_posts_are_retried_and_uncertain_ones_are_not(self):
        for status, attempts in ((403, 2), (503, 1)):
            with self.subTest(status=status):
                discord_bot.release_leaderboard_week(77, '2026-12-14')
                self.channel.send = AsyncMock(
                    side_effect=discord_bot.discord.HTTPException(Mock(status=status, reason='no'), 'no'),
                )
                for _ in range(2):
                    await discord_bot.leaderboard_loop.coro()
                self.assertEqual(self.channel.send.await_count, attempts)

    async def test_an_empty_week_is_not_posted(self):
        self.tome.leaderboard.return_value = {**self.BOARD, 'dealer': [], 'holdem': []}
        await discord_bot.post_weekly_leaderboard()
        self.channel.send.assert_not_awaited()

    async def test_loop_survives_errors(self):
        for error in (TomeError('unavailable', 'down'), KeyError('dealer')):
            self.tome.leaderboard.side_effect = error
            await discord_bot.leaderboard_loop.coro()

    def test_long_names_stay_inside_the_discord_limit(self):
        rows = [{'place': n, 'name': '_' * 150, 'won': 5, 'played': 9} for n in range(1, 11)]
        embed = discord_bot.build_leaderboard_embed({'dealer': rows, 'holdem': []}, 'T', 'more')
        self.assertLessEqual(len(embed.fields[0].value), 1024)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tome = Mock()
        self.tome.link_url.side_effect = lambda path: f'https://tome.example{path}'
        self.users = {}
        self.bot = Mock()
        self.bot.get_user.side_effect = self.users.get
        for name, value in (('tome', self.tome), ('bot', self.bot), ('tome_on_other_network', False)):
            patcher = patch.object(discord_bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def queue(self, *pairs):
        for user_id, _announcement_id in pairs:
            self.users.setdefault(int(user_id), Mock(send=AsyncMock()))
        self.tome.deliveries.return_value = {'deliveries': [
            {'discord_user_id': user_id, 'announcement': {**ANNOUNCEMENT, 'id': announcement_id}}
            for user_id, announcement_id in pairs
        ]}

    def acknowledged(self):
        return [call.args for call in self.tome.mark_delivered.call_args_list]

    async def test_sends_and_acknowledges(self):
        self.queue(('1', 5))
        await discord_bot.deliver_announcements()
        embed = self.users[1].send.await_args.kwargs['embed']
        self.assertIn('GOLD', embed.title)
        self.assertIn('https://gold.example/a', embed.description)
        # Creator text must not be able to hide a link or format itself.
        self.assertNotIn(' [here](', embed.description)
        self.assertIn(r'\*\*Big', embed.description)
        self.assertEqual(self.acknowledged(), [('1', 5)])

    async def test_closed_messages_are_skipped_and_outages_are_retried_in_order(self):
        self.queue(('1', 5), ('2', 5), ('2', 6), ('3', 5))
        answer = Mock(status=403, reason='no')
        self.users[1].send.side_effect = discord_bot.discord.Forbidden(answer, 'closed')
        self.users[2].send.side_effect = discord_bot.discord.HTTPException(answer, 'outage')
        await discord_bot.deliver_announcements()
        self.assertEqual(self.acknowledged(), [('1', 5), ('3', 5)])
        self.assertEqual(self.users[2].send.await_count, 1)

    async def test_loop_survives_errors(self):
        for error in (TomeError('unavailable', 'down'), KeyError('deliveries')):
            self.tome.deliveries.side_effect = error
            await discord_bot.announcement_loop.coro()

    async def test_loops_log_another_network_once_and_go_on_when_it_matches(self):
        self.queue(('1', 5))
        error = TomeError('other_network', 'DeFi Tome is on Mainnet now.')
        self.tome.deliveries.side_effect = self.tome.leaderboard.side_effect = error
        with patch.object(discord_bot, 'NETWORK', 'testnet'), self.assertLogs(discord_bot.logger) as logs:
            for _ in range(3):
                await discord_bot.announcement_loop.coro()
                await discord_bot.leaderboard_loop.coro()
            self.assertEqual(len(logs.records), 1)
            self.assertIn('DeFi Tome is on Mainnet, but this bot is on Testnet', logs.output[0])
            self.assertIsNone(logs.records[0].exc_info)
            self.assertEqual(self.tome.deliveries.call_count, 3)

            self.tome.deliveries.side_effect = None
            await discord_bot.announcement_loop.coro()
            self.assertEqual(self.acknowledged(), [('1', 5)])
            self.assertEqual(len(logs.records), 2)

            # A later switch is logged again.
            self.tome.deliveries.side_effect = error
            await discord_bot.announcement_loop.coro()
            self.assertEqual(len(logs.records), 3)

    async def test_startup_check_reports_the_connection(self):
        self.tome.url = 'https://tome.example'
        with patch.object(discord_bot, 'NETWORK', 'mainnet'):
            for error, expected in (
                (None, 'DeFi Tome OK'),
                (TomeError('other_network', 'x'), 'DeFi Tome is on Testnet, but this bot is on Mainnet'),
                (TomeError('bad_key', 'wrong key'), 'DeFi Tome problem (bad_key): wrong key'),
            ):
                with self.subTest(expected=expected), self.assertLogs(discord_bot.logger) as logs:
                    self.tome.markets.side_effect = error
                    self.assertIn(expected, await discord_bot.check_tome())
                    self.assertEqual(len(logs.records), 1)

    def test_longest_announcement_fits_in_one_message(self):
        item = {**ANNOUNCEMENT, 'title': '*' * 120, 'message': '*' * 2000, 'link': 'https://' + 'a' * 492}
        embed = discord_bot.build_announcement_embed(item)
        self.assertLessEqual(len(embed.description), 4096)


if __name__ == '__main__':
    unittest.main()
