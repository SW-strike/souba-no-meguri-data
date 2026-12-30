import datetime as D
import json
import pathlib
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

import update as U

DAY = D.date


def row(key, date, status='confirmed', **more):
    base = dict.fromkeys(('id country category title shortTitle date time endDate timeZone timeStatus importance status sourceName '
                          'sourceUrl checkedAt note companyName ticker fiscalPeriod earningsTiming isSample previousDate '
                          'previousTime previousTiming previousSource').split(), '')
    base.update(id=key, date=date, status=status, title=key, importance='4')
    base.update(more)
    return base


class Results(unittest.TestCase):
    def test_series(self):
        text = json.dumps({'status': 'REQUEST_SUCCEEDED', 'Results': {'series': [{'seriesID': 'X', 'data': [
            {'year': '2026', 'period': 'M11', 'value': '336.040'}, {'year': '2026', 'period': 'M10', 'value': '337.511'},
            {'year': '2026', 'period': 'M13', 'value': '1'}, {'year': '2025', 'period': 'M11', 'value': '324.122'},
            {'year': '2025', 'period': 'M10', 'value': '-'}]}]}})
        raw = U.parse_bls(text)['X']
        self.assertEqual(sorted(raw), ['2025-11', '2026-10', '2026-11'])
        self.assertEqual(U.month_series(raw, 'yoy', 1), {'2026-11': '3.7'}, '1年前がない月は作らない')
        self.assertEqual(U.month_series(raw, 'mom', 1), {'2026-11': '-0.4'})
        self.assertEqual(U.month_series({'2026-10': U.number('159215'), '2026-11': U.number('159209')}, 'diff', 1, '0.1'), {'2026-11': '-0.6'})
        self.assertEqual(U.month_series({'2026-10': U.number('100'), '2026-11': U.number('99.99')}, 'mom', 1), {'2026-11': '0.0'}, '−0.0 にしない')
        self.assertEqual((U.shift('2026-Q1', 1), U.shift('2026-01', 1), U.shift('2026-Q3', 4)), ('2025-Q4', '2025-12', '2025-Q3'))
        with self.assertRaises(U.SourceError):
            U.parse_bls('{"status": "REQUEST_NOT_PROCESSED", "message": ["limit"]}')

    def test_pages(self):
        self.assertEqual({k: str(v) for k, v in U.parse_bea_gdp('Quarter 2026|Q3 2026 (3rd)|+4.3%|Q2 2026|+2.2%|Real').items()},
                         {'2026-Q2': '2.2', '2026-Q3': '4.3'})
        page = 'x|Change From Month One Year Ago|November 2026|+3.8%|October 2026|−0.1%|The 2020 5.0%'
        self.assertEqual({k: str(v) for k, v in U.parse_bea_prices(page).items()}, {'2026-11': '3.8', '2026-10': '-0.1'})
        value = lambda when, cycle, region, v: {'VALUE': {'@indicator': 'A', '@time': when, '@cycle': cycle, '@regionCode': region, '@isSeasonal': '2', '$': v}}
        raw = U.parse_dashboard(json.dumps({'GET_STATS': {'STATISTICAL_DATA': {'DATA_INF': {'DATA_OBJ': [
            value('20261100', '1', '00000', '2.5'), value('20263Q00', '2', '00000', '-0.8'), value('20261100', '1', '13000', '9')]}}}}))
        self.assertEqual({k: {a: str(b) for a, b in v.items()} for k, v in raw.items()}, {('A', '2'): {'2026-11': '2.5'}, ('Aq', '2'): {'2026-Q3': '-0.8'}})
        self.assertEqual(U.parse_dashboard('{"GET_STATS": {"RESULT": {"status": "1"}}}'), {})

    def test_period_and_due(self):
        make = lambda i, d, t='', c='8:30': dict.fromkeys(U.BASE, '') | dict(id=i, date=d, title=t, time=c, timeZone='America/New_York', status='confirmed')
        self.assertEqual(U.period_of(make('us-cpi-2027-01', '2027-01-13'), 'us-cpi-', 25), '2026-12')
        self.assertEqual(U.period_of(make('us-gdp-1', '2026-04-09', '米国GDP（2025年10〜12月期 確定値）'), 'us-gdp-', 60), '2025-Q4')
        for month, quarter in (('02', '2026-Q4'), ('03', '2026-Q4'), ('05', '2027-Q1'), ('09', '2027-Q2'), ('12', '2027-Q3')):
            self.assertEqual(U.period_of(make('us-productivity-1', f'2027-{month}-04'), 'us-productivity-', 80), quarter)
        lags = {x[0]: x[2] for x in U.RESULTS}
        for prefix, date, period in (('jp-unemployment-', '2027-01-29', '2026-12'), ('jp-unemployment-', '2027-03-02', '2027-01'),
                                     ('jp-unemployment-', '2027-03-30', '2027-02'), ('us-pce-', '2026-12-23', '2026-11'),
                                     ('us-employment-', '2026-07-02', '2026-06'), ('us-jolts-', '2027-01-05', '2026-11'),
                                     ('us-eci-', '2027-01-29', '2026-Q4'), ('us-eci-', '2027-04-30', '2027-Q1'), ('jp-wages-', '2027-01-07', '2026-11')):
            self.assertEqual(U.period_of(make('x', date), prefix, lags[prefix]), period, prefix + date)
        tables = {'us': [make('us-cpi-2027-01', '2027-01-13')], 'jp': []}
        at = lambda day, hour: D.datetime(2027, 1, day, hour, tzinfo=D.timezone.utc)
        old = {'us-cpi-': {'measures': [{'name': str(i), 'values': {'2026-11': '1'}} for i in range(4)]}}
        new = {'us-cpi-': {'checkedAt': '2027-01-13T14:00:00Z', 'measures': [{'name': str(i), 'values': {'2026-12': '1'}} for i in range(4)]}}
        self.assertEqual(U.due_results(tables, old, at(13, 13)), [], '発表の前')
        self.assertEqual(U.due_results(tables, old, at(13, 14)), ['us-cpi-'])
        self.assertEqual(U.due_results(tables, old, at(20, 14)), ['us-cpi-'])
        self.assertEqual(U.due_results(tables, new, at(20, 14)), [], '取り込み済み')
        self.assertEqual(U.due_results(tables, old, at(28, 14)), [], '10日で打ち切り')
        new['us-cpi-']['checkedAt'] = '2027-01-13T13:00:00Z'
        self.assertEqual(U.due_results(tables, new, at(13, 14)), ['us-cpi-'], '数値があっても、発表後に読んでいなければ読む')

    def test_weekly_schedules(self):
        text = ('|2026 Release Schedule|Month|Dates|December|04|30|2027 Release Schedule|Month|Dates|January|04*|06|February|03|05|*Delayed release date')
        self.assertEqual([o['date'].isoformat() for o in U.parse_cot(text)], ['2026-12-04', '2026-12-30', '2027-01-04', '2027-01-06', '2027-02-03', '2027-02-05'])
        text = ('|公表予定日|内容|令和9年1月7日（木）|令和8年12月20日～12月26日、|令和8年12月27日～令和9年1月2日|令和9年1月12日（火）|令和8年12月|'
                '令和9年4月8日（木）|令和9年3月、令和9年3月28日～4月3日|(注1）現時点')
        self.assertEqual([o['date'].isoformat() for o in U.parse_securities(text)], ['2027-01-07', '2027-04-08'])

    def test_census_rss(self):
        item = lambda key, body: f'<item><title>x</title><description><![CDATA[{body}]]></description><guid isPermaLink="false">{key}</guid></item>'
        raw = U.parse_census_rss(
            item('housing_starts', "starts in November 2026 were at a seasonally adjusted annual rate of 1,191,000. This is 7.1 percent (+/- 12.6%)* below "
                 'the revised October 2026 estimate of 1,282,000.<p><br>November 2026: -7.1* % Change<br>October 2026 (r): +7.1* % Change<br></p>')
            + item('intl_trade', 'The deficit increased to $120.3 billion in January from $104.5 billion in December (revised), as x.'
                   '<p><br>January 2027: 15.0° % Change<br>December 2026 (r): -0.8° % Change</p>')
            + item('rental', '3rd Qtr 2026: +0.5 Percentage Points'))
        show = lambda key: {k: str(v) for k, v in raw[key].items()}
        self.assertEqual(show(('housing_starts', 'pct')), {'2026-11': '-7.1', '2026-10': '7.1'})
        self.assertEqual(show(('housing_starts', 'level')), {'2026-11': '1191000', '2026-10': '1282000'})
        self.assertEqual(show(('intl_trade', 'level')), {'2027-01': '-120.3', '2026-12': '-104.5'}, '赤字はマイナス、年は一覧から')
        self.assertEqual(len(raw), 4)

    def test_histories(self):
        months = ''.join(f'{i + 1},{m}-{y}\n' for i, (y, m) in enumerate((y, m) for y in (2024, 2025, 2026) for m in 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()))
        head = ('"CATEGORIES"\ncat_idx,cat_code,cat_desc,cat_indent\n1,STARTS,"a",0\n2,ASTARTS,"b, c",0\n\n\nDATA TYPES\ndt_idx,dt_code,dt_desc,dt_unit\n1,TOTAL,"x",K\n\n'
                'GEO LEVELS\ngeo_idx,geo_code,geo_desc\n1,US,"US"\n2,NE,"NE"\n\nTIME PERIODS\nper_idx,per_name\n' + months
                + '\nDATA\nper_idx,cat_idx,dt_idx,et_idx,geo_idx,is_adj,val\n')
        text = head + ''.join(f'{i},2,1,0,1,1,{1000 + i}\n{i},2,1,0,2,1,5\n{i},2,1,0,1,0,6\n{i},1,1,0,1,1,7\n' for i in range(1, 37))
        rows = U.parse_census_file(text, 'ASTARTS', 'TOTAL')
        self.assertEqual((len(rows), str(rows['2024-01']), str(rows['2026-12'])), (36, '1001', '1036'), '全国の季節調整済みだけ')
        with self.assertRaises(U.SourceError):
            U.parse_census_file(text, 'OTHER', 'TOTAL')
        lines = ''.join(f'"B50001"        {y}     ' + '  '.join(f'{100 + y - 2021}.{m:04d}' for m in range(12)) + '\n' for y in range(2021, 2026))
        index = U.parse_index_file(lines + '"B50001"        2026     106.0000  107.0600\n')
        self.assertEqual((str(index['2026-02']), round(U.percent_changes(index)['2026-02'], 2)), ('107.0600', 1))
        names = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()
        table = ''.join(f'|{m} {y}|{(y * 12 + i) * 1000:,}.00|1.0|2.0' for y in range(2021, 2027) for i, m in enumerate(names))
        self.assertEqual(round(U.parse_g19_history(table)['credit']['2026-12'], 3), round(U.decimal.Decimal(1200) / (2026 * 12 + 10), 3))

    def test_bea_api(self):
        def answer(rows):
            return json.dumps({'BEAAPI': {'Request': {'RequestParam': [{'ParameterName': 'USERID', 'ParameterValue': 'SECRET-1'}]},
                                          'Results': {'Data': [{'SeriesCode': c, 'TimePeriod': p, 'DataValue': v} for c, p, v in rows]}}})
        gdp = U.parse_bea_api(answer([('A191RL', '2026Q3', '4.3'), ('A191RL', '2026Q2', '-0.6'), ('DPCERL', '2026Q3', '9')]), {'A191RL': 'gdp'})
        self.assertEqual({k: str(v) for k, v in gdp['gdp'].items()}, {'2026-Q3': '4.3', '2026-Q2': '-0.6'})
        months = [(c, f'{y}M{m:02d}', f'{100 + (y - 2025) * step}.000') for c, step in (('DPCERG', 3), ('DPCCRG', 2)) for y in (2025, 2026) for m in range(1, 13)]
        seen = []
        with mock.patch.object(U, 'fetch', lambda url: seen.append(url) or answer(months)):
            rows = U.read_bea_history('pce', 'SECRET-1')
        self.assertEqual((rows['pce']['2026-11'], rows['core']['2026-01'], len(rows['pce'])), (3, 2, 12))
        self.assertIn('TableName=T20804', seen[0])
        with self.assertRaises(U.SourceError):
            U.parse_bea_api(answer([('DPCERG', '2026M01', '100')]), {'DPCERG': 'pce', 'DPCCRG': 'core'})

        def refuse(url):
            raise U.SourceError(f'読めません {url}')
        with mock.patch.object(U, 'fetch', refuse), self.assertRaises(U.SourceError) as caught:
            U.read_bea_history('gdp', 'SECRET-1')
        self.assertNotIn('SECRET-1', str(caught.exception), 'キーを公開の知らせに出さない')
        refused = json.dumps({'BEAAPI': {'Results': {'Error': {'APIErrorCode': '1', 'APIErrorDescription': 'Invalid API UserId.'}}}})
        with self.assertRaisesRegex(U.SourceError, 'Invalid API UserId'):
            U.parse_bea_api(refused, {'A191RL': 'gdp'})

    def test_bea_retry(self):
        full = {'measures': [{'values': {f'2025-{m:02d}': '1' for m in range(1, 13)}}]}
        stored = {'us-gdp-': full, 'us-pce-': {'measures': [{'values': {'2026-11': '3.8'}}]}}
        self.assertEqual(U.short_history(stored), ['us-pce-'])
        self.assertEqual(U.short_history({'us-gdp-': full, 'us-pce-': full}), [])
        asked = []
        read = lambda prefixes, tables, stored, history=False: asked.append((prefixes, history)) or {}
        with mock.patch.object(U, 'read_results', read), mock.patch.object(U, 'merge_results', lambda *a: None), \
                mock.patch.object(U, 'due_results', lambda *a: []):
            for key, daily in (('k', True), ('k', False), ('', True)):
                with mock.patch.dict('os.environ', {'BEA_API_KEY': key}):
                    U.update_results({}, stored, False, daily=daily)
        self.assertEqual(asked, [(['us-pce-'], True)], 'キーがあり、1日1回の確認のときだけ')

    def test_release_times(self):
        row = lambda id, date, **more: {'id': id, 'date': date, 'time': '8:30', 'timeZone': 'America/New_York', 'status': 'confirmed', 'endDate': ''} | more
        tables = {'us': [row('us-employment-2027-02', '2027-02-05'), row('us-employment-2027-01', '2027-01-08'), row('us-cpi-2027-01', '2027-01-08'),
                         row('us-employment-2026-12', '2026-12-29'), row('us-ism-2027-01', '2027-01-04'), row('us-ppi-2027-01', '2027-01-14', status='cancelled')]}
        self.assertEqual(U.release_times(tables, D.date(2027, 1, 15)), ['2027-01-08T13:30:00Z', '2027-02-05T13:30:00Z'],
                         '同じ時刻は1つ。月の途中では減らさない。結果を読まない指標と中止は入れない')

    def test_fed_tables(self):
        months = '|'.join(m + '|[r]' for m in ('Sept.', 'Oct.', 'Nov.', 'Dec.', 'Jan.', 'Feb.'))
        text = (f"|Percent change|2026|2027|Feb.|'26 to|Feb.|'27|{months}|{months}|Total index|102.0|102.3|102.2|102.8|102.4|102.3|.2|.3|.0|.6|-.4|-.1|1.8"
                '|Previous estimates|1|x|Total industry|79.4|85.2|78.7|85.1|66.4|76.4|77.0|77.1|77.0|77.3|76.9|76.7|1.4|Previous estimates|')
        raw = U.parse_g17_results(text)
        self.assertEqual((sorted(raw['ip'])[0], str(raw['ip']['2027-02']), str(raw['ip']['2027-01']), str(raw['use']['2027-02']), str(raw['yoy']['2027-02'])),
                         ('2026-09', '-0.1', '-0.4', '76.7', '1.8'))
        with self.assertRaises(U.SourceError):
            U.parse_g17_results('|Total index|1|')
        text = 'Release Date|*|: December 7, 2026|October 2026|In October|Total percent change|(annual rate)|2|5.7|6.0|1.4|Revolving|'
        self.assertEqual({k: str(v) for k, v in U.parse_g19(text)['credit'].items()}, {'2026-10': '1.4'})

    def test_series_apis(self):
        euro = {'id': ['geo', 'time'], 'size': [1, 2], 'value': {'0': 2.5, '1': -0.1}, 'dimension': {'time': {'category': {'index': {'2026-10': 0, '2026-11': 1, '2026-12': 2}}}}}
        self.assertEqual({k: str(v) for k, v in U.parse_euro_series(json.dumps(euro)).items()}, {'2026-10': '2.5', '2026-11': '-0.1'})
        with self.assertRaises(U.SourceError):
            U.parse_euro_series(json.dumps(euro | {'size': [2, 2]}))
        self.assertEqual({k: str(v) for k, v in U.parse_ons_series('{"months": [{"date": "2026 NOV", "value": "3.6"}, {"date": "2026 DEC", "value": ""}]}').items()},
                         {'2026-11': '3.6'})
        self.assertEqual(U.month_series({'2026-12': U.number('4.7')}, 'ahead', 1), {'2027-01': '4.7'})
        raw = U.parse_customs('2026/11,300 ,500 \n2026/12,0 ,0 \n')
        self.assertEqual((raw['balance'], raw['export']), ({'2026-11': -200}, {'2026-11': 300}))

    def test_policy_rates(self):
        for text, rate in (('the target range for the federal funds rate by 1/4 percentage point to 4 to 4-1/4 percent, in', '4.25'),
                           ('the target range for the federal funds rate at 3‑1/2 to 3‑3/4 percent. In', '3.75'),
                           ('preferred to lower the target range for the federal funds rate by 1/4 percentage point at this meeting. '
                            'x target range for the federal funds rate at 0 to 1/4 percent.', '0.25')):
            self.assertEqual(U.parse_fed_target(text), U.number(rate))
        self.assertEqual(U.parse_ecb_rate('the interest rates on the deposit facility, the main refinancing operations and the marginal lending facility '
                                          'will remain unchanged at 2.50%, 2.65% and 2.90% respectively'), U.number('2.50'))
        self.assertEqual(U.parse_bank_rate('|Rate|05 Nov 26|4.00|18 Dec 25|3.75|')[DAY(2025, 12, 18)], U.number('3.75'))
        self.assertEqual(U.parse_boj_target('無担保コールレート（O/N物）：1.5％程度で推移'), U.number('1.5'))
        for parse in (U.parse_fed_target, U.parse_ecb_rate, U.parse_boj_target):
            self.assertRaises(U.SourceError, parse, 'x')
        # 日銀は、決定が載るまで待ち、今の値を過去の会合に入れない。
        make = lambda i, a, b: dict.fromkeys(U.BASE, '') | dict(id=i, date=a, endDate=b, timeZone='Asia/Tokyo', status='confirmed')
        tables = {'jp': [make('jp-boj-mpm-2026-10', '2026-10-29', '2026-10-30'), make('jp-boj-mpm-2026-12', '2026-12-17', '2026-12-18')]}
        real, U.fetch = U.fetch, lambda *a, **k: '無担保コールレート（O/N物）：1.5％程度'
        try:
            at = lambda day: D.datetime(2026, 12, day, 0, tzinfo=D.timezone.utc)
            self.assertEqual(U.read_rates('jp-boj-mpm-', tables, {}, at(24)), {'2026-12': U.number('1.5')})
            self.assertEqual(U.read_rates('jp-boj-mpm-', tables, {}, at(20)), {}, '決定の直後は読まない')
        finally:
            U.fetch = real
        self.assertFalse(U.meets(make('us-fomc-minutes-2026-12', '', ''), 'us-fomc-'))

    def test_merge_keeps_old(self):
        stored = {'jp-unemployment-': {'measures': [{'name': '完全失業率', 'unit': '%', 'signed': False, 'values': {'2026-10': '2.4'}}], 'checkedAt': 'a'}}
        U.merge_results(stored, {'dash': {}}, ['jp-unemployment-'], 'b')
        self.assertEqual(stored['jp-unemployment-']['checkedAt'], 'a', '読めなければ前のまま')
        U.merge_results(stored, {'dash': {('0301010000020020010', '2'): {'2026-11': U.number('2.5')}}}, ['jp-unemployment-'], 'b')
        self.assertEqual(stored['jp-unemployment-']['measures'][0]['values'], {'2026-10': '2.4', '2026-11': '2.5'})
        self.assertEqual(stored['jp-unemployment-']['checkedAt'], 'b')

    def test_guides(self):
        guides = json.loads((pathlib.Path(U.__file__).parent / 'Data' / 'guides.json').read_text()) if (pathlib.Path(U.__file__).parent / 'Data').exists() \
            else json.loads((pathlib.Path(U.__file__).parent.parent / 'Data' / 'guides.json').read_text())
        self.assertEqual([x[0] for x in U.RESULTS if x[0] not in guides], [], '結果のある指標には説明がある')
        self.assertTrue(all(g.get('what') and g.get('why') for g in guides.values()))


