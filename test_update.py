import datetime as D
import unittest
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


class Parsers(unittest.TestCase):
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
