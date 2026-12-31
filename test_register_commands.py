import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('TOKEN', 'test-token')
os.environ.setdefault('PASSWORD', 'test-password')

import discord_bot


class FakeDiscord:
    """Keeps what is registered, as Discord does: a list for everywhere (None) and one for each server."""

    def __init__(self, servers):
        self.registered = {None: [], **servers}
        self.calls = []
        self.fail = set()

    def _call(self, name, guild):
        key = guild.id if guild else None
        self.calls.append((name, key))
        if (name, key) in self.fail:
            raise discord_bot.discord.HTTPException(Mock(status=500, reason='down'), 'down')
        return key

    async def sync(self, *, guild=None):
        key = self._call('sync', guild)
        self.registered[key] = [command.name for command in discord_bot.bot.tree.get_commands(guild=guild)]

    async def fetch_commands(self, *, guild=None):
        return self.registered[self._call('fetch', guild)]


class RegisterCommandsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.discord = FakeDiscord({1: ['swaps', 'info'], 2: [], 3: ['swaps']})
        for patcher in (
            patch.object(discord_bot, 'commands_registered', False),
            patch.object(discord_bot.bot.tree, 'sync', self.discord.sync),
            patch.object(discord_bot.bot.tree, 'fetch_commands', self.discord.fetch_commands),
            patch.object(type(discord_bot.bot), 'guilds', [Mock(id=number) for number in (1, 2, 3)]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_each_command_is_left_once(self):
        await discord_bot.register_commands()
        self.assertIn('swaps', self.discord.registered[None])
        self.assertEqual(len(self.discord.registered[None]), len(set(self.discord.registered[None])))
        self.assertEqual([self.discord.registered[server] for server in (1, 2, 3)], [[], [], []])
        self.assertNotIn(('sync', 2), self.discord.calls)

        self.discord.calls.clear()
        await discord_bot.register_commands()  # after a reconnect
        self.assertEqual(self.discord.calls, [])

    async def test_the_server_copies_stay_while_discord_refuses_the_commands(self):
        self.discord.fail = {('sync', None)}
        await discord_bot.register_commands()
        self.assertEqual(self.discord.registered[1], ['swaps', 'info'])
        self.discord.fail = set()
        await discord_bot.register_commands()
        self.assertEqual(self.discord.registered[1], [])

    async def test_one_server_that_fails_does_not_stop_the_others(self):
        self.discord.fail = {('fetch', 1)}
        await discord_bot.register_commands()
        self.assertEqual((self.discord.registered[1], self.discord.registered[3]), (['swaps', 'info'], []))
        self.discord.fail = set()
        await discord_bot.register_commands()
        self.assertEqual(self.discord.registered[1], [])


if __name__ == '__main__':
    unittest.main()
