"""Talks to an Evrmore node, and says in plain words why a call failed."""
from urllib.parse import urlsplit

import requests

# What people see in Discord. The bot owner gets the detail in the log.
UNAVAILABLE = "I can't reach the Evrmore network right now. Try again in a few minutes."
BUSY = 'The Evrmore network is busy right now. Try again in a minute.'
STARTING = 'My Evrmore node is still starting up. Try again in a few minutes.'
SETUP = "My connection to the Evrmore network isn't set up right. The bot owner has to fix it."

NODE_IN_WARMUP = -28
NO_ADDRESS_INDEX = 'no information available for address'


class NodeError(Exception):
    """The node gave no usable answer.

    str() is the detail for the log and never holds a login or the parameters.
    user_message is safe to show to anyone. maybe_delivered is True when the
    node may have acted on the call although no answer came back.
    """

    def __init__(self, detail, user_message=UNAVAILABLE, maybe_delivered=False):
        super().__init__(detail)
        self.user_message = user_message
        self.maybe_delivered = maybe_delivered


class RpcError(Exception):
    """The node answered, and its answer is an error."""


class NodeClient:
    """Minimal JSON-RPC client. Every node method is a method of this object."""

    def __init__(self, url, timeout=30, user=None, password=None):
        self.url = str(url).strip().rstrip('/')
        self.timeout = timeout
        self.auth = (user, password or '') if user else None

    @property
    def address(self):
        """The node's address without any login that is part of the URL."""
        try:
            parts = urlsplit(self.url)
            host = parts.netloc.rpartition('@')[2]
        except ValueError:
            host = ''
        if not host:
            return 'the address in RPC_URL (it must look like http://127.0.0.1:8819)'
        return f'{parts.scheme}://{host}{parts.path}'

    @property
    def has_login(self):
        return self.auth is not None or '@' in self.url

    def __getattr__(self, method_name):
        if method_name.startswith('_'):
            raise AttributeError(method_name)

        def _call(*args, **kwargs):
            params = list(args)
            if kwargs:
                params.append(kwargs)
            return self._request(method_name, params)

        return _call

    def _request(self, method, params):
        payload = {
            'jsonrpc': '1.0',
            'id': 'evrmorebot',
            'method': method,
            'params': params,
        }
        failure = None
        try:
            response = requests.post(
                self.url, json=payload, timeout=self.timeout, auth=self.auth
            )
        except requests.RequestException as exc:
            failure = self._connection_failure(method, exc)
        # Raised out here so that the log does not repeat the whole requests traceback.
        if failure:
            raise failure

        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not ('result' in body or 'error' in body):
            raise self._reply_failure(method, response)

        error = body.get('error')
        if error:
            code = error.get('code') if isinstance(error, dict) else None
            if code == NODE_IN_WARMUP:
                raise NodeError(
                    f'{method}: {self.address} is still starting: {error.get("message")}',
                    STARTING,
                )
            if NO_ADDRESS_INDEX in str(error).lower():
                raise NodeError(
                    f'{method}: {self.address} has no address index. Add addressindex=1 to '
                    'evrmore.conf and start the node once with -reindex.',
                    SETUP,
                )
            raise RpcError(str(error))
        if not response.ok:
            raise self._reply_failure(method, response)
        return body.get('result')

    def _connection_failure(self, method, exc):
        # The exception's own text can hold the URL with its login, so it is only
        # searched here and never passed on.
        text = str(exc).lower()
        user_message = UNAVAILABLE
        maybe_delivered = False
        if isinstance(exc, requests.ConnectTimeout):
            reason = 'did not accept a connection in time. Is the node on, and is its address right?'
        elif isinstance(exc, requests.Timeout) or 'timed out' in text:
            reason = f'accepted the call but sent no answer within {self.timeout} seconds.'
            maybe_delivered = True
        elif isinstance(exc, requests.exceptions.SSLError):
            reason = 'failed the secure connection. A node of your own needs http://, not https://.'
            user_message = SETUP
        elif 'refused' in text:
            reason = 'refused the connection. Is the node running with server=1, and is the port right?'
        elif isinstance(exc, requests.ConnectionError) and (
            'aborted' in text or 'reset' in text or 'disconnected' in text
        ):
            reason = (
                'closed the connection without answering. The port may be the peer port '
                '(8820 or 18820) instead of the RPC port (8819 or 18819), or the node stopped.'
            )
            maybe_delivered = True
        elif isinstance(exc, requests.ConnectionError):
            reason = 'could not be reached. Check the address and the network.'
        elif isinstance(exc, ValueError):
            reason = 'is not a valid address. RPC_URL must look like http://127.0.0.1:8819'
            user_message = SETUP
        else:
            reason = 'broke off the answer.'
            maybe_delivered = True
        return NodeError(
            f'{method}: {self.address} {reason} ({type(exc).__name__})',
            user_message,
            maybe_delivered,
        )

    def _reply_failure(self, method, response):
        status = response.status_code
        user_message = UNAVAILABLE
        maybe_delivered = False
        if status == 401:
            user_message = SETUP
            if self.has_login:
                reason = (
                    'The node refused the login. RPC_USER and PASSWORD in .env must match '
                    'rpcuser and rpcpassword in evrmore.conf.'
                )
            else:
                reason = 'The node wants a login, and none was sent. Set RPC_USER and PASSWORD in .env.'
        elif status == 403:
            user_message = SETUP
            reason = "The node does not allow this computer. Add its address as rpcallowip in evrmore.conf."
        elif status in (404, 405):
            user_message = SETUP
            reason = 'There is no node at this address. Check the port and path in RPC_URL.'
        elif status == 429 or 'work queue depth exceeded' in response.text[:200].lower():
            user_message = BUSY
            reason = 'The node has too many requests waiting.'
        else:
            maybe_delivered = True
            reason = 'The answer is not from an Evrmore node, or the node failed.'
        # The answer itself stays out: a proxy can echo the call, private keys included.
        kind = response.headers.get('Content-Type') or 'no content type'
        return NodeError(
            f'{method}: {self.address} answered HTTP {status} '
            f'({len(response.content)} bytes, {kind}). {reason}',
            user_message,
            maybe_delivered,
        )
