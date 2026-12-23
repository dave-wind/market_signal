"""Bounded Feishu application API. Credentials and messages stay out of logs."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import re
from threading import Lock
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

import httpx

API = 'https://open.feishu.cn/open-apis'
TOKEN = 'https://accounts.feishu.cn/oauth/v3/token'
MESSAGE_ID = re.compile(r'om_[A-Za-z0-9_-]{8,128}')
_token_lock = Lock()
_token_cache = None
_bot_cache = None


class _HideGroup(logging.Filter):
    def filter(self, record):
        return '/open-apis/im/v1/' not in record.getMessage()


logging.getLogger('httpx').addFilter(_HideGroup())


class AppError(Exception):
    def __init__(self, code, status='rejected'):
        self.code = code
        self.status = status
        super().__init__(code)


@dataclass(frozen=True, repr=False)
class App:
    app_id: str
    app_secret: str
    chat_id: str

    @classmethod
    def from_local(cls, fields):
        if not all(isinstance(v, str) for v in fields.values()):
            return None
        app = cls(**{k: v.strip() for k, v in fields.items()})
        if (
            re.fullmatch(r'cli_[A-Za-z0-9_-]{8,64}', app.app_id)
            and app.app_secret
            and re.fullmatch(r'oc_[A-Za-z0-9_-]{8,128}', app.chat_id)
        ):
            return app

    def identity(self):
        return sha256((self.app_id + ':' + self.chat_id).encode()).hexdigest()

    def token(self, client):
        global _token_cache
        key = sha256((self.app_id + ':' + self.app_secret).encode()).digest()
        with _token_lock:
            now = monotonic()
            if _token_cache and _token_cache[0] == key and _token_cache[1] > now:
                return _token_cache[2]
            try:
                response = client.post(
                    TOKEN,
                    data={
                        'grant_type': 'client_credentials',
                        'client_id': self.app_id,
                        'client_secret': self.app_secret,
                    },
                )
                data = response.json()
            except (httpx.HTTPError, ValueError):
                raise AppError('app_auth_unavailable', 'retry_wait') from None
            if response.status_code == 429 or response.status_code >= 500:
                raise AppError('app_auth_unavailable', 'retry_wait')
            token = data.get('access_token') if isinstance(data, dict) else None
            if response.status_code != 200 or not isinstance(token, str) or not token:
                raise AppError('app_auth_failed')
            ttl = data.get('expires_in')
            if type(ttl) == int and ttl > 90:
                _token_cache = key, now + ttl - 90, token
            return token

    def request(self, client, path, *, params=None, body=None, image=None, expired=None):
        global _token_cache
        headers = {'Authorization': 'Bearer ' + self.token(client)}
        if expired and expired(datetime.now(timezone.utc)):
            raise AppError('expired', 'blocked')
        try:
            if image is not None:
                response = client.post(
                    API + path,
                    headers=headers,
                    data={'image_type': 'message'},
                    files={'image': ('ratings.png', image, 'image/png')},
                )
            else:
                response = client.request(
                    'GET' if body is None else 'POST',
                    API + path,
                    headers=headers,
                    params=params,
                    json=body,
                )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise AppError('app_connection_failed', 'retry_wait') from None
        except httpx.HTTPError:
            raise AppError('app_transport_unknown', 'uncertain') from None
        if response.status_code == 429:
            raise AppError('app_rate_limit', 'retry_wait')
        if 300 <= response.status_code < 400 or response.status_code == 408 or response.status_code >= 500:
            raise AppError('app_upstream_unknown', 'uncertain')
        try:
            result = response.json()
        except ValueError:
            raise AppError('app_invalid_response', 'uncertain') from None
        code = result.get('code') if isinstance(result, dict) else None
        if type(code) is not int:
            raise AppError('app_invalid_response', 'uncertain')
        if code in (99991663, 99991664, 230027) or response.status_code == 401:
            with _token_lock:
                _token_cache = None
        if code or response.status_code != 200:
            raise AppError(
                'app_' + str(code), 'retry_wait' if code in (99991663, 99991664, 230020) else 'rejected'
            )
        return result

    def upload_matrix(self, png):
        with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
            result = self.request(client, '/im/v1/images', image=png)
        key = (result.get('data') or {}).get('image_key')
        if not isinstance(key, str) or not key.startswith('img_'):
            raise AppError('app_image_key_missing')
        return key

    def bot_id(self, client):
        global _bot_cache
        if _bot_cache and _bot_cache[0] == self.identity() and _bot_cache[1] > monotonic():
            return _bot_cache[2]
        info = self.request(client, '/bot/v3/info/').get('bot') or {}
        identity = info.get('open_id')
        if not isinstance(identity, str) or not identity.startswith('ou_'):
            raise AppError('app_identity_missing')
        _bot_cache = self.identity(), monotonic() + 3600, identity
        return identity

    def messages(self, client, start, end):
        params = dict(
            container_id_type='chat',
            container_id=self.chat_id,
            start_time=start,
            end_time=end,
            sort_type='ByCreateTimeAsc',
            page_size=50,
        )
        seen = set()
        for _ in range(20):
            data = self.request(client, '/im/v1/messages', params=params).get('data')
            if not isinstance(data, dict) or not isinstance(data.get('items'), list):
                raise AppError('app_history_invalid')
            yield from data['items']
            if not data.get('has_more'):
                return
            cursor = data.get('page_token')
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
            params['page_token'] = cursor
        raise AppError('app_history_incomplete')

    def send(self, payload, key, *, reply_to=None, expired=None):
        """Use a stable Feishu idempotency key across retries of the same delivery."""
        path = '/im/v1/messages'
        uid = str(uuid5(NAMESPACE_URL, 'market-signal/' + self.identity() + '/' + key))
        body = dict(
            msg_type='interactive',
            content=json.dumps(payload['card'], ensure_ascii=False, separators=(',', ':')),
            uuid=uid,
        )
        params = None
        if reply_to is not None:
            if not MESSAGE_ID.fullmatch(reply_to):
                return 'blocked', 'app_bad_reply'
            path += '/' + reply_to + '/reply'
        else:
            params = {'receive_id_type': 'chat_id'}
            body['receive_id'] = self.chat_id
        try:
            with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
                self.request(client, path, params=params, body=body, expired=expired)
        except AppError as exc:
            return exc.status, exc.code
        return 'sent', 'ok'
