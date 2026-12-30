#!/usr/bin/env python3
"""公式の公表日程を読み、Data/*.csv を直して events.json を作る。標準ライブラリだけで動く。

使い方:
  python3 update.py            ふだんの更新（公式日程は週1回、SEC は発表が近い会社だけ）
  python3 update.py --all      すべての取得元を今すぐ読む
  python3 update.py --results  発表が済んだのに結果がまだない指標だけを確かめる（発表の直後に動かす）
  python3 update.py --offline  取得せず、CSV から events.json を作り直す

考え方:
  - 公式の日程と合ったものだけを「確定」にする。読み取れないものは推定のままにし、review.md に書く。
  - 取得を断るサイト（403、robots.txt）は、別の手段で回り込まない。
  - 1 つの取得元で確定日が一度に多く動いたら、読み違いとみなして変更しない。
"""
import csv, datetime as D, html, io, json, os, pathlib, re, sys, time, zipfile
import decimal
import urllib.error, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

HERE = pathlib.Path(__file__).resolve().parent
DATA = pathlib.Path(os.environ.get('DATA_DIR', HERE / 'Data'))
OUTPUT = pathlib.Path(os.environ.get('OUTPUT', HERE / 'events.json'))
STATE = DATA.parent / 'state.json' if 'DATA_DIR' not in os.environ else OUTPUT.parent / 'state.json'
REVIEW = OUTPUT.parent / 'review.md'
RELEASES = OUTPUT.parent / 'releases.json'
REPO = os.environ.get('GITHUB_REPOSITORY', '')
AGENT = 'anomaly-calendar-updater/1.0' + (f' (+https://github.com/{REPO})' if REPO else '')
NOW = D.datetime.now(D.timezone.utc)
TODAY = NOW.astimezone(ZoneInfo('Asia/Tokyo')).date()
STAMP = NOW.strftime('%Y-%m-%dT%H:%M:%SZ')
FILES = ['au', 'ca', 'ch', 'cn', 'de', 'earnings_jp', 'earnings_us', 'eu', 'gb', 'jp', 'nz', 'us']
MONTHS = {m: i + 1 for i, m in enumerate(
    'January February March April May June July August September October November December'.split())}

review: list[str] = []
log: list[str] = []


class SourceError(Exception):
    pass


# ---------------------------------------------------------------- 取得

_robots: dict[str, str | None] = {}
# 間隔を空けて読むよう求めているサイト（robots.txt の Crawl-delay）。
SLOW = {'https://www.destatis.de': 30, 'https://www150.statcan.gc.ca': 2}


def robots_allow(text, url):
    """robots.txt（RFC 9309）の判定。* と $ を解釈し、いちばん長く合う行に従う。同じ長さなら許可を優先する。"""
    groups, agents, open_group = {}, [], False
    for line in text.splitlines():
        key, _, value = line.split('#')[0].partition(':')
        key, value = key.strip().lower(), value.strip()
        if key == 'user-agent':
            agents = agents + [value.lower()] if open_group else [value.lower()]
            open_group = True
            for a in agents:
                groups.setdefault(a, [])
        elif key in ('allow', 'disallow'):
            open_group = False
            for a in agents:
                if value:
                    groups[a].append((key == 'allow', value))
        elif key:
            open_group = False
    name = AGENT.split('/')[0].lower()
    rules = groups.get(name, groups.get('*', []))
    parts = urllib.parse.urlparse(url)
    target = (parts.path or '/') + ('?' + parts.query if parts.query else '')
    hits = [(len(rule), allow) for allow, rule in rules
            if re.match(re.escape(rule).replace(r'\*', '.*').replace(r'\$', '$') if rule.endswith('$')
                        else re.escape(rule).replace(r'\*', '.*'), target)]
    return max(hits)[1] if hits else True


def fetch(url, check_robots=True, agent=None, payload=None, charset=None, binary=False):
    host = '{0.scheme}://{0.netloc}'.format(urllib.parse.urlparse(url))
    if check_robots:
        if host not in _robots:
            try:
                text = _get(host + '/robots.txt')
                _robots[host] = '' if '<html' in text.lower() else text
            except urllib.error.HTTPError as error:
                # 404 は制限なし。403 などは断られたとみなす。
                _robots[host] = '' if error.code == 404 else None
        if _robots[host] is None or not robots_allow(_robots[host], url):
            raise SourceError('robots.txt で自動取得が認められていない')
        time.sleep(SLOW.get(host, 1))
    try:
        return _get(url, agent, payload, charset, binary)
    except urllib.error.HTTPError as error:
        raise SourceError(f'HTTP {error.code}') from error


def _get(url, agent=None, payload=None, charset=None, binary=False):
    headers = {'User-Agent': agent or AGENT, 'Accept': '*/*'} | ({'Content-Type': 'application/json'} if payload else {})
    request = urllib.request.Request(url, headers=headers, data=json.dumps(payload).encode() if payload else None)
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read()
        charset = charset or response.headers.get_content_charset()
    if binary:
        return body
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


def squash(page):
    return re.sub(r'\s+', ' ', plain(page))


def parse_census(page, pattern):
    """米国勢調査局の一覧表。1 行が 1 回の公表。"""
    out = []
    for body in re.findall(r'(?s)<tr[^>]*>(.*?)</tr>', page):
        cells = [re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', '', c))).strip()
                 for c in re.findall(r'(?s)<td[^>]*>(.*?)</td>', body)]
        if len(cells) < 3 or not re.match(pattern, cells[0]):
            continue
        day = re.match(r'([A-Z][a-z]+) (\d{1,2}), (20\d\d)', cells[1])
        clock = re.match(r'(\d{1,2}):(\d\d) (AM|PM)', cells[2])
        if day and clock:
            hour = int(clock[1]) % 12 + (12 if clock[3] == 'PM' else 0)
            out.append({'date': D.date(int(day[3]), MONTHS[day[1]], int(day[2])), 'time': f'{hour}:{clock[2]}'})
    return out


def parse_g17(text):
    return [{'date': D.date(int(y), MONTHS[m], int(d))}
            for d, m, y in re.findall(r'[A-Z][a-z]+ 20\d\d\s+(\d{1,2})-([A-Z][a-z]+)-(20\d\d)', text)]


def parse_empire(text):
    """年ごとに、月名 4 つと日付 4 つが交互に並ぶ。公表済みの日付の後ろには report と付く。"""
    out = []
    short = {k[:3].upper(): v for k, v in MONTHS.items()}
    for section in re.finditer(r'\|(20\d\d)\|(JAN\|.*?)(?=\|20\d\d\|JAN|\|Historical|\Z)', text, re.S):
        words = [w for w in section[2].split('|') if w != 'report']
        months = [short[w] for w in words if w in short]
        days = [int(w) for w in words if re.fullmatch(r'\d{1,2}', w)]
        if len(months) == len(days) == 12:
            out += [{'date': D.date(int(section[1]), m, d)} for m, d in zip(months, days)]
    return out


def parse_philly(text):
    """直近の公表日だけが載っている。"""
    short = {k[:3]: v for k, v in MONTHS.items()}
    return [{'date': D.date(int(y), short[m], int(d))} for m, d, y in
            re.findall(r'\|([A-Z][a-z]{2})\|(\d{1,2})\|(20\d\d)\|[A-Z][a-z]+ Manufacturing Business Outlook Survey\|', text)]


def parse_eia(text, today=None):
    """石油在庫統計。ふだんは水曜 10:30。祝日のある週だけ、別の日時が表にある。"""
    out, moved = [], {}
    date = r'([A-Z][a-z]+) (\d{1,2}), (20\d\d)'
    for a, b, c, d, e, f, h, m, half in re.findall(date + r'\|' + date + r'\|[A-Z][a-z]+day\|(\d{1,2}):(\d\d) ([ap])\.m\.', text):
        friday = D.date(int(c), MONTHS[a], int(b))
        moved[friday + D.timedelta(days=5)] = {'date': D.date(int(f), MONTHS[d], int(e)),
                                               'time': f'{int(h) % 12 + (12 if half == "p" else 0)}:{m}'}
    if not moved:
        return []
    day = today or TODAY
    day += D.timedelta(days=(2 - day.weekday()) % 7)
    while day <= max(moved):
        out.append(moved.get(day, {'date': day, 'time': '10:30'}))
        day += D.timedelta(days=7)
    return out


def parse_cot(text):
    """CFTC の公表日の一覧。年の見出しの下に、月と日が並ぶ。"""
    out = []
    for year, body in re.findall(r'(20\d\d) Release Schedule\|Month\|Dates\|(.*?)(?=20\d\d Release Schedule\||\*Delayed|$)', text):
        for month, days in re.findall(r'(' + '|'.join(MONTHS) + r')((?:\|\d{1,2}\*?)+)', body):
            out += [{'date': D.date(int(year), MONTHS[month], int(d))} for d in re.findall(r'\d+', days)]
    return out


def parse_securities(text):
    """対外・対内証券売買の公表予定。週の分が入っている日だけ。"""
    rows = re.findall(r'令和(\d+)年(\d{1,2})月(\d{1,2})日（.）\|(.*?)(?=\|令和\d+年\d{1,2}月\d{1,2}日（|\|\(注|$)', text)
    return [{'date': D.date(int(y) + 2018, int(m), int(d))} for y, m, d, body in rows if '～' in body]


def parse_estat(text, pattern):
    """e-Stat の公表予定一覧。日が決まっていない「下旬」などは入れない。"""
    return [{'date': D.date.fromisoformat(day), 'time': f'{int(h)}:{m}'} for label, day, h, m in
            re.findall(r'([^|]*)\|公表日\|(20\d\d-\d\d-\d\d) (\d\d):(\d\d)', text) if re.search(pattern, label)]


def parse_trade(text):
    """財務省の貿易統計。1 行に 4 つ並ぶ日付の 3 つ目が、速報（月分）の公表日。"""
    day = r'(?:令和(\d+)年)?(\d{1,2})月(\d{1,2})日'
    head = text.split('普通貿易統計（確々報')[0]
    rows = [(int(m[8]) + 2018 if m[8] else None, int(m[9]), int(m[10]))
            for m in re.finditer(r'(\d{1,2})月分\|' + r'\|'.join([day] * 4), head)]
    # 年は変わったところから付く。付いていない行は、その前の年。
    first = next((y for y, _, _ in rows if y), None)
    return [{'date': D.date(y or first - 1, m, d)} for y, m, d in rows] if first else []


def parse_wareki(text, pattern):
    """「令和9年1月12日…」と、そのすぐ後ろの内容が pattern に合うもの。"""
    out = []
    for m in re.finditer(r'令和(\d+)年(\d{1,2})月(\d{1,2})日(?=[ （）月火水木金土午])', text):
        if re.search(pattern, text[m.start():m.end() + 45]):
            out.append({'date': D.date(int(m[1]) + 2018, int(m[2]), int(m[3]))})
    return out


def parse_watcher(text):
    return [{'date': D.date(int(y) + 2018, int(m), int(d)), 'time': '' if clock == '未定' else clock,
             'note': '公表時刻は未定です。' if clock == '未定' else ''} for y, m, d, clock in
            re.findall(r'月調査\|令和(\d+)年(\d{1,2})月(\d{1,2})日\|(未定|\d{1,2}:\d\d)', text)]


