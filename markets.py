"""為替・金利・金利差の日ごとの値と、投機筋のポジション、証券投資の週ごとの値を集める。

  python3 markets.py          まだ届いていない日があるものだけを読む
  python3 markets.py --all    3年分を読み直す

どれも公的機関が公開している値で、市場の終値やリアルタイムの値ではない。
"""
import csv
import datetime as D
import decimal
import json
import os
import pathlib
import re
import sys
import urllib.parse

import update as U

OUTPUT = pathlib.Path(os.environ.get('MARKETS', U.HERE / 'markets.json'))
YEARS = 3
ECB = 'https://data-api.ecb.europa.eu/service/data/EXR/D.USD+JPY.EUR.SP00.A?format=csvdata&startPeriod='
TREASURY = ('https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{0}/all'
            '?type=daily_treasury_yield_curve&field_tdr_date_value={0}&page&_format=csv')
MOF = 'https://www.mof.go.jp/jgbs/reference/interest_rate/'
REAL = TREASURY.replace('daily_treasury_yield_curve', 'daily_treasury_real_yield_curve')
SECURITIES = 'https://www.mof.go.jp/policy/international_policy/reference/itn_transactions_in_securities/'
# CFTC の先物だけの集計（Legacy、Futures Only）。
CFTC = 'https://publicreporting.cftc.gov/resource/6dca-aqww.json'
CONTRACTS = {'097741': 'cotjpy', '099741': 'coteur', '088691': 'cotgold', '067651': 'cotoil', '13874A': 'cotsp500', '043602': 'cotus10y'}
FED = 'https://www.federalreserve.gov/releases/h10/summary/jrxwtfb_nb.htm'
ERAS = {'S': 1925, 'H': 1988, 'R': 2018}


# どれも {系列: {日付: 値}} を返す。

def parse_ecb(text):
    """1ユーロあたりの円とドル。そろった日は、1ドルあたりの円も求める。"""
    rates = {'JPY': {}, 'USD': {}}
    for x in csv.DictReader(text.splitlines()):
        value = U.number(x['OBS_VALUE'])
        if value and value.is_finite():
            rates[x['CURRENCY']][x['TIME_PERIOD']] = value
    yen, dollar = rates['JPY'], rates['USD']
    return {'usdjpy': {day: str((yen[day] / dollar[day]).quantize(decimal.Decimal('0.01'), decimal.ROUND_HALF_UP))
                       for day in yen if day in dollar},
            'eurjpy': {day: str(v) for day, v in yen.items()}, 'eurusd': {day: str(v) for day, v in dollar.items()}}


def parse_treasury(text):
    out = {'us2y': {}, 'us10y': {}}
    for x in csv.DictReader(text.splitlines()):
        day = D.datetime.strptime(x['Date'], '%m/%d/%Y').date().isoformat()
        for key, column in (('us2y', '2 Yr'), ('us10y', '10 Yr')):
            value = U.number(x[column])
            if value is not None:
                out[key][day] = str(value)
    return out


def parse_mof(text):
    """和暦（R8.12.25）の表。値のない日は「-」。"""
    rows = list(csv.reader(text.splitlines()))
    head = next(r for r in rows if r and r[0] == '基準日')
    out = {'jp2y': {}, 'jp10y': {}}
    for r in rows:
        if len(r) < len(head) or r[0][:1] not in ERAS:
            continue
        year, month, day = r[0][1:].split('.')
        for key, name in (('jp2y', '2年'), ('jp10y', '10年')):
            value = U.number(r[head.index(name)])
            if value is not None:
                out[key][D.date(ERAS[r[0][0]] + int(year), int(month), int(day)).isoformat()] = str(value)
    return out


def parse_fed(text):
    """「24-DEC-26|125.3748」。休みの日は ND。"""
    out = {}
    for day, month, year, value in re.findall(r'(\d{1,2})-([A-Z]{3})-(\d\d)\|(\d+\.\d+)', text):
        number = next(n for name, n in U.MONTHS.items() if name[:3].upper() == month)
        out[D.date(2000 + int(year), number, int(day)).isoformat()] = value
    if not out:
        raise U.SourceError('表が見つからない')
    return {'usdindex': out}


