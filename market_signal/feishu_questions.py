"""Answer real Dave mentions from an allowlist of read-only research views."""

from datetime import datetime, timedelta, timezone
import json
import logging
import re
from time import monotonic

import httpx

from . import feishu_push as push
from . import dave_dialog, feishu_backfill
from .feishu_research import answer, card
from .feishu_app import AppError, MESSAGE_ID
from .market_context import ROOT
from .resource_store import ResourceUnavailable

POLL_SECONDS = 10
ACTIVE_SECONDS = 3
MAX_AGE = timedelta(minutes=30)
STATE = ROOT / 'work/feishu-questions.json'
log = logging.getLogger('market_signal.feishu')


def question(item, chat, bot_id):
    """Never rely on display names or user-supplied text alone for identity."""
    if (
        not bot_id
        or not isinstance(item, dict)
        or item.get('chat_id') != chat
        or item.get('deleted')
        or (item.get('sender') or {}).get('sender_type') != 'user'
        or not MESSAGE_ID.fullmatch(item.get('message_id') or '')
    ):
        return None
    kind = item.get('msg_type')
    if kind not in ('text', 'post'):
        return None
    try:
        body = json.loads(item['body']['content'])
        mentions = []
        for mention in item.get('mentions') or []:
            identity = mention.get('id')
            if isinstance(identity, dict):
                identity = identity.get('open_id')
            if identity == bot_id:
                mentions.append(mention)
        if kind == 'text':
            msg = body['text']
        else:
            post = body.get('zh_cn') or body.get('en_us') or body
            parts = [post.get('title') or '']
            for row in post['content']:
                for node in row:
                    if node.get('tag') == 'text':
                        parts.append(node.get('text', ''))
                    if node.get('tag') == 'at' and node.get('user_id') == bot_id:
                        mentions.append({'name': node.get('user_name') or node.get('name')})
            msg = ' '.join(parts)
        if not mentions or not isinstance(msg, str):
            return None
        names = ' '.join(str(m.get('name') or '') for m in mentions)
        if not re.search(r'(?<![a-z0-9_])dave(?![a-z0-9_])', names + ' ' + msg, re.I):
            return None
        for m in mentions:
            if m.get('key'):
                msg = msg.replace(m['key'], ' ')
        msg = re.sub(r'@?dave|@_user_\d+', ' ', msg, flags=re.I).strip()
        if len(msg) > 1000:
            return '提问超长'
        return msg
    except (TypeError, KeyError, AttributeError, ValueError):
        return None


def _state(app):
    try:
        saved = json.loads(STATE.read_bytes())
        if saved.get('group') == app.identity():
            return saved
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def status(bot):
    if not bot.dave_enabled:
        return {'state': 'disabled'}
    if not bot.app:
        return {'state': 'missing_app'}
    saved = _state(bot.app)
    current = saved.get('state', 'starting')
    if saved.get('checked_at') and datetime.now(timezone.utc) - datetime.fromisoformat(
        saved['checked_at']
    ) > timedelta(seconds=max(60, saved.get('interval', POLL_SECONDS) * 2)):
        current = 'stale'
    return dict(
        interval_seconds=saved.get('interval', POLL_SECONDS),
        gpt_enabled=bot.dave_gpt,
        last_answer_mode=saved.get('last_answer_mode'),
        state=current,
        checked_at=saved.get('checked_at'),
        answered=saved.get('answered', 0),
        last_answered_at=saved.get('last_answered_at'),
    )


def _save(saved):
    tmp = STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(saved), encoding='utf8')
    tmp.chmod(0o600)
    tmp.replace(STATE)