class Parsers(unittest.TestCase):
    def test_robots(self):
        text = ('User-agent: Other\nDisallow: /\n\nUser-agent: *\nDisallow: /SiteGlobals/\nAllow: /SiteGlobals/Forms/Suche/*_Formular.*\n'
                'Disallow: /search?\nDisallow: /*.pdf$\n')
        for path, allowed in (('/SiteGlobals/Forms/Suche/Termine/EN/Terminsuche_Formular.html?nn=1', True), ('/SiteGlobals/x', False),
                              ('/search?q=1', False), ('/searching', True), ('/a/b.pdf', False), ('/a/b.pdf?x', True), ('/', True)):
            self.assertEqual(U.robots_allow(text, 'https://example.com' + path), allowed, path)
        self.assertTrue(U.robots_allow('', 'https://example.com/a'))
        self.assertFalse(U.robots_allow('User-agent: a\nUser-agent: *\nDisallow: /', 'https://example.com/a'))

    def test_fomc(self):
        text = '|2026 FOMC Meetings|January|27-28|Statement:|March|17-18*|2027 FOMC Meetings|April/May|30-1|June|8-9*|* Note|'
        self.assertEqual([o['date'] for o in U.parse_fomc(text)],
                         [DAY(2026, 1, 28), DAY(2026, 3, 18), DAY(2027, 5, 1), DAY(2027, 6, 9)])

    def test_boj(self):
        text = ('表 2026年|x|10月29日（木）・30日（金） [PDF 1KB]|10月30日（金） [PDF]|11月10日（火） [PDF]|12月23日（水） [PDF]|10月30日（金）|'
                '12月17日（木）・18日（金）[PDF 2KB]|-|12月28日（月） [PDF]|2027年 1月27日（水）|12月18日（金）|（注）|'
                '表 2027年|x|1月21日（木）・22日（金）|1月22日（金）|2月 1日（月）|3月24日（水）|1月22日（金）|'
                '12月16日（木）・17日（金）|-|12月27日（月）|未定|12月17日（金）|（注）|')
        self.assertEqual([(o['start'], o['date']) for o in U.parse_boj(text, 'mpm')][-1], (DAY(2027, 12, 16), DAY(2027, 12, 17)))
        self.assertEqual([o['date'] for o in U.parse_boj(text, 'opinions')],
                         [DAY(2026, 11, 10), DAY(2026, 12, 28), DAY(2027, 2, 1), DAY(2027, 12, 27)])
        self.assertEqual([o['date'] for o in U.parse_boj(text, 'minutes')], [DAY(2026, 12, 23), DAY(2027, 1, 27), DAY(2027, 3, 24)])

    def test_ecb_and_boe(self):
        ecb = ('|03/02/2027|Governing Council of the ECB: monetary policy meeting in Frankfurt (Day 1)|04/02/2027|Governing Council of the '
               'ECB: monetary policy meeting in Frankfurt (Day 2), followed by press conference|24/02/2027|Governing Council of the ECB: '
               'non-monetary policy meeting (virtual)|')
        away = ('28/10/2027|Governing Council of the ECB: monetary policy meeting hosted by Bulgarian National Bank, '
                'followed by press conference|')
        self.assertEqual([o['date'] for o in U.parse_ecb(ecb + away)], [DAY(2027, 2, 4), DAY(2027, 10, 28)])
        boe = '|2027 confirmed dates|Thursday 4 February|February MPC|Thursday 18 March|March|2028 provisional dates|Thursday 3 February|x|'
        got = U.parse_boe(boe)
        self.assertEqual([o['date'] for o in got], [DAY(2027, 2, 4), DAY(2027, 3, 18), DAY(2028, 2, 3)])
        self.assertEqual(got[2]['status'], 'estimated')

    def test_bea(self):
        ics = ('BEGIN:VEVENT\r\nSUMMARY:GDP (Third Estimate)\\, Industries\\, Corporate Profits\\,\r\n  1st Quarter 2027\r\n'
               'DTSTART:20270625T123000Z\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nSUMMARY:Personal Income and Outlays\\, May 2027\r\n'
               'DTSTART:20270625T123000Z\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nSUMMARY:GDP by County\\, 2026\r\nDTSTART:20271201T133000Z\r\nEND:VEVENT')
        self.assertEqual(U.parse_bea(ics, 'gdp'), [{'date': DAY(2027, 6, 25), 'time': '8:30', 'title': '米国GDP（2027年1〜3月期 確定値）'}])
        self.assertEqual(len(U.parse_bea(ics, 'pce')), 1)

    def test_japan_statistics(self):
        text = ('|Date of release|December, 2025|January 23, 2026|January, 2026|January 30, 2026|2025 yearly average of Japan|'
                'February|March 24|March|March 31|March|April 24|April|May 1|December|January 22, 2027|January, 2027|January 29, 2027|')
        self.assertEqual([o['date'] for o in U.parse_jp_cpi(text, 'japan')],
                         [DAY(2026, 1, 23), DAY(2026, 3, 24), DAY(2026, 4, 24), DAY(2027, 1, 22)])
        self.assertEqual([o['date'] for o in U.parse_jp_cpi(text, 'tokyo')],
                         [DAY(2026, 1, 30), DAY(2026, 3, 31), DAY(2026, 5, 1), DAY(2027, 1, 29)])
        gdp = '|2026年10-12月期（1次速報）|2027（令和9）年2月15日（月）|8時50分|2027年1-3月期（1次速報）|土日・祝日を除き、|'
        self.assertEqual(U.parse_jp_gdp(gdp), [{'date': DAY(2027, 2, 15), 'title': '日本GDP 1次速報（2026年10〜12月期）'}])


    def test_us_sources(self):
        page = ('<tr><td>Advance Monthly Sales for\n   Retail and Food Services</td><td>January 15, 2027</td><td>8:30 AM</td><td>x</td></tr>'
                '<tr><td>New Residential Sales</td><td>January 27, 2027</td><td>1:00 PM</td></tr>')
        self.assertEqual(U.parse_census(page, 'Advance Monthly Sales for Retail'), [{'date': DAY(2027, 1, 15), 'time': '8:30'}])
        self.assertEqual(U.parse_census(page, 'New Res'), [{'date': DAY(2027, 1, 27), 'time': '13:00'}])
        self.assertEqual(U.parse_g17('June 2027       16-June-2027\nJuly 2027 16-July-2027'), [{'date': DAY(2027, 6, 16)}, {'date': DAY(2027, 7, 16)}])
        empire = ('|2026|JAN|FEB|MAR|APR|15|report|17|report|16|report|15|report|MAY|JUN|JUL|AUG|15|15|15|17|SEP|OCT|NOV|DEC|15|15|16|15|'
                  '2027|JAN|FEB|MAR|APR|15|16|15|15|MAY|JUN|JUL|AUG|17|15|15|16|SEP|OCT|NOV|DEC|15|15|15|15|Historical Reports|')
        got = [o['date'] for o in U.parse_empire(empire)]
        self.assertEqual((len(got), got[0], got[13], got[-1]), (24, DAY(2026, 1, 15), DAY(2027, 2, 16), DAY(2027, 12, 15)))
        eia = '|January 15, 2027|January 21, 2027|Thursday|12:00 p.m.|Martin Luther King Jr. Day|'
        self.assertEqual(U.parse_eia(eia, DAY(2027, 1, 7)), [{'date': DAY(2027, 1, 13), 'time': '10:30'}, {'date': DAY(2027, 1, 21), 'time': '12:00'}])

    def test_japan_sources(self):
        estat = '|1|2027年|1月分 速報|公表日|2027-02-26 08:50|3|1月分 確報|公表日|2027-03-19 13:30|7|2月分 速報|公表日|2027-03 下旬 14:00|'
        self.assertEqual(U.parse_estat(estat, '月分 速報'), [{'date': DAY(2027, 2, 26), 'time': '8:50'}])
        trade = ('|11月分|11月27日|12月8日|12月16日|12月25日|12月分|12月25日|令和9年1月8日|令和9年1月21日|令和9年1月28日|年分|ー|ー|令和9年1月21日|'
                 '令和9年1月28日|1月分|令和9年1月28日|令和9年2月5日|令和9年2月17日|令和9年2月25日|')
        self.assertEqual([o['date'] for o in U.parse_trade(trade)], [DAY(2026, 12, 16), DAY(2027, 1, 21), DAY(2027, 2, 17)])
        watcher = '|令和8年12月調査|令和9年1月12日|14:00|令和9年2月調査|令和9年3月8日|未定|'
        self.assertEqual([(o['date'], o['time']) for o in U.parse_watcher(watcher)], [(DAY(2027, 1, 12), '14:00'), (DAY(2027, 3, 8), '')])
        boj = ('（2026年12月25日更新）。|公表予定|表 公表予定|12月28日（月）|8:50|○|主な意見|1月 5日（火）|8:50|○|●|マネタリーベース（12月）|7日（木）|'
               '14:00頃|○|●|地域経済報告（1月）|')
        self.assertEqual(U.parse_boj_calendar(boj, 'マネタリーベース（'), [{'date': DAY(2027, 1, 5), 'time': '8:50'}])
        self.assertEqual(U.parse_boj_calendar(boj, '地域経済報告（'), [{'date': DAY(2027, 1, 7), 'time': '14:00'}])

    def test_other_countries(self):
        de = ('|Gross domestic product|First release|Reporting period|: 4th quarter 2026|Date of issue|: 2027.01.29 (deadline)|ICS/iCal|'
              'Gross domestic product|Detailed breakdown|Reporting period|: 4th quarter 2026|Date of issue|: 2027.02.25 (deadline)|')
        self.assertEqual(U.parse_destatis(de, r'Gross domestic product\|First release'), [{'date': DAY(2027, 1, 29)}])
        ca = ('|Upcoming releases|December 28|to|January 8, 2027|December 30|Retail trade,|January 8|(lockup)|Labour Force Survey,|December 2026|')
        self.assertEqual(U.parse_statcan(ca, 'Labour Force Survey,'), [{'date': DAY(2027, 1, 8)}])
        self.assertEqual(U.parse_statcan(ca, 'Retail trade,'), [{'date': DAY(2026, 12, 30)}])
        boc = '|Schedule for 2027|Dates|Publications|January 27|Interest rate announcement and|Monetary Policy Report|March 3|Interest rate announcement|See|'
        self.assertEqual([o['date'] for o in U.parse_boc(boc)], [DAY(2027, 1, 27), DAY(2027, 3, 3)])

    def test_ruled_dates(self):
        us = [row('us-employment-1', '2027-07-02'), row('us-fomc-2027-01', '2027-01-27')]
        got = U.ruled_dates(us, DAY(2027, 1, 1), DAY(2027, 12, 31))
        self.assertIn(DAY(2027, 11, 24), got['us-claims-'][0])
        self.assertNotIn(DAY(2027, 11, 25), got['us-claims-'][0])
        self.assertEqual(got['us-adp-'][0], [DAY(2027, 6, 30)])
        self.assertEqual(got['us-beige-'][0], [DAY(2027, 1, 13)])
        self.assertEqual(got['us-confidence-'][0][0], DAY(2027, 1, 26))
        U.fill_ruled(us, DAY(2027, 2, 28), DAY(2027, 1, 1))
        count = len(us)
        U.fill_ruled(us, DAY(2027, 2, 28), DAY(2027, 1, 1))
        self.assertEqual(len(us), count, '2回目は増えない')
        known = [row('us-confidence-2027-01', '2027-01-26')]
        U.fill_ruled(known, DAY(2027, 2, 28), DAY(2026, 12, 29))
        self.assertEqual([r['date'] for r in known if r['id'].startswith('us-confidence-')], ['2027-01-26', '2027-02-23'])

    def test_first_row_of_a_new_series(self):
        rows = []
        U.reconcile(rows, 'jp-watcher-', [{'date': DAY(2027, 3, 8), 'time': '', 'note': '未定'}], '内閣府', 'https://example.com', 10, DAY(2027, 1, 1))
        self.assertEqual((rows[0]['title'], rows[0]['timeStatus'], rows[0]['status']), ('景気ウォッチャー調査', 'undecided', 'confirmed'))


