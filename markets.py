"""為替・金利・金利差の、日ごとの値を集める。

  python3 markets.py          まだ届いていない日があるものだけを読む
  python3 markets.py --all    3年分を読み直す

どれも公的機関が公開している1日1回の値で、市場の終値やリアルタイムの値ではない。
"""
import csv
import datetime as D
import decimal
import json
import os
import pathlib
import re
import sys

import update as U

OUTPUT = pathlib.Path(os.environ.get('MARKETS', U.HERE / 'markets.json'))
YEARS = 3
ECB = 'https://data-api.ecb.europa.eu/service/data/EXR/D.USD+JPY.EUR.SP00.A?format=csvdata&startPeriod='
TREASURY = ('https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{0}/all'
            '?type=daily_treasury_yield_curve&field_tdr_date_value={0}&page&_format=csv')
MOF = 'https://www.mof.go.jp/jgbs/reference/interest_rate/'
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


# (読み方, 読む時期, 出典, ページ, 値の日付の時間帯, 値が決まる時刻)
SOURCES = {
    'ecb': (read_ecb, weekday_due, '欧州中央銀行（ECB）',
            'https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/index.en.html', 'Europe/Berlin', '14:15'),
    'treasury': (read_treasury, weekday_due, '米国財務省',
                 'https://home.treasury.gov/policy-issues/financing-the-government/interest-rate-statistics', 'America/New_York', '15:30'),
    'mof': (read_mof, weekday_due, '財務省', MOF + 'index.htm', 'Asia/Tokyo', '15:00'),
    'fed': (read_fed, weekly_due, '米連邦準備理事会（FRB）', 'https://www.federalreserve.gov/releases/h10/current/default.htm', 'America/New_York', '12:00'),
}
ECB_TIME = 'ECBが毎営業日、中央ヨーロッパ時間14時15分ごろ（日本時間22時15分、夏は21時15分）の市場をもとに公表する参考レート'
UST = '米国財務省が毎営業日の夕方に公表する、国債の利回り曲線（{}年）の値です。日付は米国の日付です。'
JGB = '財務省が営業日ごとに公表する国債金利情報の、{}年の値（半年複利）です。翌営業日に公表されます。'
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
]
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
            raise U.SourceError(f'{day} の値が前の日と離れすぎている')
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
            'values': [[k, float(v)] for k, v in sorted(values.items())]}


def series_of(values):
    out = [entry(key, group, name, unit, digits, source, countries, note, values[key])
           for key, group, name, unit, digits, source, countries, _, note in SERIES if values.get(key)]
    for key, name, a, b, countries, note in SPREADS:
        if values.get(a) and values.get(b):
            both = {day: str((decimal.Decimal(values[a][day]) - decimal.Decimal(values[b][day])).quantize(decimal.Decimal('0.01'), decimal.ROUND_HALF_UP))
                    for day in values[a] if day in values[b]}
            label = '米国財務省・財務省' if b.startswith('jp') else None
            out.append(entry(key, '金利差', name, 'ポイント', 2, 'treasury', countries, note, both, label))
    return out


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