def parse_real(text):
    return {'us10yreal': {D.datetime.strptime(x['Date'], '%m/%d/%Y').date().isoformat(): str(U.number(x['10 YR']))
                          for x in csv.DictReader(text.splitlines()) if U.number(x['10 YR']) is not None}}


def parse_cftc(text):
    """投機筋（非商業部門）の、買いから売りを引いた枚数。"""
    out = {key: {} for key in CONTRACTS.values()}
    for x in json.loads(text):
        net = int(x['noncomm_positions_long_all']) - int(x['noncomm_positions_short_all'])
        out[CONTRACTS[x['cftc_contract_market_code']]][x['report_date_as_yyyy_mm_dd'][:10]] = str(net)
    return out


def parse_securities(text):
    """「2026．12．13～12．19」の週の表。日付は週の終わりの土曜にする。海外勢の株と、国内勢の外国の中長期債の差し引き。"""
    out = {'foreignstock': {}, 'japanbond': {}}
    rows = list(csv.reader(text.splitlines()))
    # 列が入れ替わったら、別の数値を読まないようにやめる。
    if not any(len(r) > 15 and '株式' in r[1] and '中長期債' in re.sub(r'\s', '', r[4]) and '株式' in r[12] for r in rows):
        raise U.SourceError('表の形が変わっています')
    for r in rows:
        week = re.match(r'(20\d\d)．(\d+)．(\d+)\s*～', r[0]) if r else None
        if not week:
            continue
        end = (D.date(*map(int, week.groups())) + D.timedelta(6)).isoformat()
        for key, column in (('foreignstock', 14), ('japanbond', 6)):
            value = U.number(r[column].strip())
            if value is not None:
                out[key][end] = str(value)
    return out


def read_ecb(since):
    return parse_ecb(U.fetch(ECB + since))


def read_treasury(since):
    out = {}
    for year in range(int(since[:4]), U.NOW.year + 1):
        for key, values in parse_treasury(U.fetch(TREASURY.format(year))).items():
            out.setdefault(key, {}).update(values)
    return out


def read_mof(since):
    """今月分だけの表で足りなければ、過去の全部が入った表も読む。"""
    recent = parse_mof(U.fetch(MOF + 'jgbcm.csv', charset='cp932'))
    days = recent['jp10y']
    if days and (D.date.fromisoformat(min(days)) - D.date.fromisoformat(since)).days <= 1:
        return recent
    past = parse_mof(U.fetch(MOF + 'data/jgbcm_all.csv', charset='cp932'))
    return {key: past[key] | recent[key] for key in recent}


def read_real(since):
    out = {}
    for year in range(int(since[:4]), U.NOW.year + 1):
        out |= parse_real(U.fetch(REAL.format(year)))['us10yreal']
    return {'us10yreal': out}


def read_cftc(since):
    codes = ','.join(f"'{code}'" for code in CONTRACTS)
    query = {'$select': 'report_date_as_yyyy_mm_dd,cftc_contract_market_code,noncomm_positions_long_all,noncomm_positions_short_all',
             '$where': f"report_date_as_yyyy_mm_dd>='{since}' AND cftc_contract_market_code in({codes})", '$limit': 5000}
    return parse_cftc(U.fetch(CFTC + '?' + urllib.parse.urlencode(query)))


def read_securities(since):
    return parse_securities(U.fetch(SECURITIES + 'week.csv', charset='cp932'))


def read_fed(since):
    return parse_fed(U.plain(U.fetch(FED)))


def weekday_due(last, today):
    """直近の平日の値をまだ持っていないか。"""
    while today.weekday() > 4:
        today -= D.timedelta(1)
    return last < today.isoformat()


def weekly_due(last, today):
    """毎週月曜に、前の週の分が出る。"""
    return (today - D.date.fromisoformat(last)).days >= 10


