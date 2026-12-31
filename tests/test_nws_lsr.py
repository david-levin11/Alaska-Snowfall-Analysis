import copy
import unittest
from urllib.parse import parse_qs, urlsplit
from nws_lsr import parse_snow_product, download_nws_lsr, NWSLSRError


TEXT = '''000
NWAK51 PAFC 310020
LSRAFC

Preliminary Local Storm Report
National Weather Service Anchorage AK
320 PM AKST Wed Dec 30 2026

..TIME...   ...EVENT...      ...CITY LOCATION...     ...LAT.LON...
..DATE...   ....MAG....      ..COUNTY LOCATION..ST.. ...SOURCE....
            ..REMARKS..

0320 PM     Snow             Anchorage (Potter Valle 61.06N 149.76W
12/30/2026  M5.0 inch        Anchorage          AK   Trained Spotter

            Last 24 hours, liquid equivalent 0.23 inches.

&&
$$
KM
'''


def product(text=TEXT, id='original', issued='2026-12-31T00:20:00+00:00'):
    return {'id': id, 'issuanceTime': issued, 'issuingOffice': 'PAFC',
            'productCode': 'LSR', 'productText': text}


class ParserTests(unittest.TestCase):
    def test_actual_afc_bulletin(self):
        reports = parse_snow_product(product(), 'AFC')
        self.assertEqual(len(reports), 1)
        p = reports[0]['properties']
        self.assertEqual(p['valid'], '2026-12-31T00:20:00Z')
        self.assertEqual(p['magnitude'], '5.0')
        self.assertEqual(p['lat'], 61.06)
        self.assertEqual(p['lon'], -149.76)
        self.assertEqual(p['source'], 'Trained Spotter')
        self.assertIn('Last 24 hours', p['remark'])

    def test_multiple_rows_and_non_snow(self):
        more = '''
0400 PM     Snow             Another Site           62.00N 150.00W
12/30/2026  E8.0 inch        Matanuska          AK   Public
            Estimated snowfall.
0500 PM     Hail             A Different Site       62.50N 150.50W
12/30/2026  M1.0 inch        Matanuska          AK   Public
'''
        reports = parse_snow_product(product(TEXT.replace('&&', more + '\n&&')), 'AFC')
        self.assertEqual(len(reports), 2)
        self.assertEqual(reports[1]['properties']['qualifier'], 'E')
        self.assertEqual(reports[1]['properties']['valid'], '2026-12-31T01:00:00Z')

    def test_summer_daylight_time(self):
        text = TEXT.replace('AKST', 'AKDT').replace('12/30/2026', '07/15/2026')
        self.assertEqual(parse_snow_product(product(text), 'AFC')[0]['properties']['valid'],
                         '2026-07-15T23:20:00Z')

    def test_prior_date_across_dst_uses_report_date(self):
        text = TEXT.replace('AKST', 'AKDT').replace('12/30/2026', '03/07/2026')
        self.assertEqual(parse_snow_product(product(text), 'AFC')[0]['properties']['valid'],
                         '2026-03-08T00:20:00Z')

    def test_year_boundary(self):
        text = TEXT.replace('0320 PM', '1120 PM').replace('12/30/2026', '12/31/2026')
        self.assertEqual(parse_snow_product(product(text), 'AFC')[0]['properties']['valid'],
                         '2027-01-01T08:20:00Z')

    def test_bad_snow_rows_fail_clearly(self):
        for text in [TEXT.replace('61.06N', 'BADLAT'),
                     TEXT.replace('M5.0 inch', 'M5.0 BADUNIT'),
                     TEXT.replace('AKST', 'XXXX'),
                     TEXT.replace('M5.0 inch', 'T inch'),
                     TEXT.replace('0320 PM', '0130 AM').replace('12/30/2026', '11/01/2026'),
                     TEXT.replace('0320 PM', '0230 AM').replace('12/30/2026', '03/08/2026')]:
            with self.subTest(text=text), self.assertRaises(NWSLSRError):
                parse_snow_product(product(text), 'AFC')

    def test_snow_depth_is_not_new_snow(self):
        text = TEXT.replace('Snow             ', 'Snow Depth       ')
        self.assertEqual(parse_snow_product(product(text), 'AFC'), [])


class RetrievalTests(unittest.TestCase):
    def fake_fetch(self, products):
        self.urls = []
        def fetch(url):
            self.urls.append(url)
            if urlsplit(url).path == '/products':
                return {'@graph': [{'id': p['id']} for p in products]}
            return copy.deepcopy(next(p for p in products if url.endswith('/' + p['id'])))
        return fetch

    def request(self, products, start='202612300900', end='202612311800'):
        return download_nws_lsr(self.fake_fetch(products), start, end, 'AFC')

    def test_latest_correction_wins_and_summary_duplicates_removed(self):
        corrected = product(TEXT.replace('M5.0 inch', 'M6.0 inch'), 'correction',
                            '2026-12-31T02:00:00+00:00')
        data = self.request([corrected, product()])
        self.assertEqual(len(data['features']), 1)
        self.assertEqual(data['features'][0]['properties']['magnitude'], '6.0')
        self.assertEqual(data['nws_audit']['products_checked'], 2)
        # Repeated listing references cause only one request per product.
        self.assertEqual(sum(url.endswith('/original') for url in self.urls), 1)

    def test_event_filter_not_issuance_filter(self):
        delayed = product(issued='2027-01-02T12:00:00+00:00')
        self.assertEqual(len(self.request([delayed])['features']), 1)
        self.assertEqual(self.request([product()], end='202612310000')['features'], [])
        query = parse_qs(urlsplit(self.urls[0]).query)
        self.assertEqual(query['location'], ['AFC'])
        self.assertEqual(query['type'], ['LSR'])

    def test_boundaries_are_inclusive(self):
        self.assertEqual(len(self.request([product()], start='202612310020')['features']), 1)
        self.assertEqual(len(self.request([product()], end='202612310020')['features']), 1)

    def test_no_bulletins_is_not_reported_as_no_snow(self):
        with self.assertRaisesRegex(NWSLSRError, 'archive availability'):
            self.request([])

    def test_truncated_listing(self):
        with self.assertRaisesRegex(NWSLSRError, 'limit'):
            download_nws_lsr(lambda url: {'@graph': [{'id': str(n)} for n in range(500)]},
                             '202612300900', '202612311800', 'AFC')

    def test_wrong_office_rejected(self):
        p = product()
        p['issuingOffice'] = 'PAJK'
        with self.assertRaisesRegex(NWSLSRError, 'office'):
            self.request([p])

    def test_invalid_listing(self):
        with self.assertRaisesRegex(NWSLSRError, 'listing'):
            download_nws_lsr(lambda url: {'error': 'Service unavailable'},
                             '202612300900', '202612311800', 'AFC')


if __name__ == '__main__':
    unittest.main()
