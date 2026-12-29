"""Reshape annual outcomes to IPO-relative columns, t-3 through t+5.

Run from any directory:
    python3 /path/to/exploration/scripts/05b_reshapedata.py
    python3 /path/to/exploration/scripts/05b_reshapedata.py --dry-run

Default input: ../basedata/firmlist50.csv (never modified).
Output: firmlist50_wide.csv. No audit file is created.
One row per CUSIP/IPO-date event, including events without eligible outcomes.
Suffixes use the calendar year containing most reporting-period days minus IPO
year. Actual period dates remain unchanged. Annual rows without starts use a
trailing 365-day approximation only for year assignment; ties keep the end year.
Full annual periods take priority; otherwise retain the longest reported short
operating period without annualization. Calendar-year returns never shift.
Different end dates, starts or accounting bases within a firm-year are flagged
and left blank. Compatible duplicate records merge only nonconflicting values.
Legacy annual rows without starts remain eligible and are flagged in status.
Annual returns are calendar-year returns, independently deduplicated across
ALL source rows using fiscalyear (falling back to fiscalend), as in 05_crsp.py.
IPO/delisting-year returns may cover fewer than twelve months; not annualized.
Excluded rows and ambiguous/missing/conflicting evidence are summarized in the terminal.
"""

import argparse
import csv
from collections import Counter, defaultdict
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parent))
from ipo_controls import CONTROL_FIELDS, controls, add_founding

DATA = Path(__file__).resolve().parents[1] / 'basedata'
FINANCIAL = ['revenue', 'opincome', 'netincome', 'totassets', 'totliabilities',
             'equity', 'opcashflow', 'capex', 'opmargin', 'freecashflow']
OUTCOMES = ['annualreturn', *FINANCIAL]
METADATA = ['fiscalend', 'period_start', 'income_basis', 'accounting_basis',
            'cashflow_unit_assumption', 'revenue_method', 'opincome_method',
            'netincome_method']
PERIOD_FIELDS = {'yrsinceipo', 'fiscalend', 'fiscalyear', 'period_start',
                 'period_type', 'oproa', 'netroa', 'roe', *OUTCOMES, *METADATA}


def date_value(value):
    for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%m/%d/%y'):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except (ValueError, AttributeError):
            pass
    return None


def financial_year(row, end, ipo):
    """Calendar year containing the greatest number of reporting-period days.

    Actual starts take priority. Annual rows lacking starts use a trailing
    365-day interval solely for year assignment; the missing start stays blank.
    Exact ties retain the end year pending review. Returns use calendar years.
    """
    start = date_value(row.get('period_start', ''))
    if start is None and row.get('period_type') == 'annual':
        start = end - timedelta(days=364)
    if start is None or start > end:
        return end.year
    counts = {year: (min(end, date(year, 12, 31)) -
                     max(start, date(year, 1, 1))).days + 1
              for year in range(start.year, end.year + 1)}
    winners = [year for year, days in counts.items() if days == max(counts.values())]
    return winners[0] if len(winners) == 1 else end.year


def integer(value):
    try:
        n = Decimal(value.strip())
        return int(n) if n.is_finite() and n == n.to_integral_value() else None
    except (InvalidOperation, ValueError, AttributeError):
        return None


def suffix(year):
    return f'__tm{-year}' if year < 0 else '__t0' if year == 0 else f'__tp{year}'


def present(value):
    return value.strip() not in ('', '.', 'NA', 'NaN', 'nan')


PERIOD_FIELDS.update({'wide_selected','recovery_evidence','recovery_publication_timing','recovery_fixed_sources','annualreturn_calendar_year','annualreturn_coverage'})


