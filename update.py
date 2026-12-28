#!/usr/bin/env python3
"""公式の公表日程を読み、Data/*.csv を直して events.json を作る。標準ライブラリだけで動く。

使い方:
  python3 update.py            ふだんの更新（公式日程は週1回、SEC は発表が近い会社だけ）
  python3 update.py --all      すべての取得元を今すぐ読む
  python3 update.py --offline  取得せず、CSV から events.json を作り直す

考え方:
  - 公式の日程と合ったものだけを「確定」にする。読み取れないものは推定のままにし、review.md に書く。
  - 取得を断るサイト（403、robots.txt）は、別の手段で回り込まない。
  - 1 つの取得元で確定日が一度に多く動いたら、読み違いとみなして変更しない。
"""
import csv, datetime as D, html, io, json, os, pathlib, re, sys, time
import urllib.error, urllib.parse, urllib.request, urllib.robotparser
from zoneinfo import ZoneInfo

HERE = pathlib.Path(__file__).resolve().parent
DATA = pathlib.Path(os.environ.get('DATA_DIR', HERE / 'Data'))
OUTPUT = pathlib.Path(os.environ.get('OUTPUT', HERE / 'events.json'))
STATE = DATA.parent / 'state.json' if 'DATA_DIR' not in os.environ else OUTPUT.parent / 'state.json'
REVIEW = OUTPUT.parent / 'review.md'
REPO = os.environ.get('GITHUB_REPOSITORY', '')
AGENT = 'anomaly-calendar-updater/1.0' + (f' (+https://github.com/{REPO})' if REPO else '')
NOW = D.datetime.now(D.timezone.utc)
TODAY = NOW.astimezone(ZoneInfo('Asia/Tokyo')).date()
STAMP = NOW.strftime('%Y-%m-%dT%H:%M:%SZ')
FILES = ['cn', 'earnings_jp', 'earnings_us', 'eu', 'gb', 'jp', 'us']
MONTHS = {m: i + 1 for i, m in enumerate(
    'January February March April May June July August September October November December'.split())}

review: list[str] = []
log: list[str] = []


class SourceError(Exception):
    pass


# ---------------------------------------------------------------- 取得

_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}


def fetch(url, check_robots=True, agent=None):
    host = '{0.scheme}://{0.netloc}'.format(urllib.parse.urlparse(url))
    if check_robots:
        if host not in _robots:
            parser = urllib.robotparser.RobotFileParser()
            try:
                text = _get(host + '/robots.txt')
                parser.parse([] if '<html' in text.lower() else text.splitlines())
                _robots[host] = parser
            except urllib.error.HTTPError as error:
                # 404 は制限なし。403 などは断られたとみなす。
                _robots[host] = None if error.code != 404 else parser
                if error.code == 404:
                    parser.parse([])
        if _robots[host] is None or not _robots[host].can_fetch(AGENT, url):
            raise SourceError('robots.txt で自動取得が認められていない')
        time.sleep(1)
    try:
        return _get(url, agent)
    except urllib.error.HTTPError as error:
        raise SourceError(f'HTTP {error.code}') from error


def _get(url, agent=None):
    request = urllib.request.Request(url, headers={'User-Agent': agent or AGENT, 'Accept': '*/*'})
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read()
        charset = response.headers.get_content_charset()
    if not charset:
        found = re.search(rb'charset=["\']?([\w-]+)', body[:3000])
        charset = found[1].decode() if found else 'utf-8'
    return body.decode(charset, 'replace')


def plain(page):
    """タグを | に置き換えた文字だけの形。"""
    page = re.sub(r'(?s)<!--.*?-->', '', page)
    page = re.sub(r'(?s)<(script|style)\b.*?</\1>', '', page)
    text = html.unescape(re.sub(r'<[^>]+>', '|', page)).replace('\u3000', ' ').replace('\xa0', ' ')
    return re.sub(r'\s*\|[|\s]*', '|', text)


# ---------------------------------------------------------------- 公式日程の読み取り
# どれも [{'date': 日付, ...}] を返す。title / start / status / note は必要なものだけ。

def parse_fomc(text):
    out = []
    for section in re.finditer(r'(20\d\d) FOMC Meetings\|(.*?)(?=20\d\d FOMC Meetings|\Z)', text, re.S):
        year = int(section[1])
        for m in re.finditer(r'(?:^|\|)([A-Z][a-z]+)(?:/([A-Z][a-z]+))?\|(\d{1,2})-(\d{1,2})\*?(?=\|)', section[2]):
            month = MONTHS.get(m[2] or m[1]) or next((v for k, v in MONTHS.items() if k.startswith(m[2] or m[1])), None)
            if month:
                out.append({'date': D.date(year, month, int(m[4]))})
    return out


