"""매매 원칙 판정. "04 주식 평가" 폴더 evaluate.py 의 eval_rules 와 같은 코드라 바꿀 때 함께 바꾼다."""


def eval_rules(S, avg=None):
    C, O, V = S['c'], S['o'], S['v']
    n = len(C) - 1

    def ma(k, e=n):
        return None if e - k + 1 < 0 else sum(C[e-k+1:e+1]) / k

    def rsi(e):
        g = l = 0.0
        for i in range(e-13, e+1):
            d = C[i] - C[i-1]
            if d > 0: g += d
            else: l -= d
        return 100.0 if l == 0 else 100 - 100 / (1 + g / l)

    def pct(a, b):
        return round((a / b - 1) * 1000) / 10

    hi250 = max(C[max(0, n-249):]); hi60 = max(C[max(0, n-59):])
    m5, m10, m20, m60, m200 = ma(5), ma(10), ma(20), ma(60), ma(200)
    r = {'기준일': S['d'][n], '종가': round(C[n])}
    r['고점대비1년'] = pct(C[n], hi250)
    r['고점대비60일'] = pct(C[n], hi60)
    r['수익률20일'] = pct(C[n], C[n-20])
    r['RSI14'] = round(rsi(n))
    r['바닥권'] = r['고점대비1년'] <= -50
    r['추격주의'] = r['수익률20일'] >= 30 or r['고점대비1년'] > -5
    r['골든크로스3_5'] = any(ma(3, n-k) > ma(5, n-k) and ma(3, n-k-1) <= ma(5, n-k-1) for k in range(3))
    r['RSI반등'] = any(rsi(n-k) >= 30 and rsi(n-k-1) < 30 for k in range(3))
    r['몸통5일선돌파'] = O[n] < m5 < C[n]
    r['정배열5_20_60'] = m5 > m20 and m5 > m60
    r['위200일선'] = None if m200 is None else C[n] > m200

    def volbar(i):
        a20 = sum(V[i-20:i]) / 20
        return V[i] >= 2 * a20 and C[i] > O[i] and C[i] / C[i-1] - 1 >= 0.03
    r['거래량양봉'] = any(volbar(n-k) for k in range(5))
    r['이탈5_10일선'] = C[n] < m5 and C[n] < m10
    r['이탈20일선'] = C[n] < m20
    r['고점대비10_20'] = -20 <= r['고점대비60일'] <= -10
    r['고점대비20초과'] = r['고점대비60일'] < -20
    # 마지막 날부터 거꾸로 거래량 0이 2일 이상 이어지면 거래정지 의심 → 마지막 거래일 (아니면 빈칸)
    z = 0
    while z <= n and not V[n-z]:
        z += 1
    r['거래정지의심'] = S['d'][n-z] if 2 <= z <= n else ''
    if avg:
        r['평단수익률'] = pct(C[n], avg)
        p = r['평단수익률']
        r['익절단계'] = '3차(+30%)' if p >= 30 else '2차(+25%)' if p >= 25 else '1차(+20%)' if p >= 20 else ''
        r['손실관리점검'] = p < 0 and r['이탈20일선']
    buy = [k for k in ['골든크로스3_5', 'RSI반등', '몸통5일선돌파', '정배열5_20_60', '거래량양봉'] if r[k]]
    warn = []
    if r['거래정지의심']: warn.append('거래정지 의심')
    if r['추격주의']: warn.append('급등·고점 근처(추격주의)')
    if r['이탈20일선']: warn.append('종가 20일선 아래')
    elif r['이탈5_10일선']: warn.append('5·10일선 이탈')
    if r['고점대비10_20']: warn.append('60일 고점 대비 -10~-20%')
    if r.get('손실관리점검'): warn.append('평단 아래+20일선 이탈')
    r['충족신호'] = '/'.join(buy)
    r['경고'] = '/'.join(warn)
    r['요약'] = ('바닥권' if r['바닥권'] else '바닥권 아님') + f', 신호 {len(buy)}개' + (', 경고: ' + ', '.join(warn) if warn else '')
    if r['거래정지의심']:
        r['요약'] = f"거래정지 의심 (마지막 거래 {r['거래정지의심']}), 공시 확인 필요"
    return r
