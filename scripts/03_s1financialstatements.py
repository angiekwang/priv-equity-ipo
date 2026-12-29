"""Save statements from IPO registration filings available by the IPO date.

Includes S-1, F-1, N-2, S-11, SB-2, and their amendments; S-3 is a fallback
for offerings such as tracking stocks. Statements incorporated only by reference
remain explicit source gaps until the referenced document is supplied.

Saves extracted statement HTML by default. Use --dry-run to inspect without writing.
Only statements with resolved units are saved. Source captions and normalized
unit metadata are retained. A dollar presentation without a scale caption can
be labeled explicitly with --assume-unscaled-dollars; it is never called an
explicit disclosure. No units are inferred from amount magnitudes.
"""
from pathlib import Path
from html import escape
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
import hashlib
import random
import re
import pandas as pd
from bs4 import BeautifulSoup
from s1_edgar import find_statement, find_statements, filing_order, primary_document, UNITS
from s1_units import identify_statement_units, annotate_statement_units, filing_unit_context, resolve_statement_units

DIR = Path(__file__).resolve().parents[1]
CSV = DIR / 'basedata/firmlist50.csv'
FILINGS = DIR / 'filings'
STATEMENTS = {
    'balance': 'consolidated_balance_sheet.html',
    'income': 'consolidated_income_statement.html',
    'cashflow': 'consolidated_cash_flow.html',
}
MONTH = r'(?:January|February|March|April|May|June|July|August|September|October|November|December)'
REGISTRATION = re.compile(r'_(?:S-1|F-1|N-2|S-11|SB-2|S-3|1-A|1-A-POS|1-A POS)(?:-A)?_')
SUCCESS = {'explicit', 'explicit_filing_policy', 'reviewed_related_statement', 'assumed_unscaled_dollars', 'assumed_unscaled_currency'}
REVIEWED_UNITS = DIR / 'financial_units_validation/reviewed_units.json'


def reviewed_statement_units(path, kind, units):
    """Apply source-bound, documented unit reviews when a caption is absent."""
    if not REVIEWED_UNITS.exists():
        return units
    reviews = json.loads(REVIEWED_UNITS.read_text())['resolutions']
    review = next((r for r in reviews if r['source_file'] == path.name and kind in r['kinds']), None)
    if not review:
        return units
    if hashlib.sha256(path.read_bytes()).hexdigest() != review['source_sha256']:
        raise ValueError('Reviewed unit source changed: ' + path.name)
    text = re.sub(r'\s+', ' ', BeautifulSoup(primary_document(path.read_text(errors='replace')), 'html.parser').get_text(' ', strip=True))
    if not all(re.sub(r'\s+', ' ', evidence) in text for evidence in review['evidence']):
        raise ValueError('Reviewed unit evidence missing: ' + path.name)
    return {**units, 'status': 'reviewed_related_statement',
            'multiplier': review['multiplier'], 'currency': review['currency'],
            'evidence': review['evidence'], 'review_rationale': review['rationale'],
            'reviewed_source_sha256': review['source_sha256']}


def event_key(record):
    return record['ticker'], record['offerdate']


def registration_files(folder):
    return [path for path in folder.iterdir() if path.is_file() and path.suffix.lower() in ['.htm', '.html', '.txt'] and REGISTRATION.search(path.name)]


def filing_date(path):
    metadata = path.with_name(path.name + '.source.json')
    if metadata.exists():
        source = json.loads(metadata.read_text())
        if source.get('source_file') == path.name and source.get('source_url', '').startswith('https://www.sec.gov/Archives/'):
            date = pd.to_datetime(source.get('filing_date'), errors='coerce')
            if not pd.isna(date):
                return date
    with path.open(encoding='utf-8', errors='replace') as source:
        prefix = source.read(40000)
    match = re.search(r'FILED AS OF DATE:\s*(\d{8})', prefix)
    if match:
        return pd.to_datetime(match[1], format='%Y%m%d', errors='coerce')
    text = re.sub(r'\s+', ' ', BeautifulSoup(prefix, 'html.parser').get_text(' ', strip=True))
    text = re.sub(r'\s+,', ',', text)
    match = re.search(r'as filed.{0,180}?(' + MONTH + r'\s+\d{1,2},?\s+\d{4})', text, re.I)
    return pd.to_datetime(match[1], errors='coerce') if match else pd.NaT


