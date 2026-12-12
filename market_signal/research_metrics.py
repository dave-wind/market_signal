"""Pure, point-in-time analytics shared by the v4 research endpoints and the worker."""
from collections import Counter, defaultdict
from math import log, sqrt
from statistics import mean, stdev
from .market_state import STATES, brier, probabilities, state_for


def window_check(board, symbol, sessions):
    """An edge belongs to the window only if both its endpoints are used."""
    check = board.checks.get(symbol)
    if check is None:
        return [f'{symbol} 未在该日核验']
    invalid = set(check.blocked_days) | set(check.rejected)
    issues = [f'{symbol} {d} 收盘缺失或有争议' for d in sessions if d not in check.pairs or d in invalid]
    issues.extend(f'{symbol} {d} 跨日收益已隔离' for d in sessions[1:] if d in check.blocked_edges)
    return issues


def returns(board, symbol, days, leg=1):
    pairs = board.checks[symbol].pairs
    return 100 * (pairs[days[-1]][leg] / pairs[days[0]][leg] - 1)


def relative(board, stock, peer, days):
    keys = (stock, peer, 'SPY.US')
    gaps = [gap for s in keys for gap in window_check(board, s, days)]
    if gaps:
        return {}, gaps
    a, p, b = (returns(board, s, days) for s in keys)
    return dict(peer=peer, stock_pct=round(a, 6), peer_pct=round(p, 6), spy_pct=round(b, 6),
                stock_minus_spy_pp=round(a-b, 6), peer_minus_spy_pp=round(p-b, 6),
                stock_minus_peer_pp=round(a-p, 6)), []


def price_audit(board, symbol, days):
    gaps = window_check(board, symbol, days)
    check = board.checks.get(symbol)
    if not check:
        return {}, gaps
    facts = dict(vintage=check.vintage, changed_days=[str(d) for d in check.changed_days if d in days],
                 actions=[f.model_dump(mode='json') for f in check.findings if f.day in days[1:]],
                 source_gaps=check.source_gaps, previous_revision=board.previous_revision)
    if not gaps:
        a, b = (returns(board, symbol, days, i) for i in (0, 1))
        facts.update(raw_pct=round(a, 6), forward_pct=round(b, 6), difference_pp=round(b-a, 6),
                     sign_changed=((a>0)-(a<0))!=((b>0)-(b<0)))
    return facts, gaps


def change(a, b, outcome):
    if a is None or b is None:
        return dict(change='unrated', evaluation='unrated', directional_hit_delta=None)
    relation = ('unchanged' if a==b else 'to_neutral' if b==3 else 'from_neutral' if a==3
                else 'reversed' if (a-3)*(b-3)<0 else 'same_direction')
    paired = outcome not in (None, 0) and 3 not in (a,b)
    return dict(change=relation, evaluation='pending' if outcome is None else 'paired' if paired else 'unpaired',
                directional_hit_delta=(int((b-3)*outcome>0)-int((a-3)*outcome>0)) if paired else None)


def state_control(prices):
    """Five-session diagnostic. Keep the 15 known days of the future 20-day label."""
    if len(prices)<300:
        return {'status':'short_history'}
    transitions = defaultdict(Counter)
    counts, past, losses = Counter(), [], []
    def state(t):
        return state_for(prices[t]-prices[t-5],prices[t]-prices[t-20])
    for t in range(20,len(prices)-5,5):
        current, actual = state(t),state(t+5)
        if t>=252:
            held = Counter(state_for(g-1,prices[t]*g-prices[t-15]) for g in past)
            predictions = [probabilities(c) for c in (counts,transitions[current],held)]
            binary = [(p['risk_on']+p['recovery']-int(actual in ('risk_on','recovery')))**2 for p in predictions[:2]]
            losses.append([*(brier(p,actual) for p in predictions),*binary])
        past.append(prices[t+5]/prices[t])
        transitions[current][actual]+=1
        counts[actual]+=1
    keys=('unconditional','transition','known_15','binary_unconditional','binary_transition')
    return dict(status='research_replay', forecasts=len(losses), states=list(STATES),
                brier={key:round(mean(column),7) for key,column in zip(keys,zip(*losses))})


def risk_features(board):
    days=board.sessions[-64:]
    gaps=window_check(board,'SPY.US',days)
    if len(days)<64:gaps.append('缺少 64 日核验价格')
    if gaps:return {},gaps
    p=[board.checks['SPY.US'].pairs[d][1] for d in days]
    changes=[log(b/a) for a,b in zip(p,p[1:])]
    realized={str(n):round(stdev(changes[-n:])*sqrt(252)*100,4) for n in (5,20,63)}
    path=p[-21:]
    drawdown=max(100*(1-price/max(path[:i+1])) for i,price in enumerate(path))
    return dict(realized_annual_vol_pct=realized, trailing_max_drawdown_20_pct=round(drawdown,4),
                spy_20_pct=round(returns(board,'SPY.US',days[-21:]),5)),[]


