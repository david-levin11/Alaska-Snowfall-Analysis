"""Test LSR retrieval without importing the GUI or ArcGIS dependencies."""
import ast
import io
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch
from unittest.mock import Mock
import urllib.parse
import urllib.request
from nws_lsr import download_nws_lsr, NWSLSRError


SOURCE = Path(__file__).resolve().parents[1] / 'GetSnowfallData.py'
tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
names = {'LSRDownloadError', 'downloadLSR', '_download_lsr_json', 'formatLSRcsv'}
nodes = [node for node in tree.body
         if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names]
namespace = dict(os=os, sys=sys, subprocess=subprocess, tempfile=tempfile,
                 urllib=urllib, json=json, logging=logging, datetime=datetime,
                 download_nws_lsr=download_nws_lsr, NWSLSRError=NWSLSRError)
exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), 'exec'), namespace)
download = namespace['downloadLSR']
DownloadError = namespace['LSRDownloadError']
BASE = 'https://mesonet.agron.iastate.edu/geojson/lsr.geojson'
REPORT = {'type': 'FeatureCollection', 'features': [{
    'type': 'Feature', 'properties': {
        'city': 'Anchorage (Potter Valley)', 'lat': 61.06, 'lon': -149.76,
        'valid': '2026-12-31T00:20:00Z', 'typetext': 'SNOW', 'magnitude': '5',
    }}]}


class LSRDownloadTests(unittest.TestCase):
    def setUp(self):
        self.platform = patch.object(sys, 'platform', 'win32')
        self.platform.start()
        self.addCleanup(self.platform.stop)
        self.output_path = None

    def fake_download(self, payload):
        def run(args, **kwargs):
            self.output_path = kwargs['env']['SNOWFALL_LSR_OUTPUT']
            Path(self.output_path).write_text(payload, encoding='utf-8-sig')
            return subprocess.CompletedProcess(args, 0, '', '')
        return run

    def request(self, base=BASE):
        return download(base, '202612300900', '202612311800', 'AFC')

    def test_windows_report_and_existing_csv_conversion(self):
        with patch.object(subprocess, 'run', side_effect=self.fake_download(json.dumps(REPORT))) as run:
            data = self.request()
        self.assertEqual(data, REPORT)
        self.assertFalse(Path(self.output_path).exists())
        args, kwargs = run.call_args
        self.assertTrue(args[0][0].endswith('powershell.exe'))
        self.assertIn('-NonInteractive', args[0])
        command = args[0][-1]
        self.assertIn('-UseBasicParsing', command)
        self.assertNotIn('SkipCertificateCheck', command)
        self.assertNotIn('20261230', command)
        self.assertTrue(kwargs['check'])
        self.assertEqual(kwargs['timeout'], 45)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(kwargs['env']['SNOWFALL_LSR_URL']).query)
        self.assertEqual(query, {'sts': ['202612300900'], 'ets': ['202612311800'], 'wfos': ['AFC']})
        result = namespace['formatLSRcsv'](data, {key: [] for key in
            ['stationname', 'Lat', 'Lon', 'datetime', 'Type', 'snowfall', 'ObType']})
        self.assertEqual(result['snowfall'], ['5'])
        self.assertEqual(result['datetime'], [datetime(2026, 12, 31, 0, 20)])

    def test_empty_collection_is_success(self):
        empty = {'type': 'FeatureCollection', 'features': []}
        with patch.object(subprocess, 'run', side_effect=self.fake_download(json.dumps(empty))):
            self.assertEqual(self.request(), empty)

    def test_nws_source_routes_through_shared_downloader(self):
        nws = Mock(return_value=REPORT)
        with patch.dict(namespace, download_nws_lsr=nws):
            self.assertEqual(download(BASE, '202612300900', '202612311800', 'AFC',
                                      source='NWS API (experimental)'), REPORT)
        self.assertIs(nws.call_args.args[0], namespace['_download_lsr_json'])

    def test_nws_parser_failure_becomes_gui_download_error(self):
        nws = Mock(side_effect=NWSLSRError('Unrecognized snowfall row'))
        with patch.dict(namespace, download_nws_lsr=nws):
            with self.assertRaisesRegex(DownloadError, 'Unrecognized snowfall row'):
                download(BASE, '202612300900', '202612311800', 'AFC',
                         source='NWS API (experimental)')

    def test_legacy_config_uses_https_geojson(self):
        for base in ['http://mesonet.agron.iastate.edu/geojson/lsr.php?',
                     'https://mesonet.agron.iastate.edu/geojson/lsr.php?']:
            with self.subTest(base=base), patch.object(subprocess, 'run', side_effect=self.fake_download(json.dumps(REPORT))) as run:
                self.request(base)
                url = run.call_args.kwargs['env']['SNOWFALL_LSR_URL']
                self.assertTrue(url.startswith(BASE + '?'))

    def test_query_separator(self):
        for base in [BASE, BASE + '?', BASE + '?fmt=geojson&']:
            with self.subTest(base=base), patch.object(subprocess, 'run', side_effect=self.fake_download(json.dumps(REPORT))) as run:
                self.request(base)
                url = run.call_args.kwargs['env']['SNOWFALL_LSR_URL']
                self.assertEqual(url.count('?'), 1)
                self.assertNotIn('?&', url)

    def test_powershell_failure_preserves_error_and_cleans_up(self):
        def fail(args, **kwargs):
            self.output_path = kwargs['env']['SNOWFALL_LSR_OUTPUT']
            Path(self.output_path).write_text('partial')
            raise subprocess.CalledProcessError(1, args, stderr='Certificate validation failed')
        with patch.object(subprocess, 'run', side_effect=fail):
            with self.assertRaisesRegex(DownloadError, 'Certificate validation failed'):
                self.request()
        self.assertFalse(Path(self.output_path).parent.exists())

    def test_timeout(self):
        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('powershell', 45)):
            with self.assertRaisesRegex(DownloadError, 'timed out'):
                self.request()

    def test_missing_powershell(self):
        with patch.object(subprocess, 'run', side_effect=FileNotFoundError('powershell.exe')):
            with self.assertRaisesRegex(DownloadError, 'powershell.exe'):
                self.request()

    def test_invalid_payloads_do_not_become_empty_reports(self):
        for payload in ['<html>Service unavailable</html>', '{"error":"Service unavailable"}',
                        'null', '{"type":"FeatureCollection","features":null}']:
            with self.subTest(payload=payload), patch.object(subprocess, 'run', side_effect=self.fake_download(payload)):
                with self.assertRaises(DownloadError):
                    self.request()
                self.assertFalse(Path(self.output_path).exists())

    def test_non_windows_uses_urllib(self):
        with patch.object(sys, 'platform', 'linux'), patch.object(urllib.request, 'urlopen', return_value=io.BytesIO(json.dumps(REPORT).encode())) as open_url, patch.object(subprocess, 'run') as run:
            self.assertEqual(self.request(), REPORT)
        run.assert_not_called()
        self.assertEqual(open_url.call_args.kwargs['timeout'], 30)


if __name__ == '__main__':
    unittest.main()