def cftc_due(last, today):
    """月曜の分が水曜に、水曜の分が金曜に出る。"""
    last = D.date.fromisoformat(last)
    return (today - last).days >= (7 if last.weekday() == 2 else 4)


def securities_due(last, today):
    """土曜までの週の分が、次の木曜の朝に出る。"""
    return (today - D.date.fromisoformat(last)).days >= 12


# (読み方, 読む時期, 出典, ページ, 値の日付の時間帯, 値が決まる時刻)
SOURCES = {
    'ecb': (read_ecb, weekday_due, '欧州中央銀行（ECB）',
            'https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/index.en.html', 'Europe/Berlin', '14:15'),
    'treasury': (read_treasury, weekday_due, '米国財務省',
                 'https://home.treasury.gov/policy-issues/financing-the-government/interest-rate-statistics', 'America/New_York', '15:30'),
    'mof': (read_mof, weekday_due, '財務省', MOF + 'index.htm', 'Asia/Tokyo', '15:00'),
    'fed': (read_fed, weekly_due, '米連邦準備理事会（FRB）', 'https://www.federalreserve.gov/releases/h10/current/default.htm', 'America/New_York', '12:00'),
    'real': (read_real, weekday_due, '米国財務省',
             'https://home.treasury.gov/policy-issues/financing-the-government/interest-rate-statistics', 'America/New_York', '15:30'),
    'cftc': (read_cftc, cftc_due, '米商品先物取引委員会（CFTC）', 'https://www.cftc.gov/MarketReports/CommitmentsofTraders/index.htm', 'America/New_York', '15:30'),
    'securities': (read_securities, securities_due, '財務省', SECURITIES + 'index.htm', 'Asia/Tokyo', '8:50'),
}
ECB_TIME = 'ECBが毎営業日、中央ヨーロッパ時間14時15分ごろ（日本時間22時15分、夏は21時15分）の市場をもとに公表する参考レート'
UST = '米国財務省が毎営業日の夕方に公表する、国債の利回り曲線（{}年）の値です。日付は米国の日付です。'
JGB = '財務省が営業日ごとに公表する国債金利情報の、{}年の値（半年複利）です。翌営業日に公表されます。'
COT = ('米国の先物市場で、利益を狙って売買する参加者（非商業部門）が持つ{}の、買いから売りを引いた枚数です。0より上は買い越し、下は売り越しです。'
       '月曜時点の値が水曜に、水曜時点の値が金曜に公表されます（米国時間）。2026年12月上旬の分までは週1回の公表でした。先物だけの集計で、オプションは含みません。')
