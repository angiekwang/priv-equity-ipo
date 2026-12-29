"""Recover pre-IPO registration sources for identified firms lacking a source.

Uses SEC submissions metadata, preserves existing files and writes a JSON audit.
Uses verified CIK resolutions when supplied and includes equivalent IPO forms.
"""
import argparse
import importlib.util
import json
from pathlib import Path
import time
import pandas as pd
import requests

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('s1_saver', HERE / '03_s1financialstatements.py')
saver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(saver)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--ticker', help='Force additional sources for comma-separated tickers')
    parser.add_argument('--max-files', type=int, default=1, help='Maximum additional sources per firm')
    parser.add_argument('--cik-resolutions', type=Path)
    parser.add_argument('--audit', type=Path, default=Path('/Users/angiewang/Library/CloudStorage/OneDrive-Personal/Research/priv-equity-ipo/sample50/logs/source_recovery.json'))
    args = parser.parse_args()
    session = requests.Session()
    session.headers['User-Agent'] = 'Angie Wang aw1407@georgetown.edu'
    cache = Path('/Users/angiewang/Library/CloudStorage/OneDrive-Personal/Research/priv-equity-ipo/sample50/cache')
    cache.mkdir(exist_ok=True)
    def get(url, target):
        if target.exists():
            return target.read_bytes()
        time.sleep(.25)
        response = session.get(url, timeout=30)
        response.raise_for_status()
        target.write_bytes(response.content)
        return response.content
    def provenance(target, url, filed):
        target.with_name(target.name + '.source.json').write_text(json.dumps(
            dict(source_url=url, filing_date=filed, source_file=target.name), indent=2) + '\n')
    def paper_notice(target):
        return 'AUTO-GENERATED PAPER DOCUMENT' in target.read_text(encoding='utf-8', errors='replace')[:40000]
    firms = pd.read_csv(saver.CSV).drop_duplicates(['ticker', 'offerdate'])
    resolutions = {}
    if args.cik_resolutions:
        for resolution in json.loads(args.cik_resolutions.read_text())['resolutions']:
            resolutions[(resolution['ticker'], resolution['offerdate'])] = resolution
            mask = (firms.cik.isna() | resolution.get('replace_existing', False)) & firms.ticker.eq(resolution['ticker']) & firms.offerdate.eq(resolution['offerdate'])
            firms.loc[mask, 'cik'] = resolution['cik']
    records = []
    for _, firm in firms.iterrows():
        if args.ticker and firm.ticker not in args.ticker.split(','):
            continue
        if pd.isna(firm.cik):
            continue
        cik, ipo = int(firm.cik), pd.to_datetime(firm.offerdate, format='mixed')
        folders = list(saver.FILINGS.glob(f'*_{cik:010d}'))
        if not args.ticker and any(saver.select_filings(folder, ipo) for folder in folders):
            continue
        record = dict(ticker=firm.ticker, cik=cik, ipo_date=ipo.strftime('%Y-%m-%d'))
        try:
            indexed = resolutions.get((firm.ticker, firm.offerdate), {}).get('registration_source')
            if indexed and not args.ticker:
                accession = Path(indexed['filename']).stem
                folder = saver.FILINGS / f'{firm.ticker}_{cik:010d}'
                folder.mkdir(exist_ok=True)
                target = folder / f'{firm.ticker}_{indexed["form"].replace("/", "-")}_{accession}_submission.txt'
                url = 'https://www.sec.gov/Archives/' + indexed['filename']
                get(url, target)
                provenance(target, url, indexed['filed'])
                record.update(status='paper_registration_only' if paper_notice(target) else 'recovered',
                              sources=[dict(source=str(target), source_url=url, filed=indexed['filed'], paper_notice=paper_notice(target))])
                records.append(record)
                args.audit.write_text(json.dumps(records, indent=2) + '\n')
                print(json.dumps(record), flush=True)
                if args.limit and len(records) >= args.limit:
                    break
                continue
            lo = (ipo - pd.DateOffset(years=2)).strftime('%Y-%m-%d')
            hi = ipo.strftime('%Y-%m-%d')
            if indexed and args.ticker:
                batch = {name: [] for name in ['form', 'filingDate', 'accessionNumber', 'primaryDocument']}
                quarter = pd.Period(ipo, freq='Q')
                for period in [quarter, quarter - 1]:
                    index_path = cache / f'master_{period.year}Q{period.quarter}.idx'
                    if index_path.exists():
                        for line in index_path.read_text(encoding='latin1').splitlines():
                            parts = line.split('|')
                            if len(parts) == 5 and parts[0] == str(cik):
                                for name, value in zip(batch, [parts[2], parts[3], Path(parts[4]).stem, '']):
                                    batch[name].append(value)
                submission, batches = {'name': indexed.get('name')}, [batch]
            else:
                submission = json.loads(get(f'https://data.sec.gov/submissions/CIK{cik:010d}.json', cache / f'{cik}.json'))
                batches = [submission['filings']['recent']]
                for archive in submission['filings'].get('files', []):
                    if archive['filingFrom'] <= hi and archive['filingTo'] >= lo:
                        batches.append(json.loads(get('https://data.sec.gov/submissions/' + archive['name'], cache / archive['name'])))
            candidates = []
            forms_in_window = set()
            for batch in batches:
                for i, form in enumerate(batch.get('form', [])):
                    date = batch['filingDate'][i]
                    if lo <= date <= hi:
                        forms_in_window.add(form)
                    if form in ['S-1', 'S-1/A', 'F-1', 'F-1/A', 'N-2', 'N-2/A', 'S-11', 'S-11/A', 'SB-2', 'SB-2/A', 'S-3', 'S-3/A','1-A','1-A/A','1-A POS'] and lo <= date <= hi:
                        candidates.append((date, batch['accessionNumber'][i], form, batch['primaryDocument'][i]))
            # The verified IPO index also supplies complete-submission URLs for
            # legacy amendments whose primaryDocument is absent or unavailable.
            if indexed:
                quarter = pd.Period(ipo, freq='Q')
                for period in [quarter, quarter - 1]:
                    index_path = cache / f'master_{period.year}Q{period.quarter}.idx'
                    if not index_path.exists():
                        continue
                    for line in index_path.read_text(encoding='latin1').splitlines():
                        parts = line.split('|')
                        if len(parts) == 5 and parts[0] == str(cik) and lo <= parts[3] <= hi and parts[2] in ['S-1','S-1/A','F-1','F-1/A','N-2','N-2/A','S-11','S-11/A','SB-2','SB-2/A','S-3','S-3/A','1-A','1-A/A','1-A POS']:
                            candidates.append((parts[3], Path(parts[4]).stem, parts[2], ''))
            if not candidates:
                record['status'] = 'no_preipo_s1_in_sec_metadata'
                record['forms_in_ipo_window'] = sorted(forms_in_window)
                record['sec_company_name'] = submission.get('name')
            else:
                folder = saver.FILINGS / f'{firm.ticker}_{cik:010d}'
                folder.mkdir(exist_ok=True)
                saved = []
                existing = ' '.join(p.name for d in folders for p in d.iterdir())
                for date, accession, form, document in sorted(candidates, reverse=True):
                    if accession in existing:
                        continue
                    filename = f'{firm.ticker}_{form.replace("/", "-")}_{accession}_{Path(document).name if document else "submission.txt"}'
                    target = folder / filename
                    url = (f'https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace("-", "")}/{document}' if document else
                           f'https://www.sec.gov/Archives/edgar/data/{cik}/{accession}.txt')
                    try:
                        get(url, target)
                    except requests.HTTPError as error:
                        if error.response.status_code != 404 or not document:
                            raise
                        target = folder / f'{firm.ticker}_{form.replace("/", "-")}_{accession}_submission.txt'
                        url = f'https://www.sec.gov/Archives/edgar/data/{cik}/{accession}.txt'
                        get(url, target)
                    saved.append(dict(source=str(target), source_url=url, filed=date, paper_notice=paper_notice(target)))
                    existing += ' ' + accession
                    provenance(target, url, date)
                    if len(saved) >= args.max_files:
                        break
                status = ('paper_registration_only' if saved and all(s['paper_notice'] for s in saved) else
                          'recovered' if saved else 'no_additional_s1')
                record.update(status=status, sources=saved)
        except (requests.RequestException, ValueError, KeyError) as error:
            record.update(status='source_recovery_failed', error=str(error))
        records.append(record)
        args.audit.write_text(json.dumps(records, indent=2) + '\n')
        print(json.dumps(record), flush=True)
        # A server-wide access failure will affect all requests; do not hammer SEC.
        if record['status'] == 'source_recovery_failed' and ('403' in record['error'] or 'NameResolution' in record['error']):
            return 1
        if args.limit and len(records) >= args.limit:
            break
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
