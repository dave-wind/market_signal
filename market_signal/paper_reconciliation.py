"""Compare a declared, paper-only end-of-day export with the original local simulation.

There is no broker request, order entry, position mutation or live-account credential here.
"""
from datetime import date,datetime,timezone
from collections import defaultdict
from typing import Literal
from math import isclose

from pydantic import AwareDatetime,Field,PositiveFloat,model_validator

from . import paper_ledger,price_quality,ratings
from .evidence_contract import Contract
from .research_v4 import Symbol,digest
from .resource_store import committed_resource, read_resource, ResourceNotFound

PREFIX='paper-reconcile/1.0:'


class Fill(Contract):
    trade_id:str=Field(min_length=1,max_length=72,pattern=r'^[a-zA-Z0-9._-]+$')
    order_id:str=Field(min_length=1,max_length=72,pattern=r'^[a-zA-Z0-9._-]+$')
    symbol:Symbol
    side:Literal['buy','sell']
    quantity:PositiveFloat
    price:PositiveFloat
    filled_at:AwareDatetime


class Position(Contract):
    symbol:Symbol
    quantity:PositiveFloat
    cost_price:PositiveFloat|None=None


class Export(Contract):
    source:Literal['longbridge_paper']
    currency:Literal['USD']
    day:date
    as_of:AwareDatetime
    day_revision:int=Field(gt=0,strict=True)
    source_revision:int=Field(gt=0,strict=True)
    fills:list[Fill]=Field(max_length=500)
    fees_by_order_usd:dict[str,float]=Field(default_factory=dict)
    positions:list[Position]=Field(max_length=100)
    cash_usd:float=Field(ge=0)

    @model_validator(mode='after')
    def validate_export(self):
        cal=ratings.calendar()
        if not cal.is_session(self.day) or not cal.session_close(self.day)<=self.as_of<=datetime.now(timezone.utc):
            raise ValueError('需要已收盘的常规交易日快照和真实时间')
        if self.as_of.astimezone(ratings.NY).date()!=self.day:
            raise ValueError('模拟快照时点须属于所选纽约交易日')
        if len({f.trade_id for f in self.fills})!=len(self.fills):raise ValueError('模拟成交编号重复')
        if len({p.symbol for p in self.positions})!=len(self.positions):raise ValueError('持仓代码重复')
        orders={}
        for f in self.fills:
            if not cal.session_open(self.day)<=f.filled_at<=cal.session_close(self.day):
                raise ValueError('成交时间不在该日常规时段内')
            if not f.symbol.endswith('.US'):raise ValueError('只对照美股和美元计价的模拟组合')
            if orders.setdefault(f.order_id,(f.symbol,f.side))!=(f.symbol,f.side):
                raise ValueError('同一模拟订单下的证券或方向冲突')
        if self.fees_by_order_usd.keys()-orders.keys() or any(v<0 for v in self.fees_by_order_usd.values()):
            raise ValueError('订单费用必须与模拟成交对应且非负')
        if any(not p.symbol.endswith('.US') for p in self.positions):
            raise ValueError('仅支持美股虚拟持仓')
        return self


class Reconciliation(Contract):
    declaration:Literal['user_declared_paper_only']='user_declared_paper_only'
    imported_at:AwareDatetime
    submitted:Export
    price_revision:int
    executions:list[dict]
    holdings:list[dict]
    nav_usd:float|None
    local_nav_usd:float
    missing_prices:list[str]
    fees_usd:float|None
    missing_fee_orders:int
    broker_identity_verified:Literal[False]=False
    changes_local_book:Literal[False]=False


def compare(data,day,board):
    if day.day!=data.day or day.active_rating!=data.source_revision or board.through!=data.day:
        raise ValueError('模拟账页、行情日期或正式评级修订不一致')
    fills=defaultdict(list)
    for f in data.fills:fills[(f.symbol,f.side)].append(f)
    base={(f['symbol'],f['side']):f for f in day.fills}
    executions=[]
    for symbol,side in sorted(set(base)|set(fills)):
        local=base.get((symbol,side))
        batch=fills.get((symbol,side),[])
        qty=sum(f.quantity for f in batch)
        price=sum(f.quantity*f.price for f in batch)/qty if qty else None
        reference=local['reference_close'] if local else None
        expected=local['quantity'] if local else 0
        status=('unexpected' if not local else 'missing' if not qty else 'matched' if isclose(qty,expected,abs_tol=1e-7)
                else 'partial' if qty<expected else 'excess')
        executions.append(dict(symbol=symbol,side=side,quantity_status=status,local_quantity=expected,
            reported_quantity=qty,reported_vwap=price,local_fill_price=local['simulated_price'] if local else None,
            reference_close=reference,adverse_vs_close_bp=round((1 if side=='buy' else -1)*(price/reference-1)*10000,5)
                if price and reference else None))
    positions={p.symbol:p for p in data.positions}
    holdings=[]
    missing=[]
    value=data.cash_usd
    for s in sorted(set(positions)|set(day.positions_usd)):
        ref=board.checks.get(s)
        p=positions.get(s)
        mark=None
        if ref and data.day in ref.pairs and data.day not in ref.blocked_days and data.day not in ref.rejected:
            mark=ref.pairs[data.day][0]
        if p and mark is None:missing.append(s)
        mv=mark*p.quantity if mark and p else None if p else 0
        if mv is not None:value+=mv
        holdings.append(dict(symbol=s,quantity=p.quantity if p else 0,close=mark,reported_usd=mv,
             original_usd=day.positions_usd.get(s,0),difference_usd=mv-day.positions_usd.get(s,0) if mv is not None else None,
             unrealized_usd=(mark-p.cost_price)*p.quantity if p and p.cost_price and mark else None))
    for row in holdings:
        row['weight_pct']=100*row['reported_usd']/value if not missing and value else None
    missing_orders={f.order_id for f in data.fills}-data.fees_by_order_usd.keys()
    return Reconciliation(imported_at=datetime.now(timezone.utc),submitted=data,price_revision=day.price_revision,
        executions=executions,holdings=holdings,nav_usd=value if not missing else None,local_nav_usd=day.nav_usd,
        missing_prices=missing,fees_usd=sum(data.fees_by_order_usd.values()) if not missing_orders else None,
        missing_fee_orders=len(missing_orders))


def archive(data):
    key=PREFIX+digest(data.model_dump(mode='json'))
    def build():
        day=paper_ledger.Day.model_validate(committed_resource(paper_ledger.PREFIX+'day:'+str(data.day),
                  paper_ledger.Day,data.day_revision)[2])
        board=price_quality.Board.model_validate(price_quality.read_board(day.day,day.price_revision)[2])
        return compare(data,day,board).model_dump(mode='json')
    read_resource(key,build,Reconciliation,None)
    rev,_,record=committed_resource(key,Reconciliation)
    return dict(revision=rev,result=record)


def load(revision):
    from .research_jobs import database
    with database() as db,db.cursor() as cur:
        cur.execute('SELECT resource_key FROM msr_v1_resource WHERE id=%s AND resource_key LIKE %s',(revision,PREFIX+'%'))
        row=cur.fetchone()
    if not row:raise ResourceNotFound('未找到外部模拟对账版本')
    return dict(revision=revision,result=committed_resource(row[0],Reconciliation,revision)[2])
