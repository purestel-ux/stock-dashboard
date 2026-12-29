"""시간대별 주식 대시보드

하루 4번(07:30 장전 / 12:10 오전장 / 16:00 마감 / 20:00 저녁) 자료를 모아 docs/index.html 을 새로 만든다.
GitHub Actions 가 정해진 시간에 실행하고, GitHub Pages 가 docs 폴더를 웹페이지로 보여 준다.

직접 실행:  python dashboard.py            (지금 시각에 맞는 시간대)
            python dashboard.py --slot close (시간대 지정: morning / midday / close / evening)
필요한 것:  파이썬 3.9 이상. 추가 설치 없음.
"""
import bisect, csv, html, json, os, re, statistics, sys, time, datetime as dt
import urllib.request, urllib.parse, xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import mock
from rules import eval_rules

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(HERE, 'docs')
DATA = os.path.join(DOCS, 'data')
KST = dt.timezone(dt.timedelta(hours=9))
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}

SLOTS = {
    'morning': '07:30 장전 브리핑',
    'midday': '12:10 오전장 정리',
    'close': '16:00 마감 정리',
    'evening': '20:00 저녁 요약',
}
GROUPS = {
    '해외 증시': [('S&P 500', '^GSPC'), ('나스닥', '^IXIC'), ('다우', '^DJI'), ('필라델피아 반도체', '^SOX'), ('VIX', '^VIX')],
    '미국 주요 종목': [('엔비디아', 'NVDA'), ('마이크론', 'MU'), ('브로드컴', 'AVGO'), ('TSMC', 'TSM'), ('ASE', 'ASX'), ('AMD', 'AMD'),
                 ('테슬라', 'TSLA'), ('애플', 'AAPL'), ('마이크로소프트', 'MSFT'), ('알파벳', 'GOOGL')],
    '미국 선물': [('S&P 선물', 'ES=F'), ('나스닥 선물', 'NQ=F')],
    '국내 증시': [('코스피', '^KS11'), ('코스닥', '^KQ11')],
    '환율·금리·원자재': [('원/달러', 'KRW=X'), ('미국 10년물', '^TNX'), ('WTI', 'CL=F'), ('금', 'GC=F'), ('비트코인', 'BTC-USD')],
}
PLAN = {   # 시간대별로 모을 것
    'morning': {'groups': ['해외 증시', '미국 주요 종목', '환율·금리·원자재', '국내 증시'], 'news': ['미국 증시 마감', '반도체 주가', '코스피 전망'], 'watch': 'reuse'},
    'midday': {'groups': ['국내 증시', '환율·금리·원자재'], 'news': ['특징주', '오전장 증시'], 'watch': 'quote'},
    'close': {'groups': ['국내 증시', '환율·금리·원자재'], 'news': ['마감 시황', '외국인 순매수'], 'watch': 'full'},
    'evening': {'groups': ['미국 선물', '국내 증시', '환율·금리·원자재'], 'news': ['증시 일정', '반도체 전망'], 'watch': 'reuse'},
}