def parse_boj(text, kind):
    out = []
    # 月日だけのときは、会合の年を補う。議事要旨は翌年にまたがることがある。
    day = r'(?:(20\d\d)年 ?)?(\d{1,2})月 ?(\d{1,2})日（.）'
    row = re.compile(r'(\d{1,2})月 ?(\d{1,2})日（.）・(?:(\d{1,2})月 ?)?(\d{1,2})日（.）[^|]*\|(?:-|[^|]*)\|([^|]*)\|([^|]*)\|')
    for section in re.finditer(r'表 ?(20\d\d)年\|(.*?)(?=表 ?20\d\d年|（注）|\Z)', text, re.S):
        year = int(section[1])
        for m in row.finditer(section[2]):
            start = D.date(year, int(m[1]), int(m[2]))
            end = D.date(year, int(m[3] or m[1]), int(m[4]))
            if kind == 'mpm':
                out.append({'date': end, 'start': start})
                continue
            found = re.match(day, m[5] if kind == 'opinions' else m[6])
            if found:
                y = int(found[1]) if found[1] else year
                when = D.date(y, int(found[2]), int(found[3]))
                if when < end:
                    when = when.replace(year=y + 1)
                out.append({'date': when})
    return out


def parse_ecb(text):
    return [{'date': D.date(int(y), int(m), int(d))} for d, m, y in
            re.findall(r'(\d\d)/(\d\d)/(\d{4})\|[^|]*: monetary policy meeting[^|]*(?:\(Day 2\)|press conference)', text)]


def parse_boe(text):
    out = []
    for section in re.finditer(r'\|(20\d\d) (confirmed|provisional) dates\|(.*?)(?=\|20\d\d (?:confirmed|provisional) dates|Reports and announcements|\Z)', text, re.S):
        for d, m in re.findall(r'\|?[A-Z][a-z]+day (\d{1,2}) ([A-Z][a-z]+)\|', section[3]):
            item = {'date': D.date(int(section[1]), MONTHS[m], int(d))}
            if section[2] == 'provisional':
                item.update(status='estimated', note='イングランド銀行の暫定日程です。')
            out.append(item)
    return out


def quarter_name(q, year):
    return f'{year}年{(q - 1) * 3 + 1}〜{q * 3}月期'


def parse_bea(ics, kind):
    out = []
    ics = re.sub(r'\r?\n[ \t]', '', ics)
    for block in re.findall(r'(?s)BEGIN:VEVENT(.*?)END:VEVENT', ics):
        title = re.search(r'SUMMARY:(.*)', block)
        start = re.search(r'DTSTART[^:]*:(\d{8}T\d{6})Z', block)
        if not title or not start:
            continue
        name = title[1].replace('\\,', ',')
        when = D.datetime.strptime(start[1], '%Y%m%dT%H%M%S').replace(tzinfo=D.timezone.utc).astimezone(ZoneInfo('America/New_York'))
        item = {'date': when.date(), 'time': f'{when.hour}:{when.minute:02d}'}
        if kind == 'pce' and re.match(r'Personal Income and Outlays,', name):
            out.append(item)
        stage = re.match(r'(?:GDP|Gross Domestic Product) \((Advance|Second|Third) Estimate\)', name)
        if kind == 'gdp' and stage:
            quarter = re.search(r'(\d)(?:st|nd|rd|th) Quarter(?: and Year)? (\d{4})', name)
            if quarter:
                label = {'Advance': '速報値', 'Second': '改定値', 'Third': '確定値'}[stage[1]]
                item['title'] = f'米国GDP（{quarter_name(int(quarter[1]), int(quarter[2]))} {label}）'
            out.append(item)
    return out


def parse_ons(payload, pattern):
    out = []
    for release in json.loads(payload)['releases']:
        d = release['description']
        if d.get('cancelled') or d.get('published') or 'time series' in d['title'] or 'timeseries' in d['title']:
            continue
        if not re.match(pattern, d['title'], re.I):
            continue
        when = D.datetime.fromisoformat(d['release_date'].replace('Z', '+00:00')).astimezone(ZoneInfo('Europe/London'))
        item = {'date': when.date(), 'time': f'{when.hour}:{when.minute:02d}'}
        if not d.get('finalised'):
            item.update(status='estimated', note='ONSの暫定日程です。')
        out.append(item)
    return out


def parse_jp_cpi(text, kind):
    """全国と東京都区部が 1 行に交互に並ぶ英語の表。年は変わるときだけ書いてある。"""
    body = text[text.find('Date of release'):]
    release = re.findall(r'\|([A-Z][a-z]+)(?:, (\d{4}))?\|([A-Z][a-z]+) (\d{1,2})(?:, (\d{4}))?(?=\|)', body)
    out, year = [], None
    for survey, _, month, day, stated in release:
        if survey not in MONTHS or month not in MONTHS:
            continue
        year = int(stated) if stated else year
        if year is None:
            continue
        when = D.date(year, MONTHS[month], int(day))
        # 都区部は調査月と同じ月末か翌月初、全国は翌月の下旬。
        gap = (when.year * 12 + when.month) - (when.year * 12 + MONTHS[survey])
        gap = gap % 12
        tokyo = gap == 0 or (gap == 1 and when.day <= 7)
        if tokyo == (kind == 'tokyo'):
            out.append({'date': when})
    return out