def select_filings(folder, ipo, allow_later=False, allow_undated=False):
    before, later, undated = [], [], []
    for path in registration_files(folder):
        date = filing_date(path)
        if pd.isna(date):
            undated.append((path, date))
        elif date <= ipo:
            before.append((path, date))
        else:
            later.append((path, date))
    before.sort(key=lambda pair: (pair[1], filing_order(pair[0])), reverse=True)
    before.sort(key=lambda pair: '_S-3' in pair[0].name)
    # Optional fallbacks remain behind all filings known to be available at IPO.
    later.sort(key=lambda pair: (pair[1], filing_order(pair[0])))
    undated.sort(key=lambda pair: filing_order(pair[0]), reverse=True)
    return before + (later if allow_later else []) + (undated if allow_undated else [])


def extract_firm(folder, ipo, kinds, allow_later=False, allow_undated=False,
                 assume_unscaled_dollars=True, diagnostics=None):
    sources = select_filings(folder, ipo, allow_later, allow_undated)
    results = {}
    for path, filed in sources:
        pending = [kind for kind in kinds if kind not in results]
        if not pending:
            break
        statements = find_statements(path, pending)
        context = None
        for kind, statement in statements.items():
            units = identify_statement_units(statement)
            if units['status'] == 'units_unresolved':
                if context is None:
                    context = filing_unit_context(primary_document(path.read_text(encoding='utf-8', errors='replace')))
                units = resolve_statement_units(statement, context, False)
                if units['status'] == 'units_unresolved' and assume_unscaled_dollars:
                    units = reviewed_statement_units(path, kind, units)
                if units['status'] == 'units_unresolved' and assume_unscaled_dollars:
                    units = resolve_statement_units(statement, context, True)
            if diagnostics is not None:
                diagnostics.append(dict(kind=kind, source=path.name, **units))
            if units['status'] in SUCCESS:
                results[kind] = (path, filed, annotate_statement_units(statement, units))
    return results


def statement_html(path, filed, ipo, statement):
    date = '' if pd.isna(filed) else filed.strftime('%Y-%m-%d')
    unit_tag = BeautifulSoup(statement, 'html.parser').find(class_='statement-units')
    metadata = ''
    if unit_tag:
        metadata = ''.join(f'<meta name="{name}" content="{escape(unit_tag[attr], quote=True)}">'
                           for name, attr in [('unit-status', 'data-unit-status'),
                                              ('unit-multiplier', 'data-unit-multiplier'),
                                              ('unit-currency', 'data-unit-currency')])
    return ('<!DOCTYPE html><html><head><meta charset="utf-8">'
            f'<meta name="source-filing-date" content="{date}">'
            f'<meta name="ipo-date" content="{ipo:%Y-%m-%d}">'
            f'{metadata}</head><body><p>Source: {escape(path.name)}</p>{statement}</body></html>')