def volatility_control(prices, sessions):
    """Annual frozen fit for post-signal close +1 to +21 volatility. No future bars at fit time."""
    import numpy as np
    if len(prices)!=len(sessions) or len(prices)<350:return {'status':'short_history'}
    p=np.asarray(prices,dtype=float)
    if not np.isfinite(p).all() or np.min(p)<=0:raise ValueError('无效的市场价格')
    log_r=np.diff(np.log(p))
    def features(t):
        vols=[np.std(log_r[t-n:t],ddof=1)*np.sqrt(252)*100 for n in (5,20,63)]
        return [*(100*(p[t]/p[t-n]-1) for n in (5,20,63)),
                100*(p[t]/p[t-62:t+1].max()-1),*(np.log(max(v,1e-8)) for v in vols)]
    last=len(p)-1
    first=next(i for i,d in enumerate(sessions) if d.year==sessions[-1].year)
    history=range(127,first-21)
    if len(history)<252:return {'status':'short_history'}
    x=np.asarray([features(t) for t in history])
    y=np.asarray([np.log(max(1e-8,np.std(log_r[t+1:t+21],ddof=1)*np.sqrt(252)*100)) for t in history])
    center=x.mean(0)
    scale=x.std(0)
    scale[scale<1e-10]=1
    a=(x-center)/scale
    coef=np.linalg.solve(a.T@a+.10*len(x)*np.eye(x.shape[1]),a.T@(y-y.mean()))
    predicted=np.exp(y.mean()+((features(last)-center)/scale)@coef)
    if not np.isfinite(predicted):return {'status':'unstable'}
    return dict(status='research_only',version='volatility-ridge/1.0',training_dates=len(history),
                training_last_label=str(sessions[history[-1]+21]),through=str(sessions[last]),
                horizon=20,entry_lag=1,annualized_volatility_pct=round(float(predicted),4))


def portfolio_risk(board, weights):
    """Frozen target weights, accounting for residual cash at zero return."""
    days=board.sessions[-64:]
    gaps=[g for s in set(weights)|{'SPY.US'} for g in window_check(board,s,days)]
    if len(days)<64 or not weights or any(x<=0 for x in weights.values()) or sum(weights.values())>1.000001:
        gaps.append('缺少完整风险窗口或合资格目标')
    if gaps:return {},sorted(gaps)
    def daily(s):
        p=[board.checks[s].pairs[d][1] for d in days]
        return [y/x-1 for x,y in zip(p,p[1:])]
    def cov(a,b):
        x,y=mean(a),mean(b)
        return sum((i-x)*(j-y) for i,j in zip(a,b))/(len(a)-1)
    spy=daily('SPY.US')
    series={s:daily(s) for s in weights}
    basket=[sum(w*series[s][i] for s,w in weights.items()) for i in range(len(spy))]
    var,benchmark=cov(basket,basket),cov(spy,spy)
    if not var or not benchmark:return {},['样本方差为零']
    component={s:round(w*cov(series[s],basket)/var,6) for s,w in weights.items()}
    return dict(samples=len(spy),target_weights=weights,variance_contribution=component,
                beta_spy=round(cov(basket,spy)/benchmark,5),
                annual_vol_pct=round(sqrt(var*252)*100,4),spy_vol_pct=round(sqrt(benchmark*252)*100,4)),[]


def selection_scores(rows, keep, outcomes):
    """Compare the same number of decisions. No sign changes, resampling or missing-price substitutions."""
    selected=set(keep)
    base=sorted(rows,key=lambda s:(-abs(rows[s]),s))[:len(keep)]
    if not selected or len(selected)!=len(keep) or selected-set(rows) or any(v==0 for v in rows.values()):
        raise ValueError('同覆盖比较的目标、方向或数量不符')
    added=sorted(selected-set(base))
    dropped=sorted(set(base)-selected)
    out=dict(kept=sorted(selected),baseline=base,overlap=len(selected.intersection(base)),gain_pp=None,
             added=added,dropped=dropped,added_pp=None,dropped_pp=None)
    if any(outcomes.get(s) is None for s in rows):return out
    def payoff(symbols):
        return mean((1 if rows[s]>0 else -1)*outcomes[s] for s in symbols)
    def component(symbols):
        return round(sum((1 if rows[s]>0 else -1)*outcomes[s] for s in symbols)/len(keep),6)
    out.update(added_pp=component(added),dropped_pp=component(dropped),
               model_pp=round(payoff(sorted(selected)),6),baseline_pp=round(payoff(base),6),
               gain_pp=round(payoff(sorted(selected))-payoff(base),6))
    return out