def poll(bot, stop):
    """Only retain the watermark and counters. Re-read overlapping pages after outages."""
    now = datetime.now(timezone.utc)
    app = bot.app
    dave_dialog.expire()
    end = int(now.timestamp())
    saved = _state(app)
    first = saved.get('enabled_at', end)
    start = max(first, saved.get('through', first) - 15, end - int(MAX_AGE.total_seconds()))
    state = dict(
        group=app.identity(),
        enabled_at=first,
        through=saved.get('through', first),
        checked_at=now.isoformat(),
        answered=0,
        last_answered_at=saved.get('last_answered_at'),
        last_answer_mode=saved.get('last_answer_mode'),
        state='ok',
    )
    retry = False
    last_read = state['through']
    try:
        with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
            bot_id = app.bot_id(client)
            for item in app.messages(client, min(start, end - 1), end):
                if stop.is_set():
                    return
                try:
                    created = int(item.get('create_time', '')) / 1000
                except (ValueError, TypeError):
                    continue
                if not start <= created <= end:
                    continue
                # Feishu returns ascending pages. Preserve progress if a later page fails.
                last_read = max(last_read, int(created))
                query = question(item, app.chat_id, bot_id)
                if query is None:
                    continue
                mid = item['message_id']
                receipt = push.receipt(push.question_key(app, mid))
                if receipt and receipt.status != 'retry_wait':
                    continue
                if receipt and receipt.retry_at and receipt.retry_at > now:
                    retry = True
                    continue
                memory = {}
                try:
                    replay = feishu_backfill.handle(query, bot, datetime.fromtimestamp(created, timezone.utc))
                    if replay is not None:
                        payload = replay
                    elif bot.dave_gpt:
                        thread = dave_dialog.conversation(app, item['sender'].get('id'), query)
                        payload, memory = dave_dialog.respond(query, app, thread)
                    else:
                        payload = answer(query, app=app)
                except (ResourceUnavailable, LookupError, ValueError, TypeError):
                    payload = card('Dave 查询', ['暂时没有可核验的资料，请稍后再查。'])
                except Exception as exc:
                    log.warning('Dave query unavailable (%s)', type(exc).__name__)
                    payload = card('Dave 查询', ['这项查询暂时不可用，请稍后再查或发送“帮助”。'])
                deadline = datetime.fromtimestamp(created, timezone.utc) + MAX_AGE
                if datetime.now(timezone.utc) >= deadline:
                    continue
                try:
                    result = push.deliver_once(
                        0, bot, payload, lambda at, until=deadline: at >= until, reply_to=mid
                    )
                except ResourceUnavailable:
                    retry = True
                    state['state'] = 'reply_deferred'
                    continue
                if result['status'] == 'sent':
                    if memory:
                        thread.remember(**memory)
                    title = payload['card']['header']['title']['content']
                    state['last_answer_mode'] = 'gpt' if 'GPT 研究解读' in title else 'local'
                    state['answered'] += 1
                    state['last_answered_at'] = datetime.now(timezone.utc).isoformat()
                else:
                    state['state'] = result['detail']
                    retry |= result['status'] == 'retry_wait'
                if stop.wait(0.25):
                    return
        if not retry:
            state['through'] = end
    except AppError as exc:
        if not retry:
            state['through'] = last_read
        state['state'] = 'missing_group_scope' if exc.code == 'app_230027' else exc.code
    except Exception as exc:
        state['state'] = 'poll_failed'
        log.warning('Feishu question poll deferred (%s)', type(exc).__name__)
    if state['state'] != 'ok':
        state['interval'] = min(300, max(30, saved.get('interval', POLL_SECONDS) * 2))
    elif state['last_answered_at'] and now - datetime.fromisoformat(state['last_answered_at']) < timedelta(
        minutes=2
    ):
        state['interval'] = ACTIVE_SECONDS
    else:
        state['interval'] = POLL_SECONDS
    _save(state)
    return state['interval']


def collect_loop(stop):
    while not stop.is_set():
        started = monotonic()
        delay = POLL_SECONDS
        try:
            bot, _ = push.local_bot()
            if bot.dave_enabled and bot.app:
                delay = poll(bot, stop) or POLL_SECONDS
                if not stop.is_set():
                    feishu_backfill.flush(bot)
        except Exception as exc:
            log.warning('Feishu question service unavailable (%s)', type(exc).__name__)
        stop.wait(max(1.0, delay - (monotonic() - started)))