def parse_jp_gdp(text):
    out = []
    for y, a, b, stage, ry, rm, rd in re.findall(
            r'(20\d\d)年(\d{1,2})-(\d{1,2})月期（([12])次速報）\|(20\d\d)（[^）]*）年(\d{1,2})月(\d{1,2})日', text):
        out.append({'date': D.date(int(ry), int(rm), int(rd)),
                    'title': f'日本GDP {stage}次速報（{y}年{a}〜{b}月期）'})
    return out


def ons_url(query):
    return ('https://api.beta.ons.gov.uk/v1/search/releases?limit=50&release-type=type-upcoming&sort=release_date_asc&query='
            + urllib.parse.quote(query))


FOMC = 'https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm'
BOJ = 'https://www.boj.or.jp/mopo/mpmsche_minu/index.htm'
BEA = 'https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics'
CPI = 'https://www.stat.go.jp/english/data/cpi/1582.html'

# (CSV, id の頭, 取得元, 読み取り, 出典名, 日程の画面, 最低件数, 日付を対応づける幅)
SERIES = [
    ('us', 'us-fomc-2', FOMC, lambda s: parse_fomc(plain(s)), 'Federal Reserve', FOMC, 8, 20),
    ('jp', 'jp-boj-mpm-', BOJ, lambda s: parse_boj(plain(s), 'mpm'), '日本銀行', BOJ, 8, 20),
    ('jp', 'jp-boj-opinions-', BOJ, lambda s: parse_boj(plain(s), 'opinions'), '日本銀行', BOJ, 6, 15),
    ('jp', 'jp-boj-minutes-', BOJ, lambda s: parse_boj(plain(s), 'minutes'), '日本銀行', BOJ, 6, 15),
    ('eu', 'eu-ecb-', 'https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html',
     lambda s: parse_ecb(plain(s)), 'ECB', None, 3, 20),
    ('gb', 'gb-boe-', 'https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates',
     lambda s: parse_boe(plain(s)), 'Bank of England', None, 3, 20),
    ('us', 'us-gdp-', BEA, lambda s: parse_bea(s, 'gdp'), 'BEA', 'https://www.bea.gov/news/schedule/full', 6, 14),
    ('us', 'us-pce-', BEA, lambda s: parse_bea(s, 'pce'), 'BEA', 'https://www.bea.gov/news/schedule/full', 6, 14),
    ('gb', 'gb-cpi-', ons_url('Consumer price inflation, UK'), lambda s: parse_ons(s, r'Consumer price inflation, UK:'),
     'ONS', 'https://www.ons.gov.uk/releasecalendar', 1, 14),
    ('gb', 'gb-labour-', ons_url('UK labour market'), lambda s: parse_ons(s, r'UK labour market'),
     'ONS', 'https://www.ons.gov.uk/releasecalendar', 1, 14),
    ('gb', 'gb-gdp-', ons_url('GDP monthly estimate'), lambda s: parse_ons(s, r'GDP monthly estimate, UK:'),
     'ONS', 'https://www.ons.gov.uk/releasecalendar', 1, 14),
    ('jp', 'jp-cpi-', CPI, lambda s: parse_jp_cpi(plain(s), 'japan'), '総務省統計局', CPI, 8, 14),
    ('jp', 'jp-tokyo-cpi-', CPI, lambda s: parse_jp_cpi(plain(s), 'tokyo'), '総務省統計局', CPI, 8, 14),
    ('jp', 'jp-gdp-', 'https://www.esri.cao.go.jp/jp/sna/kouhyou/kouhyou_top.html', lambda s: parse_jp_gdp(plain(s)),
     '内閣府', None, 1, 20),
]


def anchor(row):
    """日程を照合する日。会合は最終日。"""
    return D.date.fromisoformat(row['endDate'] or row['date'])


def new_id(rows, prefix, when):
    taken = {r['id'] for r in rows}
    stem = 'us-fomc-' if prefix == 'us-fomc-2' else prefix
    for text in (when.strftime('%Y-%m'), when.isoformat()):
        if stem + text not in taken:
            return stem + text
    return None


