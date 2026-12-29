"""Resolve missing IPO CIKs using local candidates and SEC identity evidence.

Does not modify firmlist50.csv. A match requires a closely matching official
company/former name and a registration filing in the two-year IPO window.
Ticker-only matches are never accepted.
"""
import argparse
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import time
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[1]
FORMS = {'S-1', 'S-1/A', 'F-1', 'F-1/A', 'S-11', 'S-11/A', 'N-2', 'N-2/A', 'SB-2', 'SB-2/A','1-A','1-A/A','1-A POS'}


def name_key(name):
    name = re.sub(r'\bcia\b', 'compania', str(name).lower())
    name = re.sub(r'\b(?:incorporated|inc|corporation|corp|limited|ltd|plc|company|co|the)\b', '', str(name).lower())
    return re.sub(r'[^a-z0-9]', '', name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('/Users/angiewang/Library/CloudStorage/OneDrive-Personal/Research/priv-equity-ipo/sample50/logs/cik_resolutions.json'))
    parser.add_argument('--ticker', help='Recheck a known identifier for one ticker')
    args = parser.parse_args()
    session = requests.Session()
    session.headers['User-Agent'] = 'Angie Wang aw1407@georgetown.edu'
    cache = Path('/Users/angiewang/Library/CloudStorage/OneDrive-Personal/Research/priv-equity-ipo/sample50/cache')
    cache.mkdir(exist_ok=True)
    def get(url, path):
        if path.exists():
            return json.loads(path.read_text())
        time.sleep(.25)
        response = session.get(url, timeout=30)
        response.raise_for_status()
        value = response.json()
        path.write_text(json.dumps(value))
        return value
    try:
        tickers = get('https://www.sec.gov/files/company_tickers.json', cache / 'company_tickers.json')
    except requests.RequestException as error:
        print(f'Current ticker list unavailable; using CUSIP candidates and IPO indexes: {error}', flush=True)
        tickers = {}
    by_ticker = {row['ticker']: int(row['cik_str']) for row in tickers.values()}
    mapping = pd.read_csv(ROOT / 'basedata/cik-cusip-maps.csv', dtype=str)
    mapping['key'] = mapping.cusip8.str.upper().str.zfill(8)
    firms = pd.read_csv(ROOT / 'basedata/firmlist50.csv', dtype=str).drop_duplicates(['ticker', 'offerdate'])
    if args.ticker:
        firms = firms[firms.ticker.eq(args.ticker)].copy()
        firms['cik'] = None
    resolutions, unresolved = [], []
    for _, firm in firms[firms.cik.isna()].iterrows():
        key = str(firm.cusip8).upper().zfill(8)
        candidates = set(pd.to_numeric(mapping.loc[mapping.key.eq(key), 'cik'], errors='coerce').dropna().astype(int))
        if firm.ticker in by_ticker:
            candidates.add(by_ticker[firm.ticker])
        matches = []
        for cik in sorted(candidates):
            try:
                metadata = get(f'https://data.sec.gov/submissions/CIK{cik:010d}.json', cache / f'{cik}.json')
                aliases = [metadata.get('name', '')] + [a['name'] for a in metadata.get('formerNames', [])]
                score, alias = max((SequenceMatcher(None, name_key(firm.firmname), name_key(alias)).ratio(), alias) for alias in aliases)
                if score < .94 or len(name_key(firm.firmname)) < 6:
                    continue
                ipo = pd.to_datetime(firm.offerdate, format='mixed')
                lo, hi = (ipo - pd.DateOffset(years=2)).strftime('%Y-%m-%d'), ipo.strftime('%Y-%m-%d')
                batches = [metadata['filings']['recent']]
                for archive in metadata['filings'].get('files', []):
                    if archive['filingFrom'] <= hi and archive['filingTo'] >= lo:
                        batches.append(get('https://data.sec.gov/submissions/' + archive['name'], cache / archive['name']))
                eligible = [batch['accessionNumber'][i] for batch in batches for i, form in enumerate(batch.get('form', []))
                            if form in FORMS and lo <= batch['filingDate'][i] <= hi]
                if eligible:
                    matches.append(dict(ticker=firm.ticker, offerdate=firm.offerdate, cik=cik,
                                        official_name=metadata['name'], matched_name=alias, name_similarity=score,
                                        registration_accessions=eligible,
                                        source_url=f'https://data.sec.gov/submissions/CIK{cik:010d}.json'))
            except (requests.RequestException, KeyError, ValueError) as error:
                print(f'{firm.ticker} candidate {cik}: {error}', flush=True)
        if len(matches) == 1:
            resolutions.extend(matches)
            print(f'{firm.ticker}: verified CIK {matches[0]["cik"]}', flush=True)
        else:
            unresolved.append(dict(ticker=firm.ticker, offerdate=firm.offerdate, candidates=sorted(candidates),
                                   reason='ambiguous verified matches' if matches else 'no identity-and-date verified candidate'))
        args.output.write_text(json.dumps(dict(resolutions=resolutions, unresolved=unresolved), indent=2) + '\n')
    # Historical tickers and abbreviated names often disappear from current
    # ticker maps. The SEC quarterly master index identifies the actual issuer
    # and registration form at IPO, without relying on a modern ticker match.
    indexed = {}
    remaining = []
    for item in unresolved:
        firm = firms[firms.ticker.eq(item['ticker']) & firms.offerdate.eq(item['offerdate'])].iloc[0]
        ipo = pd.to_datetime(firm.offerdate, format='mixed')
        quarter = pd.Period(ipo, freq='Q')
        candidates = []
        for period in [quarter, quarter - 1]:
            index_key = f'{period.year}Q{period.quarter}'
            if index_key not in indexed:
                path = cache / f'master_{index_key}.idx'
                url = f'https://www.sec.gov/Archives/edgar/full-index/{period.year}/QTR{period.quarter}/master.idx'
                try:
                    if not path.exists():
                        time.sleep(.25)
                        response = session.get(url, timeout=30)
                        response.raise_for_status()
                        path.write_bytes(response.content)
                    rows = []
                    for line in path.read_text(encoding='latin1').splitlines():
                        parts = line.split('|')
                        if len(parts) == 5 and parts[0].isdigit() and parts[2] in FORMS:
                            rows.append(dict(cik=int(parts[0]), name=parts[1], form=parts[2], filed=parts[3], filename=parts[4], index_url=url))
                    indexed[index_key] = rows
                except requests.RequestException as error:
                    print(f'{index_key}: {error}', flush=True)
                    indexed[index_key] = []
            for entry in indexed[index_key]:
                if entry['filed'] > ipo.strftime('%Y-%m-%d'):
                    continue
                original, official = name_key(firm.firmname), name_key(entry['name'])
                score = SequenceMatcher(None, original, official).ratio()
                prefix = min(len(original), len(official)) >= 12 and (official.startswith(original) or original.startswith(official))
                if score >= .92 or prefix:
                    candidates.append((1.0 if original == official else max(score, .94 if prefix else 0), entry))
        scores = {}
        for score, entry in candidates:
            scores[entry['cik']] = max(scores.get(entry['cik'], 0), score)
        ranked = sorted(scores, key=lambda cik: scores[cik], reverse=True)
        if ranked and (len(ranked) == 1 or scores[ranked[0]] - scores[ranked[1]] >= .05):
            cik = ranked[0]
            entries = [entry for score, entry in candidates if entry['cik'] == cik]
            latest = max(entries, key=lambda e: (e['filed'], e['filename']))
            resolutions.append(dict(ticker=firm.ticker, offerdate=firm.offerdate, cik=cik,
                                    official_name=latest['name'], matched_name=latest['name'], name_similarity=scores[cik],
                                    registration_accessions=[Path(e['filename']).stem for e in entries],
                                    registration_source=latest, source_url=latest['index_url']))
            print(f'{firm.ticker}: SEC IPO-period index verified CIK {cik}', flush=True)
        else:
            remaining.append({**item, 'quarterly_index_candidates': ranked,
                              'reason': 'no unique IPO-period SEC index name match'})
        args.output.write_text(json.dumps(dict(resolutions=resolutions, unresolved=remaining + unresolved[unresolved.index(item)+1:]), indent=2) + '\n')
    unresolved = remaining
    args.output.write_text(json.dumps(dict(resolutions=resolutions, unresolved=unresolved), indent=2) + '\n')
    print(f'{len(resolutions)} resolved; {len(unresolved)} unresolved', flush=True)


if __name__ == '__main__':
    main()