class Reconcile(unittest.TestCase):
    def setUp(self):
        U.review.clear()

    def go(self, rows, dates, **more):
        return U.reconcile(rows, 'gb-cpi-', [dict({'date': d}, **more) for d in dates], 'ONS', 'https://x', 14, today=DAY(2027, 1, 1))

    def test_estimate_moves_and_is_confirmed(self):
        rows = [row('gb-cpi-2027-01', '2027-01-18', 'estimated', note='推定')]
        self.go(rows, [DAY(2027, 1, 20)])
        self.assertEqual((rows[0]['date'], rows[0]['status'], rows[0]['note'], len(rows)), ('2027-01-20', 'confirmed', '', 1))

    def test_confirmed_date_change_keeps_old_date(self):
        rows = [row('gb-cpi-2027-01', '2027-01-20')]
        self.go(rows, [DAY(2027, 1, 22)])
        self.assertEqual(rows[0]['status'], 'changed')
        self.assertIn('1月20日', rows[0]['note'])

    def test_adds_new_and_reports_missing(self):
        rows = [row('gb-cpi-2027-01', '2027-01-20'), row('gb-cpi-2027-02', '2027-02-17')]
        self.go(rows, [DAY(2027, 1, 20), DAY(2027, 3, 24)])
        self.assertEqual(rows[-1]['id'], 'gb-cpi-2027-03')
        self.assertEqual(rows[1]['status'], 'confirmed')
        self.assertEqual(len(U.review), 1)

    def test_provisional_stays_estimated(self):
        rows = [row('gb-cpi-2027-01', '2027-01-20', 'estimated', note='推定')]
        self.go(rows, [DAY(2027, 1, 20)], status='estimated')
        self.assertEqual(rows[0]['status'], 'estimated')

    def test_many_moves_are_rejected(self):
        rows = [row(f'gb-cpi-2027-0{m}', f'2027-0{m}-20') for m in range(1, 6)]
        with self.assertRaises(U.SourceError):
            self.go(rows, [DAY(2027, m, 22) for m in range(1, 6)])


