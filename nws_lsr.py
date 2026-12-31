"""Experimental NWS text-product LSR reader using only the standard library."""
from datetime import datetime, timedelta, timezone
import logging
import re
from urllib.parse import urlencode

API = 'https://api.weather.gov'
TIME_ROW = re.compile(
    r'^\s*(\d{3,4})\s*([AP]M)\s+(.+?)\s+(\d{1,2}\.\d+)([NS])\s+'
    r'(\d{1,3}\.\d+)([EW])\s*$', re.I)
DATE_ROW = re.compile(
    r'^\s*(\d{2}/\d{2}/\d{4})\s+([MEU]?)(\d+(?:\.\d+)?|T)\s+'
    r'(inch(?:es)?|in\.?)\s+(.+)$', re.I)
HEADER = re.compile(
    r'^\s*\d{3,4}\s+[AP]M\s+([A-Z]{2,5})\s+\w+\s+\w+\s+\d{1,2}\s+\d{4}', re.M)


class NWSLSRError(RuntimeError):
    """NWS data is missing, truncated, or cannot be safely interpreted."""


def _utc(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)


def _report_utc(date, clock, ampm, zone):
    local = datetime.strptime(date + ' ' + clock.zfill(4) + ' ' + ampm.upper(),
                              '%m/%d/%Y %I%M %p')
    # US DST rules since 2007. Resolve the report's own date, which can precede
    # issuance across a DST change, without requiring a separate tzdata package.
    standard = {'AKST': -9, 'AKDT': -9, 'PST': -8, 'PDT': -8,
                'MST': -7, 'MDT': -7, 'CST': -6, 'CDT': -6,
                'EST': -5, 'EDT': -5}
    if zone in standard:
        march = datetime(local.year, 3, 1, 2)
        spring = march + timedelta(days=(6 - march.weekday()) % 7 + 7)
        november = datetime(local.year, 11, 1, 1)
        fall = november + timedelta(days=(6 - november.weekday()) % 7)
        if spring <= local < spring + timedelta(hours=1):
            raise NWSLSRError('Nonexistent report time during the spring DST transition.')
        if fall <= local < fall + timedelta(hours=1):
            raise NWSLSRError('Ambiguous report time during the fall DST transition; use IEM and QC.')
        offset = standard[zone] + int(spring + timedelta(hours=1) <= local < fall)
        # MST can also mean Arizona (which does not observe DST). This reader is
        # intended for Alaska offices; do not guess for other CWAs.
    elif zone in {'HST', 'HDT', 'AST', 'UTC', 'GMT', 'CHST'}:
        offset = {'HST': -10, 'HDT': -9, 'AST': -4, 'UTC': 0, 'GMT': 0, 'CHST': 10}[zone]
    else:
        raise NWSLSRError('Unsupported LSR time zone: ' + zone)
    return local.replace(tzinfo=timezone(timedelta(hours=offset))).astimezone(timezone.utc)


def parse_snow_product(product, wfo):
    """Extract all snowfall entries; never treat an unparsed snow row as zero."""
    text = product.get('productText')
    if not isinstance(text, str):
        raise NWSLSRError('NWS product has no productText.')
    header = HEADER.search(text.upper())
    lines = text.splitlines()
    reports = []
    for index, line in enumerate(lines):
        # Row starts are detected separately so malformed coordinates do not
        # silently discard a snowfall observation.
        if not re.match(r'^\s*\d{3,4}\s*[AP]M\s+', line, re.I):
            continue
        if not re.search(r'\b(?:HEAVY\s+)?SNOW\b', line, re.I):
            continue
        row = TIME_ROW.match(line)
        if not row:
            raise NWSLSRError('Unrecognized snowfall row: ' + line.strip())
        event_city = re.split(r'\s{2,}', row[3].strip(), maxsplit=1)
        if len(event_city) != 2:
            raise NWSLSRError('Could not separate snowfall type and location: ' + line.strip())
        event, city = event_city
        if event.upper() not in {'SNOW', 'HEAVY SNOW'}:
            # Snow depth is not new snowfall.
            continue
        if not header:
            raise NWSLSRError('No supported local time-zone header in snowfall product.')
        following = lines[index + 1] if index + 1 < len(lines) else ''
        detail = DATE_ROW.match(following)
        if not detail:
            raise NWSLSRError('Could not parse snowfall date/magnitude: ' + following.strip())
        if detail[3].upper() == 'T':
            raise NWSLSRError('Trace snowfall requires manual QC; use IEM or review the bulletin.')
        valid = _report_utc(detail[1], row[1], row[2], header[1])
        lat = float(row[4]) * (-1 if row[5].upper() == 'S' else 1)
        lon = float(row[6]) * (-1 if row[7].upper() == 'W' else 1)
        if abs(lat) > 90 or abs(lon) > 180:
            raise NWSLSRError('Invalid coordinates in snowfall report.')
        county_source = re.split(r'\s{2,}', detail[5].strip(), maxsplit=2)
        remarks = []
        for remark in lines[index + 2:]:
            if (remark.strip() in {'&&', '$$'}
                    or re.match(r'^\s*\d{3,4}\s*[AP]M\s+', remark, re.I)):
                break
            if remark.strip():
                remarks.append(remark.strip())
        reports.append({'type': 'Feature', 'geometry': {
            'type': 'Point', 'coordinates': [lon, lat]}, 'properties': {
            'city': city, 'lat': lat, 'lon': lon,
            'valid': valid.strftime('%Y-%m-%dT%H:%M:%SZ'),
            'typetext': 'SNOW', 'magnitude': str(float(detail[3])),
            'qualifier': detail[2].upper(), 'unit': 'inch', 'wfo': wfo,
            'county': county_source[0],
            'state': county_source[1] if len(county_source) > 1 else '',
            'source': county_source[2] if len(county_source) > 2 else '',
            'remark': ' '.join(remarks), 'product_id': product.get('id'),
            'issuance_time': product.get('issuanceTime'), 'data_source': 'NWS API',
        }})
    return reports