def parse_boj_calendar(text, pattern):
    """日本銀行の公表予定（およそ 1 か月先まで）。月は変わるときだけ書いてある。"""
    stated = re.search(r'（(20\d\d)年(\d{1,2})月(\d{1,2})日更新）', text)
    if not stated:
        return []
    year, month, when, clock, last, out = int(stated[1]), int(stated[2]), None, '', int(stated[2]), []
    for part in text[text.find('表 公表予定'):].split('|'):
        day = re.fullmatch(r'(?:(\d{1,2})月 ?)?(\d{1,2})日（.）', part.strip())
        if day:
            month = int(day[1] or month)
            if month < last:
                year += 1
            last = month
            when, clock = D.date(year, month, int(day[2])), ''
        elif re.fullmatch(r'\d{1,2}:\d\d(?:頃)?', part):
            clock = part.rstrip('頃')
        elif when and re.match(pattern, part):
            out.append({'date': when, 'time': clock} if clock else {'date': when})
    return out


def parse_eurostat(payload, pattern):
    """Euro indicators の一覧。時刻は 11:00（欧州中央時間）で、末尾の Z は使わない。"""
    return [{'date': D.date.fromisoformat(x['start'][:10])} for x in json.loads(payload) if re.fullmatch(pattern, x['title'])]


def parse_destatis(text, pattern):
    """見出しは「統計名」か「統計名|段階」。pattern は両方をつないだものに当てる。"""
    return [{'date': D.date(int(y), int(m), int(d))} for title, y, m, d in
            re.findall(r'\|([^|]+(?:\|[^|]+)?)\|Reporting period\|: [^|]*\|Date of issue\|: (20\d\d)\.(\d\d)\.(\d\d)', text)
            if re.search(pattern, title)]


def parse_snb(text):
    return [{'date': D.date(int(y), int(m), int(d)), 'time': f'{int(h)}:{n}'} for d, m, y, h, n in
            re.findall(r'(\d\d)\.(\d\d)\.(20\d\d)\|(\d\d):(\d\d)\|Monetary policy assessment of [^|]*\(press release\)', text)]


def parse_boc(text):
    out = []
    for section in re.finditer(r'\|Schedule for (20\d\d)\|(.*?)(?=\|Schedule for|\|See\||\Z)', text, re.S):
        out += [{'date': D.date(int(section[1]), MONTHS[m], int(d))} for m, d in
                re.findall(r'(?:^|\|)([A-Z][a-z]+) (\d{1,2})\|Interest rate announcement', section[2])]
    return out


def parse_statcan(text, pattern):
    """およそ 2 週間先までの公表予定。"""
    head = re.search(r'Upcoming releases\|([A-Z][a-z]+) \d{1,2}\|to\|(?:([A-Z][a-z]+) )?\d{1,2}, (20\d\d)', text)
    if not head:
        return []
    out, when = [], None
    for part in text[head.end():].split('|'):
        day = re.fullmatch(r'([A-Z][a-z]+) (\d{1,2})', part.strip())
        if day and day[1] in MONTHS:
            month = MONTHS[day[1]]
            # 年またぎの週は、見出しの年が後ろの日付のもの。
            when = D.date(int(head[3]) - (month == 12 and head[2] == 'January'), month, int(day[2]))
        elif when and re.match(pattern, part):
            out.append({'date': when})
    return out


def ons_url(query):
    return ('https://api.beta.ons.gov.uk/v1/search/releases?limit=50&release-type=type-upcoming&sort=release_date_asc&query='
            + urllib.parse.quote(query))


FOMC = 'https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm'
BOJ = 'https://www.boj.or.jp/mopo/mpmsche_minu/index.htm'
BEA = 'https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics'
CPI = 'https://www.stat.go.jp/english/data/cpi/1582.html'
CENSUS = 'https://www.census.gov/economic-indicators/calendar-listview.html'
BOJ_ALL = 'https://www.boj.or.jp/about/calendar/index.htm'
EUROSTAT = 'https://ec.europa.eu/eurostat/news/release-calendar'
EURO_JSON = ('https://ec.europa.eu/eurostat/o/calendars/eventsJson?isEuroindicator=true'
             f'&start={TODAY.isoformat()}T00:00:00Z&end={TODAY.year + 1}-12-31T00:00:00Z')
STATCAN = 'https://www150.statcan.gc.ca/n1/dai-quo/cal2-eng.htm'


def estat(code):
    return f'https://www.e-stat.go.jp/release-calendar/statistics/{code}'


def destatis(query):
    return ('https://www.destatis.de/SiteGlobals/Forms/Suche/Termine/EN/Terminsuche_Formular.html?nn=263386&resourceId=2376'
            f'&input_=263386&pageLocale=en&templateQueryString={query}&resultsPerPage=100')


def census(prefix, pattern):
    return ('us', prefix, CENSUS, lambda s: parse_census(s, pattern), 'U.S. Census Bureau', None, 6, 14)


def japan(prefix, code, pattern, name, minimum=1):
    return ('jp', prefix, estat(code), lambda s: parse_estat(squash(s), pattern), name, None, minimum, 14)


def bank_of_japan(prefix, pattern):
    # 先の 1 か月分しか載らないので、見つからない週もある。
    return ('jp', prefix, BOJ_ALL, lambda s: parse_boj_calendar(squash(s), pattern), '日本銀行', None, 0, 10)


def euro(prefix, pattern, minimum=3):
    return ('eu', prefix, EURO_JSON, lambda s: parse_eurostat(s, pattern), 'Eurostat', EUROSTAT, minimum, 14)


def germany(prefix, query, pattern, minimum=3):
    return ('de', prefix, destatis(query), lambda s: parse_destatis(squash(s), pattern), 'Destatis',
            'https://www.destatis.de/EN/Press/Dates/_node.html', minimum, 10)


def canada(prefix, pattern):
    return ('ca', prefix, STATCAN, lambda s: parse_statcan(squash(s), pattern), 'Statistics Canada', None, 0, 10)


# 自動で読む指標の、はじめの 1 件を作るときの内容。
# id の頭: (国, 分類, 名前, 短い名前, 現地時刻, 時間帯, 重要度)
NY, TK, BE, LN = 'America/New_York', 'Asia/Tokyo', 'Europe/Berlin', 'Europe/London'
KINDS = {
    'us-retail-': ('US', 'activity', '米国小売売上高', '米小売', '8:30', NY, 4),
    'us-durable-': ('US', 'activity', '米国耐久財受注', '耐久財', '8:30', NY, 3),
    'us-housing-': ('US', 'activity', '米国住宅着工件数・建設許可件数', '米住宅着工', '8:30', NY, 3),
    'us-newhome-': ('US', 'activity', '米国新築住宅販売件数', '新築住宅', '10:00', NY, 3),
    'us-trade-': ('US', 'activity', '米国貿易収支', '米貿易', '8:30', NY, 3),
    'us-factory-': ('US', 'activity', '米国製造業新規受注', '製造受注', '10:00', NY, 2),
    'us-construction-': ('US', 'activity', '米国建設支出', '建設支出', '10:00', NY, 2),
    'us-wholesale-': ('US', 'activity', '米国卸売在庫', '卸売在庫', '10:00', NY, 2),
    'us-businv-': ('US', 'activity', '米国企業在庫', '企業在庫', '10:00', NY, 2),
    'us-advance-': ('US', 'activity', '米国財の貿易収支・在庫（速報）', '財の貿易', '8:30', NY, 2),
    'us-ip-': ('US', 'activity', '米国鉱工業生産・設備稼働率', '米鉱工業', '9:15', NY, 3),
    'us-empire-': ('US', 'activity', 'NY連銀製造業景気指数', 'NY連銀', '8:30', NY, 3),
    'us-philly-': ('US', 'activity', 'フィラデルフィア連銀製造業景気指数', 'フィラ連銀', '8:30', NY, 3),
    'us-oil-': ('US', 'activity', '米国週間石油在庫統計（EIA）', '原油在庫', '10:30', NY, 2),
    'us-cot-': ('US', 'activity', '投機筋のポジション（米CFTC）', '投機筋', '15:30', NY, 2),
    'jp-securities-': ('JP', 'activity', '日本 対外・対内証券投資（週次）', '証券投資', '8:50', TK, 2),
    'jp-ip-': ('JP', 'activity', '日本 鉱工業生産指数（速報）', '鉱工業', '8:50', TK, 4),
    'jp-ipfinal-': ('JP', 'activity', '日本 鉱工業生産指数（確報）', '鉱工業確', '13:30', TK, 2),
    'jp-retail-': ('JP', 'activity', '日本 商業動態統計・小売業販売額（速報）', '小売', '8:50', TK, 3),
    'jp-unemployment-': ('JP', 'employment', '日本 完全失業率（労働力調査）', '失業率', '8:30', TK, 3),
    'jp-jobratio-': ('JP', 'employment', '日本 有効求人倍率', '求人倍率', '8:30', TK, 3),
    'jp-household-': ('JP', 'activity', '日本 家計調査（二人以上の世帯）', '家計調査', '8:30', TK, 3),
    'jp-wages-': ('JP', 'employment', '毎月勤労統計・実質賃金（速報）', '賃金', '8:30', TK, 4),
    'jp-wagesfinal-': ('JP', 'employment', '毎月勤労統計（確報）', '賃金確', '8:30', TK, 2),
    'jp-machinery-': ('JP', 'activity', '日本 機械受注統計', '機械受注', '8:50', TK, 3),
    'jp-confidence-': ('JP', 'activity', '消費動向調査（消費者態度指数）', '消費動向', '14:00', TK, 3),
    'jp-coincident-': ('JP', 'activity', '景気動向指数（速報）', '景気動向', '14:00', TK, 3),
    'jp-trade-': ('JP', 'activity', '日本 貿易統計（速報）', '貿易', '8:50', TK, 4),
    'jp-bop-': ('JP', 'activity', '日本 国際収支（速報）', '国際収支', '8:50', TK, 3),
    'jp-watcher-': ('JP', 'activity', '景気ウォッチャー調査', '街角景気', '14:00', TK, 3),
    'jp-corporate-': ('JP', 'activity', '法人企業統計（四半期）', '法人統計', '8:50', TK, 4),
    'jp-cgpi-': ('JP', 'inflation', '企業物価指数', '企業物価', '8:50', TK, 3),
    'jp-sppi-': ('JP', 'inflation', '企業向けサービス価格指数', '企業サ価格', '8:50', TK, 2),
    'jp-money-': ('JP', 'central_bank', 'マネーストック', 'Mストック', '8:50', TK, 2),
    'jp-base-': ('JP', 'central_bank', 'マネタリーベース', 'Mベース', '8:50', TK, 2),
    'jp-sakura-': ('JP', 'central_bank', '日銀 地域経済報告（さくらレポート）', 'さくら', '14:00', TK, 3),
    'eu-ip-': ('EU', 'activity', 'ユーロ圏鉱工業生産', 'ユ鉱工業', '11:00', BE, 3),
    'eu-retail-': ('EU', 'activity', 'ユーロ圏小売売上高', 'ユ小売', '11:00', BE, 3),
    'eu-ppi-': ('EU', 'inflation', 'ユーロ圏生産者物価指数（PPI）', 'ユPPI', '11:00', BE, 2),
    'eu-trade-': ('EU', 'activity', 'ユーロ圏貿易収支', 'ユ貿易', '11:00', BE, 2),
    'eu-gdpemp-': ('EU', 'gdp', 'ユーロ圏GDP・雇用（改定）', 'ユGDP改', '11:00', BE, 3),
    'eu-labourcost-': ('EU', 'employment', 'ユーロ圏労働コスト指数', 'ユ労働費', '11:00', BE, 2),
    'eu-esi-': ('EU', 'activity', 'ユーロ圏景況感指数（ESI）', 'ユ景況感', '11:00', BE, 2),
    'de-cpi-': ('DE', 'inflation', 'ドイツCPI（速報）', '独CPI', '14:00', BE, 4),
    'de-cpifinal-': ('DE', 'inflation', 'ドイツCPI（確定）', '独CPI確', '8:00', BE, 2),
    'de-gdp-': ('DE', 'gdp', 'ドイツGDP（速報）', '独GDP', '', BE, 4),
    'de-ip-': ('DE', 'activity', 'ドイツ鉱工業生産', '独鉱工業', '8:00', BE, 3),
    'de-orders-': ('DE', 'activity', 'ドイツ製造業受注', '独受注', '8:00', BE, 3),
    'gb-retail-': ('GB', 'activity', '英国小売売上高', '英小売', '7:00', LN, 3),
    'gb-psf-': ('GB', 'activity', '英国公的部門財政収支', '英財政', '7:00', LN, 2),
    'ch-snb-': ('CH', 'central_bank', 'スイス国立銀行 政策金利発表', 'SNB', '9:30', 'Europe/Zurich', 4),
    'ca-boc-': ('CA', 'central_bank', 'カナダ銀行 政策金利発表', 'BOC', '9:45', 'America/Toronto', 4),
    'ca-lfs-': ('CA', 'employment', 'カナダ雇用統計', '加雇用', '8:30', 'America/Toronto', 3),
    'ca-cpi-': ('CA', 'inflation', 'カナダCPI', '加CPI', '8:30', 'America/Toronto', 3),
    'ca-gdp-': ('CA', 'gdp', 'カナダGDP', '加GDP', '8:30', 'America/Toronto', 3),
    'ca-retail-': ('CA', 'activity', 'カナダ小売売上高', '加小売', '8:30', 'America/Toronto', 2),
}


