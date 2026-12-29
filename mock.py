"""가상 1,000만 원 모의 투자. 마감 정리 때 하루씩 이어서 계산한다. 실제 주문과는 관계없다.

A 기본형: 코스피 종가가 60일선 위일 때만 투자 / B 공격형: 시장 조건 없이 항상 투자
A·B: 20일선 위인 관심종목 중 20거래일 수익률 상위 5개를 산다. 5거래일마다 순위를 다시 매긴다.
C 신고가형: 코스피가 60일선 위일 때, 종가가 직전 1년 최고 종가를 넘은 종목을 산다. 빈자리가 있으면 날마다 확인한다.
공통: 5종목까지 자산의 20%씩. 종가가 20일선 아래로 내려가면 정리한다. 종가로 판단하고 다음 거래일 시가에 사고판다.
네트워크·파일 접근 없음. 같은 입력에 같은 결과.
"""
START = '2026-12-29'            # 이날 종가로 처음 판단하고 다음 거래일부터 사고판다
CASH = 10_000_000
COUNT, EVERY, LOOK = 5, 5, 20   # 종목 수, 순위를 다시 매기는 거래일 간격, 수익률 기간
FEE, TAX = 0.00015, 0.0020      # 수수료(사고팔 때마다), 거래세(팔 때)
HIGH = 250                      # 신고가를 보는 기간(거래일)
PLANS = {'A': True, 'B': False, 'C': True}  # 코스피 60일선 조건을 쓰는지


def _ma(c, i, k):
    return sum(c[i - k + 1:i + 1]) / k


def _new_plan():
    return {'cash': CASH, 'hold': {}, 'orders': {'sell': {}, 'buy': []}, 'trades': []}


def new_state(k0):
    return {'last': START, 'n': 0, 'k0': k0, 'plans': {p: _new_plan() for p in PLANS},
            'hist': [{'d': START, **{p: CASH for p in PLANS}, 'K': k0}]}


def _decide(st, day, K, stocks, at):
    """day 종가로 다음 거래일 주문을 정한다"""
    i = K['d'].index(day)
    ma60 = _ma(K['c'], i, 60)
    st['market'] = {'k': round(K['c'][i], 2), 'ma60': round(ma60, 2), 'on': K['c'][i] > ma60}
    st['rebalance'] = st['n'] % EVERY == 0
    rank, high = [], []
    for s, S in stocks.items():
        j = at[s].get(day)
        if j is None or j < 120 or not S['v'][j]:
            continue
        if S['c'][j] > _ma(S['c'], j, 20):
            rank.append((S['c'][j] / S['c'][j - LOOK] - 1, s))
            if S['c'][j] > max(S['c'][max(0, j - HIGH):j]):
                high.append(rank[-1])
    top = [s for _, s in sorted(rank, key=lambda x: -x[0])[:COUNT]]
    new = [s for _, s in sorted(high, key=lambda x: -x[0])]   # 신고가 종목이 자리보다 많으면 20거래일 수익률 순
    for p, use in PLANS.items():
        P = st['plans'][p]
        on = st['market']['on'] or not use
        sell = dict(P['orders']['sell'])   # 거래정지로 못 판 주문은 남겨 둔다
        for s in P['hold']:
            j = at.get(s, {}).get(day)
            if not on:
                sell[s] = '코스피 60일선 아래'
            elif j is not None and stocks[s]['c'][j] < _ma(stocks[s]['c'], j, 20):
                sell[s] = '20일선 아래'
            elif p != 'C' and st['rebalance'] and s not in top:
                sell[s] = f'순위 {COUNT}위 밖'
        if not on:
            buy = []
        elif p == 'C':
            buy = [s for s in new if s not in P['hold']][:max(0, COUNT - len(P['hold']) + len(sell))]
        else:
            buy = [s for s in top if s not in P['hold']] if st['rebalance'] else []
        P['orders'] = {'sell': sell, 'buy': buy}


def _trade(st, day, stocks, at):
    """전날 정한 주문을 day 시가에 체결하고 종가로 평가한다"""
    for p, P in st['plans'].items():
        unit = st['hist'][-1][p] / COUNT   # 전날 자산의 20%
        left = {}
        for s, why in P['orders']['sell'].items():
            j = at.get(s, {}).get(day)
            if s not in P['hold']:
                continue
            if j is None or not stocks[s]['v'][j]:
                left[s] = why
                continue
            h, o = P['hold'].pop(s), stocks[s]['o'][j]
            got = round(o * h['q'] * (1 - FEE - TAX))
            P['cash'] += got
            P['trades'].append({'d': day, 's': s, 'side': '매도', 'q': h['q'], 'p': o, 'amt': got, 'pl': got - h['amt'], 'why': why})
        for s in P['orders']['buy']:
            j = at.get(s, {}).get(day)
            if j is None or not stocks[s]['v'][j] or len(P['hold']) >= COUNT:
                continue
            o = stocks[s]['o'][j]
            q = int(min(unit, P['cash']) / (o * (1 + FEE)))
            if q < 1:
                continue
            amt = round(o * q * (1 + FEE))
            P['cash'] -= amt
            P['hold'][s] = {'q': q, 'p': o, 'amt': amt, 'd': day, 'c': o}
            P['trades'].append({'d': day, 's': s, 'side': '매수', 'q': q, 'p': o, 'amt': amt})
        P['orders'] = {'sell': left, 'buy': []}
        for s, h in P['hold'].items():
            j = at.get(s, {}).get(day)
            if j is not None:
                h['c'] = stocks[s]['c'][j]


def _split(st, stocks, at):
    """액면분할 등으로 과거 시세가 바뀌면 보유 수량과 매수가를 맞춘다"""
    for P in st['plans'].values():
        for s, h in P['hold'].items():
            j = at.get(s, {}).get(st['last'])
            if j is not None and stocks[s]['v'][j] and abs(h['c'] / stocks[s]['c'][j] - 1) > 0.05:
                r = h['c'] / stocks[s]['c'][j]
                h['q'], h['p'], h['c'] = round(h['q'] * r), h['p'] / r, stocks[s]['c'][j]


def advance(st, K, stocks, until):
    """저장해 둔 상태 st를 until 날짜까지 하루씩 진행한다. 이미 계산한 날은 다시 계산하지 않는다"""
    at = {s: {d: i for i, d in enumerate(S['d'])} for s, S in stocks.items()}
    if not st:
        if START not in K['d'] or until < START:
            return None
        st = new_state(round(K['c'][K['d'].index(START)], 2))
        _decide(st, START, K, stocks, at)
    added = [p for p in PLANS if p not in st['plans']]
    if added:   # 나중에 추가한 계획은 마지막 계산일부터 같은 금액으로 시작한다
        for p in added:
            st['plans'][p] = _new_plan()
            for x in st['hist']:
                x[p] = CASH
        if st['last'] in K['d']:
            _decide(st, st['last'], K, stocks, at)
    _split(st, stocks, at)
    for day in [d for d in K['d'] if st['last'] < d <= until]:
        if sum(day in at[s] for s in stocks) < len(stocks) / 2:
            continue   # 종목 시세가 덜 들어온 날은 건너뛴다. 마지막 날이면 다음 실행 때 다시 계산한다
        _trade(st, day, stocks, at)
        st['last'], st['n'] = day, st['n'] + 1
        st['hist'].append({'d': day, **{p: round(P['cash'] + sum(h['q'] * h['c'] for h in P['hold'].values())) for p, P in st['plans'].items()},
                           'K': round(K['c'][K['d'].index(day)], 2)})
        _decide(st, day, K, stocks, at)
    return st