def download_nws_lsr(fetch_json, start, end, wfo):
    """Search issuance dates, then filter individual reports by occurrence UTC.

    Look seven days beyond the requested end for delayed reports. This does not
    imply the API retains seven days (or any guaranteed historical coverage).
    """
    if wfo not in {'AFC', 'AFG', 'AJK'}:
        raise NWSLSRError('The experimental parser currently supports AFC, AFG, and AJK.')
    first = datetime.strptime(start, '%Y%m%d%H%M').replace(tzinfo=timezone.utc)
    last = datetime.strptime(end, '%Y%m%d%H%M').replace(tzinfo=timezone.utc)
    if last <= first:
        raise NWSLSRError('The end time must be after the start time.')
    search_end = last + timedelta(days=7)
    products = {}
    cursor = first
    while cursor < search_end:
        stop = min(cursor + timedelta(days=1), search_end)
        query = urlencode({'type': 'LSR', 'location': wfo,
                           'start': cursor.isoformat(), 'end': stop.isoformat(), 'limit': 500})
        listing = fetch_json(API + '/products?' + query)
        if not isinstance(listing, dict) or not isinstance(listing.get('@graph'), list):
            raise NWSLSRError('NWS API returned an invalid product listing.')
        entries = listing['@graph']
        if len(entries) >= 500:
            raise NWSLSRError('NWS product listing reached its limit; cannot confirm complete results. Use IEM.')
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get('id'):
                raise NWSLSRError('NWS listing contains an invalid product reference.')
            products[entry['id']] = entry
        cursor = stop
    if not products:
        raise NWSLSRError('No LSR bulletins were available from the NWS API for the issuance search. '
                          'This may reflect archive availability, not an absence of reports. Try IEM.')
    bulletins = []
    for entry in products.values():
        # Build the URL ourselves rather than executing a link from a response.
        product_id = entry['id']
        if not re.fullmatch(r'[A-Za-z0-9-]+', product_id):
            raise NWSLSRError('Invalid NWS product identifier.')
        product = fetch_json(API + '/products/' + product_id)
        if (not isinstance(product, dict) or product.get('productCode') != 'LSR'
                or product.get('issuingOffice') != 'P' + wfo):
            raise NWSLSRError('Unexpected NWS product type or issuing office.')
        try:
            _utc(product['issuanceTime'])
        except (KeyError, TypeError, ValueError) as exc:
            raise NWSLSRError('Missing or invalid product issuance time.') from exc
        bulletins.append(product)
    # Summary repeats and corrections to an identical report time/location are
    # resolved using the latest-issued bulletin, including a changed magnitude.
    selected = {}
    parsed = 0
    for product in sorted(bulletins, key=lambda p: _utc(p['issuanceTime'])):
        reports = parse_snow_product(product, wfo)
        parsed += len(reports)
        for report in reports:
            p = report['properties']
            if first <= _utc(p['valid']) <= last:
                selected[(p['valid'], p['lat'], p['lon'], p['typetext'])] = report
    features = sorted(selected.values(), key=lambda r: r['properties']['valid'])
    logging.getLogger(__name__).info(
        'NWS API: %s bulletins, %s parsed snowfall entries, %s unique matching reports',
        len(bulletins), parsed, len(features))
    return {'type': 'FeatureCollection', 'features': features, 'nws_audit': {
        'requested_start': first.isoformat(), 'requested_end': last.isoformat(),
        'issuance_search_end': search_end.isoformat(), 'wfo': wfo,
        'products_checked': len(bulletins), 'snow_entries_parsed': parsed,
        'matching_unique_reports': len(features), 'products': bulletins,
        'coverage_note': 'Experimental; NWS API historical completeness is not guaranteed.',
    }}