def new_row(prefix):
    country, category, title, short, clock, zone, importance = KINDS[prefix]
    return dict.fromkeys(BASE, '') | dict(country=country, category=category, title=title, shortTitle=short, time=clock, timeZone=zone,
                                          timeStatus='fixed' if clock else 'undecided', importance=str(importance))


BASE = ('id country category title shortTitle date time endDate timeZone timeStatus importance status sourceName sourceUrl '
        'checkedAt note companyName ticker fiscalPeriod earningsTiming isSample').split()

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
    census('us-retail-', r'Advance Monthly Sales for Retail'),
    census('us-durable-', r'Advance Report on Durable Goods'),
    census('us-housing-', r'New Residential Construction'),
    census('us-newhome-', r'New Residential Sales'),
    census('us-trade-', r'U\.S\. International Trade in Goods and Services'),
    census('us-factory-', r"Full Report - Manufacturers' Shipments"),
    census('us-construction-', r'Construction Spending'),
    census('us-wholesale-', r'Monthly Wholesale Trade'),
    census('us-businv-', r'Manufacturing and Trade: Inventories'),
    census('us-advance-', r'Advance Economic Indicators Report'),
    ('us', 'us-ip-', 'https://www.federalreserve.gov/releases/g17/release_dates.htm', lambda s: parse_g17(plain(s)),
     'Federal Reserve', None, 6, 14),
    ('us', 'us-empire-', 'https://www.newyorkfed.org/survey/empire/empiresurvey_overview', lambda s: parse_empire(squash(s)),
     'New York Fed', None, 12, 10),
    ('us', 'us-philly-', 'https://www.philadelphiafed.org/surveys-and-data/regional-economic-analysis/manufacturing-business-outlook-survey',
     lambda s: parse_philly(squash(s)), 'Philadelphia Fed', None, 1, 10),
    ('us', 'us-oil-', 'https://www.eia.gov/petroleum/supply/weekly/schedule.php', lambda s: parse_eia(squash(s)), 'EIA', None, 20, 2),
    ('us', 'us-cot-', 'https://www.cftc.gov/MarketReports/CommitmentsofTraders/ReleaseSchedule/index.htm', lambda s: parse_cot(squash(s)),
     'CFTC', None, 20, 1),
    ('jp', 'jp-securities-', 'https://www.mof.go.jp/policy/international_policy/reference/itn_transactions_in_securities/schedule.htm',
     lambda s: parse_securities(squash(s)), '財務省', None, 4, 3),
    japan('jp-ip-', '00550300', r'月分 速報', '経済産業省', 3),
    japan('jp-ipfinal-', '00550300', r'月分 確報', '経済産業省', 3),
    japan('jp-retail-', '00550030', r'^速報', '経済産業省', 3),
    japan('jp-unemployment-', '00200531', r'^基本集計（20\d\d年[\d１-９]+月分）', '総務省統計局'),
    japan('jp-jobratio-', '00450222', r'^令和\d+年\d+月分', '厚生労働省'),
    japan('jp-household-', '00200561', r'年\d+月分 二人以上の世帯', '総務省統計局'),
    japan('jp-wages-', '00450071', r'月分 速報', '厚生労働省'),
    japan('jp-wagesfinal-', '00450071', r'月分 確報', '厚生労働省'),
    japan('jp-machinery-', '00100401', r'月実績', '内閣府'),
    japan('jp-confidence-', '00100405', r'月調査', '内閣府'),
    japan('jp-coincident-', '00100406', r'月分 速報$', '内閣府'),
    ('jp', 'jp-trade-', 'https://www.customs.go.jp/toukei/calendar/calend.htm', lambda s: parse_trade(squash(s)), '財務省', None, 1, 10),
    ('jp', 'jp-bop-', 'https://www.mof.go.jp/policy/international_policy/reference/balance_of_payments/index.htm',
     lambda s: parse_wareki(squash(s), r'午前8時50分\|令和\d+年\d+月中（速報）'), '財務省', None, 1, 14),
    ('jp', 'jp-corporate-', 'https://www.mof.go.jp/pri/reference/ssc/results/release_info.htm',
     lambda s: parse_wareki(re.sub(r'年次別調査.*', '', squash(s)), r'8時50分'), '財務省', None, 1, 20),
    ('jp', 'jp-watcher-', 'https://www5.cao.go.jp/keizai3/watcher/watcher-yotei.html', lambda s: parse_watcher(squash(s)),
     '内閣府', None, 1, 10),
    bank_of_japan('jp-cgpi-', r'企業物価指数（\d'),
    bank_of_japan('jp-sppi-', r'企業向けサービス価格指数（\d'),
    bank_of_japan('jp-money-', r'マネーストック（\d'),
    bank_of_japan('jp-base-', r'マネタリーベース（\d'),
    bank_of_japan('jp-sakura-', r'地域経済報告（\d'),
    euro('eu-hicp-flash-', r'Flash estimate inflation euro area'),
    euro('eu-hicp-final-', r'Inflation \(HICP\)'),
    euro('eu-unemployment-', r'Unemployment'),
    euro('eu-gdp-flash-', r'Preliminary flash estimate GDP - EU and euro area', 1),
    euro('eu-gdpemp-', r'Flash estimate GDP and employment - EU and euro area', 1),
    euro('eu-ip-', r'Industrial production'),
    euro('eu-retail-', r'Retail trade'),
    euro('eu-ppi-', r'Industrial producer prices, domestic market'),
    euro('eu-trade-', r'International trade in goods'),
    euro('eu-esi-', r'Economic Sentiment Indicator.*'),
    euro('eu-labourcost-', r'Labour cost index', 1),
    germany('de-cpi-', 'consumer+price+index', r'\|?Preliminary consumer price index'),
    germany('de-cpifinal-', 'consumer+price+index', r'(?:^|\|)Consumer price index'),
    germany('de-gdp-', 'gross+domestic+product', r'Gross domestic product\|First release', 1),
    germany('de-ip-', 'production+index', r'Production index'),
    germany('de-orders-', 'orders+received', r'Manufacturing . Indices of orders received'),
    ('gb', 'gb-retail-', ons_url('Retail sales, Great Britain'), lambda s: parse_ons(s, r'Retail sales[;,:] Great Britain:'),
     'ONS', 'https://www.ons.gov.uk/releasecalendar', 1, 14),
    ('gb', 'gb-psf-', ons_url('Public sector finances, UK'), lambda s: parse_ons(s, r'Public sector finances, UK:'),
     'ONS', 'https://www.ons.gov.uk/releasecalendar', 1, 14),
    ('ch', 'ch-snb-', 'https://www.snb.ch/en/services-events/digital-services/event-schedule', lambda s: parse_snb(squash(s)),
     'Swiss National Bank', None, 2, 14),
    ('ca', 'ca-boc-', 'https://www.bankofcanada.ca/core-functions/monetary-policy/key-interest-rate/', lambda s: parse_boc(squash(s)),
     'Bank of Canada', None, 1, 14),
    canada('ca-lfs-', r'Labour Force Survey,'),
    canada('ca-cpi-', r'Consumer Price Index,'),
    canada('ca-gdp-', r'Gross domestic product'),
    canada('ca-retail-', r'Retail trade,'),
]


# ---------------------------------------------------------------- 決まった曜日に出る指標

FEDERAL_HOLIDAYS_ON_THURSDAY = {'11-11'}   # 退役軍人の日。感謝祭は下で求める。


