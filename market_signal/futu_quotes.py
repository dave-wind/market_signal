"""Read-only, signed requests to the Futu quote API."""
import base64
import hashlib
import json
import os
from pathlib import Path
import time
from datetime import date
from urllib.parse import urlencode
from uuid import uuid4

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_der_private_key, load_pem_private_key


CONFIG = Path(__file__).resolve().parents[1] / "config/futu.json"
HOST = "https://webapi.futunn.com"


class QuoteError(RuntimeError):
    """Safe to include in a report. Never propagate raw headers or key material."""


class FutuQuotes:
    def __init__(self, client: httpx.Client):
        self.client = client
        app, secret = os.getenv("FUTU_API_KEY"), os.getenv("FUTU_SECRET")
        try:
            if not app and not secret:
                config = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
                app, secret = config["FUTU_API_KEY"], config["FUTU_SECRET"]
            if not app or not secret:
                raise ValueError
            encoded = secret.strip().encode("ascii")
            if encoded.startswith(b"-----BEGIN"):
                key = load_pem_private_key(encoded, password=None)
            else:
                key = load_der_private_key(base64.b64decode(encoded, validate=True), password=None)
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise QuoteError("富途 Ed25519 凭据缺失或格式无效") from None
        self._app, self._key = app, key

    def _request(self, route, params, body=None, *, envelope=False):
        path = "/api/v1.0/quote/" + route
        query = urlencode(params)
        ms = str(time.time_ns() // 1_000_000)
        method = "GET" if body is None else "POST"
        digest = hashlib.sha256(body).hexdigest() if body is not None else ""
        payload = "\n".join((ms, method, path, query, digest)).encode()
        headers = {"X-Api-Key": self._app, "X-Timestamp": ms, "X-Nonce": uuid4().hex,
                   "Authorization": base64.b64encode(self._key.sign(payload)).decode()}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            url = HOST + path + ("?" + query if query else "")
            response = self.client.request(method, url, headers=headers, content=body, follow_redirects=False)
        except httpx.RequestError:
            raise QuoteError("富途网络连接失败") from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        code = body.get("ret_code") if isinstance(body, dict) else None
        if response.status_code != 200 or code != 0:
            detail = str(code) if type(code) is int else "未知"
            meaning = {-8: "不支持该市场或品类", -9: "缺少行情权限", -10: "无数据",
                       -11: "接口限频", -12: "历史额度不足", -12006: "签名或时钟校验失败"}
            raise QuoteError(f"富途 HTTP {response.status_code}，业务码 {detail}（{meaning.get(code, '请求失败')}）")
        return body if envelope else body.get("data")

    def bars(self, symbol, start, end):
        data = self._request(symbol + "/history-kline", {"start": str(start), "end": str(end), "ktype": 2,
                                                     "autype": 0, "num": 200, "extended_time": 0})
        if not isinstance(data, dict) or not isinstance(data.get("kline_list"), list):
            raise QuoteError("富途日线格式异常")
        return data["kline_list"]

    def releases(self, series, end):
        rows = self._request("macro/indicator-history", {"indicator_id": series, "time": str(end), "max_count": 12})
        if not isinstance(rows, list):
            raise QuoteError("富途经济发布记录格式异常")
        return rows

    def economic_calendar(self, start: date, end: date):
        if end<start or (end-start).days>14:
            raise ValueError('Economic calendar range must be 1–15 days')
        items=[]
        seen=set()
        reported=[]
        page=''
        for index in range(10):
            params={'begin_date':str(start),'end_date':str(end),'market':'US',
                    'tab_type':'ECONOMIC_DATA','page_size':100}
            if page:params['page_flag']=page
            raw=self._request('economic-calendar/list',params,envelope=True)
            data=raw.get('data')
            pagination=raw.get('pagination') or {}
            reported.append(pagination.get('total'))
            if not isinstance(data,dict) or not isinstance(data.get('items'),list):
                raise QuoteError('富途经济日历格式异常')
            items.extend(data['items'])
            if pagination.get('completed') is True:
                return {'items':items,'pages':index+1,'total':reported[0],'reported_totals':reported,
                        'returned':len(items),'complete':True}
            page=pagination.get('page_flag')
            if not page or page in seen:raise QuoteError('富途经济日历分页不完整')
            seen.add(page)
        raise QuoteError('富途经济日历超过本轮分页预算，未使用截断数据')

    def snapshot(self, symbols):
        body = json.dumps({"code_list": list(symbols)}, separators=(",", ":")).encode()
        data = self._request("snapshot", {}, body=body)
        if not isinstance(data, dict) or not isinstance(data.get("snapshot_list"), list):
            raise QuoteError("富途行情快照格式异常")
        return data["snapshot_list"]

    def cashflow(self, symbol):
        data = self._request(symbol + "/financials/statements",
                             {"statement_type": 3, "financial_type": 10, "currency_code": "USD", "limit": 5})
        if not isinstance(data, dict) or not isinstance(data.get("report_list"), list):
            raise QuoteError("富途财务报表格式异常")
        return data["report_list"]