class CoverageTests(unittest.TestCase):
    def test_extends_only_when_ready(self):
        def table(prefix, n):
            return [row(f'{prefix}{m}', f'2028-0{m}-10') for m in range(1, n + 1)]
        now = {'start': '2026-01-01', 'end': '2027-12-31', 'note': ''}
        full = {'us': table('us-fomc-2', 8), 'jp': table('jp-boj-mpm-', 8), 'eu': table('eu-ecb-', 8), 'gb': table('gb-boe-', 8)}
        self.assertEqual(U.extend_coverage(full, now, DAY(2027, 11, 1))['end'], '2028-12-31')
        self.assertEqual(U.extend_coverage(full, now, DAY(2027, 6, 1)), now)
        self.assertEqual(U.extend_coverage(dict(full, jp=[]), now, DAY(2027, 11, 1)), now)


class Sec(unittest.TestCase):
    def filing(self, *when):
        return D.datetime(*when, tzinfo=ZoneInfo('America/New_York')), '0000000000-27-000001'

    def test_reported_and_next_year(self):
        rows = [row('us-earnings-tsla-2027q1', '2027-01-27', 'estimated', ticker='TSLA', previousDate='2026-01-28')]
        # 1/4 は販売台数の速報。決算ではない。
        U.apply_sec(rows, 'TSLA', 1, [self.filing(2027, 1, 4, 9, 0), self.filing(2027, 1, 28, 16, 10)], today=DAY(2027, 1, 29))
        self.assertEqual((rows[0]['status'], rows[0]['date'], rows[0]['timeStatus']), ('reported', '2027-01-28', 'after_close'))
        self.assertEqual([(r['id'], r['date'], r['previousTiming']) for r in rows[1:]],
                         [('us-earnings-tsla-2028q1', '2028-01-27', 'after_close')])

    def test_not_reported_before_release(self):
        rows = [row('us-earnings-aapl-2027q1', '2027-01-28', 'estimated', ticker='AAPL')]
        U.apply_sec(rows, 'AAPL', 1, [self.filing(2026, 10, 29, 16, 30)], today=DAY(2027, 1, 27))
        self.assertEqual(rows[0]['status'], 'estimated')


