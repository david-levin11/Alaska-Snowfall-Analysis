import ast
import csv
from datetime import datetime, timedelta
from io import BytesIO, StringIO
import json
import logging
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from snowfall_verification_export import (
    STATION_COLUMNS, archive_time, build_qc_table, export_event, synoptic_station_metadata,
)


LEGACY = ['stationname', 'Lat', 'Lon', 'datetime', 'snowfall', 'SWE', 'Precip', 'ObType']


def collection_functions(names, **dependencies):
    # The application creates a Tk window on import.
    path = Path(__file__).resolve().parents[1] / 'GetSnowfallData.py'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    scope = dict(pd=pd, np=np, datetime=datetime, timedelta=timedelta, STATION_COLUMNS=STATION_COLUMNS,
                 synoptic_station_metadata=synoptic_station_metadata, archive_time=archive_time,
                 json=json, logging=logging, StringIO=StringIO, **dependencies)
    exec(compile(tree, str(path), 'exec'), scope)
    return scope


class SnowfallExportTests(unittest.TestCase):
    def test_metadata_appends_to_gis_columns(self):
        original = dict(zip(LEGACY, ['ST01', 60., -150., '', 0., 0., 0., 'SNOWDEPTH_SITE']))
        site = {'STID': 'ST01', 'NAME': 'Example Mountain', 'MNET_ID': 25}
        frame = pd.DataFrame([{**original, **synoptic_station_metadata(site)}])
        with patch('snowfall_verification_export.synoptic_network_names', return_value={'25': 'NRCS SNOTEL'}):
            output = build_qc_table([frame], LEGACY, datetime(2026, 11, 18), datetime(2026, 11, 20), 'test')
        self.assertEqual(output.columns[:len(LEGACY)].tolist(), LEGACY)
        self.assertEqual(output.iloc[0][LEGACY].to_dict(), original)
        self.assertEqual(output.network_name.tolist(), ['NRCS SNOTEL'])
        self.assertEqual(output.site_name.tolist(), ['Example Mountain'])
        self.assertEqual(output.site_type.tolist(), ['SNOTEL'])

    def test_depth_and_analyst_zeros_keep_distinct_provenance(self):
        scope = collection_functions(
            {'manual_depth_change', 'formatSNOTELcsv', 'parsezerodata'},
            SC=SimpleNamespace(VARS='snow_depth_set_1'), check_avg_data_interval=lambda *_: False,
        )
        site = {'STID': 'ST01', 'NAME': 'Example Mountain', 'MNET_ID': 25, 'LATITUDE': 60, 'LONGITUDE': -150}
        rows = {'STATION': [{**site, 'OBSERVATIONS': {
            'date_time': ['2026-11-18T18:00:00Z', '2026-11-19T18:00:00Z'], 'snow_depth_set_1': [20., 19.],
        }}]}
        output = {key: [] for key in ('STID', 'Lat', 'Lon', 'ObType', 'Raw', 'Filtered_Depth', 'Smoothed_Depth')}
        values = scope['formatSNOTELcsv']('', rows, output, '202611181800', '202611191800', plot=False)
        self.assertEqual(values['Filtered_Depth'], [0.])
        self.assertEqual(values['depth_change_in'], [-1.])
        self.assertEqual(values['depth_start_utc'], ['2026-11-18T18:00:00Z'])
        self.assertEqual(values['depth_end_utc'], ['2026-11-19T18:00:00Z'])
        self.assertEqual(values['zero_reason'], ['negative_depth_change_clipped'])
        fresh = {key: [] for key in output}
        chosen = scope['formatSNOTELcsv']('', rows, fresh, '202611181800', '202611191800',
                                         plot=False, reported_snowfall_ids=['st01'])
        self.assertEqual(chosen['STID'], [])
        zeros = scope['parsezerodata']({'STATION': [site]})
        self.assertEqual(zeros.zero_reason.tolist(), ['analyst_entered_zero'])
        self.assertEqual(zeros.snowfall.tolist(), [0])

    def test_cocorahs_uses_new_snow_and_distinguishes_trace_and_missing(self):
        csv_text = (
            'ObservationDate,ObservationTime,StationNumber,StationName,Latitude,Longitude,NewSnowDepth,TotalSnowDepth\n'
            '2026-11-19,04:00 PM,AK-01,Total,61,-150,2,28\n'
            '2026-11-19,04:15 PM,AK-01,Total,61,-150, NA,29\n'
            '2026-11-19,04:00 PM,AK-02,Missing,61,-150, NA,15\n'
            '2026-11-19,04:00 PM,AK-03,Trace,61,-150, T,30\n'
            '2026-11-19,04:00 PM,AK-04,Zero,61,-150,0,35\n'
        )
        response = SimpleNamespace(text=csv_text, raise_for_status=lambda: None)
        scope = collection_functions({'getCoCoRahs'}, requests=SimpleNamespace(get=lambda *_a, **_k: response))
        table, _ = scope['getCoCoRahs']('202611181800', '202611191800')
        sites = table.set_index('station_id')
        self.assertEqual(sites.snowfall.to_dict(), {'AK-01': 2., 'AK-03': 0., 'AK-04': 0.})
        self.assertEqual(sites.zero_reason.to_dict(), {'AK-01': '', 'AK-03': 'reported_trace', 'AK-04': ''})

    def test_cocorahs_filters_the_utc_observation_window_before_summing(self):
        csv_text = (
            'ObservationDate,ObservationTime,EntryDateTime,StationNumber,StationName,Latitude,Longitude,NewSnowDepth\n'
            '2026-12-14,05:07 PM,,AK-MS-30,Palmer 2.6 NW,61.6275,-149.1616,4.3\n'
            '2026-12-13, 04:58 PM, 2026-12-13 06:00 PM, AK-MS-30, Palmer 2.6 NW, 61.6275, -149.1616, 0.7\n'
            '2026-12-12,05:30 PM,,AK-MS-30,Palmer 2.6 NW,61.6275,-149.1616,0.0\n'
            '2026-12-12,12:00 PM,,AK-MS-30,Palmer 2.6 NW,61.6275,-149.1616,10.0\n'
            '2026-12-13,06:00 PM,,AK-B,Boundary,61,-150,1.0\n'
        )
        params_seen = []

        def get(url, *, params, timeout):
            params_seen.append(params)
            return SimpleNamespace(text=csv_text, raise_for_status=lambda: None)

        scope = collection_functions({'getCoCoRahs'}, requests=SimpleNamespace(get=get))
        table, _ = scope['getCoCoRahs']('202612121200', '202612131800')
        sites = table.set_index('station_id')
        self.assertEqual(sites.snowfall.to_dict(), {'AK-B': 1., 'AK-MS-30': .7})
        self.assertEqual(sites.loc['AK-MS-30', 'datetime'], pd.Timestamp('2026-12-13 16:58'))
        self.assertEqual(params_seen[0]['TimesInGMT'], 'true')
        self.assertEqual(params_seen[0]['enddate'], '12/13/2026')

    def test_coop_queries_new_snow_and_keeps_report_times_aligned_between_chunks(self):
        first = '2026-11-18T18:00:00Z'
        second = '2026-11-21T18:00:00Z'
        third = '2026-11-22T18:00:00Z'
        snow, precip = 'snow_accum_24_hour_set_1', 'precip_accum_24_hour_set_1'
        base = {'STID': 'COOP1', 'NAME': 'Example COOP', 'MNET_ID': 72, 'LATITUDE': 61, 'LONGITUDE': -150}
        responses = iter([
            {'STATION': [{**base, 'OBSERVATIONS': {'date_time': [first, second], precip: [0.1, 0.2]}}]},
            {'STATION': [{**base, 'OBSERVATIONS': {'date_time': [second, third], snow: [2., None],
                                                   'snow_accum_24_hour_set_2': [4., 1.],
                                                   'snow_depth_set_1': [30., 31.]}}]},
        ])
        urls = []

        def urlopen(url):
            urls.append(url)
            return BytesIO(json.dumps(next(responses)).encode())

        scope = collection_functions({'downloadCOOP', 'grabcoopvars'},
                                     urllib=SimpleNamespace(request=SimpleNamespace(urlopen=urlopen)))
        raw = scope['downloadCOOP']('https://example.test/?', 'AFC', '72', '202611181800',
                                    '202611231800', 'test', snow, precip)
        variables = [url.partition('&vars=')[2].split('&', 1)[0] for url in urls]
        self.assertEqual(variables, ['snow_accum_24_hour,precip_accum_24_hour'] * 2)
        parsed = json.loads(raw)
        parsed['STATION'].append({**base, 'STID': 'DEPTH_ONLY', 'OBSERVATIONS': {
            'date_time': [third], 'snow_depth_set_1': [42.],
        }})
        output = scope['grabcoopvars'](parsed, snow, precip)
        self.assertEqual(output['stid'], ['COOP1'])
        self.assertEqual(output['snowfall'], [3.])
        self.assertEqual(output['datetime'], [pd.Timestamp(third).tz_localize(None)])
        self.assertEqual(output['sensor_variable'], [snow + ',snow_accum_24_hour_set_2'])

    def test_archive_copy_preserves_reviewed_values(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reviewed = root / 'SnowfallObsTEST.csv'
            reviewed.write_text(
                'stationname,Lat,Lon,datetime,snowfall,station_id,zero_reason\n'
                'Test,60,-150,11/19/2026 12:00,2.50,001,\n',
                encoding='utf-8',
            )
            original = reviewed.read_bytes()
            path = export_event(reviewed, root, 'Anchorage', '202611181800', '202611191800')
            self.assertEqual(path.name, 'Anchorage_Snowfall_Valid_202611181800_202611191800.csv')
            with path.open(newline='', encoding='utf-8') as stream:
                row, = csv.DictReader(stream)
            self.assertEqual(row['snowfall'], '2.50')
            self.assertEqual(row['station_id'], '001')
            self.assertEqual(row['datetime'], '11/19/2026 12:00')
            self.assertEqual(row['event_start_utc'], '2026-11-18T18:00:00Z')
            self.assertEqual(row['event_end_utc'], '2026-11-19T18:00:00Z')
            self.assertEqual(reviewed.read_bytes(), original)
            with self.assertRaises(ValueError):
                export_event(reviewed, root, 'Anchorage', '202611191800', '202611181800')
