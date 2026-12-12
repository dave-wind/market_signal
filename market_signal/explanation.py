"""Plain-language descriptions of computed evidence; no new trading rules."""

CONDITIONS = {
    "market_supports_trend": "市场环境是否支持趋势交易",
    "stock_trend_repaired": "股价是否站上20日均线，且该均线正在抬升",
    "score_at_least_65": "技术规则分是否达到65分（不是65%胜率）",
    "market_rebounding": "市场是否进入修复或上升状态",
    "recent_drawdown_at_least_8pct": "相对近63个交易日最高收盘价是否回落至少8%",
    "two_higher_lows": "最近三个交易日的最低价是否连续抬高",
    "closed_above_previous_high_and_sma5": "收盘价是否突破前一日高点和5日均线",
    "unlevered_benchmark_confirmed": "杠杆产品对应的非杠杆基准是否确认修复",
    "stop_distance_acceptable": "机械止损距离是否在规则允许范围内",
    "liquid_at_least_20m_usd_daily": "近20日平均每日成交金额是否至少2000万美元",
    "instrument_classification_verified": "产品类型和杠杆倍数是否已确认",
    "fundamentals_available": "是否有可供质量检查的财务数据",
    "report_published_before_asof_date": "财报是否在分析日期之前已公开",
    "report_no_older_than_180_days": "财报期间是否距分析日期不超过180天",
    "ttm_metrics_available_asof": "增长率和利润率是否在当时已经可得",
    "cashflow_currency_and_unit_verified": "现金流币种与单位是否已核对",
    "sector_available": "是否已知公司所属行业",
    "fcf_ttm_positive": "最近四个季度合计自由现金流是否为正",
    "latest_quarter_fcf_positive": "最新单季自由现金流是否为正",
    "revenue_growth_at_least_5pct": "最近四季营收同比增长是否至少5%",
    "net_margin_at_least_10pct": "最近四季净利率是否至少10%",
    "bank_insurer_requires_different_quality_model": "行业是否适用本套企业现金流模型（银行、保险等不适用）",
    "fresh_vix_below_30_for_leverage": "是否有新鲜且低于30的VIX观测，供杠杆风控使用",
    "no_known_event_within_holding_window": "拟持有期间是否没有已知重大事件（事件资料不完整）",
    "not_chasing_extended_price": "报价是否仍未超过规则允许的最高追入价",
}


def explain(r, bundle):
    f, decision = r['features'], r['decision']
    regimes = {'risk_off': '下降结构', 'risk_on': '上升趋势', 'recovery': '反弹修复',
               'panic': '价格急跌/恐慌状态', 'mixed': '信号混合'}
    verdicts = {
        'blocked_data': '数据不足或过期，当前不能形成有效入场信号。',
        'blocked_risk': '风险预算或可买股数不满足要求，当前不生成仓位。',
        'wait': '数据检查通过，但当前这套规则尚未满足入场条件。',
        'conditional_entry': '规则条件通过，仍需等价格触发；这不是立即买入结论。',
        'entry_signal': '当前这套规则检测到价格触发；不代表已经证明有盈利优势。',
    }
    stale = [s.split(':', 1)[1] for s in r['data_quality']['blocking_reasons'] if s.startswith('stale_quote:')]
    failed = [{'code': c['code'], 'meaning': CONDITIONS.get(c['code'], '该项条件未满足，需核对原始规则')}
              for c in r['conditions'] if not c['passed']]
    limitations = ['当前规则尚未证明有稳定交易优势；评分不能转换成上涨概率。',
                   '事件日历不完整，空事件列表不代表没有财报或其他风险。']
    if r['profile'] == 'technical':
        limitations.append('本次只计算技术规则，没有评估公司盈利质量、估值或长期投资价值。')
    if r['mode'] == 'replay':
        limitations.append('这是历史重放，所有触发和仓位仅是假设，不能用于现在下单。')
    return {
        'symbol': r['symbol'], 'decision_code': decision,
        'conclusion': verdicts[decision],
        'scope': ('趋势规则' if r['strategy'] == 'trend' else '反弹规则') +
                 (' + 财务质量门槛' if r['profile'] == 'quality' else '；未做基本面分析'),
        'data': {'analysis_time': r['as_of'], 'mode': r['mode'],
                 'time_meaning': '分析时间是程序运行/重放时间，不是行情更新时间；行情以各自报价时间和完整日线日期为准。',
                 'completed_daily_bar_date': f['date'], 'snapshot_collected_at': r['data_quality']['fetched_at'],
                 'quote_timestamps': {s: bundle.quotes[s].timestamp.isoformat()
                                      for s in r['data_quality']['quote_age_seconds']},
                 'stale_quote_symbols': stale,
                 'other_data_blocks': [b for b in r['data_quality']['blocking_reasons'] if not b.startswith('stale_quote:')]},
        'evidence': [
            f"截至{f['date']}的完整日线，市场规则归类为{regimes[r['market']['regime']]}。",
            f"历史收盘价{f['close']:.2f}美元，20日平均收盘价{f['sma20']:.2f}美元；股价位于该均线{'上方' if f['close'] > f['sma20'] else '下方'}。",
            f"最近20个交易日累计涨跌{f['return_20d']:.1%}；20日均线相比5个交易日前{'抬升' if f['sma20_slope_5d'] > 0 else '下降或持平'}。",
            f"技术规则分{r['score']}/100，是规则加分之和，不是{r['score']}%上涨概率。"],
        'unmet_conditions': failed,
        'price_levels': {'meaning': '根据历史日线计算的机械参考价；不是估值或预测。只有完整条件通过、数据有效时才能讨论触发。',
                         'reference_trigger_usd': r['levels']['entry_trigger'],
                         'reference_stop_usd': r['levels']['stop'],
                         'target_meaning': '2R表示目标距离是计划止损距离的两倍，不表示一定能涨到该价。',
                         'valid_now': r['actionable_now']},
        'position': r['entry_plan'],
        'position_meaning': 'null表示没有生成有效仓位计划；不是建议买0股，也不是判定公司没有价值。',
        'next_step': ('先由Codex通过长桥MCP更新报价和必要数据，再复算。' if decision == 'blocked_data'
                      else '逐项观察未满足条件；条件已通过时也需核对事件与风险，不按分数自动买入。'),
        'still_requires_judgment': ['商业逻辑是否成立、估值是否合理、重大事件如何影响公司。',
                                  '是否认可这套规则的假设，交易风险是否符合你的实际承受能力。'],
        'limitations': limitations,
    }