def process_event(task):
    """One audit record per requested firm and statement, including missing CIKs."""
    event, kinds, options = task
    cik, ipo = event['cik'], pd.to_datetime(event['offerdate'], format='mixed', errors='coerce')
    base = {**event, 'ipo_date': '' if pd.isna(ipo) else ipo.strftime('%Y-%m-%d')}
    records = []
    def missing(status):
        return [{**base, 'kind': kind, 'status': status} for kind in kinds]
    if cik is None:
        return missing('missing_cik')
    if pd.isna(ipo):
        return missing('missing_ipo_date')
    folders = sorted(path for path in FILINGS.glob(f'*_{cik:010d}') if path.is_dir())
    if not folders:
        return missing('missing_folder')
    # Prefer the IPO ticker's folder; an alias for the same CIK is a fallback.
    folders.sort(key=lambda p: (not p.name.startswith(event['ticker'] + '_'), p.name))
    folder = next((p for p in folders if registration_files(p)), folders[0])
    if not registration_files(folder):
        paper = [p for p in folder.glob('*.paper') if REGISTRATION.search(p.name)]
        if paper:
            return [{**r, 'folder': str(folder.relative_to(DIR)),
                     'paper_notices': [str(p.relative_to(DIR)) for p in paper]}
                    for r in missing('paper_registration_only')]
        return missing('no_local_registration')
    if not select_filings(folder, ipo, options['allow_later'], options['allow_undated']):
        return missing('no_eligible_registration')
    attempts = []
    results = extract_firm(folder, ipo, kinds, diagnostics=attempts, **options)
    for kind in kinds:
        record = {**base, 'kind': kind, 'folder': str(folder.relative_to(DIR)),
                  'attempts': [a for a in attempts if a['kind'] == kind]}
        if kind not in results:
            record['status'] = 'units_unresolved' if record['attempts'] else 'statement_not_found'
            records.append(record)
            continue
        path, filed, statement = results[kind]
        units = next(a for a in record['attempts'] if a['source'] == path.name)
        record.update(status=units['status'], units=units,
                      source=str(path.relative_to(DIR)),
                      source_date='' if pd.isna(filed) else filed.strftime('%Y-%m-%d'))
        output = folder / STATEMENTS[kind]
        html = statement_html(path, filed, ipo, statement)
        record.update(output=str(output.relative_to(DIR)), write_status='dry_run')
        if not event['dry_run']:
            if output.exists() and output.read_text(encoding='utf-8') == html:
                record['write_status'] = 'unchanged'
            else:
                temporary = output.with_suffix('.tmp.html')
                temporary.write_text(html, encoding='utf-8')
                temporary.replace(output)
                record['write_status'] = 'saved'
            saved = BeautifulSoup(output.read_text(encoding='utf-8'), 'html.parser')
            multiplier = saved.find('meta', attrs={'name': 'unit-multiplier'})
            if not multiplier or multiplier['content'] != str(units['multiplier']):
                raise ValueError(f'Unit metadata failed read-back: {output}')
        records.append(record)
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ticker', help='Limit to one ticker or a comma-separated list')
    parser.add_argument('--limit', type=int, help='Limit the number of CIKs')
    parser.add_argument('--sample-size', type=int, help='Reproducible sample of firms with eligible registration filings')
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--jobs', type=int, default=1, help='Independent filing worker processes')
    parser.add_argument('--audit', type=Path, help='Save full coverage and source unit evidence as JSON')
    parser.add_argument('--retry-audit', type=Path, help='Retry incomplete firms and retain successful records from this audit')
    parser.add_argument('--cik-resolutions', type=Path, help='SEC identity-and-date verified resolutions for missing CIKs')
    parser.add_argument('--assume-unscaled-dollars', action='store_true', default=True,
                        help='Label statements without a scale as assumed unscaled USD (default)')
    parser.add_argument('--require-explicit-units', action='store_false', dest='assume_unscaled_dollars',
                        help='Disable the unscaled USD fallback')
    parser.add_argument('--kind', choices=[*STATEMENTS, 'all'], default='all')
    parser.add_argument('--write', action='store_true', help='Save extracted statements (the default)')
    parser.add_argument('--dry-run', action='store_true', help='Inspect extraction without changing saved statements')
    parser.add_argument('--allow-later-sources', action='store_true')
    parser.add_argument('--allow-undated-sources', action='store_true')
    args = parser.parse_args()
    if args.write and args.dry_run:
        parser.error('--write and --dry-run are mutually exclusive')
    if args.limit is not None and args.limit < 1:
        parser.error('--limit must be positive')
    if args.jobs < 1 or (args.sample_size is not None and args.sample_size < 1):
        parser.error('--jobs and --sample-size must be positive')
    firms = pd.read_csv(CSV, dtype=str)
    firms['ticker'] = firms.ticker.fillna('')
    firms['_cik_source'] = 'firmlist50.csv'
    resolution_path = args.cik_resolutions or DIR / 'financial_units_validation/cik_resolutions.json'
    if resolution_path.exists():
        resolutions = json.loads(resolution_path.read_text())['resolutions']
        for resolution in resolutions:
            mask = (firms.cik.isna() | resolution.get('replace_existing', False)) & firms.ticker.eq(resolution['ticker']) & firms.offerdate.eq(resolution['offerdate'])
            firms.loc[mask, 'cik'] = str(resolution['cik'])
            firms.loc[mask, '_cik_source'] = resolution['source_url']
    elif args.cik_resolutions:
        parser.error(f'CIK resolution file not found: {args.cik_resolutions}')
    if args.ticker:
        firms = firms[firms.ticker.isin(args.ticker.split(','))]
    firms = firms.assign(_cik=pd.to_numeric(firms.cik, errors='coerce'),
                         _ipo=pd.to_datetime(firms.offerdate, format='mixed', errors='coerce'))
    firms = firms.drop_duplicates(['ticker', '_cik', '_ipo'])
    events = [dict(ticker=row.ticker, cik=None if pd.isna(row._cik) else int(row._cik),
                   offerdate=row.offerdate, cik_source=row._cik_source, dry_run=args.dry_run)
              for _, row in firms.sort_values(['_cik', 'ticker'], na_position='last').iterrows()]
    if args.limit:
        events = events[:args.limit]
    if args.sample_size:
        eligible = [event for event in events if event['cik'] is not None and any(
            registration_files(folder) for folder in FILINGS.glob(f'*_{event["cik"]:010d}'))]
        random.Random(args.seed).shuffle(eligible)
        events = []
        for event in eligible:
            ipo = pd.to_datetime(event['offerdate'], format='mixed', errors='coerce')
            folders = FILINGS.glob(f'*_{event["cik"]:010d}')
            if not pd.isna(ipo) and any(select_filings(p, ipo, args.allow_later_sources, args.allow_undated_sources) for p in folders):
                events.append(event)
            if len(events) == args.sample_size:
                break
    kinds = list(STATEMENTS) if args.kind == 'all' else [args.kind]
    previous = []
    if args.retry_audit:
        previous = json.loads(args.retry_audit.read_text(encoding='utf-8'))['records']
        retry_keys = {event_key(r) for r in previous if r['status'] not in SUCCESS}
        known_keys = {event_key(r) for r in previous}
        events = [event for event in events if event_key(event) in retry_keys
                  or event_key(event) not in known_keys or args.ticker]
        selected = {event_key(event) for event in events}
        previous = [r for r in previous if event_key(r) not in selected]
    options = dict(allow_later=args.allow_later_sources, allow_undated=args.allow_undated_sources,
                   assume_unscaled_dollars=args.assume_unscaled_dollars)
    tasks = [(event, kinds, options) for event in events]
    records = []
    def collect(batch):
        records.extend(batch)
        print(f'[{len(records)//len(kinds)}/{len(events)}] {batch[0]["ticker"]}: ' +
              '; '.join(f'{r["kind"]}={r["status"]}' for r in batch), flush=True)
    if args.jobs == 1:
        for task in tasks:
            collect(process_event(task))
    else:
        with ProcessPoolExecutor(max_workers=args.jobs) as pool:
            futures = {pool.submit(process_event, task): task for task in tasks}
            for future in as_completed(futures):
                try:
                    collect(future.result())
                except Exception as error:
                    event = futures[future][0]
                    collect([{**event, 'kind': kind, 'status': 'processing_error',
                              'error': f'{type(error).__name__}: {error}'} for kind in kinds])
    records.extend(previous)
    records.sort(key=lambda r: (r['ticker'], r['offerdate'], r['kind']))
    counts = dict(Counter(r['status'] for r in records))
    summary = dict(firms=len({event_key(r) for r in records}), statements=len(records), statuses=counts,
                   complete=all(r['status'] in SUCCESS for r in records) and bool(records),
                   dry_run=args.dry_run, assume_unscaled_dollars=args.assume_unscaled_dollars)
    summary['input_sha256'] = hashlib.sha256(CSV.read_bytes()).hexdigest()
    if REVIEWED_UNITS.exists():
        summary['reviewed_units_sha256'] = hashlib.sha256(REVIEWED_UNITS.read_bytes()).hexdigest()
    summary['code_sha256'] = {name: hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest()
                              for name in ['03_s1financialstatements.py', 's1_edgar.py', 's1_units.py']}
    if args.audit:
        args.audit.parent.mkdir(parents=True, exist_ok=True)
        args.audit.write_text(json.dumps(dict(summary=summary, records=records), indent=2) + '\n', encoding='utf-8')
    print(json.dumps(summary), flush=True)
    return 0 if summary['complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