def last_weekday(year, month, weekday):
    day = D.date(year + month // 12, month % 12 + 1, 1) - D.timedelta(days=1)
    return day - D.timedelta(days=(day.weekday() - weekday) % 7)


def nth_weekday(year, month, weekday, n):
    day = D.date(year, month, 1)
    return day + D.timedelta(days=(weekday - day.weekday()) % 7 + 7 * (n - 1))


def ruled_dates(us, start, end):
    """公式の日程表を自動で読めない指標の推定日。{id の頭: (日付の一覧, 決め方)}"""
    months = [(y, m) for y in range(start.year, end.year + 1) for m in range(1, 13)]
    claims, day = [], start + D.timedelta(days=(3 - start.weekday()) % 7)
    while day <= end:
        closed = day.strftime('%m-%d') in FEDERAL_HOLIDAYS_ON_THURSDAY or day == nth_weekday(day.year, 11, 3, 4)
        claims.append(day - D.timedelta(days=closed))
        day += D.timedelta(days=7)
    jobs = [anchor(r) for r in us if r['id'].startswith('us-employment-') and r['status'] != 'cancelled']
    fomc = [anchor(r) for r in us if re.match(r'us-fomc-2', r['id']) and r['status'] != 'cancelled']
    tuesdays = [last_weekday(y, m, 1) for y, m in months]
    return {
        'us-claims-': (claims, '毎週木曜日（祝日の週は前日）として計算した推定日です。'),
        'us-adp-': ([d - D.timedelta(days=(d.weekday() - 2) % 7) for d in jobs], '雇用統計の週の水曜日として計算した推定日です。'),
        'us-beige-': ([d - D.timedelta(days=14) for d in fomc], 'FOMCの2週間前として計算した推定日です。'),
        'us-confidence-': (tuesdays, '毎月の最終火曜日として計算した推定日です。'),
        'us-caseshiller-': (tuesdays, '毎月の最終火曜日として計算した推定日です。'),
        'us-philly-': ([nth_weekday(y, m, 3, 3) for y, m in months], '毎月の第3木曜日として計算した推定日です。'),
    }


RULED = {
    'us-claims-': ('US', 'employment', '米国新規失業保険申請件数', '失業保険', '8:30', NY, 3, 'U.S. Department of Labor', 'https://www.dol.gov/ui/data.pdf'),
    'us-adp-': ('US', 'employment', '米国ADP雇用報告', 'ADP', '8:15', NY, 3, 'ADP', 'https://adpemploymentreport.com/'),
    'us-beige-': ('US', 'central_bank', '米地区連銀経済報告（ベージュブック）', 'ベージュ', '14:00', NY, 3, 'Federal Reserve',
                  'https://www.federalreserve.gov/monetarypolicy/publications/beige-book-default.htm'),
    'us-confidence-': ('US', 'activity', '米国消費者信頼感指数（コンファレンスボード）', '消費者信頼', '10:00', NY, 4, 'The Conference Board',
                       'https://www.conference-board.org/topics/consumer-confidence'),
    'us-caseshiller-': ('US', 'activity', 'ケース・シラー住宅価格指数', 'ケースS', '9:00', NY, 2, 'S&P Dow Jones Indices',
                        'https://www.spglobal.com/spdji/en/index-family/indicators/sp-cotality-case-shiller/'),
    'us-philly-': KINDS['us-philly-'] + ('Philadelphia Fed', 'https://www.philadelphiafed.org/surveys-and-data/regional-economic-analysis/'
                                         'manufacturing-business-outlook-survey'),
}


def fill_ruled(us, end, today=None):
    """曜日の決まりから推定日を足す。同じ回がすでにあれば何もしない。"""
    today = today or TODAY
    for prefix, (days, reason) in ruled_dates(us, today, end).items():
        weekly = prefix == 'us-claims-'
        # 「次回の公表日」が公式に出ていれば、それより前の推定は置かない。
        known = min((anchor(r) for r in us if r['id'].startswith(prefix) and r['status'] in ('confirmed', 'changed')
                     and anchor(r) >= today), default=today)
        for day in days:
            near = 2 if weekly else 12
            if day < known:
                continue
            if not today <= day <= end or any(r['id'].startswith(prefix) and abs((anchor(r) - day).days) <= near for r in us):
                continue
            KIND = RULED[prefix]
            us.append(dict.fromkeys(BASE, '') | dict(
                id=prefix + day.isoformat(), country=KIND[0], category=KIND[1], title=KIND[2],
                shortTitle=KIND[3], date=day.isoformat(), time=KIND[4], timeZone=KIND[5], timeStatus='fixed', importance=str(KIND[6]),
                status='estimated', sourceName=KIND[7], sourceUrl=KIND[8], checkedAt=STAMP, note=reason))
            log.append(f'{prefix}{day} {KIND[2]}: 推定日を追加')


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
        if 'time' in o:
            row.update(time=o['time'], timeStatus='fixed' if o['time'] else 'undecided')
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
            if not template and prefix in KINDS:
                template = new_row(prefix)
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
    fill_ruled(us, D.date.fromisoformat(json.loads((DATA / 'coverage.json').read_text(encoding='utf-8'))['end']))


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
                   ('us', 'us-eci-', '米国の主要指標の一覧（ホワイトハウス OMB の PDF。雇用コスト・輸入物価・労働生産性・消費者信用）',
                    'https://www.whitehouse.gov/omb/'),
                   ('us', 'us-jolts-', 'BLS 求人労働異動調査（JOLTS）', 'https://www.bls.gov/schedule/news_release/jolts.htm'),
                   ('us', 'us-umich-', 'ミシガン大学消費者態度指数', 'https://data.sca.isr.umich.edu/survey-info.php'),
                   ('us', 'us-existinghome-', 'NAR 中古住宅販売件数', 'https://www.nar.realtor/press-releases/nar-statistical-news-release-schedule'),
                   ('eu', 'eu-flashconf-', '欧州委員会 消費者信頼感', 'https://economy-finance.ec.europa.eu/economic-forecast-and-surveys/business-and-consumer-surveys_en'),
                   ('de', 'de-ifo-', 'ifo 景況感指数', 'https://www.ifo.de/en/survey/ifo-business-climate-index'),
                   ('de', 'de-zew-', 'ZEW 景気期待指数', 'https://www.zew.de/en/'),
                   ('au', 'au-rba-', '豪準備銀行', 'https://www.rba.gov.au/schedules-events/board-meeting-schedules.html'),
                   ('nz', 'nz-ocr-', 'ニュージーランド準備銀行', 'https://www.rbnz.govt.nz/news-and-events/how-we-release-information'),
                   ('cn', 'cn-', '中国国家統計局', 'https://www.stats.gov.cn/english/PressRelease/ReleaseCalendar/')]
        for table, prefix, name, url in by_hand:
            if not any(r['id'].startswith(prefix) and r['date'] > f'{TODAY.year + 1}-01-31' for r in tables[table]):
                review.append(f'{name}の{TODAY.year + 1}年の日程が入っていません。自動では読めないため、CSV に足してください。 {url}')


# ---------------------------------------------------------------- 発表結果

BLS_API = 'https://api.bls.gov/publicAPI/v1/timeseries/data/'
DASHBOARD = 'https://dashboard.e-stat.go.jp/api/1.0/Json/getData?Lang=JP'
BEA_PAGES = {'gdp': 'https://www.bea.gov/data/gdp/gross-domestic-product',
             'pce': 'https://www.bea.gov/data/personal-consumption-expenditures-price-index',
             'core': 'https://www.bea.gov/data/personal-consumption-expenditures-price-index-excluding-food-and-energy'}
BEA_API = 'https://apps.bea.gov/api/data'
# 過去の値を読む表と系列。GDP は前期比年率、PCE は物価指数なので前年同月比に直す。
BEA_TABLES = {'gdp': ('T10101', 'Q', {'A191RL': 'gdp'}), 'pce': ('T20804', 'M', {'DPCERG': 'pce', 'DPCCRG': 'core'})}
BLS_NAME, DASH_NAME = '米国労働統計局（BLS）', '統計ダッシュボード（総務省）'
KEEP, KEEP_QUARTERS = 37, 21   # 残す回数。月ごとは3年、四半期は5年と、比べるための1回
PCT, PEOPLE = '%', '万人'


def shift(period, back):
    """'2026-11' や '2026-Q3' を back 回ぶん前に戻す。"""
    year, rest = period.split('-')
    size = 4 if rest[0] == 'Q' else 12
    n = int(year) * size + int(rest.lstrip('Q')) - 1 - back
    return f'{n // size}-Q{n % size + 1}' if size == 4 else f'{n // size}-{n % size + 1:02d}'


def parse_bea_api(text, names):
    """BEA の API の表から、必要な系列だけを {名前: {期間: 値}} で返す。"""
    answer = json.loads(text).get('BEAAPI') or {}
    results = answer.get('Results')
    results = results if isinstance(results, dict) else {}
    error = answer.get('Error') or results.get('Error')
    if error:
        raise SourceError(f'API の返事: {error.get("APIErrorDescription") if isinstance(error, dict) else "エラー"}')
    out = {}
    for row in results.get('Data') or []:
        found = re.fullmatch(r'(\d{4})(?:Q([1-4])|M(\d{1,2}))', row['TimePeriod'])
        value = number(row['DataValue'])
        if row['SeriesCode'] in names and found and value is not None:
            period = f'{found[1]}-Q{found[2]}' if found[2] else f'{found[1]}-{int(found[3]):02d}'
            out.setdefault(names[row['SeriesCode']], {})[period] = value
    if set(out) != set(names.values()):
        raise SourceError('表に必要な系列が見つかりません')
    return out


def read_bea_history(kind, key):
    """GDP と PCE価格指数の過去の値。キーは URL に入れる決まりなので、失敗の知らせに混ぜない。"""
    table, frequency, names = BEA_TABLES[kind]
    query = urllib.parse.urlencode({'UserID': key, 'method': 'GetData', 'DataSetName': 'NIPA', 'TableName': table, 'Frequency': frequency,
                                    'Year': ','.join(str(TODAY.year - n) for n in range(5, -1, -1)), 'ResultFormat': 'JSON'})
    try:
        rows = parse_bea_api(fetch(f'{BEA_API}?{query}'), names)
    except (SourceError, OSError, ValueError, KeyError, TypeError) as error:
        raise SourceError(str(error).replace(key, '***').replace(urllib.parse.quote_plus(key), '***')) from None
    return rows if kind == 'gdp' else {name: percent_changes(index, 12) for name, index in rows.items()}


def month_series(raw, how, digits, scale='1'):
    """指数や実数から、発表で使われる形の数値を作る。比べる回が欠けていれば、その回は作らない。"""
    out, places = {}, decimal.Decimal(1).scaleb(-digits)
    for period, value in raw.items():
        back = {'yoy': 4 if 'Q' in period else 12, 'mom': 1, 'diff': 1}.get(how)
        if how == 'ahead':   # 3か月平均の真ん中の月を、最後の月に直す
            period, result = shift(period, -1), value
        elif back is None:
            result = value
        else:
            base = raw.get(shift(period, back))
            if base is None or (how != 'diff' and base == 0):
                continue
            result = value - base if how == 'diff' else (value / base - 1) * 100
        result = (result * decimal.Decimal(scale)).quantize(places, decimal.ROUND_HALF_UP)
        out[period] = str(abs(result) if result == 0 else result)
    return out


def number(text):
    try:
        return decimal.Decimal(str(text).replace(',', ''))
    except decimal.InvalidOperation:
        return None


def parse_bls(text):
    """{系列: {期間: 値}}。値のない月（'-'）は飛ばす。"""
    data = json.loads(text)
    if data.get('status') != 'REQUEST_SUCCEEDED':
        raise SourceError('BLS: ' + ' '.join(data.get('message', []))[:200])
    out = {}
    for series in data['Results']['series']:
        rows = {}
        for x in series['data']:
            value, kind = number(x['value']), x['period']
            if value is None or not re.fullmatch(r'M(0[1-9]|1[0-2])|Q0[1-4]', kind):
                continue
            rows[f"{x['year']}-Q{int(kind[1:])}" if kind[0] == 'Q' else f"{x['year']}-{kind[1:]}"] = value
        out[series['seriesID']] = rows
    return out


def parse_dashboard(text):
    """{(系列, 季節調整の区分): {期間: 値}}"""
    data = json.loads(text)['GET_STATS']
    out = {}
    for item in data.get('STATISTICAL_DATA', {}).get('DATA_INF', {}).get('DATA_OBJ', []):
        v = item['VALUE']
        value, when = number(v.get('$')), v['@time']
        if value is None or v['@cycle'] not in '12' or v['@regionCode'] not in ('00000', '13100'):
            continue
        area = '' if v['@regionCode'] == '00000' else '@' + v['@regionCode']
        period = f'{when[:4]}-Q{when[4]}' if v['@cycle'] == '2' else f'{when[:4]}-{when[4:6]}'
        out.setdefault((v['@indicator'] + ('q' if v['@cycle'] == '2' else '') + area, v['@isSeasonal']), {})[period] = value
    return out