def reconcile(rows, prefix, official, name, url, window, today=None):
    """公式日程に合わせて rows を直す。変更した内容の一覧を返す。"""
    today = today or TODAY
    official = sorted({o['date']: o for o in official if o['date'] >= today}.values(), key=lambda o: o['date'])
    mine = [r for r in rows if r['id'].startswith(prefix) and r['status'] != 'cancelled' and anchor(r) >= today]
    if not official:
        return []
    changes, by_date = [], {anchor(r): r for r in mine}
    left_rows = [r for r in mine if anchor(r) not in {o['date'] for o in official}]
    left_official = []

    def apply(row, o):
        row.update(sourceName=name, sourceUrl=url, checkedAt=STAMP)
        if o.get('time') and row['time']:
            row['time'] = o['time']
        if o.get('title'):
            row['title'] = o['title']

    for o in official:
        row = by_date.get(o['date'])
        if not row:
            left_official.append(o)
            continue
        apply(row, o)
        if row['status'] == 'estimated' and o.get('status') != 'estimated':
            row.update(status='confirmed', note='')
            changes.append(f'{row["id"]} {row["title"]}: 推定 → 確定 {row["date"]}')

    moved = 0
    for o in left_official:
        near = sorted((r for r in left_rows if abs((anchor(r) - o['date']).days) <= window),
                      key=lambda r: abs((anchor(r) - o['date']).days))
        if near:
            row = near[0]
            left_rows.remove(row)
            before, was = anchor(row), row['status']
            row['date'] = o.get('start', o['date']).isoformat()
            if row['endDate']:
                row['endDate'] = o['date'].isoformat()
            apply(row, o)
            if was == 'estimated':
                row.update(status=o.get('status', 'confirmed'), note=o.get('note', ''))
                changes.append(f'{row["id"]} {row["title"]}: 推定 {before} → {row["status"]} {o["date"]}')
            else:
                moved += 1
                row.update(status='changed', note=f'公式の日程変更を反映しました。変更前は{before.year}年{before.month}月{before.day}日。')
                changes.append(f'{row["id"]} {row["title"]}: 日程変更 {before} → {o["date"]}')
        else:
            template = max((r for r in rows if r['id'].startswith(prefix)), key=anchor, default=None)
            key = template and new_id(rows, prefix, o['date'])
            if not key:
                continue
            row = dict(template, id=key, date=o.get('start', o['date']).isoformat(),
                       endDate=o['date'].isoformat() if 'start' in o else '',
                       status=o.get('status', 'confirmed'), note=o.get('note', ''))
            apply(row, o)
            rows.append(row)
            changes.append(f'{key} {row["title"]}: 追加 {o["date"]}')
    if moved > 3:
        raise SourceError(f'確定済みの日程が{moved}件も動くため、読み違いとみなして変更しない')
    last = official[-1]['date']
    for r in left_rows:
        if r['status'] in ('confirmed', 'changed') and anchor(r) <= last:
            review.append(f'{r["title"]}（{anchor(r)}）が公式の日程に見当たりません。中止や変更の可能性があります。 {url}')
    return changes


def update_calendars(tables):
    pages = {}
    for table, prefix, source, parse, name, url, minimum, window in SERIES:
        before = json.dumps(tables[table])
        try:
            if source not in pages:
                try:
                    pages[source] = fetch(source)
                except (SourceError, OSError) as error:
                    pages[source] = error
            if isinstance(pages[source], Exception):
                raise SourceError(str(pages[source]))
            official = parse(pages[source])
            if len(official) < minimum:
                raise SourceError(f'日程が{len(official)}件しか読めない（ページの形が変わった可能性）')
            log.extend(reconcile(tables[table], prefix, official, name, url or source, window))
        except (SourceError, ValueError, KeyError) as error:
            tables[table][:] = json.loads(before)
            review.append(f'{name}の日程（{prefix.rstrip("-2")}）を更新できませんでした: {error} {url or source}')
    # 議事録は、会合の3週間後として計算する。
    us = tables['us']
    known = {r['id'] for r in us}
    template = next((r for r in us if r['id'].startswith('us-fomc-minutes-')), None)
    for r in [r for r in us if re.match(r'us-fomc-2', r['id'])]:
        key = 'us-fomc-minutes-' + r['date']
        due = D.date.fromisoformat(r['date']) + D.timedelta(days=21)
        near = any(x['id'].startswith('us-fomc-minutes-') and abs((anchor(x) - due).days) <= 7 for x in us)
        if template and due >= TODAY and key not in known and not near:
            us.append(dict(template, id=key, date=due.isoformat(), status='estimated', checkedAt=STAMP,
                           note='会合の3週間後として計算した推定日です。'))


# ---------------------------------------------------------------- 米国の決算（SEC）

# 発表と SEC への提出がずれる会社。日付と時間帯は、提出の時刻から決めない。
FILES_LATE = {'BRK.B', 'PEP'}


def sec_filings(payload):
    """決算の発表（8-K の項目 2.02）を、現地の日時で返す。"""
    recent = json.loads(payload)['filings']['recent']
    out = []
    for i, form in enumerate(recent['form']):
        if form == '8-K' and '2.02' in recent['items'][i]:
            when = D.datetime.fromisoformat(recent['acceptanceDateTime'][i].replace('Z', '+00:00'))
            out.append((when.astimezone(ZoneInfo('America/New_York')), recent['accessionNumber'][i]))
    return sorted(out)


