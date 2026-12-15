import ast
import csv
from datetime import datetime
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
        # Load only the producer functions. The application creates a Tk window on import.
        path = Path(__file__).resolve().parents[1] / 'GetSnowfallData.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        names = {'manual_depth_change', 'formatSNOTELcsv', 'parsezerodata'}
        tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
        scope = dict(pd=pd, np=np, datetime=datetime, SC=SimpleNamespace(COOPIDS=[], VARS='snow_depth_set_1'),
                     check_avg_data_interval=lambda *_: False, STATION_COLUMNS=STATION_COLUMNS,
                     synoptic_station_metadata=synoptic_station_metadata, archive_time=archive_time)
        exec(compile(tree, str(path), 'exec'), scope)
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
        zeros = scope['parsezerodata']({'STATION': [site]})
        self.assertEqual(zeros.zero_reason.tolist(), ['analyst_entered_zero'])
        self.assertEqual(zeros.snowfall.tolist(), [0])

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
