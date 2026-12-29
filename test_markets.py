import contextlib
import datetime as D
import io
import unittest
from unittest import mock

import markets as M
import update as U

TODAY = D.date(2026, 12, 29)


class Markets(unittest.TestCase):
    def test_ecb(self):
        text = ('CURRENCY,TIME_PERIOD,OBS_VALUE\nJPY,2026-12-24,160.00\nUSD,2026-12-24,1.0000\n'
                'JPY,2026-12-28,170.05\nUSD,2026-12-28,1.0677\nJPY,2026-12-29,170\nUSD,2026-12-29,NaN\n')
        out = M.parse_ecb(text)
        self.assertEqual(out['usdjpy'], {'2026-12-24': '160.00', '2026-12-28': '159.27'})
        self.assertEqual(out['eurusd'], {'2026-12-24': '1.0000', '2026-12-28': '1.0677'})
        self.assertEqual(out['eurjpy']['2026-12-29'], '170')

    def test_treasury(self):
        self.assertEqual(M.parse_treasury('Date,"2 Yr","10 Yr"\n12/28/2026,4.85,5.04\n12/25/2026,,\n'),
                         {'us2y': {'2026-12-28': '4.85'}, 'us10y': {'2026-12-28': '5.04'}})

    def test_mof(self):
        text = '国債金利情報,,(単位 : %)\n基準日,1年,2年,10年\nH31.4.26,-0.1,-0.15,-0.045\nR8.12.25,1.7,1.892,2.765\nR8.12.26,-,-,-\n,,,\n※注意,,,\n'
        self.assertEqual(M.parse_mof(text), {'jp2y': {'2019-04-26': '-0.15', '2026-12-25': '1.892'},
                                             'jp10y': {'2019-04-26': '-0.045', '2026-12-25': '2.765'}})

    def test_fed(self):
        self.assertEqual(M.parse_fed('|Date|Rate|2-JAN-06|101.4155|24-DEC-26|125.3748|25-DEC-26|ND|'),
                         {'usdindex': {'2006-01-02': '101.4155', '2026-12-24': '125.3748'}})
        with self.assertRaises(U.SourceError):
            M.parse_fed('|Page moved|')

    def test_due(self):
        self.assertTrue(M.weekday_due('2026-12-28', TODAY))
        self.assertFalse(M.weekday_due('2026-12-25', D.date(2026, 12, 27)), '週末は金曜の値があればよい')
        self.assertFalse(M.weekly_due('2026-12-24', TODAY))
        self.assertTrue(M.weekly_due('2026-12-24', D.date(2027, 1, 4)))

    def test_merge(self):
        old = {'2023-12-01': '4.2', '2026-12-24': '5.04'}
        self.assertEqual(M.merge(old, {'2026-12-28': '5.05'}, 1, TODAY), {'2026-12-24': '5.04', '2026-12-28': '5.05'})
        for bad in ({'2026-12-28': '50.5'}, {'2027-12-28': '5.05'}):
            with self.assertRaises(U.SourceError):
                M.merge(old, bad, 1, TODAY)

    def test_failure_keeps_old_and_new_series_are_filled(self):
        old = {'us2y': {'2026-12-24': '4.85'}, 'us10y': {'2026-12-24': '5.04'}, 'usdjpy': {'2026-12-24': '160'}}
        asked = {}

        def ecb(since):
            asked['ecb'] = since
            return {k: {'2026-12-28': v} for k, v in (('usdjpy', '161'), ('eurjpy', '170'), ('eurusd', '1.06'))}

        def broken(since):
            raise U.SourceError('HTTP 500')
        sources = {k: (ecb if k == 'ecb' else broken, *v[1:]) for k, v in M.SOURCES.items()}
        with mock.patch.object(M, 'SOURCES', sources), contextlib.redirect_stdout(io.StringIO()):
            out = M.collect(old, TODAY)
        self.assertEqual(asked['ecb'], '2023-12-28', '足りない系列があれば3年分を読む')
        self.assertEqual(out['us10y'], old['us10y'])
        self.assertEqual(out['eurjpy'], {'2026-12-28': '170'})
        self.assertNotIn('jp10y', out)

    def test_spread(self):
        values = {'us10y': {'2026-12-24': '5.04', '2026-12-28': '5.04'}, 'jp10y': {'2026-12-24': '2.774'},
                  'us2y': {'2026-12-24': '5.20'}, 'jp2y': {}}
        out = {s['id']: s['values'] for s in M.series_of(values)}
        self.assertEqual(out['usjp10y'], [['2026-12-24', 2.27]], '両方そろった日だけ')
        self.assertEqual(out['us10y2y'], [['2026-12-24', -0.16]])
        self.assertNotIn('usjp2y', out)


if __name__ == '__main__':
    unittest.main()