def parse_bea_gdp(text):
    """ページの上に出る「Q3 2026 (3rd) +4.3%」。"""
    text = text.replace('−', '-').replace('–', '-').replace('|', ' ').replace('  ', ' ')
    rows = re.findall(r'\bQ([1-4]) (20\d\d)(?: \([^)]*\))? ([+-]?\d+\.\d)%', text)
    return {f'{y}-Q{q}': decimal.Decimal(v) for q, y, v in reversed(rows)}


def parse_bea_prices(text):
    """「Change From Month One Year Ago」の表。"""
    text = text.replace('−', '-').replace('–', '-').replace('|', ' ').replace('  ', ' ')
    _, found, table = text.partition('Change From Month One Year Ago')
    rows = re.findall(r'(' + '|'.join(MONTHS) + r') (20\d\d) ([+-]?\d+\.\d)%', table[:400]) if found else []
    return {f'{y}-{MONTHS[m]:02d}': decimal.Decimal(v) for m, y, v in rows}


CENSUS_RSS = 'https://www.census.gov/economic-indicators/indicator.xml'
G17 = 'https://www.federalreserve.gov/releases/g17/current/default.htm'
G17_FILES = 'https://www.federalreserve.gov/releases/g17/ipdisk/'
G19_HISTORY = 'https://www.federalreserve.gov/releases/g19/HIST/cc_hist_sa_levels.html'
G19 = 'https://www.federalreserve.gov/releases/g19/current/default.htm'
EURO_API = 'https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/'
ONS_SERIES = 'https://www.ons.gov.uk/'
STATCAN_API = 'https://www150.statcan.gc.ca/t1/wds/rest/getDataFromVectorsAndLatestNPeriods'
CUSTOMS = 'https://www.customs.go.jp/toukei/suii/html/data/d41ma.csv'
FED_STATEMENT = 'https://www.federalreserve.gov/newsevents/pressreleases/monetary{:%Y%m%d}a.htm'
ECB_LIST = 'https://www.ecb.europa.eu/press/govcdec/mopo/{}/html/index_include.en.html'
BANK_RATE = 'https://www.bankofengland.co.uk/boeapps/database/Bank-Rate.asp'
BOJ_TOP = 'https://www.boj.or.jp/'


def month_of(name, year):
    return f'{int(year)}-{MONTHS[name]:02d}'


def parse_census_rss(text):
    """国勢調査局の指標の RSS。{(種類, 'pct' か 'level'): {期間: 値}}。前月比は末尾の一覧、件数と収支は本文から読む。"""
    out = {}
    name = '(' + '|'.join(MONTHS) + ')'
    for item in re.findall(r'(?s)<item>(.*?)</item>', text):
        key = re.search(r'<guid[^>]*>([^<]+)</guid>', item)
        body = re.search(r'(?s)<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>', item)
        if not key or not body:
            continue
        lines = re.sub(r'\s+', ' ', plain(html.unescape(body[1])))
        listed = re.findall(name + r' (20\d\d)(?: \(r\))?: ([+-]?\d+\.\d)[*°]* % Change', lines)
        if not listed:
            continue
        out[key[1], 'pct'] = {month_of(m, y): decimal.Decimal(v) for m, y, v in listed}
        years = {m: y for m, y, _ in listed}
        level = {}
        # 「annual rate of 1,191,000」「revised October 2026 estimate of 1,282,000」
        for m, y, v in re.findall(r'in ' + name + r' (20\d\d) were at a seasonally adjusted annual rate of ([\d,]{5,})', lines)[:1] \
                + re.findall(r'revised ' + name + r' (20\d\d) (?:estimate|rate) of ([\d,]{5,})', lines)[:1]:
            level[month_of(m, y)] = number(v)
        # 「deficit ... to $120.3 billion in October from $104.5 billion in September」
        if 'deficit' in lines:
            for v, m in re.findall(r'\$([\d,.]+) billion in ' + name, lines)[:2]:
                if m in years:
                    level[month_of(m, years[m])] = -number(v)
        if level:
            out[key[1], 'level'] = level
    return out


def parse_g17_results(text):
    """要約表の「Total index」（前月比と前年同月比）と「Total industry」（設備稼働率）。"""
    head = re.search(r"to\|[A-Z][a-z]+\.?\|'(\d\d)\|(.{40,400}?)\|Total index\|([^A-Z]+)\|Previous", text)
    rate = re.search(r'\|Total industry\|([^A-Z]+)\|Previous', text)
    if not head or not rate:
        raise SourceError('G.17 の表の形が変わっています')
    short = {m[:3]: n for m, n in MONTHS.items()}
    months = [short[m[:3]] for m in re.findall(r'\b([A-Z][a-z]{2,8})\b', head[2]) if m[:3] in short]
    values, use = [[number(x) for x in row.split('|')] for row in (head[3], rate[1])]
    if len(months) != 12 or months[:6] != months[6:] or len(values) != 13 or len(use) != 13:
        raise SourceError('G.17 の表の形が変わっています')
    last = f'20{head[1]}-{months[-1]:02d}'
    periods = [shift(last, 5 - i) for i in range(6)]
    return {'ip': dict(zip(periods, values[6:12])), 'yoy': {last: values[12]}, 'use': dict(zip(periods, use[6:12]))}


def parse_index_file(text):
    """G.17 の履歴ファイルの「Total index」。{期間: 値}"""
    out = {}
    for year, values in re.findall(r'"B50001"\s+(20\d\d)((?:[ \t]+[\d.]+)+)', text):
        out |= {f'{year}-{i + 1:02d}': number(v) for i, v in enumerate(values.split())}
    if len(out) < 60:
        raise SourceError('G.17 の履歴の形が変わっています')
    return out


def percent_changes(raw, back=1):
    return {k: (v / raw[shift(k, back)] - 1) * 100 for k, v in raw.items() if raw.get(shift(k, back))}


def parse_g19_history(text):
    """残高の履歴から、前月比年率を計算する。"""
    short = {m[:3]: n for m, n in MONTHS.items()}
    rows = {f'{y}-{short[m]:02d}': number(v) for m, y, v in re.findall(r'\|([A-Z][a-z]{2}) (20\d\d)\|([\d,.]+)\|', text)}
    if len(rows) < 60:
        raise SourceError('G.19 の履歴の形が変わっています')
    return {'credit': {k: v * 12 for k, v in percent_changes(rows).items()}}


# 国勢調査局の全期間のファイル。RSS の種類: (ファイル, 項目, 数値の種類, 実数なら RSS と同じ単位にする倍率)
CENSUS_FILE = 'https://www.census.gov/econ_getzippedfile/?programCode='
CENSUS_HISTORY = {
    'retail_sales': ('MARTS', '44X72', 'MPCSM', None), 'housing_starts': ('RESCONST', 'ASTARTS', 'TOTAL', '1000'),
    'home_sales': ('RESSALES', 'ASOLD', 'TOTAL', '1000'), 'durable_goods': ('M3ADV', 'MDM', 'MPCNO', None),
    'mfg_orders': ('M3', 'MTM', 'MPCNO', None), 'construction_value': ('VIP', 'XXXX', 'MPCT', None),
    'wholesale': ('MWTS', '42', 'MPCIM', None), 'business_sales': ('MTIS', 'TOTBUS', 'MPCIM', None),
    'intl_trade': ('FTD', 'BOPGS', 'BAL', '0.001'), 'adv_intl_trade': ('FTDADV', 'CBG', 'BAL', '0.001'),
    'adv_mrts': ('MRTSADV', '44000', 'MPCIM', None), 'adv_mwts': ('MWTSADV', '42', 'MPCIM', None)}


def parse_census_file(text, category, kind):
    """全国の、季節調整済みの値。見出しの行で始まる表がいくつも続く形。"""
    months, codes, out, head = {}, {}, {}, None
    short = {m[:3]: n for m, n in MONTHS.items()}
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 2:
            head = None
        elif head is None:
            head = row
        else:
            x = dict(zip(head, row))
            for name in ('cat', 'dt', 'geo'):
                if name + '_code' in x:
                    codes[name, x[name + '_idx']] = x[name + '_code']
            if 'per_name' in x:
                months[x['per_idx']] = f"{x['per_name'][4:]}-{short[x['per_name'][:3]]:02d}"
            elif 'val' in x and x['is_adj'] == '1' and codes.get(('cat', x['cat_idx'])) == category \
                    and codes.get(('dt', x['dt_idx'])) == kind and codes.get(('geo', x['geo_idx'])) == 'US' and number(x['val']) is not None:
                out[months[x['per_idx']]] = number(x['val'])
    if len(out) < 24:
        raise SourceError('国勢調査局のファイルの形が変わっています')
    return out


def read_census_file(guid):
    program, category, kind, scale = CENSUS_HISTORY[guid]
    with zipfile.ZipFile(io.BytesIO(fetch(CENSUS_FILE + program, binary=True))) as archive:
        name = next(n for n in archive.namelist() if n.endswith('.csv'))
        rows = parse_census_file(archive.read(name).decode('utf-8', 'replace'), category, kind)
    if scale is None:
        return {(guid, 'pct'): rows}
    return {(guid, 'level'): {k: v * decimal.Decimal(scale) for k, v in rows.items()}, (guid, 'pct'): percent_changes(rows)}


def parse_g19(text):
    """消費者信用残高の、前月比年率（表のいちばん右の月）。"""
    when = re.search(r'Release Date\|[^A-Z]*[A-Z][a-z]+ \d+, 20\d\d\|(' + '|'.join(MONTHS) + r') (20\d\d)\|', text)
    row = re.search(r'Total percent change\|\(annual rate\)\|2\|([^A-Z]+)\|Revolving', text)
    if not when or not row:
        raise SourceError('G.19 の表の形が変わっています')
    return {'credit': {month_of(when[1], when[2]): number(row[1].split('|')[-1])}}


def parse_euro_series(text):
    """Eurostat の API。1 系列だけを頼んでいるので、時間のほかに広がりがあれば読み違いとみなす。"""
    data = json.loads(text)
    if [n for k, n in zip(data['id'], data['size']) if k != 'time' and n != 1]:
        raise SourceError('Eurostat: 系列が1つに決まらない')
    times = data['dimension']['time']['category']['index']
    return {t: number(data['value'][str(i)]) for t, i in times.items() if str(i) in data['value']}


def parse_ons_series(text):
    short = {m[:3].upper(): n for m, n in MONTHS.items()}
    rows = (x['date'].split() + [number(x['value'])] for x in json.loads(text)['months'])
    return {f'{y}-{short[m[:3].upper()]:02d}': v for y, m, v in rows if v is not None}


def parse_statcan_series(text):
    return {x['object']['vectorId']: {p['refPer'][:7]: number(p['value']) for p in x['object']['vectorDataPoint'] if p['value'] is not None}
            for x in json.loads(text) if x['status'] == 'SUCCESS'}


def parse_customs(text):
    """輸出入の総額（千円）。まだ出ていない月は 0 で入っている。"""
    rows = {f'{y}-{m}': (number(a), number(b)) for y, m, a, b in re.findall(r'(20\d\d)/(\d\d),(\d+) *,(\d+)', text) if int(a) and int(b)}
    return {'balance': {k: a - b for k, (a, b) in rows.items()}, 'export': {k: a for k, (a, _) in rows.items()}}


