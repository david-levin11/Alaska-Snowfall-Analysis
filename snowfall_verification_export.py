"""Metadata helpers and an opt-in export of the analyst-reviewed snowfall CSV."""

import argparse
import csv
from datetime import datetime
import logging
from pathlib import Path
import re


STATION_COLUMNS = ('station_id', 'site_name', 'network_id', 'network_name', 'site_type')
METADATA_COLUMNS = (*STATION_COLUMNS, 'measurement_method', 'sensor_variable',
                    'depth_start_utc', 'depth_end_utc', 'depth_change_in',
                    'zero_reason', 'retrieval_start_utc', 'retrieval_end_utc')


def synoptic_station_metadata(site, site_type=''):
    network_id = str(site.get('MNET_ID') or '')
    return {
        'station_id': site.get('STID') or '',
        'site_name': site.get('NAME') or site.get('STID') or '',
        'network_id': network_id,
        'network_name': '',
        'site_type': site_type or ('SNOTEL' if network_id == '25' else ''),
    }


def synoptic_network_names(token):
    """Fetch the network directory once per run. IDs remain usable if lookup fails."""
    import requests

    try:
        response = requests.get('https://api.synopticdata.com/v2/networks',
                                params={'token': token}, timeout=10)
        response.raise_for_status()
        networks = response.json()['MNET']
        return {str(item['ID']): item.get('LONGNAME') or item.get('SHORTNAME') or ''
                for item in networks}
    except (requests.RequestException, ValueError, KeyError, TypeError):
        logging.getLogger(__name__).warning('Synoptic network names could not be loaded. Network IDs were retained.')
        return {}


def archive_time(value):
    return '' if value is None else value.strftime('%Y-%m-%dT%H:%M:%SZ')


def build_qc_table(frames, legacy_columns, retrieval_start, retrieval_end, token):
    import pandas as pd

    fields = list(dict.fromkeys([*legacy_columns, *METADATA_COLUMNS]))
    table = pd.concat(frames, ignore_index=True).reindex(columns=fields)
    table['site_name'] = table['site_name'].replace('', None).fillna(table.get('stationname', ''))
    if table['network_id'].replace('', None).notna().any():
        network_names = synoptic_network_names(token)
        table['network_name'] = table['network_name'].replace('', None).fillna(table['network_id'].map(network_names))
        is_snotel = table['network_name'].fillna('').str.contains(r'\bSNOTEL\b', case=False)
        table.loc[is_snotel & table['site_type'].replace('', None).isna(), 'site_type'] = 'SNOTEL'
    depth_sites = table['sensor_variable'].eq('snow_depth_set_1')
    table.loc[depth_sites & table['site_type'].replace('', None).isna(), 'site_type'] = 'Snow depth site'
    table['retrieval_start_utc'] = archive_time(retrieval_start)
    table['retrieval_end_utc'] = archive_time(retrieval_end)
    return table


def event_time(value):
    if not re.fullmatch(r'[0-9]{12}', value):
        raise ValueError('Event times must be UTC in YYYYMMDDHHMM format.')
    return datetime.strptime(value, '%Y%m%d%H%M')


def export_event(input_csv, output_dir, name, start, end):
    """Put reviewed rows in a dated event file with explicit UTC window metadata."""
    first, last = event_time(start), event_time(end)
    if last <= first:
        raise ValueError('The event end must be after the event start.')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', name):
        raise ValueError('Event names can contain letters, numbers, underscores, and hyphens.')

    source = Path(input_csv)
    destination = Path(output_dir) / f'{name}_Snowfall_Valid_{start}_{end}.csv'
    if source.resolve() == destination.resolve():
        raise ValueError('Choose an output directory or event name different from the QC input.')
    with source.open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream)
        fields = reader.fieldnames or []
        if not {'stationname', 'Lat', 'Lon', 'snowfall'}.issubset(fields):
            raise ValueError('Input must contain stationname, Lat, Lon, and snowfall.')
        rows = list(reader)
    if not rows:
        raise ValueError('The reviewed CSV contains no reports.')
    if any(None in row for row in rows):
        raise ValueError('A CSV row has more values than the header.')

    window = {'event_start_utc': archive_time(first), 'event_end_utc': archive_time(last)}
    fields = list(dict.fromkeys([*fields, *window]))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open('x', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows({**row, **window} for row in rows)
    return destination


def main():
    parser = argparse.ArgumentParser(description='Export a QC-reviewed snowfall CSV for verification.')
    parser.add_argument('input_csv', help='Analyst-reviewed CSV used by the snowfall analysis.')
    parser.add_argument('--name', required=True, help='Event name, for example Anchorage.')
    parser.add_argument('--start', required=True, help='Event start in UTC, YYYYMMDDHHMM.')
    parser.add_argument('--end', required=True, help='Event end in UTC, YYYYMMDDHHMM.')
    parser.add_argument('--output-dir', required=True, help='Folder for the verification export.')
    args = parser.parse_args()
    try:
        print(export_event(args.input_csv, args.output_dir, args.name, args.start, args.end))
    except (OSError, ValueError, csv.Error) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