def timing_of(when):
    minutes = when.hour * 60 + when.minute
    if 4 * 60 <= minutes < 9 * 60 + 30:
        return 'before_open'
    if 16 * 60 <= minutes < 18 * 60:
        return 'after_close'
    return ''


def filing_url(cik, number):
    return f'https://www.sec.gov/Archives/edgar/data/{cik}/{number.replace("-", "")}/{number}-index.htm'


def apply_sec(rows, ticker, cik, filings, today=None):
    today = today or TODAY
    changes = []
    mine = [r for r in rows if r['ticker'] == ticker and r['status'] != 'cancelled']
    late = ticker in FILES_LATE
    for r in mine:
        if r['status'] == 'reported':
            continue
        planned = D.date.fromisoformat(r['date'])
        width = 12 if r['status'] == 'estimated' else 3
        hits = [f for f in filings if abs((f[0].date() - planned).days) <= width and f[0].date() <= today]
        if not hits:
            continue
        when, number = min(hits, key=lambda f: abs((f[0].date() - planned).days))
        r.update(status='reported', sourceName='SEC（決算の提出）', sourceUrl=filing_url(cik, number), checkedAt=STAMP,
                 note='SECへの提出で、発表を確認しました。')
        if not late:
            r['date'] = when.date().isoformat()
            if timing_of(when):
                r['timeStatus'] = r['earningsTiming'] = timing_of(when)
        changes.append(f'{r["id"]} {r["title"]}: 発表済み {r["date"]}')

    # 今年の発表から、来年の同じ時期の推定日を置く（同じ曜日になる 364 日後）。
    known = [D.date.fromisoformat(r['previousDate']) for r in mine if r.get('previousDate')]
    known += [D.date.fromisoformat(r['date']) for r in mine if r['status'] == 'reported']
    for when, number in filings:
        day = when.date()
        target = day + D.timedelta(days=364)
        if target <= today or any(abs((D.date.fromisoformat(r['date']) - target).days) <= 30 for r in rows if r['ticker'] == ticker):
            continue
        rivals = [f for f in filings if f[0].date() != day and abs((f[0].date() - day).days) <= 40]
        if rivals:
            # 販売台数の速報などが混じる会社は、ほかの決算から 3 か月おきに並ぶ方を選ぶ。
            def regular(d):
                return any(min(abs((d - k).days) % 91, 91 - abs((d - k).days) % 91) <= 8 for k in known)
            others = any(regular(f[0].date()) for f in rivals)
            if others and not regular(day):
                continue
            if others or not regular(day):
                review.append(f'{ticker}: {day} 前後にSECへの提出が複数あり、決算を見分けられません。来年の推定日を置いていません。')
                continue
        template = max((r for r in rows if r['ticker'] == ticker), key=lambda r: r['date'])
        quarter = (target.month - 1) // 3 + 1
        key = f'us-earnings-{ticker.lower()}-{target.year}q{quarter}'
        if key in {r['id'] for r in rows}:
            continue
        rows.append(dict(template, id=key, date=target.isoformat(), time='', endDate='', timeStatus='undecided',
                         earningsTiming='undecided', status='estimated', sourceName='SEC（決算の提出）',
                         sourceUrl=filing_url(cik, number), checkedAt=STAMP,
                         note=f'前年の発表日（現地 {day.year}/{day.month}/{day.day}）をもとにした推定です。',
                         fiscalPeriod=f'{target.year}年{quarter * 3 - 2}〜{quarter * 3}月発表分',
                         previousDate='' if late or not timing_of(when) else day.isoformat(), previousTime='',
                         previousTiming='' if late else timing_of(when),
                         previousSource='' if late or not timing_of(when) else filing_url(cik, number)))
        changes.append(f'{key} {template["title"]}: 来年の推定日を追加 {target}')
    return changes


def update_sec(rows, everyone):
    # SEC は、自動取得に連絡先メールアドレスの名乗りを求めている。無ければ取得しない。
    contact = os.environ.get('SEC_CONTACT', '').strip()
    if not contact:
        review.append('SECの確認を休んでいます。連絡先メールアドレス（Secrets の SEC_CONTACT）を設定すると動きます。')
        return
    ciks = json.loads((HERE / 'sec_ciks.json').read_text())
    for ticker, cik in ciks.items():
        mine = [r for r in rows if r['ticker'] == ticker]
        due = any(r['status'] not in ('reported', 'cancelled')
                  and -14 <= (D.date.fromisoformat(r['date']) - TODAY).days <= 2 for r in mine)
        if not mine or not (due or everyone):
            continue
        try:
            filings = sec_filings(fetch(f'https://data.sec.gov/submissions/CIK{cik:010d}.json', check_robots=False,
                                        agent=f'anomaly-calendar-updater {contact}'))
            log.extend(apply_sec(rows, ticker, cik, filings))
        except (SourceError, OSError, ValueError, KeyError) as error:
            if 'HTTP 403' in str(error):
                review.append('SECに取得を断られたため、この回の確認をやめました。')
                return
            review.append(f'{ticker}: SECの提出を確認できませんでした: {error}')
        time.sleep(0.4)