def parse_fed_target(text):
    """声明の「target range for the federal funds rate ... to 4 to 4-1/4 percent」の上限。"""
    text = re.sub('[\u2010-\u2015\u2212]', '-', text)
    size = r'(\d+(?:-\d/\d)?|\d/\d)'
    found = re.search(r'target range for the federal funds rate (?:at|(?:by [^.]{3,40} )?to) ' + size + ' to ' + size + r' percent(?!age)', text)
    if not found:
        raise SourceError('FOMC の声明から金利を読めない')
    whole, _, part = found[2].partition('-')
    if '/' in whole:
        whole, part = '0', whole
    top, _, bottom = part.partition('/')
    return decimal.Decimal(whole) + (decimal.Decimal(top) / decimal.Decimal(bottom) if part else 0)


def parse_ecb_rate(text):
    found = re.search(r'interest rates? on the deposit facility[^%]{0,200}?(?:to|at) (-?\d+\.\d\d)%', text)
    if not found:
        raise SourceError('ECB の発表から金利を読めない')
    return decimal.Decimal(found[1])


def parse_bank_rate(text):
    """変更のあった日と金利。"""
    short = {m[:3]: n for m, n in MONTHS.items()}
    return {D.date(2000 + int(y), short[m], int(d)): decimal.Decimal(v) for d, m, y, v in
            re.findall(r'\|(\d\d) ([A-Z][a-z]{2}) ([0-4]\d)\|(\d+\.\d+)(?=\|)', text)}


def parse_boj_target(text):
    found = re.search(r'無担保コールレート（O/N物）：([\d.]+)％程度', text)
    if not found:
        raise SourceError('日銀のページから誘導目標を読めない')
    return decimal.Decimal(found[1])


# 決定がページに載るまで待つ日数。日銀は、新しい誘導目標が次の営業日から始まる。
SETTLE = {'gb-boe-': 1, 'jp-boj-mpm-': 4}


def ends_at(row):
    """その発表や会合が終わる時刻。"""
    return released_at(row | {'date': row['endDate']}) if row.get('endDate') else released_at(row)


def meets(row, prefix):
    """us-fomc-minutes- のような、頭が同じ別の発表を除く。"""
    return row['id'].startswith(prefix) and row['id'][len(prefix)].isdigit() and row['status'] != 'cancelled'


def read_rates(prefix, tables, stored, now=None):
    """会合の月ごとの政策金利。変更がなかった会合にも値を入れる。すでに値のある会合は読み直さない。"""
    now = now or NOW
    have = next((m['values'] for m in stored.get(prefix, {}).get('measures', [])), {})
    done = sorted((ends_at(r), r['date'][:7]) for r in tables[prefix[:2]] if meets(r, prefix)
                  and ends_at(r) + D.timedelta(days=SETTLE.get(prefix, 0)) <= now)
    missing = [(at.date(), month) for at, month in done if month not in have][-10:]
    out = {k: decimal.Decimal(v) for k, v in have.items()}
    if prefix == 'jp-boj-mpm-':
        # 今の値しか載らないので、直近の会合だけに入れる。次の会合が済んだ直後は、どちらの値か決められないので読まない。
        unsettled = any(meets(r, prefix) and ends_at(r) - D.timedelta(days=1) <= now < ends_at(r) + D.timedelta(days=SETTLE[prefix])
                        for r in tables['jp'])
        missing = [] if unsettled else [x for x in missing if x[1] == done[-1][1]]
    if not missing:
        return out
    if prefix == 'us-fomc-':
        for day, month in missing:
            out[month] = parse_fed_target(squash(fetch(FED_STATEMENT.format(day))).replace('|', ' '))
    elif prefix == 'eu-ecb-':
        links = {}
        for year in sorted({day.year for day, _ in missing}):
            for path, day in re.findall(r'href="(/press/pr/date/[^"]*/ecb\.mp(\d{6})~[^"]*\.en\.html)"', fetch(ECB_LIST.format(year))):
                links[day] = 'https://www.ecb.europa.eu' + path
        for day, month in missing:
            if f'{day:%y%m%d}' in links:
                out[month] = parse_ecb_rate(squash(fetch(links[f'{day:%y%m%d}'])).replace('|', ' '))
    elif prefix == 'gb-boe-':
        changes = parse_bank_rate(squash(fetch(BANK_RATE)))
        for day, month in missing:
            out[month] = changes[max(d for d in changes if d <= day)]
    elif prefix == 'jp-boj-mpm-':
        out[missing[-1][1]] = parse_boj_target(squash(fetch(BOJ_TOP)))
    return out