class InvestorRelations(unittest.TestCase):
    def find(self, text, period='2027年3月期 第3四半期', planned=DAY(2027, 2, 5)):
        return U.find_release(text, period, planned)

    def test_layouts(self):
        self.assertEqual(self.find('|2027年2月4日|2026年度第3四半期決算公表 (13:00予定)|年を選択|'), (DAY(2027, 2, 4), '13:00'))
        self.assertEqual(self.find('|2027.02.05|2027年3月期第3四半期決算発表 (予定)|2026.10.30|2027年3月期第2四半期決算発表|'), (DAY(2027, 2, 5), None))
        self.assertEqual(self.find('|未定|2027年3月期 決算発表|2027年2月2日 14時00分 (予定)|2027年3月期 第3四半期決算発表|2026年11月30日 13時00分|'),
                         (DAY(2027, 2, 2), '14:00'))
        self.assertEqual(self.find('|2027年|1月27日|第150期（2027年3月期） 第3四半期決算発表|＊15時30分に開示を予定しています|',
                                   planned=DAY(2027, 1, 27)), (DAY(2027, 1, 27), '15:30'))
        self.assertEqual(self.find('|2026年度第3四半期決算発表は1月27日（水）15:30の予定です|', planned=DAY(2027, 1, 27)), (DAY(2027, 1, 27), '15:30'))
        self.assertEqual(self.find('|2027年3月31日（水）|期末|2月4日（木）|2027年3月期 第3四半期 決算発表|2026年11月6日（金）|'), (DAY(2027, 2, 4), None))
        self.assertEqual(self.find('|2026年度第3四半期決算|2027年1月28日|2026年度第4四半期決算|2027年5月13日|', '2027年3月期 通期', DAY(2027, 5, 12)),
                         (DAY(2027, 5, 13), None))

    def test_refuses_last_year_and_briefings(self):
        # 前年度の同じ時期、日にち未定、説明会は採らない。
        self.assertIsNone(self.find('|2月 5日|決算|2025年度 第3四半期決算発表|'))
        self.assertIsNone(self.find('|2027年|2月 上旬|[上旬]2027年3月期 第3四半期 決算発表|2026年|'))
        self.assertIsNone(self.find('|2月8日|2027年3月期 第3四半期 決算説明会|'))

    def test_time_becomes_fixed(self):
        r = row('jp-earnings-8001-2027q1', '2027-02-05', 'estimated', earningsTiming='undecided')
        U.apply_ir(r, DAY(2027, 2, 4), '13:00', 'https://x')
        self.assertEqual((r['date'], r['time'], r['timeStatus'], r['status']), ('2027-02-04', '13:00', 'fixed', 'confirmed'))

    def test_roll_forward(self):
        U.log.clear()
        rows = [row('jp-earnings-8001-2027q1', '2027-02-04', ticker='8001', fiscalPeriod='2027年3月期 第3四半期', time='13:00', sourceUrl='https://x'),
                row('jp-earnings-7203-2027q1', '2027-02-05', 'estimated', ticker='7203', fiscalPeriod='2027年3月期 第3四半期')]
        U.roll_japan(rows, today=DAY(2027, 3, 1))
        self.assertEqual([(r['id'], r['date'], r['status'], r['fiscalPeriod'], r['previousTime']) for r in rows[2:]],
                         [('jp-earnings-8001-2028q1', '2028-02-03', 'estimated', '2028年3月期 第3四半期', '13:00')])


if __name__ == '__main__':
    unittest.main()
