"""서학개미(국내 투자자) 미국 주식 순매수·순매도 순위

자료: 한국예탁결제원 세이브로(seibro.or.kr) 국제거래 > 외화증권예탁결제 > 종목별내역(주식TOP50)
결제일 기준이라 실제 매매보다 며칠 늦다. 순매도 순위는 세이브로에 없어서
매수·매도·합계·순매수 상위 50종목을 합친 뒤 매수액 - 매도액으로 계산한다.
"""
import datetime as dt, html, re, urllib.request
from concurrent.futures import ThreadPoolExecutor

PAGE = 'https://seibro.or.kr/websquare/control.jsp?w2xPath=/IPORTAL/user/ovsSec/BIP_CNTS10013V.xml&menuNo=921'
URL = 'https://seibro.or.kr/websquare/engine/proworks/callServletService.jsp'
BUY, SELL, TOTAL, NET = 1, 2, 3, 4   # 세이브로의 D_TYPE
TOP = 10

# 세이브로 이름은 영어 약자라서 자주 나오는 종목만 한글 이름을 붙인다 (국제증권식별번호 → 이름). 없으면 영어 이름을 다듬어 쓴다
NAMES = {
    'US25459W4583': 'SOXL 반도체 3배', 'US25461H2913': 'SOXS 반도체 하락 3배', 'US74347X8314': 'TQQQ 나스닥 3배', 'US74350P6759': 'SQQQ 나스닥 하락 3배',
    'US74347R2067': 'QLD 나스닥 2배', 'US25460G2865': 'TSLL 테슬라 2배', 'US38747R8271': 'NVDL 엔비디아 2배', 'US25461A3876': 'KORU 한국 3배',
    'US46090E1038': 'QQQ 나스닥100', 'US46138G6492': 'QQQM 나스닥100', 'US9229083632': 'VOO S&P500', 'US4642872000': 'IVV S&P500', 'US78462F1030': 'SPY S&P500',
    'US46641Q3992': 'BBUS 미국 주식', 'US4642875235': 'SOXX 반도체', 'US46138G6153': 'SOXQ 반도체', 'US92189F6768': 'SMH 반도체', 'US4642882579': 'ACWI 세계 주식',
    'US4642867729': 'EWY 한국 주식', 'US46434G8226': 'EWJ 일본 주식', 'US4642872349': 'EEM 신흥국', 'US8085247976': 'SCHD 배당', 'US46641Q3323': 'JEPI 월배당',
    'US46654Q2030': 'JEPQ 나스닥 월배당', 'US46436E7186': 'SGOV 초단기 국채', 'US4642874402': 'IEF 미국채 7-10년', 'US4642874329': 'TLT 미국채 20년',
    'US88340F1755': '앤트로픽 하락 1배', 'US03703U1079': '앤트로픽', 'US84615Q1031': '스페이스X', 'US15675D1037': '세레브라스', 'US67066G1040': '엔비디아', 'US88160R1014': '테슬라', 'US5951121038': '마이크론',
    'US69608A1088': '팔란티어', 'US11135F1012': '브로드컴', 'US46222L1089': '아이온큐', 'US02079K3059': '알파벳 A', 'US5949181045': '마이크로소프트', 'US30303M1027': '메타',
    'US0231351067': '아마존', 'US0378331005': '애플', 'US0079031078': 'AMD', 'US4581401001': '인텔', 'US5738741041': '마벨', 'US8740391003': 'TSMC', 'US7475251036': '퀄컴',
    'US78392B2060': 'SK하이닉스 ADR', 'US80004C2008': '샌디스크', 'US6974351057': '팔로알토 네트웍스', 'US0937121079': '블룸에너지', 'US18915M1071': '클라우드플레어',
    'US22788C1053': '크라우드스트라이크', 'US60770K1079': '모더나', 'US58933Y1055': '머크', 'US5324571083': '일라이릴리', 'US8835561023': '써모피셔', 'US03831W1080': '앱러빈',
    'NL0009805522': '네비우스', 'VGG794831062': '실SQ', 'US90184D1000': '트위스트 바이오', 'US8334451098': '스노우플레이크', 'AU0000185993': '아이렌', 'US21873S1087': '코어위브',
    'US7731211089': '로켓랩', 'US6541061031': '나이키', 'US36828A1016': 'GE 버노바', 'US9311421039': '월마트', 'US91332U1016': '유니티', 'US0846707026': '버크셔 B',
    'US74768A1043': '퀀티뉴엄', 'US64119N6085': '넷스코프', 'US68389X1054': '오라클', 'US64110L1061': '넷플릭스', 'US7707001027': '로빈후드', 'US24703L2025': '델',
    'US5949724083': '마이크로스트래티지', 'US88023B1035': '템퍼스 AI', 'US5398301094': '록히드마틴', 'CA15101Q2071': '셀레스티카', 'US55024U1097': '루멘텀',
}


