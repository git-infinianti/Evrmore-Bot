import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault('TOKEN', 'test-token')
os.environ.setdefault('PASSWORD', 'test-password')

import discord

import discord_bot


class RoleFactTests(unittest.IsolatedAsyncioTestCase):
    async def register(self, **outcome):
        request = AsyncMock(**outcome)
        with (
            patch.object(discord_bot.bot.http, 'request', request),
            patch.object(type(discord_bot.bot), 'application_id', 123),
        ):
            await discord_bot.register_role_facts()
        return request.await_args

    async def test_discord_gets_the_facts_within_its_limits(self):
        call = await self.register()
        route = call.args[0]
        self.assertEqual(route.method, 'PUT')
        self.assertTrue(route.url.endswith('/applications/123/role-connections/metadata'))
        facts = call.kwargs['json']
        # DeFi Tome sends exactly these keys.
        self.assertEqual({fact['key']: fact['type'] for fact in facts}, {'email_confirmed': 7, 'member_since': 6})
        for fact in facts:
            self.assertLessEqual(len(fact['name']), 100)
            self.assertLessEqual(len(fact['description']), 200)

    async def test_a_refusal_does_not_stop_the_bot(self):
        refusal = discord.HTTPException(Mock(status=403, reason='Forbidden'), 'no')
        with self.assertLogs(discord_bot.logger, 'WARNING'):
            await self.register(side_effect=refusal)


class MessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_messages_are_neither_requested_nor_logged(self):
        self.assertFalse(discord_bot.intents.message_content)
        with patch.object(discord_bot, 'logger') as logger:
            await discord_bot.on_message(Mock(content='private words'))
        self.assertEqual(logger.mock_calls, [])


if __name__ == '__main__':
    unittest.main()