# ---------------------------------------------------------------- 日本の決算（各社の IR カレンダー）

def period_pattern(period):
    """「2027年3月期 第3四半期」を、会社ごとの書き方の違いを含めて探す形。"""
    m = re.match(r'(\d{4})年(\d{1,2})月期 (.+)', period)
    if not m:
        return None
    year, month, part = int(m[1]), int(m[2]), m[3]
    fiscal = rf'(?:{year}年{month}月期|{year if month == 12 else year - 1}年度)[）)]?'
    stage = r'(?:通期|期末|本|第4四半期)?' if part == '通期' else r'(?:第2四半期|中間)' if part == '第2四半期' else re.escape(part)
    return re.compile(rf'{fiscal} ?{stage} ?(?:[（(][^）)]*[）)])? ?(?:連結)?決算(?:発表|公表|短信)?(?!説明|資料|日|期|補足|電話|投資家)')


DATE = re.compile(r'(?:(20\d\d)[年./] ?)?(\d{1,2})[月./] ?(\d{1,2})(?:日|(?![\d./]))')
CLOCK = re.compile(r'(?<!\d)(\d{1,2})(?::|時)(\d{2})分?')


def find_release(text, period, planned):
    """IR カレンダーから (日付, 時刻) を探す。1 つに決まらなければ None。"""
    pattern = period_pattern(period)
    if not pattern:
        return None
    parts = text.split('|')
    found = {}
    for i, part in enumerate(parts):
        label = pattern.search(part)
        if not label:
            continue

        def dates(segment):
            out = []
            for m in DATE.finditer(segment):
                year = int(m[1]) if m[1] else planned.year
                try:
                    day = D.date(year, int(m[2]), int(m[3]))
                except ValueError:
                    continue
                if abs((day - planned).days) <= 14:
                    out.append(day)
            return out
        # 見出しと同じ欄、すぐ前、すぐ後の順。前後の両方にあれば決めない。
        inside = dates(part[label.end():]) or dates(part[:label.start()])
        before = next((d for k in (1, 2, 3) if i >= k and (d := dates(parts[i - k]))), [])
        after = next((d for k in (1,) if i + k < len(parts) and (d := dates(parts[i + k]))), [])
        days = set(inside or before or after) if inside or not (before and after and before != after) else set()
        near = [part] + parts[max(0, i - 2):i] + [p for p in parts[i + 1:i + 2] if re.search('開示|予定|発表', p)]
        clocks = {f'{int(h)}:{m}' for p in near for h, m in CLOCK.findall(p) if 8 <= int(h) <= 18}
        for day in days:
            found.setdefault(day, set()).update(clocks)
    if len(found) != 1:
        return None
    day, clocks = next(iter(found.items()))
    return day, clocks.pop() if len(clocks) == 1 else None


def apply_ir(row, day, clock, url):
    before = row['date']
    was = row['status']
    if was != 'estimated' and abs((day - D.date.fromisoformat(before)).days) > 14:
        return None
    changed = day.isoformat() != before
    note = '会社のIRカレンダーに載っている予定日です。変更されることがあります。'
    if changed and was != 'estimated':
        note = f'会社のIRカレンダーの日程変更を反映しました。変更前は{before}。'
    row.update(date=day.isoformat(), status='changed' if changed and was != 'estimated' else 'confirmed' if was == 'estimated' else was,
               sourceName='会社IR', sourceUrl=url, checkedAt=STAMP)
    if changed or was == 'estimated':
        row['note'] = note
    if clock:
        row.update(time=clock, timeStatus='fixed')
    if changed or was == 'estimated' or clock:
        return f'{row["id"]} {row["title"]}: {was} {before} → {row["status"]} {day} {clock or ""}'.rstrip()
    return None


def update_ir(rows):
    pages = json.loads((HERE / 'ir_calendars.json').read_text())
    for r in list(rows):
        planned = D.date.fromisoformat(r['date'])
        if r['status'] in ('reported', 'cancelled') or not 0 <= (planned - TODAY).days <= 75:
            continue
        url = pages.get(r['ticker'])
        if not url:
            continue
        try:
            hit = find_release(plain(fetch(url)), r['fiscalPeriod'], planned)
        except (SourceError, OSError) as error:
            log.append(f'{r["ticker"]} IRカレンダーを読めない: {error}')
            continue
        if hit:
            old = dict(r)
            text = apply_ir(r, *hit, url)
            if text and any(old[k] != r[k] for k in ('date', 'time', 'status')):
                log.append(text)