WEEK = '財務省が指定した銀行や証券会社などからの報告による、1週間の合計です。翌週の木曜の朝に公表され、後から改定されることがあります。'
# (id, 種類, 名前, 単位, 小数, 取得元, 重ねる国, 1日の動きの上限, 説明)。上限より大きく動いたら、読み違いを疑って採らない。
SERIES = [
    ('usdjpy', '為替', 'ドル円', '円', 2, 'ecb', ('US', 'JP'), 15,
     ECB_TIME + '（ユーロに対する円とドル）から、このアプリが1ドルあたりの円を計算しています。市場の終値ではありません。'),
    ('eurjpy', '為替', 'ユーロ円', '円', 2, 'ecb', ('EU', 'JP'), 15, ECB_TIME + 'です。市場の終値ではありません。'),
    ('eurusd', '為替', 'ユーロドル', 'ドル', 4, 'ecb', ('EU', 'US'), 0.1, ECB_TIME + 'です。市場の終値ではありません。'),
    ('usdindex', '為替', 'ドル指数（FRB）', '', 2, 'fed', ('US',), 5,
     'FRBが公表する、幅広い通貨に対するドルの強さです。2006年1月を100とし、数字が大きいほどドル高です。ニュースで見るドルインデックス（DXY）とは対象の通貨と水準が違います。1日ごとの値が、週に1回まとめて公表されます。'),
    ('us2y', '金利', '米2年', '%', 2, 'treasury', ('US',), 1, UST.format(2)),
    ('us10y', '金利', '米10年', '%', 2, 'treasury', ('US',), 1, UST.format(10)),
    ('jp2y', '金利', '日本2年', '%', 3, 'mof', ('JP',), 1, JGB.format(2)),
    ('jp10y', '金利', '日本10年', '%', 3, 'mof', ('JP',), 1, JGB.format(10)),
    ('us10yreal', '金利', '米10年 実質', '%', 2, 'real', ('US',), 1,
     '物価に連動する米国債（TIPS）の10年の利回りです。物価上昇の分を除いた金利で、金やハイテク株の動きを見るときによく使われます。米国財務省が毎営業日の夕方に公表します。日付は米国の日付です。'),
    ('cotjpy', '投機筋', '円', '枚', 0, 'cftc', ('US',), 500000, COT.format('円の先物') + '買い越しは円高、売り越しは円安を見込む持ち高です。'),
    ('coteur', '投機筋', 'ユーロ', '枚', 0, 'cftc', ('US',), 500000, COT.format('ユーロの先物')),
    ('cotgold', '投機筋', '金', '枚', 0, 'cftc', ('US',), 500000, COT.format('金の先物')),
    ('cotoil', '投機筋', '原油（WTI）', '枚', 0, 'cftc', ('US',), 500000, COT.format('WTI原油の先物')),
    ('cotsp500', '投機筋', 'S&P500', '枚', 0, 'cftc', ('US',), 500000, COT.format('S&P500のミニ先物') + '株式の値下がりに備える売りも含みます。'),
    ('cotus10y', '投機筋', '米10年債', '枚', 0, 'cftc', ('US',), 800000, COT.format('米10年国債の先物') + '現物の国債と組み合わせた取引の売りも多く含みます。'),
    ('foreignstock', '証券投資', '海外勢の日本株', '億円', 0, 'securities', ('JP',), 200000,
     '海外の投資家が日本の株式や投資ファンドを買った額から、売った額を引いたものです。プラスは買い越しです。' + WEEK),
    ('japanbond', '証券投資', '国内勢の外国債券', '億円', 0, 'securities', ('JP',), 200000,
     '日本の投資家が外国の中長期債を買った額から、売った額を引いたものです。プラスは買い越しです。' + WEEK),
]
# 見出しのないところで使う名前。ないものは、名前と種類から作る。
TITLES = {'us10yreal': '米10年 実質金利', 'us10ybei': '米10年 期待インフレ率', 'foreignstock': '海外勢の日本株', 'japanbond': '国内勢の外国債券',
          **{x[0]: f'投機筋の{x[2]}' for x in SERIES if x[1] == '投機筋'}}
GROUPS = ['為替', '金利', '金利差', '投機筋', '証券投資']
# 値の間隔と、棒で描くもの（1週間の合計は、つなげた線にしない）。
PERIODS = {'cftc': 'report', 'securities': 'week'}
SPREAD = 'このアプリが計算しています。どちらかの市場が休みの日は、値がありません。'
# (id, 名前, 引かれる側, 引く側, 重ねる国, 説明)。値の日付と時刻は、遅く決まる米国に合わせる。
SPREADS = [
    ('usjp10y', '日米10年', 'us10y', 'jp10y', ('US', 'JP'), '米国の10年金利から日本の10年金利を引いた差です。' + SPREAD),
    ('usjp2y', '日米2年', 'us2y', 'jp2y', ('US', 'JP'), '米国の2年金利から日本の2年金利を引いた差です。' + SPREAD),
    ('us10y2y', '米10年−2年', 'us10y', 'us2y', ('US',), '米国の10年金利から2年金利を引いた差です。0より下は、短い金利の方が高い「逆イールド」と呼ばれる状態です。このアプリが計算しています。'),
]


