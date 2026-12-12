"""Five-session price states and Dirichlet-smoothed transition estimates."""
from collections import Counter, defaultdict
from datetime import date
from math import log, sqrt
from random import Random
from statistics import mean, stdev

from pydantic import BaseModel, Field

STATES = ("risk_on", "pullback", "recovery", "risk_off")
VERSION = "market-state/1.0"


class StateProbability(BaseModel):
    state: str
    probability: float = Field(ge=0,le=1)
    credible95: tuple[float,float]


class StateAssessment(BaseModel):
    model_version: str = VERSION
    through: date
    state: str
    previous_5d_state: str
    changed: bool
    return_5d_pct: float
    return_20d_pct: float
    standardized_5d_move: float | None
    volatility_20d_annual_pct: float
    volatility_trailing_percentile: float
    cross_asset_5d_pct: dict[str,float]
    next_5d_state: list[StateProbability]
    unconditional_next_5d: dict[str,float] = Field(default_factory=dict)
    conditional_transitions: int
    historical_transitions: int
    walk_forward: dict
    validated_predictive_edge: bool = False
    probability_up: None = None


def state_for(short, medium):
    if medium>=0:
        return "risk_on" if short>=0 else "pullback"
    return "recovery" if short>=0 else "risk_off"


def probabilities(counts):
    total=sum(counts.values())+len(STATES)
    return {s:(counts.get(s,0)+1)/total for s in STATES}


def brier(probability, observed):
    return sum((probability[s]-int(s==observed))**2 for s in STATES)


def block_interval(values, block=5):
    """Paired circular block bootstrap retains local dependence in forecast errors."""
    if len(values)<20:
        return None
    rng=Random(20261202)
    draws=[]
    for _ in range(2000):
        sample=[]
        while len(sample)<len(values):
            start=rng.randrange(len(values))
            sample.extend(values[(start+j)%len(values)] for j in range(block))
        draws.append(mean(sample[:len(values)]))
    draws.sort()
    return [round(draws[49],5),round(draws[1949],5)]


def assess_prices(closes, days):
    """Features use only bars through t; transitions use non-overlapping five-session steps."""
    spy=closes["SPY.US"]
    if len(days)<300 or any(d not in series for d in days for series in closes.values()):
        raise ValueError("At least 300 complete aligned sessions are required")
    prices=[spy[d] for d in days]
    returns=[log(b/a) for a,b in zip(prices,prices[1:])]
    def ret(i,n):
        return 100*(prices[i]/prices[i-n]-1)
    states={i:state_for(ret(i,5),ret(i,20)) for i in range(20,len(days))}
    points=list(range(20,len(days),5))
    counts=defaultdict(Counter)
    unconditional=Counter()
    losses=[]
    base_losses=[]
    persistence_losses=[]
    for a,b in zip(points,points[1:]):
        previous, target=states[a],states[b]
        if a>=252:
            losses.append(brier(probabilities(counts[previous]),target))
            base_losses.append(brier(probabilities(unconditional),target))
            persistence_losses.append(brier({s:float(s==previous) for s in STATES},target))
        counts[previous][target]+=1
        unconditional[target]+=1
    now=len(days)-1
    current=states[now]
    sample=counts[current]
    rng=Random(20261202)
    estimates=[]
    for s in STATES:
        alpha=sample.get(s,0)+1
        beta=sum(sample.values())+len(STATES)-alpha
        draws=sorted(rng.betavariate(alpha,beta) for _ in range(4000))
        estimates.append(StateProbability(state=s,probability=round(probabilities(sample)[s],5),
            credible95=(round(draws[99],5),round(draws[3899],5))))
    vol=stdev(returns[-20:])*sqrt(252)*100
    past_vol=[stdev(returns[i-20:i])*sqrt(252)*100 for i in range(max(20,len(returns)-252),len(returns))]
    scale=stdev(returns[-68:-5])*sqrt(5)
    standard=sum(returns[-5:])/scale if scale else None
    cross={k:round(100*(p[days[-1]]/p[days[-6]]-1),4) for k,p in closes.items()}
    validation={"method":"expanding window, five-session non-overlapping forecast origins",
                "vintage":"latest_adjusted_at_fetch","research_replay":True,"forecasts":len(losses),
                "multiclass_brier":round(mean(losses),5) if losses else None,
                "unconditional_brier":round(mean(base_losses),5) if base_losses else None,
                "persistence_brier":round(mean(persistence_losses),5) if persistence_losses else None,
                "brier_improvement_vs_unconditional":round(mean(b-a for a,b in zip(losses,base_losses)),5) if losses else None,
                "paired_block_bootstrap95":block_interval([b-a for a,b in zip(losses,base_losses)]),
                "bootstrap_block_forecasts":5,
                "price_state_only":True}
    return StateAssessment(through=days[-1],state=current,previous_5d_state=states[now-5],
        changed=current!=states[now-5],return_5d_pct=round(ret(now,5),4),return_20d_pct=round(ret(now,20),4),
        standardized_5d_move=round(standard,3) if standard is not None else None,
        volatility_20d_annual_pct=round(vol,3),
        volatility_trailing_percentile=round(100*sum(v<vol for v in past_vol)/len(past_vol),2),
        cross_asset_5d_pct=cross,next_5d_state=estimates,conditional_transitions=sum(sample.values()),
        historical_transitions=sum(unconditional.values()),walk_forward=validation,
        unconditional_next_5d=probabilities(unconditional))