def roll_japan(rows, today=None):
    """会社が公表した日に発表を終えたら、来年の同じ時期の推定日を置く。"""
    today = today or TODAY
    for r in list(rows):
        day = D.date.fromisoformat(r['date'])
        if r['status'] not in ('confirmed', 'changed', 'reported') or day >= today:
            continue
        target = day + D.timedelta(days=364)
        if any(x['ticker'] == r['ticker'] and abs((D.date.fromisoformat(x['date']) - target).days) <= 30 for x in rows):
            continue
        year = lambda s: re.sub(r'(20\d\d)', lambda m: str(int(m[1]) + 1), s)
        rows.append(dict(r, id=year(r['id']), date=target.isoformat(), time='', timeStatus='undecided', earningsTiming='undecided',
                         status='estimated', fiscalPeriod=year(r['fiscalPeriod']), checkedAt=STAMP,
                         note=f'前年の予定日（{day.year}/{day.month}/{day.day}）をもとにした推定です。',
                         previousDate=r['date'] if r['time'] else '', previousTime=r['time'], previousTiming='',
                         previousSource=r['sourceUrl'] if r['time'] else ''))
        log.append(f'{year(r["id"])} {r["title"]}: 来年の推定日を追加 {target}')


# ---------------------------------------------------------------- 人が確かめるもの

def list_checks(tables):
    soon = [r for name in ('earnings_jp', 'earnings_us') for r in tables[name]
            if r['status'] == 'estimated' and 0 <= (D.date.fromisoformat(r['date']) - TODAY).days <= 21]
    for r in sorted(soon, key=lambda r: r['date']):
        review.append(f'{r["companyName"]}（{r["ticker"]}）の決算は、{r["date"]} の推定のままです。会社の発表で確かめてください。')
    for r in tables['earnings_jp'] + tables['earnings_us']:
        if r['status'] == 'estimated' and (TODAY - D.date.fromisoformat(r['date'])).days > 14:
            review.append(f'{r["companyName"]}（{r["ticker"]}）の決算（推定 {r["date"]}）は、発表を確認できていません。')
    if (TODAY.month, TODAY.day) >= (11, 15):
        by_hand = [('us', 'us-employment-', 'BLS 雇用統計・CPI・PPI', 'https://www.bls.gov/schedule/'),
                   ('us', 'us-ism-', 'ISM 景況指数', 'https://www.ismworld.org/supply-management-news-and-reports/reports/rob-report-calendar'),
                   ('eu', 'eu-hicp-', 'Eurostat', 'https://ec.europa.eu/eurostat/news/release-calendar'),
                   ('cn', 'cn-', '中国国家統計局', 'https://www.stats.gov.cn/english/PressRelease/ReleaseCalendar/')]
        for table, prefix, name, url in by_hand:
            if not any(r['id'].startswith(prefix) and r['date'] > f'{TODAY.year + 1}-01-31' for r in tables[table]):
                review.append(f'{name}の{TODAY.year + 1}年の日程が入っていません。自動では読めないため、CSV に足してください。 {url}')


# ---------------------------------------------------------------- CSV と JSON

def read_tables():
    tables, formats = {}, {}
    for name in FILES:
        text = (DATA / f'{name}.csv').read_bytes().decode('utf-8')
        formats[name] = (text.startswith('\ufeff'), '\r\n' if '\r\n' in text else '\n',
                         next(csv.reader(io.StringIO(text.lstrip('\ufeff')))))
        tables[name] = list(csv.DictReader(io.StringIO(text.lstrip('\ufeff'))))
    return tables, formats


def write_tables(tables, formats):
    for name, rows in tables.items():
        bom, ending, columns = formats[name]
        out = io.StringIO()
        writer = csv.DictWriter(out, columns, lineterminator=ending)
        writer.writeheader()
        writer.writerows(rows)
        (DATA / f'{name}.csv').write_bytes((('\ufeff' if bom else '') + out.getvalue()).encode('utf-8'))