def nice_name(isin, name):
    if isin in NAMES:
        return NAMES[isin]
    s = re.split(r'\s(?:SPLR|EXOF|MRGR|CHAN|SOFF)\b', name)[0]
    s = re.sub(r'\b(?:INC|CORP(?:ORATION)?|CO|LTD|LIMITED|PLC|HOLDINGS?|ORD|COM|NPV|O\.N\.|CL\.? ?[A-C]|DL-|USD?[\d.]*|0\.?0*1|TRUST|NEW)\b\.?', ' ', s, flags=re.I)
    s = re.sub(r'[\s,\-&]+$', '', re.sub(r'\s+', ' ', s)).strip()
    return s or name


def query(start, end, kind):
    """start~end(YYYYMMDD) 결제분의 미국 주식 상위 50종목. 자료가 없는 날은 빈 목록"""
    body = ('<reqParam action="getImptFrcurStkSetlAmtList" task="ksd.safe.bip.cnts.OvsSec.process.OvsSecIsinPTask"><MENU_NO value="921"/>'
            '<W2XPATH value="/IPORTAL/user/ovsSec/BIP_CNTS10013V.xml"/><PG_START value="1"/><PG_END value="50"/>'
            f'<START_DT value="{start}"/><END_DT value="{end}"/><S_TYPE value="2"/><S_COUNTRY value="US"/><D_TYPE value="{kind}"/></reqParam>')
    req = urllib.request.Request(URL, body.encode(), {'Content-Type': 'application/xml; charset="UTF-8"', 'User-Agent': 'Mozilla/5.0', 'Referer': PAGE})
    with urllib.request.urlopen(req, timeout=20) as r:
        t = r.read().decode('utf-8', 'replace')
    if '<vector' not in t:
        raise ValueError('세이브로 응답 형식이 다름')
    out = []
    for m in re.findall(r'<result>(.*?)</result>', t, re.S):
        x = {k: html.unescape(v) for k, v in re.findall(r'<(\w+) value="([^"]*)"', m)}
        out.append({'isin': x['ISIN'], 'name': x['KOR_SECN_NM'], 'buy': int(x['SUM_FRSEC_BUY_AMT']), 'sell': int(x['SUM_FRSEC_SELL_AMT'])})
    return out


def rank(lists):
    """상위 50 목록 여러 개를 합쳐 순매수·순매도 상위를 뽑는다. 금액은 백만 달러. 네트워크 접근 없음"""
    u = {x['isin']: x for xs in lists for x in xs}
    net = lambda x: x['buy'] - x['sell']
    ys = sorted(u.values(), key=net, reverse=True)
    row = lambda x: {'name': nice_name(x['isin'], x['name']), 'net': round(net(x) / 1e6, 1)}
    return {'순매수': [row(x) for x in ys if net(x) > 0][:TOP], '순매도': [row(x) for x in ys[::-1] if net(x) < 0][:TOP]}


def fetch_rank(today):
    """가장 최근 결제일 하루와, 그날까지 7일 동안의 순위"""
    f = lambda d: d.strftime('%Y%m%d')
    for k in range(12):
        day = today - dt.timedelta(k)
        if day.weekday() < 5 and len(query(f(day), f(day), NET)) >= 50:   # 50개가 안 차면 아직 덜 모인 날로 보고 건너뛴다
            break
    else:
        raise ValueError('최근 결제 자료 없음')
    first = day - dt.timedelta(6)
    jobs = [(a, day, t) for a in (day, first) for t in (BUY, SELL, TOTAL, NET)]
    with ThreadPoolExecutor(3) as ex:
        R = list(ex.map(lambda j: query(f(j[0]), f(j[1]), j[2]), jobs))
    return {'결제일': day.isoformat(), '주간시작': first.isoformat(), '일간': rank(R[:4]), '주간': rank(R[4:])}