def http(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def chart(sym, days):
    now = int(time.time())
    url = (f'https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}'
           f'?period1={now - days * 86400}&period2={now}&interval=1d')
    return json.loads(http(url))['chart']['result'][0]


def quote(sym):
    """현재가(장중이면 지연 시세)와 전일 종가 대비 등락률"""
    try:
        res = chart(sym, 10)
        m = res['meta']
        bars = [(t, c) for t, c in zip(res['timestamp'], res['indicators']['quote'][0]['close']) if c is not None]
        price = m.get('regularMarketPrice') or bars[-1][1]
        # 전일 종가 = 시세 날짜보다 앞선 마지막 봉. 날짜는 거래소 현지 기준 (미국장은 한국 시간으로 자정을 넘긴다)
        tz = dt.timezone(dt.timedelta(seconds=m.get('gmtoffset', 32400)))
        day = lambda t: dt.datetime.fromtimestamp(t, tz).date()
        mkt_day = day(m.get('regularMarketTime', bars[-1][0]))
        prev = next((c for t, c in reversed(bars) if day(t) < mkt_day), None)
        t = dt.datetime.fromtimestamp(m.get('regularMarketTime', 0), KST).strftime('%m-%d %H:%M')
        return {'price': price, 'chg': (price / prev - 1) * 100 if prev else None, 'time': t}
    except Exception as e:
        return {'error': str(e)[:80]}


def series(sym):
    res = chart(sym, 2 * 365)
    q = res['indicators']['quote'][0]
    S = {'d': [], 'o': [], 'c': [], 'v': []}
    for i, t in enumerate(res['timestamp']):
        if q['close'][i] is not None and q['open'][i] is not None:
            S['d'].append(dt.datetime.fromtimestamp(t, KST).strftime('%Y-%m-%d'))
            S['o'].append(q['open'][i]); S['c'].append(q['close'][i]); S['v'].append(q['volume'][i] or 0)
    return S


# 뉴스에서 뺄 출처 (주소에 이 글자가 있으면 제외): 네이버 프리미엄콘텐츠
NEWS_SKIP = ('premium.naver.com',)


def news(query, n=6):
    url = 'https://news.google.com/rss/search?' + urllib.parse.urlencode({'q': query + ' when:1d', 'hl': 'ko', 'gl': 'KR', 'ceid': 'KR:ko'})
    try:
        root = ET.fromstring(http(url))
    except Exception as e:
        return [{'error': str(e)[:80]}]
    out = []
    for it in root.iter('item'):
        title = it.findtext('title') or ''
        src = it.findtext('source') or ''
        el = it.find('source')
        if el is not None and any(k in (el.get('url') or '') for k in NEWS_SKIP):
            continue
        if src and title.endswith(' - ' + src):
            title = title[: -len(src) - 3]
        try:
            pub = dt.datetime.strptime(it.findtext('pubDate'), '%a, %d %b %Y %H:%M:%S %Z').replace(tzinfo=dt.timezone.utc).astimezone(KST).strftime('%m-%d %H:%M')
        except Exception:
            pub = ''
        out.append({'title': title, 'source': src, 'time': pub, 'link': it.findtext('link') or ''})
        if len(out) >= n:
            break
    return out


def read_watchlist():
    with open(os.path.join(HERE, 'watchlist.csv'), encoding='utf-8-sig') as f:
        return [r for r in csv.DictReader(f) if r.get('심볼')]


def watch_quotes(wl):
    with ThreadPoolExecutor(8) as ex:
        qs = list(ex.map(lambda r: quote(r['심볼']), wl))
    return [{'name': r['종목명'], 'sym': r['심볼'], 'theme': r.get('테마', ''), **q} for r, q in zip(wl, qs)]


PERIODS = {21: '1개월', 63: '3개월', 125: '6개월'}   # 차트의 기간 버튼과 같은 거래일 수


SERIES = {}   # 심볼 → 2년 일봉. 마감 정리 때 채워서 시장 상태 계산에 쓴다
CHARTS = {}   # 심볼 → 차트 자료. 마감 정리 때 채워서 docs/data/charts.json 에 저장


def pack_chart(name, S, n=125):
    """최근 n거래일(약 6개월) 종가와 20일선·60일선. 값은 종가 기준"""
    c = S['c']
    lo = max(0, len(c) - n)
    dig = 0 if c[-1] >= 5000 else 2

    def ma(k):
        return [None if i < k - 1 else round(sum(c[i - k + 1:i + 1]) / k, dig) for i in range(lo, len(c))]
    return {'n': name, 'd': [d[2:].replace('-', '') for d in S['d'][lo:]], 'c': [round(v, dig) for v in c[lo:]], 'm20': ma(20), 'm60': ma(60)}


def index_charts():
    def one(p):
        try:
            S = SERIES[p[1]] = series(p[1])
            CHARTS[p[1]] = pack_chart(p[0], S)
        except Exception as e:
            print('차트 자료 실패:', p[0], str(e)[:80])
    with ThreadPoolExecutor(6) as ex:
        list(ex.map(one, [p for g in GROUPS.values() for p in g]))


def watch_rules(wl):
    def one(r):
        try:
            S = SERIES[r['심볼']] = series(r['심볼'])
            x = eval_rules(S)
            CHARTS[r['심볼']] = pack_chart(r['종목명'], S)
            x['거래없음'] = CHARTS[r['심볼']]['h'] = x['거래정지의심']
            c = S['c']
            x['시가'] = S['o'][-1]
            x['이평'] = {str(k): sum(c[-k:]) / k for k in (3, 5, 10, 20, 60, 200) if len(c) >= k}   # 돋보기 설명용
            x['수익'] = {str(n): round((c[-1] / c[-n] - 1) * 100, 1) for n in PERIODS if len(c) >= n}
            return {'name': r['종목명'], 'sym': r['심볼'], 'theme': r.get('테마', ''), **x}
        except Exception as e:
            return {'name': r['종목명'], 'sym': r['심볼'], 'error': str(e)[:80]}
    with ThreadPoolExecutor(8) as ex:
        return list(ex.map(one, wl))


# 시장 공포 기준 (참고 표시용 초안, "04 주식 평가" 폴더 backtest_types.py 와 같은 값). 신호·경고에는 넣지 않는다
FEAR_BREADTH, FEAR_INDEX, FEAR_MIN, FEAR_DAYS = 80, -10, 20, 20


def market_state(K, stocks):
    """코스피 일봉 K와 관심종목 일봉 {심볼: 일봉}으로 시장 상태를 계산한다. 네트워크·파일 접근 없음"""
    below = {}   # 날짜 → {심볼: 20일선 아래인지}
    for sym, S in stocks.items():
        c = S['c']
        for n in range(max(19, len(c) - 60), len(c)):
            below.setdefault(S['d'][n], {})[sym] = c[n] < sum(c[n - 19:n + 1]) / 20
    days = []
    for n in range(max(59, len(K['c']) - 40), len(K['c'])):
        b = below.get(K['d'][n], {})
        if len(b) >= max(FEAR_MIN, len(stocks) / 2):   # 종목 시세가 덜 들어온 날은 뺀다
            dd = (K['c'][n] / max(K['c'][n - 59:n + 1]) - 1) * 100
            share = sum(b.values()) / len(b) * 100
            days.append({'기준일': K['d'][n], '코스피': round(K['c'][n], 2), '코스피고점대비60일': round(dd, 1), '아래': sum(b.values()), '전체': len(b), '비율': round(share, 1),
                         '지수해당': dd <= FEAR_INDEX, '비율해당': share >= FEAR_BREADTH})
    if not days:
        return None
    fear = [x['지수해당'] and x['비율해당'] for x in days]
    now = below[days[-1]['기준일']]
    old = below[days[-2]['기준일']] if len(days) > 1 else {}
    return {**days[-1], '공포': fear[-1], '최근공포일수': sum(fear[-FEAR_DAYS:]),
            '일별': [{**x, '공포': f} for x, f in zip(days, fear)][-FEAR_DAYS:],
            '아래종목': [s for s in now if now[s]],
            '내려감': [s for s in now if now[s] and old.get(s) is False],
            '올라옴': [s for s in now if not now[s] and old.get(s)],
            '빠짐': [s for s in old if s not in now]}


# 지수와 비교: 마감 정리 때만 계산한다
COMPARE = [('코스피', '^KS11'), ('코스닥', '^KQ11'), ('S&P 500', '^GSPC'), ('나스닥', '^IXIC')]
FX = 'KRW=X'
COMPARE_YEARS = (1, 2, 5, 10, 20)


def long_close(sym):
    """20년 남짓의 종가 {거래소 현지 날짜: 종가}"""
    res = chart(sym, 21 * 366)
    m = res['meta']
    # +1시간: 환율 봉은 런던 0시 기준이라 서머타임 때 하루 앞 날짜로 잡히는 것을 막는다
    tz = dt.timezone(dt.timedelta(seconds=m.get('gmtoffset', 32400) + 3600))
    D = {dt.datetime.fromtimestamp(t, tz).strftime('%Y-%m-%d'): c for t, c in zip(res['timestamp'], res['indicators']['quote'][0]['close']) if c}
    reg = m.get('currentTradingPeriod', {}).get('regular', {})
    if sym in ('^GSPC', '^IXIC') and reg.get('start', 0) <= time.time() < reg.get('end', 0):
        D.pop(dt.datetime.fromtimestamp(reg['start'], tz).strftime('%Y-%m-%d'), None)   # 미국장이 열려 있으면 오늘 봉은 뺀다
    return D


def index_compare(L, stocks):
    """지수 종가 L({심볼: {날짜: 종가}})과 관심종목 일봉 목록으로 기간별 수익률을 계산한다. 네트워크·파일 접근 없음"""
    K = L.get('^KS11')
    if not K:
        return None
    kd = sorted(K)
    end = kd[-1]
    ds = {s: sorted(D or {}) for s, D in L.items()}

    def at(D, days, d):   # d 또는 그 전 마지막 종가
        i = bisect.bisect_right(days, d)
        return D[days[i - 1]] if i else None

    def ret(D, days, a):
        x, y = at(D, days, a), at(D, days, end)
        return (y / x - 1) * 100 if x and y else None
    r1 = lambda v: None if v is None else round(v, 1)
    starts = [(label, kd[-n]) for n, label in PERIODS.items() if len(kd) >= n]   # 순위와 같은 날짜부터
    for y in COMPARE_YEARS:
        starts.append((f'{y}년', f'{int(end[:4]) - y}{end[4:].replace("-02-29", "-02-28")}'))
    W = [(dict(zip(S['d'], S['c'])), S['d']) for S in stocks]
    out = []
    for label, a in starts:
        fx = ret(L[FX], ds[FX], a) if L.get(FX) else None
        row = {'기간': label, '시작': a, '지수': {}, '원화': {}}
        for _, s in COMPARE:
            v = ret(L[s], ds[s], a) if L.get(s) else None
            row['지수'][s] = r1(v)
            if s in ('^GSPC', '^IXIC'):
                row['원화'][s] = r1(((1 + v / 100) * (1 + fx / 100) - 1) * 100) if v is not None and fx is not None else None
        ks = ret(K, kd, a)
        ws = [v for v in (ret(D, days, a) for D, days in W) if v is not None]   # 그 기간의 시세가 다 있는 종목만
        if ks is not None and len(ws) >= max(1, len(W) / 2):
            row['관심'] = {'중앙값': r1(statistics.median(ws)), '이긴수': sum(v > ks for v in ws), '전체': len(ws)}
        out.append(row)
    dd = {}
    for _, s in COMPARE:
        top = low = 0
        for d in ds.get(s, []):
            if starts[len(starts) - len(COMPARE_YEARS)][1] <= d <= end:
                top = max(top, L[s][d]); low = min(low, L[s][d] / top - 1)
        dd[s] = round(low * 100, 1) if top else None
    return {'기준일': end, '기간별': out, '최대하락1년': dd}


def fetch_compare():
    def one(s):
        try:
            return s, long_close(s)
        except Exception as e:
            print('지수 비교 자료 실패:', s, str(e)[:80])
            return s, None
    with ThreadPoolExecutor(5) as ex:
        return dict(ex.map(one, [s for _, s in COMPARE] + [FX]))


def update_mock(K, stocks):
    """가상 모의 투자를 마지막 마감까지 이어서 계산해 docs/data/mock.json 에 저장한다. 실패해도 전체 실행은 멈추지 않는다"""
    now = dt.datetime.now(KST)
    until = now.date() if now.strftime('%H%M') >= '1545' else now.date() - dt.timedelta(days=1)   # 장중 시세는 쓰지 않는다
    try:
        st = mock.advance(load('mock'), K, stocks, until.isoformat())
        if st:
            with open(os.path.join(DATA, 'mock.json'), 'w', encoding='utf-8') as f:
                json.dump(st, f, ensure_ascii=False, indent=1)
    except Exception as e:
        print('모의 투자 계산 실패:', repr(e)[:120])


def collect(slot):
    plan = PLAN[slot]
    data = {'slot': slot, 'title': SLOTS[slot], 'updated': dt.datetime.now(KST).strftime('%Y-%m-%d %H:%M'), 'groups': {}, 'news': {}}
    for g in plan['groups']:
        with ThreadPoolExecutor(6) as ex:
            qs = list(ex.map(lambda p: quote(p[1]), GROUPS[g]))
        data['groups'][g] = [{'name': n, 'sym': s, **q} for (n, s), q in zip(GROUPS[g], qs)]
    for q in plan['news']:
        data['news'][q] = news(q)
    wl = read_watchlist()
    if plan['watch'] in ('quote', 'full'):
        data['watch'] = watch_quotes(wl)
    if plan['watch'] == 'full':
        data['rules'] = watch_rules(wl)
        index_charts()
        K = SERIES.get('^KS11')
        data['market'] = market_state(K, {r['심볼']: SERIES[r['심볼']] for r in wl if r['심볼'] in SERIES}) if K else None
        halted = {r['sym'] for r in data['rules'] if r.get('거래없음')}
        data['compare'] = index_compare(fetch_compare(), [SERIES[r['심볼']] for r in wl if r['심볼'] in SERIES and r['심볼'] not in halted])
        update_mock(K, {r['심볼']: SERIES[r['심볼']] for r in wl if r['심볼'] in SERIES})
        if CHARTS:
            with open(os.path.join(DATA, 'charts.json'), 'w', encoding='utf-8') as f:
                json.dump(CHARTS, f, ensure_ascii=False, separators=(',', ':'))
        data['rules_date'] = next((r['기준일'] for r in data['rules'] if '기준일' in r), '')
    else:
        prev = load('close')   # 마지막 마감 정리의 원칙 점검을 다시 보여 준다
        if prev and prev.get('rules'):
            data['rules'] = prev['rules']; data['rules_date'] = prev.get('rules_date', '')
            for k in ('market', 'compare'):
                if k in prev:
                    data[k] = prev[k]
        if slot == 'evening':
            data['watch'] = watch_quotes(wl)
    return data


def load(slot):
    p = os.path.join(DATA, slot + '.json')
    if os.path.exists(p):
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    return None


# ---------------------------------------------------------------- HTML
E = html.escape


def fmt(v, d=2):
    if v is None:
        return '-'
    if abs(v) >= 1000:
        return f'{v:,.0f}'
    return f'{v:,.{d}f}'


def chg(v):
    if v is None:
        return '<span class="flat">-</span>'
    cls = 'up' if v > 0 else 'down' if v < 0 else 'flat'
    sign = '▲' if v > 0 else '▼' if v < 0 else ''
    return f'<span class="{cls}">{sign}{abs(v):.2f}%</span>'


def nm(x):
    return f'<button class="nm" data-s="{E(x["sym"])}">{E(x["name"])}</button>'


# 돋보기 설명: (묶음, 판정 키, 이름, 기준). 기준을 바꾸면 rules.py 와 함께 고친다.
EXPLAIN = [
    ('종목 선정', '바닥권', '바닥권', '1년(250거래일) 최고 종가 대비 -50% 이하'),
    ('종목 선정', '추격주의', '추격주의', '20거래일 수익률 +30% 이상, 또는 1년 최고 종가 대비 -5% 이내'),
    ('매수 신호 5가지', '골든크로스3_5', '골든크로스', '최근 3거래일 안에 3일선이 5일선을 위로 돌파'),
    ('매수 신호 5가지', 'RSI반등', 'RSI 반등', '최근 3거래일 안에 RSI(14)가 30 미만에서 30 이상으로 올라옴. RSI는 최근 14거래일의 상승폭과 하락폭을 비교한 0~100 값으로, 70 이상이면 상승, 30 이하면 하락 쪽으로 크게 쏠린 상태'),
    ('매수 신호 5가지', '몸통5일선돌파', '몸통 5일선 돌파', '기준일 시가는 5일선 아래, 종가는 5일선 위'),
    ('매수 신호 5가지', '정배열5_20_60', '정배열', '5일선이 20일선과 60일선보다 모두 위'),
    ('매수 신호 5가지', '거래량양봉', '거래량 실린 양봉', '최근 5거래일 안에 거래량이 직전 20일 평균의 2배 이상이고, 시가보다 오르며 전일 대비 +3% 이상인 날이 있음'),
    ('경계·정리 기준', '이탈5_10일선', '5·10일선 이탈', '종가가 5일선과 10일선보다 모두 아래'),
    ('경계·정리 기준', '이탈20일선', '20일선 이탈', '종가가 20일선 아래'),
    ('경계·정리 기준', '고점대비10_20', '고점 대비 -10~-20%', '60거래일 최고 종가 대비 -10% ~ -20%'),
    ('경계·정리 기준', '고점대비20초과', '고점 대비 -20% 초과', '60거래일 최고 종가 대비 -20%보다 더 하락'),
    ('참고', '위200일선', '200일선 위', '종가가 200일선 위'),
    ('참고', '거래정지의심', '거래정지 의심', '마지막 날까지 거래량 0이 2일 이상 이어짐'),
]
LENS = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5"/><path d="M15.5 15.5 21 21"/></svg>'


def lens(x):
    return f'<button class="mg" data-w="{E(x["sym"])}" aria-label="{E(x["name"])} 판정 설명">{LENS}</button>'


def why_data():
    """돋보기 창에 쓸 자료. 마지막 마감 정리의 원칙 점검에서 뽑는다"""
    out = {}
    for x in (load('close') or {}).get('rules', []):
        if 'error' not in x:
            out[x['sym']] = {'n': x['name'], 'd': x['기준일'], 'c': x['종가'], 'o': x.get('시가'), 'y': x['고점대비1년'], 'q': x['고점대비60일'], 'm': x['수익률20일'],
                             'r': x['RSI14'], 'a': {k: round(v, 1) for k, v in x.get('이평', {}).items()}, 'h': x.get('거래정지의심', ''),
                             'k': [None if x.get(e[1], '') is None else int(bool(x.get(e[1]))) for e in EXPLAIN]}
    js = json.dumps({'e': EXPLAIN, 's': out}, ensure_ascii=False, separators=(',', ':'))
    return js.replace('<', '\\u003c')


def section_groups(d):
    out = []
    for g, items in d['groups'].items():
        cards = []
        for it in items:
            if 'error' in it:
                cards.append(f'<div class="card"><div class="n">{E(it["name"])}</div><div class="v flat">갱신 실패</div></div>')
            else:
                cards.append(f'<button class="card" data-s="{E(it["sym"])}"><div class="n">{E(it["name"])}</div><div class="v">{fmt(it["price"])}</div><div class="c">{chg(it["chg"])}</div></button>')
        out.append(f'<h3>{E(g)}</h3><div class="cards">{"".join(cards)}</div>')
    return ''.join(out)


def section_market(d):
    if 'market' not in d:
        return ''
    m = d['market']
    if not m:
        return '<h3>시장 상태</h3><p class="muted">갱신 실패</p>'

    def card(name, val, hit, sub):
        v = f'<span class="hot">{val}</span>' if hit else val
        tag, attr = ('button', ' data-m') if m.get('일별') else ('div', '')   # 예전 자료에는 세부 내용이 없다
        return f'<{tag} class="card"{attr}><div class="n">{name}</div><div class="v">{v}</div><div class="c muted">{sub}</div></{tag}>'
    cards = (card('시장 공포', '해당' if m['공포'] else '아님', m['공포'], f'기준 2개 중 {m["지수해당"] + m["비율해당"]}개')
             + card('코스피 60일 고점', f'{m["코스피고점대비60일"]:.1f}%', m['지수해당'], f'기준 {FEAR_INDEX}% 이하')
             + card('20일선 아래 종목', f'{m["비율"]:.0f}%', m['비율해당'], f'기준 {FEAR_BREADTH}% 이상'))
    return (f'<h3>시장 상태 <span class="muted">(기준일 {E(m["기준일"])})</span></h3><div class="cards">{cards}</div>'
            f'<p class="muted">관심종목 {m["전체"]}개 중 {m["아래"]}개가 20일선 아래입니다. 최근 {FEAR_DAYS}거래일 중 공포에 해당한 날은 {m["최근공포일수"]}일입니다.{" 칸을 누르면 날짜별 값과 종목 변화를 볼 수 있습니다." if m.get("일별") else ""}<br>'
            '두 기준을 모두 채우면 공포로 표시합니다. 2021년 이후 공포 국면 12번 중 9번은 급락한 관심종목이 20거래일 뒤 평균적으로 올랐고, 3번은 더 내렸습니다. '
            '내린 3번은 공포가 길게 이어진 때였습니다. 참고 표시이며 매매 신호가 아닙니다.</p>')


def market_detail():
    """시장 상태 칸을 누르면 열리는 창 (마지막 마감 정리 기준)"""
    c = load('close') or {}
    m = c.get('market') or {}
    if not m.get('일별'):
        return ''
    R = {r['sym']: r for r in c.get('rules', []) if r.get('sym')}
    md = lambda s: f'{int(s[5:7])}/{int(s[8:])}'
    pct = lambda x: f'{x["비율"]:.0f}%'

    def names(title, syms):
        items = ''.join(f'<div class="nr">{nm(R[s])}</div>' for s in syms if s in R)
        return f'<h4>{title} ({len(syms)})</h4>' + (f'<div class="ng">{items}</div>' if items else '<p class="muted">없음</p>')
    days = m['일별'][::-1]
    out = ''
    if len(days) > 1:
        a, b = days[1], days[0]
        out = (f'<h4>전 거래일과 비교</h4><table class="mk"><tr><th></th><th class="r">{md(a["기준일"])}</th><th class="r">{md(b["기준일"])}</th></tr>'
               + ''.join(f'<tr><td>{n}</td><td class="r">{f(a)}</td><td class="r">{f(b)}</td></tr>' for n, f in (
                   ('시장 공포', lambda x: '해당' if x['공포'] else '아님'),
                   ('60일 고점', lambda x: f'{x["코스피고점대비60일"]:.1f}%'),
                   ('20일선 아래', lambda x: f'{x["아래"]}/{x["전체"]}개 {pct(x)}'))) + '</table>'
               + names('20일선 아래로 내려간 종목', m['내려감']) + names('20일선 위로 올라온 종목', m['올라옴']))
        if m['빠짐']:
            out += f'<p class="muted">{md(b["기준일"])} 시세가 없어 계산에서 빠진 종목: {", ".join(E(R[s]["name"]) if s in R else E(s) for s in m["빠짐"])}</p>'
    hot = lambda t, y: f'<span class="hot">{t}</span>' if y else t
    rows = ''.join(f'<tr><td>{md(x["기준일"])}</td><td class="r">{x["코스피"]:,.0f}</td><td class="r">{hot(f"""{x["코스피고점대비60일"]:.1f}%""", x["지수해당"])}</td>'
                   f'<td class="r">{hot(pct(x), x["비율해당"])}</td><td class="r">{"해당" if x["공포"] else "아님"}</td></tr>' for x in days)
    return (f'<dialog id="dlm"><div class="dh"><div><b>시장 상태</b><div class="muted">기준일 {E(m["기준일"])}</div></div><button id="mx" aria-label="닫기">✕</button></div>{out}'
            f'<h4>최근 {len(days)}거래일</h4><table class="md"><tr><th>날짜</th><th class="r">코스피</th><th class="r">60일 고점</th><th class="r">20선 아래</th><th class="r">공포</th></tr>{rows}</table>'
            f'<p class="muted">색칠한 값은 기준에 해당하는 날입니다 (60일 고점 {FEAR_INDEX}% 이하, 20일선 아래 {FEAR_BREADTH}% 이상). 둘 다 해당하면 공포입니다.</p>'
            + names('지금 20일선 아래인 종목', m['아래종목'])
            + '<p class="muted">종목을 누르면 차트가 열립니다. 참고 표시이며 매수·매도 추천이 아닙니다.</p></dialog>')


def section_watch(d):
    w = [x for x in d.get('watch', []) if x.get('chg') is not None]
    if not w:
        return ''
    w.sort(key=lambda x: x['chg'], reverse=True)

    def rows(xs):
        return ''.join(f'<tr><td>{nm(x)} <span class="muted">{E(x["theme"])}</span></td><td class="r">{fmt(x["price"], 0)}</td><td class="r">{chg(x["chg"])}</td></tr>' for x in xs)
    up, down = w[:8], list(reversed(w[-8:]))
    fail = len(d.get('watch', [])) - len(w)
    note = f'<p class="muted">시세를 못 가져온 종목 {fail}개</p>' if fail else ''
    return (f'<h3>관심종목 등락 ({len(w)}종목)</h3><div class="two">'
            f'<div><h4>상승 상위</h4><table class="q">{rows(up)}</table></div>'
            f'<div><h4>하락 상위</h4><table class="q">{rows(down)}</table></div></div>{note}')


def section_rank(d):
    rs = [r for r in d.get('rules', []) if r.get('수익') and not r.get('거래없음')]
    if not rs:
        return ''
    btn, blk = [], []
    for n, label in PERIODS.items():
        xs = sorted((r for r in rs if str(n) in r['수익']), key=lambda r: -r['수익'][str(n)])
        on = ' on' if n == 63 else ''
        up = sum(r['수익'][str(n)] > 0 for r in xs)

        def tbl(ys):
            return '<table class="q2">' + ''.join(f'<tr><td>{nm(r)} <span class="muted">{E(r["theme"])}</span></td><td class="r">{chg(r["수익"][str(n)])}</td></tr>' for r in ys) + '</table>'
        btn.append(f'<button class="{on.strip()}" data-p="{n}">{label}</button>')
        blk.append(f'<div class="rk{on}" data-p="{n}"><p class="muted">{len(xs)}종목 중 오른 종목 {up}개</p><div class="two"><div><h4>수익률 상위</h4>{tbl(xs[:5])}</div>'
                   f'<div><h4>수익률 하위</h4>{tbl(xs[::-1][:5])}</div></div></div>')
    return (f'<h3>기간별 수익률 <span class="muted">(기준일 {E(d.get("rules_date", ""))})</span></h3>'
            f'<div class="rg rp" role="group" aria-label="순위 기간">{"".join(btn)}</div>{"".join(blk)}')


def section_compare(d):
    if 'compare' not in d:
        return ''
    m = d['compare']
    if not m:
        return '<h3>지수와 비교</h3><p class="muted">갱신 실패</p>'

    def pct(v):
        if v is None:
            return '<span class="flat">자료 없음</span>'
        return f'<span class="{"up" if v > 0 else "down" if v < 0 else "flat"}">{"▲" if v > 0 else "▼" if v < 0 else ""}{abs(v):,.1f}%</span>'
    btn, blk = [], []
    for x in m['기간별']:
        rows = []
        for n, s in COMPARE:
            rows.append((nm({'sym': s, 'name': n}), x['지수'][s], ''))
            if s in x['원화']:
                rows.append(('<span class="muted">원화 환산</span>', x['원화'][s], ''))
        w = x.get('관심')
        if w:
            rows.append(('관심종목 중앙값', w['중앙값'], ' me'))
        vs = [v for _, v, _ in rows if v is not None] + [0]
        lo, span = min(vs), (max(vs) - min(vs)) or 1
        zero = -lo / span * 100

        def bar(v):
            b = '' if v is None else f'<i class="{"n" if v < 0 else "p"}" style="left:{zero + min(v, 0) / span * 100:.1f}%;width:{abs(v) / span * 100:.1f}%"></i>'
            return f'<div class="tk">{b}<u style="left:{zero:.1f}%"></u></div>'
        on = 'on' if x['기간'] == '1년' else ''
        note = f'관심종목 {w["전체"]}개 중 코스피보다 많이 오르거나 덜 내린 종목은 {w["이긴수"]}개입니다.' if w else '관심종목은 최근 1년까지만 계산합니다.'
        btn.append(f'<button class="{on}" data-p="{x["기간"]}">{x["기간"]}</button>')
        blk.append(f'<div class="xk {on}" data-p="{x["기간"]}"><div class="xb">' + ''.join(f'<div class="ir{c}"><span>{n}</span>{bar(v)}<span class="r">{pct(v)}</span></div>' for n, v, c in rows)
                   + f'</div><p class="muted">{E(x["시작"])}부터 {E(m["기준일"])}까지. {note}</p></div>')
    dd = ', '.join(f'{E(n)} {m["최대하락1년"][s]:.1f}%' for n, s in COMPARE if m['최대하락1년'].get(s) is not None)
    return (f'<h3>지수와 비교 <span class="muted">(기준일 {E(m["기준일"])})</span></h3>'
            f'<div class="rg xp" role="group" aria-label="비교 기간">{"".join(btn)}</div>{"".join(blk)}'
            f'<p class="muted">최근 1년 중 고점에서 가장 많이 빠진 폭: {dd}<br>배당·세금·수수료는 뺀 수익률입니다. 관심종목은 지금 고른 목록이라 이미 오른 종목이 섞여 있을 수 있습니다. 지난 성과가 앞으로도 이어진다는 뜻은 아닙니다.</p>')


# 표의 강조 기준. 화면 표시일 뿐 신호·경고에는 넣지 않는다
RSI_HIGH, RSI_LOW, NEAR_HIGH = 70, 30, -5


def c_rsi(r):
    v = r['RSI14']
    return f'<span class="hot">{v}</span>' if not r.get('거래없음') and (v >= RSI_HIGH or v <= RSI_LOW) else str(v)


def c_high(r):
    t = f'{r["고점대비1년"]:.1f}%'
    return f'<b>{t}</b>' if r['고점대비1년'] > NEAR_HIGH else t


def c_ma20(r):
    return '<span class="am">아래</span>' if r['이탈20일선'] else '위'


MOCK_NAME = {'A': 'A 기본형', 'B': 'B 공격형', 'C': 'C 신고가형'}


def rate(v):
    """수익률 표시. 소수 첫째 자리"""
    v = round(v, 1)
    return f'<span class="{"up" if v > 0 else "down" if v < 0 else "flat"}">{"▲" if v > 0 else "▼" if v < 0 else ""}{abs(v):.1f}%</span>'


def mock_plan(st, p, names):
    """다음 거래일에 할 일 한 줄"""
    P = st['plans'][p]
    o = P['orders']
    w = [f'매도 {", ".join(names.get(s, s) for s in o["sell"])}'] if o['sell'] else []
    w += [f'매수 {", ".join(names.get(s, s) for s in o["buy"])}'] if o['buy'] else []
    if w:
        return ' / '.join(w)
    if mock.PLANS[p] and not st['market']['on']:
        return '매수 없음 (코스피가 60일선 아래)'
    if p == 'C' and len(P['hold']) < mock.COUNT:
        return '매수 없음 (새로 신고가인 종목 없음)'
    return '없음 (그대로 보유)' if P['hold'] else '없음 (현금 보유)'


def section_mock():
    st = load('mock')
    if not st:
        return ''
    names = {x['sym']: x['name'] for x in (load('close') or {}).get('rules', [])}
    a, z = st['hist'][0], st['hist'][-1]

    def card(name, k, sub):
        return f'<button class="card" data-v><div class="n">{name}</div><div class="v">{rate((z[k] / a[k] - 1) * 100)}</div><div class="c muted">{sub}</div></button>'
    cards = ''.join(card(MOCK_NAME[p], p, f'{z[p] / 1e4:,.0f}만 원') for p in mock.PLANS) + card('코스피', 'K', f'{z["K"]:,.0f}')
    return (f'<h3>모의 투자 <span class="muted">(가상 1,000만 원, 기준일 {E(z["d"])})</span></h3><div class="cards c4">{cards}</div>'
            f'<p class="muted">다음 거래일 할 일<br>{"<br>".join(f"{MOCK_NAME[p]}: {E(mock_plan(st, p, names))}" for p in mock.PLANS)}<br>'
            '칸을 누르면 보유 종목과 거래 내역을 볼 수 있습니다. 규칙대로 계산한 가상 매매이며 매수·매도 추천이 아닙니다.</p>')


def mock_detail():
    """모의 투자 칸을 누르면 열리는 창"""
    st = load('mock')
    if not st:
        return ''
    names = {x['sym']: x['name'] for x in (load('close') or {}).get('rules', [])}
    md = lambda s: f'{int(s[5:7])}/{int(s[8:])}'
    link = lambda s: f'<button class="nm" data-s="{E(s)}">{E(names.get(s, s))}</button>'
    z, out = st['hist'][-1], ''
    for p in mock.PLANS:
        P = st['plans'][p]
        rows = ''.join(f'<tr><td>{link(s)}</td><td class="r">{h["q"]:,}주</td><td class="r">{h["c"]:,.0f}</td><td class="r">{rate((h["q"] * h["c"] / h["amt"] - 1) * 100)}</td></tr>' for s, h in P['hold'].items())
        out += (f'<h4>{MOCK_NAME[p]}: {z[p]:,}원 (현금 {P["cash"]:,}원)</h4>'
                + (f'<table class="mh"><tr><th>보유 종목</th><th class="r">수량</th><th class="r">종가</th><th class="r">수익률</th></tr>{rows}</table>' if rows else '<p class="muted">보유 종목 없음</p>')
                + f'<p class="muted">다음 거래일: {E(mock_plan(st, p, names))}</p>')
    tr = sorted(((t['d'], p, t) for p, P in st['plans'].items() for t in P['trades']), key=lambda x: x[0], reverse=True)[:20]
    rows = ''.join(f'<tr><td>{md(d)} {p}</td><td>{link(t["s"])}</td><td class="r">{t["side"]} {t["q"]:,}주</td><td class="r">{t["p"]:,.0f}</td></tr>'
                   + (f'<tr class="t2"><td colspan="4" class="muted">{E(t["why"])}, 손익 {t["pl"]:+,}원</td></tr>' if t['side'] == '매도' else '') for d, p, t in tr)
    out += '<h4>최근 거래 (20건까지)</h4>' + (f'<table class="mt"><tr><th>날짜</th><th>종목</th><th class="r">거래</th><th class="r">가격</th></tr>{rows}</table>' if rows else '<p class="muted">아직 거래가 없습니다.</p>')
    a = st['hist'][0]
    rows = ''.join(f'<tr><td>{md(x["d"])}</td>' + ''.join(f'<td class="r">{rate((x[k] / a[k] - 1) * 100)}</td>' for k in (*mock.PLANS, 'K')) + '</tr>' for x in st['hist'][::-1][:20])
    out += f'<h4>날짜별 누적 수익률 (최근 20거래일)</h4><table class="mv"><tr><th>날짜</th>{"".join(f"<th class=r>{p}</th>" for p in mock.PLANS)}<th class="r">코스피</th></tr>{rows}</table>'
    return (f'<dialog id="dlv"><div class="dh"><div><b>모의 투자</b><div class="muted">가상 1,000만 원, 기준일 {E(z["d"])}</div></div><button id="vx" aria-label="닫기">✕</button></div>{out}'
            f'<h4>규칙</h4><p class="muted">A·B: 20일선 위인 관심종목 중 최근 {mock.LOOK}거래일에 가장 많이 오른 {mock.COUNT}개를 사고, {mock.EVERY}거래일마다 순위를 다시 매깁니다.<br>'
            f'C: 종가가 직전 1년 최고 종가를 넘은 종목을 삽니다. 빈자리가 있으면 날마다 확인합니다.<br>'
            f'공통: {mock.COUNT}종목까지 자산의 20%씩 사고, 종가가 20일선 아래로 내려가면 정리합니다. 종가로 판단하고 다음 거래일 시가에 사고판 것으로 계산합니다.<br>'
            'A와 C는 코스피가 60일선 위일 때만 투자하고, B는 항상 투자합니다.<br>'
            '수수료 0.015%와 거래세 0.2%를 뺐고, 배당은 넣지 않았습니다. 많이 오른 종목을 사는 방식이라 크게 빠질 수 있습니다. 실제 주문이 아니며 매수·매도 추천이 아닙니다.</p></dialog>')


def section_rules(d, full):
    rs = [r for r in d.get('rules', []) if 'error' not in r]
    if not rs:
        return ''

    def nsig(r):
        return len(r['충족신호'].split('/')) if r.get('충족신호') else 0
    rs.sort(key=lambda r: (-nsig(r), len(r.get('경고', '').split('/')) if r.get('경고') else 0))
    live = [r for r in rs if not r.get('거래없음')]
    above = [r for r in live if nsig(r) >= 2 and not r['이탈20일선']]
    below = [r for r in live if nsig(r) >= 2 and r['이탈20일선']]
    weak = [r for r in live if nsig(r) < 2 and r['이탈20일선']]
    date = f'<span class="muted">(기준일 {E(d.get("rules_date", ""))})</span>'
    note = ('<p class="muted">추천 목록이 아니라 상태 요약입니다. 과거 2년 검증에서 신호 개수는 이후 수익률과 거의 관계가 없었고, '
            '신호가 있어도 20일선 아래인 종목은 다소 약했습니다. "1년 고점"은 최근 1년 최고 종가 대비 등락입니다. 돋보기를 누르면 어떤 기준에 해당하는지 볼 수 있습니다.</p>')

    def tbl(xs):
        if not xs:
            return '<p class="muted">없음</p>'
        rows = ''.join(f'<tr class="t1"><td><div class="nr">{nm(r)}{lens(r)}</div></td><td class="r">{nsig(r)}개</td><td class="r">{c_high(r)}</td></tr><tr class="t2"><td colspan="3" class="muted">{E(brief(r, False))}</td></tr>' for r in xs)
        return f'<table class="k3"><tr><th>종목</th><th class="r">신호</th><th class="r">1년 고점</th></tr>{rows}</table>'

    def brief(r, sig):
        """표에 넣는 한 줄 설명. 행 높이가 같아야 좌우 표가 맞으므로 짧게 쓴다 (20일선 위·아래는 표에 따로 있다)"""
        if r.get('거래없음'):
            return f'거래정지 의심, 마지막 거래 {int(r["거래없음"][5:7])}/{int(r["거래없음"][8:])}, 공시 확인'
        w = (['바닥권'] if r['바닥권'] else []) + ([f'신호 {nsig(r)}개'] if sig else []) + (['추격주의'] if r['추격주의'] else [])
        if r['이탈5_10일선'] and not r['이탈20일선']:
            w.append('5·10선 이탈')
        if r['고점대비10_20']:
            w.append('고점 -10~-20%')
        return ', '.join(w) or '경고 없음'
    split = (f'<div class="two"><div><h4>신호 2개 이상 · 20일선 위 ({len(above)})</h4>{tbl(above)}</div>'
             f'<div><h4>신호 2개 이상 · 20일선 아래 ({len(below)})</h4>{tbl(below)}</div></div>')
    if not full:
        names = f'<div class="ng">{"".join(f"<div class=nr>{nm(r)}{lens(r)}</div>" for r in weak)}</div>' if weak else '<p class="muted">없음</p>'
        return (f'<h3>원칙 점검 {date}</h3>{note}{split}'
                f'<h4>신호 0~1개 · 20일선 아래 ({len(weak)})</h4>{names}')
    head = '<tr><th>종목</th><th class="r">20일선</th><th class="r">1년 고점</th><th class="r">RSI</th></tr>'

    def row(r):
        return (f'<tr class="t1"><td><div class="nr">{nm(r)}{lens(r)}</div></td>'
                f'<td class="r">{c_ma20(r)}</td>'
                f'<td class="r">{c_high(r)}</td><td class="r">{c_rsi(r)}</td></tr>'
                f'<tr class="t2"><td colspan="4" class="muted">{E(brief(r, True))}</td></tr>')
    half = (len(rs) + 1) // 2
    left, right = (''.join(row(r) for r in xs) for xs in (rs[:half], rs[half:]))
    return (f'<h3>원칙 점검 {date}</h3>{note}{split}<h4>전체 {len(rs)}종목</h4>'
            f'<p class="muted">강조: RSI <span class="hot">{RSI_HIGH} 이상·{RSI_LOW} 이하</span>, 20일선 <span class="am">아래</span>, 1년 고점 <b>{NEAR_HIGH}% 이내</b>. 확인해 볼 상태라는 뜻이며 좋고 나쁨이나 매매 신호가 아닙니다.</p>'
            f'<div class="two join"><table class="k4">{head}{left}</table><table class="k4">{head}{right}</table></div>')


def section_news(d):
    out = []
    for q, items in d['news'].items():
        lis = []
        for it in items:
            if 'error' in it:
                lis.append('<li class="muted">뉴스를 가져오지 못했어요</li>'); continue
            lis.append(f'<li><a href="{E(it["link"])}" target="_blank" rel="noopener">{E(it["title"])}<span class="muted">{E(it["source"])} · {E(it["time"])}</span></a></li>')
        out.append(f'<div><h4>{E(q)}</h4><ul class="news">{"".join(lis) or "<li class=muted>새 기사 없음</li>"}</ul></div>')
    return '<h3>뉴스</h3><div class="two">' + ''.join(out) + '</div>'


def render_slot(d):
    if not d:
        return '<p class="muted">아직 이 시간대 자료가 없어요.</p>'
    full = d['slot'] == 'close'
    return (f'<p class="muted">갱신 {E(d["updated"])} (한국 시간)</p>'
            + section_groups(d) + section_market(d) + section_watch(d) + section_rank(d) + section_compare(d) + section_mock() + section_rules(d, full) + section_news(d))


# 기준 화면: 갤럭시 폴드 6. 접은 화면(폭 약 370px)이 기본이고, 600px 이상이면 펼친 화면(폭 약 700px) 배치.
CSS = '''
:root{--bg:#fafafa;--fg:#1d1d1f;--mut:#6e6e73;--card:#fff;--line:#e5e5ea;--up:#d70015;--down:#0058d0;--m20:#eb6834;--m60:#4a3aa7;--am:#b4470f;--hot:#fde8d7}
@media (prefers-color-scheme:dark){:root{--bg:#111;--fg:#f2f2f2;--mut:#a1a1a6;--card:#1c1c1e;--line:#2c2c2e;--up:#ff6961;--down:#64a8ff;--m20:#d95926;--m60:#9085e9;--am:#ff9d6e;--hot:#4a2b17}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;font-family:"Samsung One UI",-apple-system,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;background:var(--bg);color:var(--fg);line-height:1.45;word-break:keep-all;overflow-wrap:anywhere}
main{max-width:960px;margin:0 auto;padding:12px max(12px,env(safe-area-inset-right)) calc(20px + env(safe-area-inset-bottom)) max(12px,env(safe-area-inset-left))}
h1{font-size:19px;margin:2px 0}h3{font-size:17px;margin:24px 0 8px}h4{font-size:14px;margin:12px 0 6px;color:var(--mut);font-weight:600}
.tabs{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin:10px -12px 4px;padding:8px 12px;position:sticky;top:0;background:var(--bg);z-index:2;border-bottom:1px solid var(--line)}
.tabs button{min-height:50px;border:1px solid var(--line);background:var(--card);color:var(--fg);border-radius:12px;padding:4px 2px;font:inherit;line-height:1.25;cursor:pointer;-webkit-tap-highlight-color:transparent}
.tabs b,.tabs span{display:block;white-space:nowrap}.tabs b{font-size:15px;font-variant-numeric:tabular-nums}.tabs span{font-size:12px;letter-spacing:-.02em}
.tabs button.on{background:var(--fg);color:var(--bg);border-color:var(--fg)}
.pane{display:none}.pane.on{display:block}
.cards{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:9px 8px;min-width:0}.card .n{font-size:12px;color:var(--mut);letter-spacing:-.03em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.card .v{font-size:18px;font-weight:600;font-variant-numeric:tabular-nums}.card .c{font-size:13px}
.c4{grid-template-columns:repeat(2,minmax(0,1fr))}
.up{color:var(--up)}.down{color:var(--down)}.flat{color:var(--mut)}.muted{color:var(--mut);font-size:12.5px}
.two{display:grid;grid-template-columns:minmax(0,1fr);gap:4px}
table{width:100%;border-collapse:collapse;font-size:15px;background:var(--card);border-radius:12px;overflow:hidden;table-layout:fixed}
td,th{padding:9px 8px;border-bottom:1px solid var(--line);text-align:left;font-variant-numeric:tabular-nums}th{font-size:12.5px;color:var(--mut);font-weight:600}
.r{text-align:right;white-space:nowrap}.s{font-size:14px}
.q td:nth-child(2){width:27%}.q td:nth-child(3){width:26%}
.k3 th:nth-child(2){width:18%}.k3 th:nth-child(3){width:25%}
.k4 tr>:nth-child(2){width:17%}.k4 tr>:nth-child(3){width:21%}.k4 tr>:nth-child(4){width:13%}
.mk th:nth-child(n+2){width:32%}.md td,.md th{padding:8px 6px}.md th:first-child{width:16%}.md th:last-child{width:15%}.mv th:first-child{width:16%}.mv td,.mv th{padding:8px 4px}.mv td{font-size:14px;letter-spacing:-.02em}
.mh th:nth-child(2){width:20%}.mh th:nth-child(n+3){width:23%}.mt th:first-child{width:20%}.mt th:nth-child(3){width:28%}.mt th:last-child{width:22%}.mh td,.mt td{font-size:14px;padding-left:6px;padding-right:6px}
.t1 td{border-bottom:0;padding-bottom:3px}.t2 td{padding-top:0;letter-spacing:-.04em;font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.am{color:var(--am)}.hot{color:var(--am);background:var(--hot);font-weight:700;border-radius:6px;padding:2px 5px;margin:0 -5px}p .hot{margin:0}
.join{gap:0}.join table{border-radius:0}.join table+table tr:first-child{display:none}
ul{margin:0;padding:0;list-style:none}ul.news li{border-bottom:1px solid var(--line);font-size:15px}ul.news a{display:block;padding:10px 2px;color:var(--fg);text-decoration:none}ul.news a .muted{display:block;margin-top:2px}
footer{margin:28px 0 8px;color:var(--mut);font-size:12.5px}
button.card{font:inherit;color:inherit;text-align:left;cursor:pointer}
.nm{font:inherit;color:inherit;background:none;border:0;padding:6px 0;margin:-6px 0;text-align:left;cursor:pointer;text-decoration:underline;text-decoration-color:var(--line);text-underline-offset:4px}
dialog{border:0;padding:16px 16px calc(16px + env(safe-area-inset-bottom));background:var(--card);color:var(--fg);width:100%;max-width:100%;margin:auto 0 0;border-radius:20px 20px 0 0;max-height:92dvh;overflow:auto}
dialog::backdrop{background:rgba(0,0,0,.45)}
.dh{display:flex;justify-content:space-between;align-items:flex-start}.dh b{font-size:19px}#cp{font-size:16px;font-variant-numeric:tabular-nums}#cx,#wx,#mx,#vx{width:44px;height:44px;margin:-8px -8px 0 0;border:0;background:none;color:var(--mut);font-size:20px;cursor:pointer}
.rk{display:none}.rk.on{display:block}.q2 td:nth-child(2){width:32%}
.rg{display:flex;gap:6px;margin:10px 0}.rg button{flex:1;min-height:42px;font:inherit;font-size:14px;border:1px solid var(--line);border-radius:10px;background:none;color:var(--fg);cursor:pointer}.rg button.on{background:var(--fg);color:var(--bg)}
.xp{flex-wrap:wrap}.xp button{flex:1 1 21%}.xk{display:none}.xk.on{display:block}.xb{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.ir{display:grid;grid-template-columns:114px minmax(0,1fr) 78px;gap:8px;align-items:center;min-height:40px;padding:4px 10px;border-bottom:1px solid var(--line);font-size:15px;font-variant-numeric:tabular-nums}.ir:last-child{border-bottom:0}.ir>span{white-space:nowrap;letter-spacing:-.03em}.ir.me{font-weight:700}
.tk{position:relative;height:24px}.tk i{position:absolute;top:6px;height:12px;background:var(--mut);opacity:.55}.me .tk i{background:var(--fg);opacity:1}.tk .p{border-radius:0 4px 4px 0}.tk .n{border-radius:4px 0 0 4px}.tk u{position:absolute;top:0;bottom:0;width:1px;background:var(--mut)}
.lg{display:flex;gap:14px;font-size:13px;color:var(--mut)}.lg i{display:inline-block;width:14px;height:3px;border-radius:2px;margin-right:5px;vertical-align:middle}
#cv{touch-action:pan-y;margin-top:6px}#cv svg{display:block;width:100%}#cv text{fill:var(--mut);font-size:12px;font-variant-numeric:tabular-nums}#cr{min-height:38px;margin-top:6px}
.mg{width:40px;height:36px;margin:-9px 0;padding:0;border:0;background:none;color:var(--mut);cursor:pointer;vertical-align:middle}.mg svg{display:block;margin:auto}
.nr{display:flex;align-items:center;justify-content:space-between}.nr .nm{min-width:0}.nr .mg{flex:none;width:34px;margin-right:-8px}
.ng{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px}.ng .nr{background:var(--card);border:1px solid var(--line);border-radius:10px;padding-left:12px;min-height:44px;font-size:15px}.ng .nm{flex:1;text-decoration:none;padding:11px 0;margin:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.ng .mg{width:40px;height:42px;margin:0}
#ws{margin:10px 0 2px;font-size:15px}.wy{display:grid;grid-template-columns:50px minmax(0,1fr);gap:10px;padding:10px 0;border-bottom:1px solid var(--line);font-size:15px}.wy i{font-style:normal;font-size:12.5px;text-align:center;border:1px solid var(--line);border-radius:8px;padding:2px 0;color:var(--mut);align-self:start}.wy.y i{background:var(--fg);color:var(--bg);border-color:var(--fg);font-weight:600}.wy:not(.y) b{font-weight:500}
@media(min-width:600px){
dialog{max-width:640px;margin:auto;border-radius:20px;padding:20px}
main{padding-left:max(18px,env(safe-area-inset-left));padding-right:max(18px,env(safe-area-inset-right))}h1{font-size:22px}
.tabs{gap:8px;margin-left:-18px;margin-right:-18px;padding-left:18px;padding-right:18px}.tabs button{min-height:46px}.tabs b,.tabs span{display:inline;font-size:15px}.tabs b{margin-right:5px}
.cards{grid-template-columns:repeat(5,minmax(0,1fr));gap:8px}.c4{grid-template-columns:repeat(4,minmax(0,1fr))}.card{padding:11px 12px}.card .n{font-size:13px}.card .v{font-size:20px}
.ng{grid-template-columns:repeat(4,minmax(0,1fr));gap:8px}.ng .nr{font-size:14px}
.two{grid-template-columns:repeat(2,minmax(0,1fr));gap:24px;align-items:start}
table{font-size:14px}.join table{border-radius:12px}.join table+table tr:first-child{display:table-row}
}
'''

JS = r'''
const b=[...document.querySelectorAll('.tabs button')],p=[...document.querySelectorAll('.pane')];
function show(k){b.forEach(x=>x.classList.toggle('on',x.dataset.k===k));p.forEach(x=>x.classList.toggle('on',x.id==='pane-'+k));try{history.replaceState(null,'','#'+k)}catch(e){}}
b.forEach(x=>x.onclick=()=>show(x.dataset.k));
const h=location.hash.slice(1);show(h&&document.getElementById('pane-'+h)?h:document.body.dataset.latest);

/* 차트 */
const $=x=>document.getElementById(x),dlg=$('dlg');let CH=null,cur=null,rng=63;
const nf=v=>v==null?'-':v.toLocaleString('ko-KR',{maximumFractionDigits:v>=1000?0:2}),df=d=>+d.slice(2,4)+'/'+ +d.slice(4);
const pc=v=>`<span class="${v>0?'up':v<0?'down':'flat'}">${v>0?'▲':v<0?'▼':''}${Math.abs(v).toFixed(2)}%</span>`;
async function openC(sym){try{if(!CH){const r=await fetch('data/charts.json');if(!r.ok)throw 0;CH=await r.json();}cur=CH[sym];}catch(e){cur=null;CH=null;}
 if(!dlg.open)dlg.showModal();draw();if(!cur)$('ct').textContent='차트 자료가 아직 없어요';}
function draw(){document.querySelectorAll('#dlg .rg button').forEach(x=>{const o=+x.dataset.r===rng;x.classList.toggle('on',o);x.setAttribute('aria-pressed',o);});
 $('cv').innerHTML='';$('cr').textContent='';$('cp').innerHTML='';if(!cur)return;
 const k=cur.c.length,a=Math.max(0,k-rng),D=cur.d.slice(a),C=cur.c.slice(a),A=cur.m20.slice(a),B=cur.m60.slice(a),n=C.length;
 $('ct').textContent=cur.n;$('cp').innerHTML=nf(C[n-1])+' <span class="muted">기간 등락</span> '+pc((C[n-1]/C[0]-1)*100)+' <span class="muted">'+df(D[n-1])+' 종가</span>'+(cur.h?'<br><b>거래정지 의심</b> <span class="muted">마지막 거래 '+df(cur.h.slice(2).replaceAll('-',''))+'</span>':'');
 const W=$('cv').clientWidth,H=Math.min(300,Math.max(170,innerHeight*.36)),all=[...C,...A,...B].filter(v=>v!=null);
 let lo=Math.min(...all),hi=Math.max(...all);const raw=(hi-lo||hi*.02)/3,p=10**Math.floor(Math.log10(raw)),st=[1,2,2.5,5,10].map(x=>x*p).find(x=>x>=raw);
 lo=Math.floor(lo/st)*st;hi=Math.ceil(hi/st)*st;const tk=[];for(let v=lo;v<=hi+st/2;v+=st)tk.push(v);
 const R=Math.max(...tk.map(v=>nf(v).length))*7.2+10,w=W-R,h=H-24,X=i=>4+i/(n-1)*(w-10),Y=v=>8+(hi-v)/(hi-lo)*(h-12);
 const L=(s,c,z)=>{let o='',m=1;s.forEach((v,i)=>{if(v==null){m=1;return;}o+=(m?'M':'L')+X(i).toFixed(1)+' '+Y(v).toFixed(1);m=0;});return `<path d="${o}" fill="none" stroke="${c}" stroke-width="${z}" stroke-linejoin="round" stroke-linecap="round"/>`;};
 let g=tk.map(v=>`<line x1="0" x2="${w}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--line)"/><text x="${W}" y="${Y(v)+4}" text-anchor="end">${nf(v)}</text>`).join('');
 [0,1,2,3].forEach(q=>{const i=Math.round(q*(n-1)/3);g+=`<text x="${X(i)}" y="${H-3}" text-anchor="${q==0?'start':q==3?'end':'middle'}">${df(D[i])}</text>`;});
 $('cv').innerHTML=`<svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="${cur.n} 최근 ${n}거래일 종가와 20일선, 60일선">${g}${L(B,'var(--m60)',2)}${L(A,'var(--m20)',2)}${L(C,'var(--fg)',2.2)}<g id="ch"><line y1="8" y2="${h}" stroke="var(--mut)" stroke-dasharray="3 3"/><circle r="5" fill="var(--fg)" stroke="var(--card)" stroke-width="2"/></g></svg>`;
 const at=i=>{const G=$('ch');G.children[0].setAttribute('x1',X(i));G.children[0].setAttribute('x2',X(i));G.children[1].setAttribute('cx',X(i));G.children[1].setAttribute('cy',Y(C[i]));
  const j=a+i,pv=j?cur.c[j-1]:null;$('cr').innerHTML=`<b>${df(D[i])}</b> 종가 ${nf(C[i])} ${pv?pc((C[i]/pv-1)*100):''}<br>20일선 ${nf(A[i])} · 60일선 ${nf(B[i])}`;};
 at(n-1);const mv=e=>{const b=$('cv').getBoundingClientRect();at(Math.max(0,Math.min(n-1,Math.round((e.clientX-b.left-4)/(w-10)*(n-1)))));};$('cv').onpointermove=mv;$('cv').onpointerdown=mv;}
document.addEventListener('click',e=>{const t=e.target.closest('[data-s]');if(t)openC(t.dataset.s);});
document.querySelectorAll('.rp button').forEach(x=>x.onclick=()=>document.querySelectorAll('.rp button,.rk').forEach(y=>y.classList.toggle('on',y.dataset.p===x.dataset.p)));
document.querySelectorAll('.xp button').forEach(x=>x.onclick=()=>document.querySelectorAll('.xp button,.xk').forEach(y=>y.classList.toggle('on',y.dataset.p===x.dataset.p)));
document.querySelectorAll('#dlg .rg button').forEach(x=>x.onclick=()=>{rng=+x.dataset.r;draw();});
$('cx').onclick=()=>dlg.close();dlg.onclick=e=>{if(e.target===dlg)dlg.close();};

/* 돋보기: 판정 설명 */
const WY=JSON.parse($('wd').textContent),dw=$('dlw');
function openW(sym){const s=WY.s[sym];if(!s)return;const a=s.a,sg=v=>(v>0?'+':'')+v.toFixed(1)+'%',ln=(...k)=>k.filter(x=>a[x]!=null).map(x=>x+'일선 '+nf(a[x])).join(' · '),pr='종가 '+nf(s.c);
 const val={'바닥권':'1년 고점 대비 '+sg(s.y),'추격주의':'20거래일 '+sg(s.m)+' · 1년 고점 대비 '+sg(s.y),'골든크로스3_5':ln(3,5),'RSI반등':'RSI '+s.r,'몸통5일선돌파':(s.o==null?'':'시가 '+nf(s.o)+' · ')+pr+' · '+ln(5),'정배열5_20_60':ln(5,20,60),'이탈5_10일선':pr+' · '+ln(5,10),'이탈20일선':pr+' · '+ln(20),'고점대비10_20':'60일 고점 대비 '+sg(s.q),'고점대비20초과':'60일 고점 대비 '+sg(s.q),'위200일선':pr+' · '+ln(200),'거래정지의심':s.h?'마지막 거래 '+s.h:''};
 let g='',o='';WY.e.forEach((e,i)=>{if(e[0]!==g){g=e[0];o+='<h4>'+g+'</h4>';}const k=s.k[i];
  o+=`<div class="wy${k?' y':''}"><i>${k==null?'자료 부족':k?'해당':'아님'}</i><div><b>${e[2]}</b><div class="muted">${e[3]}</div>${val[e[1]]?'<div class="muted">현재: '+val[e[1]]+'</div>':''}</div></div>`;});
 const hit=WY.e.filter((e,i)=>s.k[i]).map(e=>e[2]);
 $('wt').textContent=s.n;$('wp').textContent='판정 설명 · 기준일 '+s.d;$('ws').textContent=hit.length?'해당: '+hit.join(', '):'해당하는 기준이 없습니다.';$('wv').innerHTML=o;dw.showModal();dw.scrollTop=0;}
document.addEventListener('click',e=>{const t=e.target.closest('[data-w]');if(t)openW(t.dataset.w);});
$('wx').onclick=()=>dw.close();dw.onclick=e=>{if(e.target===dw)dw.close();};
/* 시장 상태 세부 */
const dm=$('dlm');if(dm){document.addEventListener('click',e=>{if(e.target.closest('[data-m]')){dm.showModal();dm.scrollTop=0;}});$('mx').onclick=()=>dm.close();dm.onclick=e=>{if(e.target===dm)dm.close();};}
/* 모의 투자 세부 */
const dv=$('dlv');if(dv){document.addEventListener('click',e=>{if(e.target.closest('[data-v]')){dv.showModal();dv.scrollTop=0;}});$('vx').onclick=()=>dv.close();dv.onclick=e=>{if(e.target===dv)dv.close();};}
let lw=innerWidth;addEventListener('resize',()=>{if(dlg.open&&innerWidth!==lw)draw();lw=innerWidth;});
'''


def halt_note():
    """맨 아래 안내에 이어 붙이는 거래정지 의심 종목 (마지막 마감 정리 기준)"""
    hs = [r for r in (load('close') or {}).get('rules', []) if r.get('거래없음')]
    if not hs:
        return ''
    names = ', '.join(f'{nm(r)}(마지막 거래 {int(r["거래없음"][5:7])}/{int(r["거래없음"][8:])}, {r["종가"]:,}원)' for r in hs)
    return f'<br>거래정지 의심: {names}. 순위와 신호 목록에서 뺐으니 공시를 확인하세요.'


def build_page(latest):
    datas = {k: load(k) for k in SLOTS}
    tabs = ''.join(f'<button data-k="{k}"><b>{E(v[:5])}</b><span>{E(v[6:])}</span></button>' for k, v in SLOTS.items())
    panes = ''.join(f'<section class="pane" id="pane-{k}">{render_slot(datas[k])}</section>' for k in SLOTS)
    return f'''<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#fafafa" media="(prefers-color-scheme:light)"><meta name="theme-color" content="#111111" media="(prefers-color-scheme:dark)">
<title>주식 대시보드</title><meta name="robots" content="noindex"><style>{CSS}</style></head>
<body data-latest="{latest}"><main>
<h1>주식 대시보드</h1><div class="muted">평일 07:30 · 12:10 · 16:00 · 20:00 자동 갱신 (갱신 시각은 탭마다 표시됩니다)<br>종목이나 지수를 누르면 최근 6개월 차트가 열립니다.</div>
<nav class="tabs">{tabs}</nav>{panes}
<footer>시세: 야후 파이낸스(지연 시세) · 뉴스: 구글 뉴스 · 원칙: 직접 정리한 점검 기준.<br>
원칙에 해당하는지 정리한 자료이며 매수·매도 추천이 아닙니다.{halt_note()}</footer>
</main>
<dialog id="dlg"><div class="dh"><div><b id="ct"></b><div id="cp"></div></div><button id="cx" aria-label="닫기">✕</button></div>
<div class="rg" role="group" aria-label="기간"><button data-r="21">1개월</button><button data-r="63">3개월</button><button data-r="125">6개월</button></div>
<div class="lg"><span><i style="background:var(--fg)"></i>종가</span><span><i style="background:var(--m20)"></i>20일선</span><span><i style="background:var(--m60)"></i>60일선</span></div>
<div id="cv"></div><div id="cr" class="muted" aria-live="polite"></div></dialog>
<dialog id="dlw"><div class="dh"><div><b id="wt"></b><div id="wp" class="muted"></div></div><button id="wx" aria-label="닫기">✕</button></div>
<div id="ws"></div><div id="wv"></div><p class="muted">일봉 종가 기준입니다. 과거 검증에서 신호 개수는 이후 수익률과 거의 관계가 없었습니다. 매수·매도 추천이 아닙니다.</p></dialog>
{market_detail()}
{mock_detail()}
<script type="application/json" id="wd">{why_data()}</script><script>{JS}</script></body></html>'''


def pick_slot(now):
    h = now.hour + now.minute / 60
    return 'morning' if h < 10 else 'midday' if h < 14 else 'close' if h < 18 else 'evening'


def main():
    args = sys.argv[1:]
    slot = args[args.index('--slot') + 1] if '--slot' in args else pick_slot(dt.datetime.now(KST))
    os.makedirs(DATA, exist_ok=True)
    d = collect(slot)
    with open(os.path.join(DATA, slot + '.json'), 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    with open(os.path.join(DOCS, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(build_page(slot))
    ok = sum(1 for g in d['groups'].values() for x in g if 'error' not in x)
    print(f'{SLOTS[slot]} 갱신 완료: 지표 {ok}개, 관심종목 {len(d.get("watch", []))}개, 원칙 점검 {len(d.get("rules", []))}개')


if __name__ == '__main__':
    main()