def to_event(row):
    v = {k: (x or '').strip() for k, x in row.items()}
    starts = v['date']
    if v['time']:
        h, m = map(int, v['time'].split(':'))
        local = D.datetime.combine(D.date.fromisoformat(v['date']), D.time(h, m), ZoneInfo(v['timeZone']))
        starts = local.astimezone(D.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    event = {'startsAt': starts, 'importance': int(v['importance']), 'endsAt': v['endDate']}
    for key in ('id country category title shortTitle timeZone timeStatus status sourceName sourceUrl checkedAt note '
                'companyName ticker fiscalPeriod earningsTiming').split():
        event[key] = v[key]
    if v.get('isSample') == 'true':
        event['isSample'] = True
    if v.get('previousDate'):
        event['previous'] = {k: x for k, x in (('date', v['previousDate']), ('time', v['previousTime']),
                                               ('timing', v['previousTiming']), ('sourceUrl', v['previousSource'])) if x}
    return {k: x for k, x in event.items() if x != ''}


def problems_of(events):
    """アプリ側の検査（Validation.swift）と同じ決まり。1 つでもあれば公開しない。"""
    out, seen = [], set()
    for e in events:
        def bad(text):
            out.append(f'{e.get("id")}: {text}')
        if not e.get('id') or e['id'] in seen:
            bad('id が空か重複')
        seen.add(e.get('id'))
        if not e.get('title') or not e.get('sourceName') or not re.match(r'https?://[^/]+', e.get('sourceUrl', '')):
            bad('title か出典が不正')
        if not 1 <= e['importance'] <= 5:
            bad('importance は 1〜5')
        if e.get('status') not in ('confirmed', 'estimated', 'changed', 'reported', 'cancelled'):
            bad('status が不正')
        if e.get('timeStatus') not in ('fixed', 'undecided', 'before_open', 'after_close', 'all_day'):
            bad('timeStatus が不正')
        if ('T' in e['startsAt']) != (e.get('timeStatus') == 'fixed'):
            bad('時刻と timeStatus が合わない')
        if 'endsAt' in e and e['endsAt'] < e['startsAt'][:10]:
            bad('endsAt が startsAt より前')
        if e.get('category') == 'earnings' and not all(e.get(k) for k in ('companyName', 'ticker', 'fiscalPeriod', 'earningsTiming')):
            bad('決算の項目が足りない')
        p = e.get('previous')
        if p and (p['date'] >= e['startsAt'][:10] or not p.get('sourceUrl') or not (p.get('time') or p.get('timing'))):
            bad('previous が不正')
    return out


def extend_coverage(tables, coverage, today=None):
    """翌年の主な会合日程がそろったら、収録期間を翌年末まで延ばす。"""
    year = (today or TODAY).year + 1
    ready = all(sum(r['id'].startswith(prefix) and anchor(r).year == year for r in tables[table]) >= 6
                for table, prefix in (('us', 'us-fomc-2'), ('jp', 'jp-boj-mpm-'), ('eu', 'eu-ecb-'), ('gb', 'gb-boe-')))
    if (today or TODAY).month < 10 or not ready or coverage['end'] >= f'{year}-12-31':
        return coverage
    note = f'{year}年分は、各機関が日程を公表した順に加えています。'
    return dict(coverage, end=f'{year}-12-31', note=(coverage.get('note', '') + note))


def build(tables):
    path = DATA / 'coverage.json'
    coverage = json.loads(path.read_text(encoding='utf-8'))
    extended = extend_coverage(tables, coverage)
    if extended != coverage:
        coverage = extended
        path.write_text(json.dumps(coverage, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        log.append(f'収録期間を {coverage["end"]} まで延長')
    # 収録期間より先の日程は CSV にだけ持ち、アプリには出さない。
    events = sorted((to_event(r) for rows in tables.values() for r in rows if r['date'] <= coverage['end']),
                    key=lambda e: (e['startsAt'], e['id']))
    problems = problems_of(events)
    if problems:
        sys.exit('検証エラー（出力していません）:\n' + '\n'.join(problems))
    return {'schemaVersion': 1, 'generatedAt': STAMP, 'coverage': coverage, 'events': events}


def main(args):
    tables, formats = read_tables()
    before = json.dumps(tables, sort_keys=True)
    count = sum(map(len, tables.values()))
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    last = D.date.fromisoformat(state.get('calendars', '2000-01-01'))
    weekly = '--all' in args or (TODAY - last).days >= 7
    if '--offline' not in args:
        update_sec(tables['earnings_us'], '--all' in args)
        if weekly:
            update_calendars(tables)
            update_ir(tables['earnings_jp'])
            roll_japan(tables['earnings_jp'])
            state['calendars'] = TODAY.isoformat()
            list_checks(tables)
            lines = sorted(set(review))
            REVIEW.write_text('\n'.join('- ' + x for x in lines) + ('\n' if lines else ''), encoding='utf-8')
    if sum(map(len, tables.values())) < count:
        sys.exit('行が減ったため中止しました')
    result = build(tables)
    published = json.loads(OUTPUT.read_text(encoding='utf-8')) if OUTPUT.exists() else {}
    if json.dumps(tables, sort_keys=True) != before or any(published.get(k) != result[k] for k in ('events', 'coverage')):
        write_tables(tables, formats)
        OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    if '--offline' not in args:
        STATE.write_text(json.dumps(state) + '\n')
    print(f'{len(result["events"])}件')
    print('\n'.join(log) or '日程の変更なし')
    if review:
        print('--- 確認が必要\n' + '\n'.join(sorted(set(review))))


if __name__ == '__main__':
    main(sys.argv[1:])