def merge(old, new, jump, today):
    """新しい値を足し、古い値を落とす。前後と離れすぎた値や先の日付があれば、丸ごと断る。"""
    start = first_day(today)
    values = {k: v for k, v in sorted((old | new).items()) if k >= start}
    if not values:
        raise U.SourceError('値がない')
    if max(values) > (today + D.timedelta(1)).isoformat():
        raise U.SourceError('先の日付の値がある')
    pairs = list(values.items())
    for (_, a), (day, b) in zip(pairs, pairs[1:]):
        if abs(decimal.Decimal(b) - decimal.Decimal(a)) > decimal.Decimal(str(jump)):
            raise U.SourceError(f'{day} の値が前の値と離れすぎている')
    return values


def first_day(today):
    return today.replace(year=today.year - YEARS, day=min(today.day, 28)).isoformat()


def collect(stored, today, everything=False):
    """取得元ごとに読む。1つでもおかしければ、その取得元の系列は前の内容のままにする。"""
    result = {key: values for key, values in stored.items() if values}
    for source, (read, due, name, *_) in SOURCES.items():
        items = [x for x in SERIES if x[5] == source]
        old = {x[0]: {} if everything else result.get(x[0], {}) for x in items}
        full = not all(old.values())
        last = None if full else min(max(v) for v in old.values())
        if not full and not due(last, today):
            continue
        try:
            new = read(first_day(today) if full else last)
            result |= {x[0]: merge({} if full else old[x[0]], new[x[0]], x[7], today) for x in items}
            print(f'{name}: 最新 ' + max(result[items[0][0]]))
        except (U.SourceError, OSError, ValueError, KeyError, StopIteration) as error:
            print(f'{name}を読めませんでした: {error!r}')
    return result


def entry(key, group, name, unit, digits, source, countries, note, values, source_name=None):
    _, _, label, url, zone, fixed = SOURCES[source]
    return {'id': key, 'group': group, 'name': name, 'unit': unit, 'digits': digits, 'countries': list(countries),
            'timeZone': zone, 'fixTime': fixed, 'sourceName': source_name or label, 'sourceUrl': url, 'note': note,
            **({'title': TITLES[key]} if key in TITLES else {}), **({'period': PERIODS[source]} if source in PERIODS else {}),
            'values': [[k, float(v)] for k, v in sorted(values.items())]}


def difference(a, b):
    """両方そろった日だけの差。"""
    return {day: str((decimal.Decimal(a[day]) - decimal.Decimal(b[day])).quantize(decimal.Decimal('0.01'), decimal.ROUND_HALF_UP))
            for day in a if day in b}


def series_of(values):
    out = [entry(key, group, name, unit, digits, source, countries, note, values[key])
           for key, group, name, unit, digits, source, countries, _, note in SERIES if values.get(key)]
    for key, name, a, b, countries, note in SPREADS:
        if values.get(a) and values.get(b):
            both = difference(values[a], values[b])
            label = '米国財務省・財務省' if b.startswith('jp') else None
            out.append(entry(key, '金利差', name, 'ポイント', 2, 'treasury', countries, note, both, label))
    if values.get('us10y') and values.get('us10yreal'):
        at = next(i for i, s in enumerate(out) if s['id'] == 'us10yreal') + 1
        out.insert(at, entry('us10ybei', '金利', '米10年 期待インフレ', '%', 2, 'real', ('US',),
                             '米国の10年金利から、10年の実質金利を引いた値です。市場がこの先10年の物価上昇をどのくらいと見ているかの目安です。このアプリが計算しています。',
                             difference(values['us10y'], values['us10yreal'])))
    return sorted(out, key=lambda s: GROUPS.index(s['group']))


def main(args):
    published = json.loads(OUTPUT.read_text(encoding='utf-8')) if OUTPUT.exists() else {'series': []}
    stored = {s['id']: {day: str(v) for day, v in s['values']} for s in published['series']}
    out = series_of(collect(stored, U.NOW.date(), '--all' in args))
    if out != published['series']:
        result = {'schemaVersion': 1, 'generatedAt': U.STAMP, 'series': out}
        OUTPUT.write_text(json.dumps(result, ensure_ascii=False, separators=(',', ':')).replace('],[', '],\n[') + '\n', encoding='utf-8')
    else:
        print('変更なし')


if __name__ == '__main__':
    main(sys.argv[1:])
