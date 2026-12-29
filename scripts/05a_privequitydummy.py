"""Apply the manual IPO-date PE/VC review to the sample financials.

The extract() utility below is retained for reading tables, not for assigning PE.

Default: update all firms with readable ownership tables in place.
Use --tickers DXCM NTRA ... to restrict updates; --dry-run prints results without writing files.
Ownership is in percentage points, before the offering (first stock class if
multiple classes are disclosed). Unknown/less-than-one-percent totals stay blank.
Matches are literal normalized names, not inferred affiliations from footnotes.
"""
from pathlib import Path
import sys

# Resolve the shared writer when imported by filename or run from another directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from firmfinancials_io import save_financials
import argparse
import csv
from decimal import Decimal
import re
import unicodedata
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'basedata'


def clean(text):
    return re.sub(r'\s+', ' ', text).strip()


def normalize(text):
    text = unicodedata.normalize('NFKD', text).casefold().replace('&', ' and ')
    return clean(re.sub(r'[^a-z0-9]+', ' ', text))


def load_names(path):
    # This unquoted comma-separated file contains one name with internal commas.
    text = path.read_text().replace('Welsh, Carson, Anderson & Stowe',
                                    'Welsh Carson Anderson & Stowe')
    return [n.strip().replace('Welsh Carson Anderson & Stowe',
                             'Welsh, Carson, Anderson & Stowe')
            for n in re.split(r'[,\n]', text) if n.strip()]


def table_grid(table):
    """Expand SEC spacer cells, colspans and rowspans into physical columns."""
    pending = {}
    result = []
    for tr in table.find_all('tr'):
        if tr.find_parent('table') is not table:
            continue
        row, col = [], 0
        def inherited():
            nonlocal col
            while col in pending:
                value, remaining = pending.pop(col)
                row.append(value)
                if remaining > 1:
                    pending[col] = (value, remaining - 1)
                col += 1
        for cell in tr.find_all(['td', 'th'], recursive=False):
            inherited()
            value = clean(cell.get_text(' ', strip=True))
            for _ in range(int(cell.get('colspan', 1))):
                row.append(value)
                if int(cell.get('rowspan', 1)) > 1:
                    pending[col] = (value, int(cell.get('rowspan')) - 1)
                col += 1
        inherited()
        result.append(row)
    return result


def holder_cell(row):
    """Return the first nonblank cell; SEC tables may indent holder names."""
    return next((value for value in row if value), '')