# 指標: (id の頭, 出典の種類, 戻る日数, [(名前, 単位, 小数, 符号を付けるか, 系列, 計算, 倍率)])
# 発表日から「戻る日数」だけ戻った日を含む月（四半期の指標は四半期）の結果とみなす。月で数えると、月末と月初の間で発表がずれたときに誤る。
SA, NSA = '2', '1'
# Eurostat の「ユーロ圏」。加盟国が増えて番号が変わると、確認の一覧で知らせが出る。
EA = 'EA21'
RESULTS = [
    ('us-cpi-', 'bls', 25, [('前年同月比', PCT, 1, 1, 'CUUR0000SA0', 'yoy', '1'), ('前月比', PCT, 1, 1, 'CUSR0000SA0', 'mom', '1'),
                           ('コア 前年同月比', PCT, 1, 1, 'CUUR0000SA0L1E', 'yoy', '1'), ('コア 前月比', PCT, 1, 1, 'CUSR0000SA0L1E', 'mom', '1')]),
    ('us-employment-', 'bls', 15, [('非農業部門の雇用者数（前月差）', PEOPLE, 1, 1, 'CES0000000001', 'diff', '0.1'),
                                  ('失業率', PCT, 1, 0, 'LNS14000000', '', '1'),
                                  ('平均時給 前年同月比', PCT, 1, 1, 'CES0500000003', 'yoy', '1'),
                                  ('平均時給 前月比', PCT, 1, 1, 'CES0500000003', 'mom', '1')]),
    ('us-ppi-', 'bls', 25, [('前年同月比', PCT, 1, 1, 'WPUFD4', 'yoy', '1'), ('前月比', PCT, 1, 1, 'WPSFD4', 'mom', '1')]),
    ('us-jolts-', 'bls', 50, [('求人件数', '万件', 1, 0, 'JTS000000000000000JOL', '', '0.1')]),
    ('us-eci-', 'bls', 60, [('前期比', PCT, 1, 1, 'CIS1010000000000Q', '', '1'), ('前年同期比', PCT, 1, 1, 'CIU1010000000000A', '', '1')]),
    ('us-importprice-', 'bls', 25, [('輸入物価 前月比', PCT, 1, 1, 'EIUIR', 'mom', '1'), ('輸入物価 前年同月比', PCT, 1, 1, 'EIUIR', 'yoy', '1'),
                                   ('輸出物価 前月比', PCT, 1, 1, 'EIUIQ', 'mom', '1')]),
    ('us-productivity-', 'bls', 80, [('労働生産性 前期比年率', PCT, 1, 1, 'PRS85006092', '', '1'),
                                    ('単位労働コスト 前期比年率', PCT, 1, 1, 'PRS85006112', '', '1')]),
    ('us-gdp-', 'gdp', 60, [('実質GDP 前期比年率', PCT, 1, 1, 'gdp', '', '1')]),
    ('us-pce-', 'pce', 40, [('PCE価格指数 前年同月比', PCT, 1, 1, 'pce', '', '1'), ('コアPCE 前年同月比', PCT, 1, 1, 'core', '', '1')]),
    ('jp-cpi-', 'dash', 35, [('総合 前年同月比', PCT, 1, 1, ('0703010601010030000', NSA), '', '1'),
                            ('生鮮食品を除く 前年同月比', PCT, 1, 1, ('0703010601010030010', NSA), '', '1'),
                            ('生鮮・エネルギーを除く 前年同月比', PCT, 1, 1, ('0703010601010030040', NSA), '', '1')]),
    ('jp-unemployment-', 'dash', 35, [('完全失業率', PCT, 1, 0, ('0301010000020020010', SA), '', '1')]),
    ('jp-jobratio-', 'dash', 35, [('有効求人倍率', '倍', 2, 0, ('0301020001000010010', SA), '', '1')]),
    ('jp-ip-', 'dash', 35, [('生産 前月比', PCT, 1, 1, ('0502070301000090010', SA), 'mom', '1'),
                           ('生産 前年同月比', PCT, 1, 1, ('0502070301000090010', NSA), 'yoy', '1')]),
    ('jp-retail-', 'dash', 35, [('小売業販売額 前年同月比', PCT, 1, 1, ('0601010201010010000', NSA), 'yoy', '1')]),
    ('jp-wages-', 'dash', 50, [('名目賃金 前年同月比', PCT, 1, 1, ('0302030202010030010', NSA), '', '1'),
                              ('実質賃金 前年同月比', PCT, 1, 1, ('0302030201010030010', NSA), '', '1')]),
    ('jp-machinery-', 'dash', 60, [('船舶・電力を除く民需 前月比', PCT, 1, 1, ('0701030000000010010', SA), 'mom', '1'),
                                  ('同 前年同月比', PCT, 1, 1, ('0701030000000030010', NSA), '', '1')]),
    ('jp-coincident-', 'dash', 50, [('一致指数', '', 1, 0, ('0706010500000090010', NSA), '', '1'),
                                   ('先行指数', '', 1, 0, ('0706010500000090020', NSA), '', '1')]),
    ('jp-cgpi-', 'dash', 25, [('国内企業物価 前年同月比', PCT, 1, 1, ('0703040400000030010', NSA), '', '1'),
                             ('国内企業物価 前月比', PCT, 1, 1, ('0703040400000040010', NSA), '', '1')]),
    ('jp-gdp-', 'dash', 60, [('実質GDP 前期比', PCT, 1, 1, ('0705020501000040000q', SA), '', '1'),
                            ('実質GDP 前期比年率', PCT, 1, 1, ('0705020501000060000q', SA), '', '1')]),
    # 米国勢調査局と FRB
    ('us-retail-', 'census', 25, [('小売売上高 前月比', PCT, 1, 1, ('retail_sales', 'pct'), '', '1')]),
    ('us-housing-', 'census', 25, [('住宅着工件数（年率）', '万戸', 1, 0, ('housing_starts', 'level'), '', '0.0001'),
                                  ('着工件数 前月比', PCT, 1, 1, ('housing_starts', 'pct'), '', '1')]),
    ('us-newhome-', 'census', 35, [('新築住宅の販売件数（年率）', '万戸', 1, 0, ('home_sales', 'level'), '', '0.0001'),
                                  ('販売件数 前月比', PCT, 1, 1, ('home_sales', 'pct'), '', '1')]),
    ('us-durable-', 'census', 35, [('耐久財受注 前月比', PCT, 1, 1, ('durable_goods', 'pct'), '', '1')]),
    ('us-factory-', 'census', 45, [('製造業新規受注 前月比', PCT, 1, 1, ('mfg_orders', 'pct'), '', '1')]),
    ('us-construction-', 'census', 45, [('建設支出 前月比', PCT, 1, 1, ('construction_value', 'pct'), '', '1')]),
    ('us-wholesale-', 'census', 45, [('卸売在庫 前月比', PCT, 1, 1, ('wholesale', 'pct'), '', '1')]),
    ('us-businv-', 'census', 55, [('企業在庫 前月比', PCT, 1, 1, ('business_sales', 'pct'), '', '1')]),
    ('us-trade-', 'census', 45, [('貿易収支（財・サービス）', '億ドル', 0, 1, ('intl_trade', 'level'), '', '10')]),
    ('us-advance-', 'census', 35, [('財の貿易収支', '億ドル', 0, 1, ('adv_intl_trade', 'level'), '', '10'),
                                  ('小売在庫 前月比', PCT, 1, 1, ('adv_mrts', 'pct'), '', '1'),
                                  ('卸売在庫 前月比', PCT, 1, 1, ('adv_mwts', 'pct'), '', '1')]),
    ('us-ip-', 'g17', 25, [('鉱工業生産 前月比', PCT, 1, 1, 'ip', '', '1'), ('鉱工業生産 前年同月比', PCT, 1, 1, 'yoy', '', '1'),
                          ('設備稼働率', PCT, 1, 0, 'use', '', '1')]),
    ('us-credit-', 'g19', 45, [('消費者信用残高 前月比年率', PCT, 1, 1, 'credit', '', '1')]),
    # 日本
    ('jp-tokyo-cpi-', 'dash', 10, [('生鮮食品を除く 前年同月比', PCT, 1, 1, ('0703010601010030010@13100', NSA), '', '1'),
                                  ('総合 前年同月比', PCT, 1, 1, ('0703010601010030000@13100', NSA), '', '1'),
                                  ('生鮮・エネルギーを除く 前年同月比', PCT, 1, 1, ('0703010601010030040@13100', NSA), '', '1')]),
    ('jp-household-', 'dash', 50, [('実質消費支出 前年同月比', PCT, 1, 1, ('0704010101000230000', NSA), '', '1'),
                                  ('実質消費支出 前月比', PCT, 1, 1, ('0704010101000240000', SA), '', '1')]),
    ('jp-bop-', 'dash', 55, [('経常収支', '兆円', 2, 1, ('1601010100000010000', NSA), '', '0.0001'),
                            ('経常収支（季節調整済み）', '兆円', 2, 1, ('1601010100000010000', SA), '', '0.0001')]),
    ('jp-money-', 'dash', 25, [('M2 前年同月比', PCT, 1, 1, ('0702010200000030010', NSA), '', '1')]),
    ('jp-ipfinal-', 'dash', 55, [('生産 前月比', PCT, 1, 1, ('0502070301000090010', SA), 'mom', '1'),
                                ('生産 前年同月比', PCT, 1, 1, ('0502070301000090010', NSA), 'yoy', '1')]),
    ('jp-wagesfinal-', 'dash', 68, [('名目賃金 前年同月比', PCT, 1, 1, ('0302030202010030010', NSA), '', '1'),
                                   ('実質賃金 前年同月比', PCT, 1, 1, ('0302030201010030010', NSA), '', '1')]),
    ('jp-trade-', 'customs', 25, [('貿易収支', '兆円', 2, 1, 'balance', '', '0.000000001'), ('輸出額 前年同月比', PCT, 1, 1, 'export', 'yoy', '1')]),
    # ユーロ圏とドイツ
    *[(prefix, 'euro', lag, [('HICP 前年同月比', PCT, 1, 1, f'prc_hicp_minr?geo={geo}&unit=RCH_A&coicop18=TOTAL', '', '1'),
                            ('エネルギー・食品などを除く 前年同月比', PCT, 1, 1, f'prc_hicp_minr?geo={geo}&unit=RCH_A&coicop18=TOT_X_NRG_FOOD', '', '1')][:n])
      for prefix, lag, geo, n in (('eu-hicp-flash-', 15, 'EA', 2), ('eu-hicp-final-', 25, 'EA', 2), ('de-cpi-', 15, 'DE', 1), ('de-cpifinal-', 25, 'DE', 1))],
    *[(prefix, 'euro', 60, [('実質GDP 前期比', PCT, 1, 1, f'namq_10_gdp?geo={geo}&unit=CLV_PCH_PRE&s_adj=SCA&na_item=B1GQ', '', '1'),
                           ('実質GDP 前年同期比', PCT, 1, 1, f'namq_10_gdp?geo={geo}&unit=CLV_PCH_SM&s_adj=SCA&na_item=B1GQ', '', '1')])
      for prefix, geo in (('eu-gdp-flash-', EA), ('eu-gdpemp-', EA), ('de-gdp-', 'DE'))],
    ('eu-unemployment-', 'euro', 45, [('失業率', PCT, 1, 0, f'une_rt_m?geo={EA}&s_adj=SA&age=TOTAL&sex=T&unit=PC_ACT', '', '1')]),
    ('eu-retail-', 'euro', 45, [('小売売上高 前月比', PCT, 1, 1, f'sts_trtu_m?geo={EA}&indic_bt=VOL_SLS&nace_r2=G47&s_adj=SCA&unit=PCH_PRE', '', '1')]),
    ('eu-ip-', 'euro', 55, [('鉱工業生産 前月比', PCT, 1, 1, f'sts_inpr_m?geo={EA}&nace_r2=B-D&s_adj=SCA&unit=PCH_PRE', '', '1')]),
    ('eu-ppi-', 'euro', 45, [('生産者物価 前月比', PCT, 1, 1, f'sts_inppd_m?geo={EA}&nace_r2=B-E36&s_adj=NSA&unit=PCH_PRE', '', '1'),
                            ('生産者物価 前年同月比', PCT, 1, 1, f'sts_inppd_m?geo={EA}&nace_r2=B-E36&s_adj=NSA&unit=PCH_SM', '', '1')]),
    ('eu-trade-', 'euro', 55, [('財の貿易収支', '億ユーロ', 0, 1,
                               f'ext_st_easitc?partner=EXT_{EA}&sitc06=TOTAL&stk_flow=BAL_RT&indic_et=TRD_VAL', '', '0.01')]),
    ('eu-labourcost-', 'euro', 85, [('労働コスト 前年同期比', PCT, 1, 1, f'lc_lci_r2_q?geo={EA}&unit=PCH_SM&s_adj=CA&lcstruct=D1_D4_MD5&nace_r2=B-S', '', '1')]),
    ('eu-esi-', 'euro', 10, [('景況感指数', '', 1, 0, f'ei_bssi_m_r2?geo={EA}&indic=BS-ESI-I&s_adj=SA', '', '1')]),
    # 英国とカナダ
    ('gb-cpi-', 'ons', 25, [('CPI 前年同月比', PCT, 1, 1, 'economy/inflationandpriceindices/timeseries/d7g7/mm23', '', '1'),
                           ('コア 前年同月比', PCT, 1, 1, 'economy/inflationandpriceindices/timeseries/dko8/mm23', '', '1')]),
    ('gb-gdp-', 'ons', 55, [('月次GDP 前月比', PCT, 1, 1, 'economy/grossdomesticproductgdp/timeseries/ecyx/mgdp', '', '1')]),
    # 失業率は3か月の真ん中の月、賃金は最後の月で表されているので、最後の月にそろえる。
    ('gb-labour-', 'ons', 60, [('失業率（3か月平均）', PCT, 1, 0, 'employmentandlabourmarket/peoplenotinwork/unemployment/timeseries/mgsx/lms', 'ahead', '1'),
                              ('賃金・賞与除く 前年同期比', PCT, 1, 1, 'employmentandlabourmarket/peopleinwork/earningsandworkinghours/timeseries/kai9/lms', '', '1')]),
    ('gb-retail-', 'ons', 25, [('小売売上高 前月比', PCT, 1, 1, 'businessindustryandtrade/retailindustry/timeseries/j5ec/drsi', '', '1'),
                              ('小売売上高 前年同月比', PCT, 1, 1, 'businessindustryandtrade/retailindustry/timeseries/j5eb/drsi', '', '1')]),
    ('gb-psf-', 'ons', 25, [('財政収支', '億ポンド', 0, 1, 'economy/governmentpublicsectorandtaxes/publicsectorfinance/timeseries/j5ii/pusf', '', '0.01')]),
    ('ca-lfs-', 'statcan', 15, [('雇用者数（前月差）', PEOPLE, 1, 1, 2062811, 'diff', '0.1'), ('失業率', PCT, 1, 0, 2062815, '', '1')]),
    # 政策金利。期間は会合の月。
    ('us-fomc-', 'fomc', 0, [('政策金利（誘導目標の上限）', PCT, 2, 0, 'rate', '', '1')]),
    ('eu-ecb-', 'ecb', 0, [('政策金利（預金ファシリティ）', PCT, 2, 0, 'rate', '', '1')]),
    ('gb-boe-', 'boe', 0, [('政策金利（バンクレート）', PCT, 2, 0, 'rate', '', '1')]),
    ('jp-boj-mpm-', 'boj', 0, [('政策金利（翌日物の誘導目標）', PCT, 2, 0, 'rate', '', '1')]),
]
RATES = {'fomc', 'ecb', 'boe', 'boj'}
RESULT_SOURCE = {'bls': (BLS_NAME, 'https://www.bls.gov/data/'), 'dash': (DASH_NAME, 'https://dashboard.e-stat.go.jp/'),
                 'census': ('米国勢調査局', 'https://www.census.gov/economic-indicators/'), 'g17': ('FRB G.17', G17), 'g19': ('FRB G.19', G19),
                 'customs': ('財務省貿易統計', 'https://www.customs.go.jp/toukei/info/index.htm'),
                 'euro': ('Eurostat', 'https://ec.europa.eu/eurostat/data/database'), 'ons': ('英国国家統計局（ONS）', ONS_SERIES),
                 'statcan': ('カナダ統計局', 'https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1410028701'),
                 'fomc': ('FRB', 'https://www.federalreserve.gov/monetarypolicy/openmarket.htm'),
                 'ecb': ('ECB', 'https://www.ecb.europa.eu/stats/policy_and_exchange_rates/key_ecb_interest_rates/html/index.en.html'),
                 'boe': ('イングランド銀行', BANK_RATE), 'boj': ('日本銀行', BOJ_TOP),
                 'gdp': ('米国商務省経済分析局（BEA）', BEA_PAGES['gdp']), 'pce': ('米国商務省経済分析局（BEA）', BEA_PAGES['pce'])}
QUARTERLY = {'us-gdp-', 'jp-gdp-', 'us-eci-', 'us-productivity-', 'eu-gdp-flash-', 'eu-gdpemp-', 'eu-labourcost-', 'de-gdp-'}
# 2025年秋の政府閉鎖で米国の発表月がずれていたため、対応づけるのはこの日以降の発表だけにする。
RESULTS_FROM = '2026-07-01'


def period_of(row, prefix, lag):
    """その発表が、どの期間の結果か。題名に期間があれば、それを使う。"""
    named = re.search(r'(20\d\d)年(\d+)〜\d+月期', row['title'])
    if named:
        return f'{named[1]}-Q{(int(named[2]) + 2) // 3}'
    month = (D.date.fromisoformat(row['date']) - D.timedelta(days=lag)).strftime('%Y-%m')
    return f'{month[:4]}-Q{(int(month[5:]) + 2) // 3}' if prefix in QUARTERLY else month


def released_at(row):
    h, m = map(int, (row['time'] or '23:59').split(':'))
    return D.datetime.combine(D.date.fromisoformat(row['date']), D.time(h, m), ZoneInfo(row['timeZone']))


