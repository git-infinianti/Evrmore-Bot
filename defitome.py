"""Client for the DeFi Tome companion API."""
from urllib.parse import quote

import requests


class TomeError(Exception):
    """A failed companion request. `code` is stable; the text is for logs."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class TomeClient:
    def __init__(self, url, key, network, timeout=10, api_url=''):
        self.url = str(url or '').strip().rstrip('/')
        # The bot can reach DeFi Tome at another address than people do.
        self.api_url = str(api_url or '').strip().rstrip('/') or self.url
        self.key = str(key or '').strip()
        self.network = network
        self.timeout = timeout

    @property
    def enabled(self):
        return bool(self.url and self.key)

    def link_url(self, path):
        """Turn a path returned by DeFi Tome into a link people can open."""
        return f'{self.url}{path}'

    def _request(self, method, path, **kwargs):
        if not self.enabled:
            raise TomeError('not_configured', 'defitome-url or DEFITOME_BOT_KEY is not set')
        response = None
        try:
            response = requests.request(
                method,
                f'{self.api_url}/api/v1/companion/{path}',
                headers={'X-Companion-Key': self.key},
                timeout=self.timeout,
                # A redirect would resend the key to wherever it points.
                allow_redirects=False,
                **kwargs,
            )
            body = response.json()
        except (requests.RequestException, ValueError) as exc:
            # The API's own 404 answers are JSON. Any other one means it has no such address.
            if response is not None and response.status_code == 404:
                raise TomeError('not_supported', f'DeFi Tome does not have {path}') from exc
            raise TomeError('unavailable', f'DeFi Tome did not answer: {exc}') from exc
        if not isinstance(body, dict) or not body.get('success'):
            details = body if isinstance(body, dict) else {}
            raise TomeError(
                details.get('code', 'unavailable'),
                details.get('error', f'HTTP {response.status_code}'),
            )
        return body

    def _get(self, path, **params):
        return self._request('GET', path, params={'network': self.network, **params})

    def site_network(self):
        """The network DeFi Tome is on, and whether its operator allows sending there."""
        body = self._request('GET', 'network/')
        if body.get('network') not in ('testnet', 'mainnet') or not isinstance(body.get('can_send'), bool):
            raise TomeError('unavailable', 'DeFi Tome did not say which network it is on')
        return body['network'], body['can_send']

    def link(self, code, discord_user_id, discord_username):
        return self._request('POST', 'link/', json={
            'code': code,
            'discord_user_id': str(discord_user_id),
            'discord_username': discord_username,
        })

    def unlink(self, discord_user_id):
        return self._request('POST', 'unlink/', json={'discord_user_id': str(discord_user_id)})

    def account(self, discord_user_id):
        return self._get(f'accounts/{quote(str(discord_user_id), safe="")}/')

    def offers(self, discord_user_id):
        return self._get('offers/', discord_user_id=str(discord_user_id))

    def markets(self):
        return self._get('markets/')

    def bitcoin_offers(self):
        return self._get('bitcoin-offers/')

    def leaderboard(self, period):
        return self._get('leaderboard/', period=period)

    def announcements(self, discord_user_id):
        return self._get('announcements/', discord_user_id=str(discord_user_id))

    def deliveries(self):
        return self._get('announcements/deliveries/')

    def mark_delivered(self, discord_user_id, announcement_id):
        return self._request('POST', 'announcements/delivered/', json={
            'discord_user_id': str(discord_user_id),
            'announcement_id': announcement_id,
        })