def reshape(rows, fieldnames):
    """Pure transformation; return output rows, header, and review audit."""
    rows, fieldnames=add_founding([dict(r) for r in rows],list(fieldnames))
    fixed = [k for k in fieldnames if k not in PERIOD_FIELDS and k not in CONTROL_FIELDS]
    fixed += CONTROL_FIELDS
    years = range(-3, 6)
    time_fields = [*OUTCOMES, *METADATA, 'annual_status', 'annualreturn_status']
    header = fixed + [k + suffix(y) for y in years for k in time_fields]
    groups, audit = defaultdict(list), []
    for line, row in enumerate(rows, 2):
        if not row.get('cusip', '').strip() or not date_value(row.get('offerdate', '')):
            raise ValueError(f'Row {line}: valid CUSIP and IPO date are required.')
        key = (row['cusip'].strip(), date_value(row['offerdate']))
        groups[key].append((line, row))

    def issue(records, relative_year, variable, reason, values=()):
        first = records[0][1]
        audit.append(dict(cusip=first['cusip'], offerdate=first['offerdate'],
                          ticker=first.get('ticker', ''), relative_year=relative_year,
                          variable=variable, reason=reason,
                          source_rows=';'.join(str(n) for n, _ in records),
                          values=json.dumps(list(values), ensure_ascii=False)))

    def unique(records, field, year='', numeric=False):
        values = list(dict.fromkeys(r.get(field, '').strip() for _, r in records
                                    if present(r.get(field, ''))))
        if numeric:
            parsed = []
            for value in values:
                try:
                    n = Decimal(value)
                    if not n.is_finite():
                        raise InvalidOperation
                    parsed.append(n)
                except InvalidOperation:
                    issue(records, year, field, 'invalid_numeric_value', values)
                    return '', True
            conflict = len(set(parsed)) > 1
        else:
            conflict = len(values) > 1
        if conflict:
            issue(records, year, field, 'conflicting_values', values)
            return '', True
        return (values[0] if values else ''), False

    output = []
    for (_, ipo), records in groups.items():
        result = dict.fromkeys(header, '')
        for field in fixed:
            if field not in CONTROL_FIELDS: result[field], _ = unique(records, field)
        # IPO year follows the actual IPO date; disclose inconsistent source labels.
        for _, r in records:
            if present(r.get('offeryear', '')) and integer(r['offeryear']) != ipo.year:
                issue(records, '', 'offeryear', 'does_not_match_ipo_date', [r['offeryear']])
                break
        if 'offeryear' in result:
            result['offeryear'] = str(ipo.year)
        annual, returns = defaultdict(list), defaultdict(list)
        short = defaultdict(list)
        for line, row in records:
            end = date_value(row.get('fiscalend', ''))
            record_year = integer(row.get('fiscalyear','')) or (end.year if end else None)
            if row.get('period_type') == 'annual':
                if end is None:
                    issue([(line, row)], '', 'fiscalend', 'annual_end_date_unresolved')
                elif -3 <= financial_year(row, end, ipo) - ipo.year <= 5:
                    annual[financial_year(row, end, ipo) - ipo.year].append((line, row))
                else:
                    issue([(line, row)], end.year - ipo.year, 'financials', 'outside_requested_window')
            elif row.get('period_type') in {'quarter', 'six_months', 'other_duration'} and end is not None:
                year = financial_year(row, end, ipo) - ipo.year
                if -3 <= year <= 5 and date_value(row.get('period_start', '')) is not None:
                    short[year].append((line, row))
            elif any(present(row.get(k, '')) for k in FINANCIAL):
                issue([(line, row)], '' if end is None else end.year - ipo.year,
                      'financials', 'nonannual_or_unclassified_period_excluded',
                      [row.get('period_type', '')])
            if present(row.get('annualreturn', '')):
                year = integer(row.get('fiscalyear', ''))
                if year is None and end:
                    year = end.year
                if year is None:
                    issue([(line, row)], '', 'annualreturn', 'return_year_unresolved')
                elif -3 <= year - ipo.year <= 5:
                    returns[year - ipo.year].append((line, row))
                else:
                    issue([(line, row)], year - ipo.year, 'annualreturn', 'outside_requested_window')
        for year in years:
            tag = suffix(year)
            result['annual_status' + tag] = 'no_annual_observation'
            result['annualreturn_status' + tag] = 'not_available'
            rr = returns[year]
            if rr:
                value, conflict = unique(rr, 'annualreturn', year, numeric=True)
                result['annualreturn' + tag] = value
                result['annualreturn_status' + tag] = 'conflict' if conflict else 'calendar_year_available_months'
            aa = annual[year]
            selected = [(line, row) for line, row in aa if row.get('wide_selected') == '1']
            if selected:
                aa = selected
            # Prefer a full annual flow period; otherwise retain the longest
            # reported short operating period, without scaling to twelve months.
            if not any(any(present(row.get(k, '')) for k in ('revenue', 'opincome', 'netincome', 'opcashflow')) for _, row in aa) and short[year]:
                candidates = short[year]
                longest = max((date_value(row['fiscalend']) - date_value(row['period_start'])).days for _, row in candidates)
                aa = [(line, row) for line, row in candidates
                      if (date_value(row['fiscalend']) - date_value(row['period_start'])).days == longest]
            if not aa:
                continue
            ends = {date_value(r['fiscalend']) for _, r in aa}
            starts = set()
            bad_dates = False
            bases = set()
            for _, r in aa:
                if present(r.get('period_start', '')):
                    start = date_value(r['period_start'])
                    if start is None or start > date_value(r['fiscalend']):
                        bad_dates = True
                    else:
                        starts.add(start)
                basis = {r.get(k, '').strip().lower() for k in ('income_basis', 'accounting_basis')}
                explicit = basis - {'', 'unspecified'}
                if len(explicit) > 1:
                    bad_dates = True
                bases.add(tuple(sorted(explicit)))
            # An unspecified basis is not silently equated with predecessor/successor.
            if len(ends) > 1 or len(starts) > 1 or len(bases) > 1 or bad_dates:
                result['annual_status' + tag] = 'ambiguous_period_or_basis'
                issue(aa, year, 'financials', 'ambiguous_period_or_basis',
                      [dict(end=r['fiscalend'], start=r.get('period_start', ''),
                            income_basis=r.get('income_basis', ''),
                            accounting_basis=r.get('accounting_basis', '')) for _, r in aa])
                continue
            result['fiscalend' + tag] = next(iter(ends)).isoformat()
            result['period_start' + tag] = next(iter(starts)).isoformat() if starts else ''
            if len(aa)==1 and aa[0][1].get('wide_selected')=='1':
                result['fiscalend' + tag] = aa[0][1]['fiscalend']
                result['period_start' + tag] = aa[0][1].get('period_start','')
            conflicts = set()
            for field in FINANCIAL:
                value, conflict = unique(aa, field, year, numeric=True)
                result[field + tag] = value
                if conflict:
                    conflicts.add(field)
            for field in METADATA[2:]:
                result[field + tag], _ = unique(aa, field, year)
            # Never retain a ratio computed from an ambiguous component.
            for derived, components in {'opmargin': {'opincome', 'revenue'},
                                        'freecashflow': {'opcashflow', 'capex'}}.items():
                if components & conflicts:
                    result[derived + tag] = ''
                    issue(aa, year, derived, 'component_conflict')
            result['annual_status' + tag] = ('value_conflict' if conflicts else
                                            'annual_start_missing' if not starts else
                                            'annual_partial_start_evidence' if any(not present(r.get('period_start', '')) for _, r in aa) else
                                            'annual')
        for year in years:
            tag=suffix(year);result['opmargin'+tag]=''
            try:
                num=Decimal(result.get('opincome'+tag,''));den=Decimal(result.get('revenue'+tag,''))
                if num.is_finite() and den.is_finite() and den>0: result['opmargin'+tag]=str(num/den)
            except (InvalidOperation,ValueError,TypeError): pass
        result.update(controls(result))
        output.append(result)
    header=[k.replace('opmargin__','opmargin_') for k in header]
    output=[{k.replace('opmargin__','opmargin_'):v for k,v in r.items()} for r in output]
    return output, header, audit


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--input', type=Path, default=DATA / 'firmlist50.csv')
    parser.add_argument('--output', type=Path, default=DATA / 'firmlist50_wide.csv')
    parser.add_argument('--dry-run', action='store_true', help='Print coverage without writing files')
    args = parser.parse_args()
    if args.input.resolve() == args.output.resolve():
        parser.error('Input and output must be different files.')
    with args.input.open(newline='', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        required = {'cusip', 'offerdate', 'period_type', 'fiscalend', *(k for k in OUTCOMES if k!='opmargin')}
        if not required.issubset(reader.fieldnames or []):
            parser.error(f'Missing columns: {sorted(required - set(reader.fieldnames or []))}')
        rows = list(reader)
        output, header, audit = reshape(rows, reader.fieldnames)
    if args.output.exists():
        with args.output.open(newline='', encoding='utf-8-sig') as existing:
            old_reader = csv.DictReader(existing)
            old_columns = [k for k in old_reader.fieldnames if k.split('__')[0] not in {'oproa','netroa','roe'}]
            for k in list(old_columns):
                if k.startswith('opincome__'):
                    name=k.replace('opincome__','opmargin_')
                    if name not in old_columns: old_columns.insert(old_columns.index(k)+1,name)
            old_rows = list(old_reader)
        for field in CONTROL_FIELDS:
            if field not in old_columns: old_columns.append(field)
        if not set(old_columns).issubset(header):
            parser.error('Existing wide file has unsupported columns; refusing to discard them.')
        rank = {(r.get('cik') or r['cusip'],date_value(r['offerdate'])):i for i,r in enumerate(old_rows)}
        output.sort(key=lambda r:rank.get((r.get('cik') or r['cusip'],date_value(r['offerdate'])),len(rank)))
        header = old_columns
        output = [{k:r[k] for k in header} for r in output]
    if not args.dry_run:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        from wide_presentation import display_rows
        output=display_rows(output)
        temp = args.output.with_suffix(args.output.suffix + '.tmp')
        with temp.open('w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=header)
            writer.writeheader()
            writer.writerows(output)
        temp.replace(args.output)
    print(json.dumps(dict(input_rows=len(rows), firms=len(output), columns=len(header),
                          populated_outcomes={suffix(y):sum(present(r.get((k + suffix(y)).replace('opmargin__','opmargin_'),'')) for r in output for k in OUTCOMES) for y in range(-3, 6)},
                          audit_reasons=dict(Counter(r['reason'] for r in audit)),
                          dry_run=args.dry_run, output=str(args.output)), indent=2))


if __name__ == '__main__':
    main()