def extract(path, names):
    soup = BeautifulSoup(path.read_text(errors='replace'), 'lxml')
    matches, seen, usable = [], set(), False
    previous_cols = None
    multiclass_review = False
    for number, table in enumerate(soup.find_all('table'), 1):
        rows = table_grid(table)
        header = []
        data_start = None
        for i, row in enumerate(rows):
            # A holder row starts with a name and contains separate numeric cells.
            if row and re.search(r'[A-Za-z]', holder_cell(row)) and any(
                re.fullmatch(r'[\d,]+(?:\.\d+)?\s*%?|[*—–-]', x)
                for x in row[1:] if x):
                data_start = i
                break
            header.append(row)
        labels = ' '.join(' '.join(r) for r in header)
        if data_start is None:
            continue
        # Explicit after-only tables are a separate scenario, not additional
        # holdings to add to the before-offering table (e.g. PETC).
        before = re.compile(r'before|prior', re.I)
        after = re.compile(r'after|following', re.I)
        if after.search(labels) and not before.search(labels):
            previous_cols = None
            continue
        percent_cols = sorted({i for r in header for i, x in enumerate(r)
                               if i > 0 and re.search(r'percent|%', x, re.I)})
        if percent_cols and re.search(r'beneficial|common stock|ownership', labels, re.I):
            # Narrow broad percentage bands using lower-level time labels.
            before_cols = [col for col in percent_cols if any(
                col < len(r) and before.search(r[col]) for r in header)]
            if before_cols:
                percent_cols = before_cols
            previous_cols = (percent_cols, max(map(len, rows)))
        elif (previous_cols and not percent_cols and
              max(map(len, rows)) == previous_cols[1] and
              not re.search(r'^\(\d+\)', holder_cell(rows[data_start]))):
            percent_cols = previous_cols[0]
        else:
            previous_cols = None
            continue
        usable = True
        percent_col = percent_cols[0]
        # Colspan labels may start on an empty spacer; use the first data
        # column inside the contiguous first percentage header span.
        span = [percent_col]
        for col in percent_cols[1:]:
            if col != span[-1] + 1:
                break
            span.append(col)
        percent_col = next((col for col in span if any(
            col < len(r) and re.fullmatch(r'\d+(?:\.\d+)?\s*%?|[*—–-]', r[col])
            for r in rows[data_start:])), percent_col)
        for row in rows[data_start:]:
            if not row:
                continue
            # An address does not turn an individual into an institutional holder.
            holder = re.split(r'\bc\s*/\s*o\b|\bcare of\b', holder_cell(row), flags=re.I)[0]
            normalized = ' ' + normalize(holder) + ' '
            found = [name for name in names
                     if ' ' + normalize(name) + ' ' in normalized]
            # Accel-KKR must not also be counted as Accel and KKR.
            found = [n for n in found if not any(n != other and
                     (' ' + normalize(n) + ' ') in (' ' + normalize(other) + ' ')
                     for other in found)]
            if not found:
                continue
            raw = row[percent_col] if percent_col < len(row) else ''
            raw = re.sub(r'\(\d+\)', '', raw).strip().rstrip('%').strip()
            value = Decimal(raw) if re.fullmatch(r'\d+(?:\.\d+)?', raw) else None
            if raw in ('—', '–', '-'):
                value = Decimal(0)
            if value is not None and value > 100:
                value = None
            # A zero in the first class does not imply zero ownership of
            # the issuer: YELP's investors hold Class B instead of Class A.
            # Do not substitute voting power or sum percentages with different
            # class denominators. Keep the dummy/name and request review.
            if value == 0 and re.search(r'class\s*a', labels, re.I) and re.search(
                    r'class\s*b', labels, re.I):
                for col in percent_cols:
                    if col <= percent_col or col >= len(row):
                        continue
                    other = row[col].strip().rstrip('%').strip()
                    if re.fullmatch(r'\d+(?:\.\d+)?', other) and Decimal(other) > 0:
                        multiclass_review = True
                        value = None
                        break

            # Repeated tables/headers should not duplicate the same holding.
            key = (normalize(holder), raw)
            if key in seen:
                continue
            seen.add(key)
            matches.append(dict(names=found, holder=holder, percent=raw,
                                value=value, table=number))
    unique_names = list(dict.fromkeys(n for m in matches for n in m['names']))
    total = sum((m['value'] for m in matches), Decimal(0)) if matches and all(
        m['value'] is not None for m in matches) else None
    status = 'matched' if matches else 'no_name_match' if usable else 'no_readable_table'
    if matches and total is None:
        status = 'review_unknown_percentage'
    # A manager-level holding and its funds can appear in separate tables.
    # Do not add potentially overlapping disclosures (MWE).
    if any(len({m['table'] for m in matches if name in m['names']}) > 1
           for name in unique_names):
        total, status = None, 'review_possible_overlapping_tables'
    if multiclass_review:
        total, status = None, 'review_multiclass_ownership'
    if total is not None and total > 100:
        total, status = None, 'review_total_above_100'
    return dict(pe='1' if matches else '0' if usable else '',
                pe_name='; '.join(unique_names),
                pe_ownpercent=format(total, 'f') if total is not None else '',
                status=status, matches=matches)


def main():
    from pe_backing_review import apply_reviewed, decision
    import io
    parser=argparse.ArgumentParser(description='Apply manual IPO-date PE/VC review for this sample.')
    parser.add_argument('--tickers',nargs='+')
    parser.add_argument('--dry-run',action='store_true')
    parser.add_argument('--csv',type=Path,default=BASE/'firmlist50.csv')
    parser.add_argument('--names',type=Path,help='Legacy compatibility; manual decisions replace name matching.')
    args=parser.parse_args();original=args.csv.read_bytes()
    reader=csv.DictReader(io.StringIO(original.decode('utf-8-sig')));rows=list(reader);fields=reader.fieldnames
    reviewed,fields=apply_reviewed(rows,fields)
    if args.tickers:
        rows=[new if old.get('ticker') in args.tickers else {k:old.get(k,'') for k in fields} for old,new in zip(rows,reviewed)]
    else:rows=reviewed
    events={r['ticker']:decision(r) for r in rows if decision(r) and (not args.tickers or r['ticker'] in args.tickers)}
    for ticker,item in events.items():
        print(ticker,item['pe'] or 'not_applicable',item['vc'] or 'not_applicable',item['pe_vc'] or 'not_applicable',item['pe_name'],item['pe_ownpercent'],item['issuer_type'],sep=' | ')
    if not args.dry_run:
        out=io.StringIO(newline='');writer=csv.DictWriter(out,fieldnames=fields);writer.writeheader();writer.writerows(rows)
        save_financials(args.csv,out.getvalue(),expected_bytes=original)
    print('Manually reviewed firms:',len(events),'No audit files created.')


if __name__ == '__main__':
    main()