def result_rows(tables, prefix):
    # ドイツの1月中旬の GDP は前年1年分の発表で、四半期の値は月末に出る。
    return [r for r in tables.get(prefix[:2], []) if meets(r, prefix) and r['date'] >= RESULTS_FROM
            and not (prefix == 'de-gdp-' and r['date'][5:7] == '01' and r['date'][8:] < '20')]


def due_results(tables, stored, now=None):
    """発表が済んだのに、結果がまだない指標。発表から10日を過ぎたら、ふだんの週1回の確認に任せる。"""
    now, out = now or NOW, []
    for prefix, _, lag, measures in RESULTS:
        have = stored.get(prefix, {}).get('measures', [])
        for r in result_rows(tables, prefix):
            out_at = ends_at(r) + D.timedelta(days=SETTLE.get(prefix, 0))
            # 改定値は同じ期間の数値が変わるので、発表のあとに一度も読んでいなければ読む。
            fresh = stored.get(prefix, {}).get('checkedAt', '') >= out_at.astimezone(D.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            if D.timedelta(0) <= now - out_at <= D.timedelta(days=10) and not (
                    fresh and len(have) == len(measures) and all(period_of(r, prefix, lag) in m['values'] for m in have)):
                out.append(prefix)
                break
    return out


def release_times(tables, today=None):
    """結果を読む指標の、発表の時刻（UTC）。発表の直後に合図を送る側が読む。毎日変わらないよう、今月の1日から先を並べる。"""
    first = (today or TODAY).replace(day=1).isoformat()
    times = {(ends_at(r) + D.timedelta(days=SETTLE.get(prefix, 0))).astimezone(D.timezone.utc)
             for prefix, _, _, _ in RESULTS for r in result_rows(tables, prefix) if r['date'] >= first}
    return [t.strftime('%Y-%m-%dT%H:%M:%SZ') for t in sorted(times)]


def read_results(prefixes, tables, stored, history=False):
    """必要な取得元だけを読む。{出典の種類: {系列: {期間: 値}}}。history なら、最新の回しか載せない取得元の過去の値も読む。"""
    wanted = [x for x in RESULTS if x[0] in prefixes]
    raw = {}

    def attempt(kind, name, read):
        try:
            for series, rows in read().items():
                raw.setdefault(kind, {}).setdefault(series, {}).update(rows)
        except (SourceError, OSError, ValueError, KeyError) as error:
            review.append(f'{name}の結果を読めませんでした: {error}')

    codes = sorted({m[4] for x in wanted if x[1] == 'bls' for m in x[3]})
    if codes:
        # 登録なしの API は、1 回に25系列、1日25回まで。robots.txt は API を対象から外しているが、これは自動利用のための公式の窓口。
        attempt('bls', 'BLS', lambda: parse_bls(fetch(BLS_API, check_robots=False, payload={
            'seriesid': codes, 'startyear': str(TODAY.year - 5), 'endyear': str(TODAY.year)})))
    for _, _, _, measures in (x for x in wanted if x[1] == 'dash'):
        names = ','.join(sorted({m[4][0].partition('@')[0] for m in measures}))
        area = measures[0][4][0].partition('@')[2]
        where = f'RegionCode={area}' if area else 'RegionalRank=2'
        quarterly = names.endswith('q')
        start = f'{TODAY.year - 5}' + ('1Q00' if quarterly else '0100')
        attempt('dash', '統計ダッシュボード',
                lambda: parse_dashboard(fetch(f'{DASHBOARD}&{where}&IndicatorCode={names.replace("q", "")}&TimeFrom={start}')))
    # 過去の値を先に入れ、最新の発表で上書きする。キーがなければ、過去の値は読まない。
    key = os.environ.get('BEA_API_KEY', '').strip()
    for kind in BEA_TABLES:
        if history and key and any(x[1] == kind for x in wanted):
            attempt(kind, 'BEA の過去の値', lambda: read_bea_history(kind, key))
    for kind, page, parse in (('gdp', 'gdp', parse_bea_gdp), ('pce', 'pce', parse_bea_prices), ('pce', 'core', parse_bea_prices)):
        if any(x[1] == kind for x in wanted):
            attempt(kind, 'BEA', lambda: {page: parse(squash(fetch(BEA_PAGES[page])))})
    kinds = {x[1] for x in wanted}
    # 過去の値を先に入れ、最新の発表で上書きする。
    if history and 'census' in kinds:
        for guid in sorted({m[4][0] for x in wanted if x[1] == 'census' for m in x[3]}):
            attempt('census', '国勢調査局の過去の値', lambda: read_census_file(guid))
    if history and 'g17' in kinds:
        def g17_history():
            index = parse_index_file(fetch(G17_FILES + 'ip_sa.txt'))
            return {'ip': percent_changes(index), 'yoy': percent_changes(index, 12), 'use': parse_index_file(fetch(G17_FILES + 'utl_sa.txt'))}
        attempt('g17', 'FRB の過去の値', g17_history)
    if history and 'g19' in kinds:
        attempt('g19', 'FRB の過去の値', lambda: parse_g19_history(squash(fetch(G19_HISTORY))))
    if 'census' in kinds:
        attempt('census', '国勢調査局', lambda: parse_census_rss(fetch(CENSUS_RSS)))
    for kind, url, parse in (('g17', G17, parse_g17_results), ('g19', G19, parse_g19)):
        if kind in kinds:
            attempt(kind, 'FRB', lambda: parse(squash(fetch(url))))
    if 'customs' in kinds:
        attempt('customs', '税関', lambda: parse_customs(fetch(CUSTOMS, charset='cp932')))
    if 'statcan' in kinds:
        vectors = sorted({m[4] for x in wanted if x[1] == 'statcan' for m in x[3]})
        attempt('statcan', 'カナダ統計局', lambda: parse_statcan_series(fetch(STATCAN_API, payload=[{'vectorId': v, 'latestN': KEEP + 1} for v in vectors])))
    for code in sorted({m[4] for x in wanted if x[1] == 'euro' for m in x[3]}):
        attempt('euro', f'Eurostat（{code.partition("?")[0]}）',
                lambda: {code: parse_euro_series(fetch(f'{EURO_API}{code}&format=JSON&lastTimePeriod={KEEP}'))})
    for code in sorted({m[4] for x in wanted if x[1] == 'ons' for m in x[3]}):
        attempt('ons', 'ONS', lambda: {code: parse_ons_series(fetch(f'{ONS_SERIES}{code}/data'))})
    for prefix, kind, _, _ in wanted:
        if kind in RATES:
            attempt(kind, RESULT_SOURCE[kind][0], lambda: {'rate': read_rates(prefix, tables, stored)})
    return raw


def merge_results(stored, raw, prefixes, stamp=None):
    """読めた分だけ書き換える。読めない指標は、前の内容を残す。"""
    for prefix, kind, _, measures in RESULTS:
        if prefix not in prefixes or kind not in raw:
            continue
        old = {m['name']: m['values'] for m in stored.get(prefix, {}).get('measures', [])}
        new = []
        for name, unit, digits, signed, code, how, scale in measures:
            read = month_series(raw[kind].get(code, {}), how, digits, scale)
            values = dict(sorted((old.get(name, {}) | read).items())[-(KEEP_QUARTERS if prefix in QUARTERLY else KEEP):])
            if read:
                new.append({'name': name, 'unit': unit, 'signed': bool(signed), 'values': values})
        if len(new) != len(measures):
            review.append(f'結果の一部が読めませんでした（{prefix.rstrip("-")}）')
            continue
        entry = stored.get(prefix, {})
        if entry.get('measures') != new:
            latest = max(new[0]['values'])
            log.append(f'{prefix.rstrip("-")}: 結果を更新（{latest} {new[0]["name"]} {new[0]["values"][latest]}{new[0]["unit"]}）')
        stored[prefix] = {'measures': new, 'checkedAt': stamp or STAMP}
    return stored


def short_history(stored):
    """BEA の指標のうち、過去の値がまだ入っていないもの。"""
    return [prefix for prefix, kind, _, measures in RESULTS if kind in BEA_TABLES
            and any(len(m.get('values', {})) < 12 for m in stored.get(prefix, {}).get('measures') or [{}])]


def update_results(tables, stored, everything, daily=False):
    prefixes = [x[0] for x in RESULTS] if everything else due_results(tables, stored)
    if daily and not everything and os.environ.get('BEA_API_KEY', '').strip():
        # 週1回の確認で BEA が応えなかったときは、過去の値が入るまで1日1回だけ読み直す。
        missing = short_history(stored)
        if missing:
            merge_results(stored, read_results(missing, tables, stored, history=True), missing)
            prefixes = [p for p in prefixes if p not in missing]
    if prefixes:
        merge_results(stored, read_results(prefixes, tables, stored, history=everything), prefixes)


def indicators(tables, stored, guides):
    """アプリに渡す、指標ごとの説明と結果。"""
    kinds = {x[0]: x for x in RESULTS}
    out = []
    for prefix in sorted(set(guides) | set(stored)):
        item = {'prefix': prefix} | {k: guides.get(prefix, {}).get(k) for k in ('what', 'why', 'tip') if guides.get(prefix, {}).get(k)}
        if prefix in stored and prefix in kinds:
            _, kind, lag, _ = kinds[prefix]
            name, url = RESULT_SOURCE[kind]
            item |= stored[prefix] | {'sourceName': name, 'sourceUrl': url,
                                      'releases': {r['id']: period_of(r, prefix, lag) for r in result_rows(tables, prefix)}}
        out.append(item)
    return out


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


def build(tables, stored=None):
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
    guides = json.loads((DATA / 'guides.json').read_text(encoding='utf-8')) if (DATA / 'guides.json').exists() else {}
    return {'schemaVersion': 1, 'generatedAt': STAMP, 'coverage': coverage, 'events': events,
            'indicators': indicators(tables, stored or {}, guides)}


def main(args):
    tables, formats = read_tables()
    before = json.dumps(tables, sort_keys=True)
    count = sum(map(len, tables.values()))
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    last = D.date.fromisoformat(state.get('calendars', '2000-01-01'))
    weekly = '--all' in args or (TODAY - last).days >= 7
    path = DATA / 'results.json'
    stored = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    if '--offline' not in args:
        update_results(tables, stored, '--all' in args or (weekly and '--results' not in args), daily='--results' not in args)
    if '--offline' not in args and '--results' not in args:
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
    result = build(tables, stored)
    published = json.loads(OUTPUT.read_text(encoding='utf-8')) if OUTPUT.exists() else {}
    if json.dumps(tables, sort_keys=True) != before or any(published.get(k) != result[k] for k in ('events', 'coverage', 'indicators')):
        write_tables(tables, formats)
        path.write_text(json.dumps(stored, ensure_ascii=False, indent=1, sort_keys=True) + '\n', encoding='utf-8')
        OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    if 'DATA_DIR' not in os.environ:   # アプリに同梱するデータを作るときは要らない。
        RELEASES.write_text(json.dumps({'releases': release_times(tables)}, indent=0) + '\n', encoding='utf-8')
    if '--offline' not in args and '--results' not in args:
        STATE.write_text(json.dumps(state) + '\n')
    print(f'{len(result["events"])}件')
    print('\n'.join(log) or '日程の変更なし')
    if review:
        print('--- 確認が必要\n' + '\n'.join(sorted(set(review))))


if __name__ == '__main__':
    main(sys.argv[1:])
