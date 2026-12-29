"""Resolve two abbreviated/alternative-form issuers against cached SEC evidence."""
from pathlib import Path
from datetime import datetime
import csv,json,re
ROOT=Path(__file__).resolve().parents[1]
path=ROOT/'logs/cik_resolutions.json'
doc=json.loads(path.read_text());known={(r['ticker'],r['offerdate']) for r in doc['resolutions']}
with (ROOT/'inputs/firmlist50.csv').open() as f:sample={r['Ticker']:r for r in csv.DictReader(f)}
def canonical(s):
 s=re.sub(r'\bcia\b','compania',s.lower())
 s=re.sub(r'\b(?:incorporated|inc|corporation|corp|limited|ltd|plc|company|co|the)\b','',s)
 return re.sub('[^a-z0-9]','',s)
for ticker,cik in [('LOMA',1711375),('XSPL',1717556)]:
 row=sample[ticker];key=(ticker,row['offerdate'])
 if key in known:continue
 metadata=json.loads((ROOT/'cache'/f'{cik}.json').read_text())
 aliases=[metadata['name']]+[r['name'] for r in metadata.get('formerNames',[])]
 match=[a for a in aliases if canonical(a).startswith(canonical(row['IPO name']))]
 assert len(match)==1,(ticker,match)
 entries=[]
 for p in (ROOT/'cache').glob('master_*.idx'):
  for line in p.read_text(encoding='latin1').splitlines():
   parts=line.split('|')
   if len(parts)!=5 or parts[0]!=str(cik):continue
   if parts[2] not in {'F-1','F-1/A','S-1','S-1/A','1-A','1-A/A','1-A POS'}:continue
   if not (row['offerdate'][:4] >= parts[3][:4] >= str(int(row['offeryear'])-2)) or parts[3]>row['offerdate']:continue
   assert canonical(parts[1]).startswith(canonical(row['IPO name'])),(ticker,parts[1])
   year,quarter=p.stem.removeprefix('master_').split('Q')
   entries.append(dict(cik=cik,name=parts[1],form=parts[2],filed=parts[3],filename=parts[4],index_url=f'https://www.sec.gov/Archives/edgar/full-index/{year}/QTR{quarter}/master.idx'))
 assert entries,ticker
 latest=max(entries,key=lambda r:(r['filed'],r['filename']))
 doc['resolutions'].append(dict(ticker=ticker,offerdate=row['offerdate'],cik=cik,official_name=metadata['name'],matched_name=match[0],name_similarity=1.0,registration_accessions=[Path(r['filename']).stem for r in entries],registration_source=latest,source_url=latest['index_url'],resolution_basis='Candidate identifier plus SEC historical-name/prefix match and IPO-window offering filings; Cia expanded to Compania where applicable'))
 known.add(key);print(f'{ticker}: verified {cik} from {latest["form"]} filed {latest["filed"]}')
doc['unresolved']=[r for r in doc['unresolved'] if (r['ticker'],r['offerdate']) not in known]
path.write_text(json.dumps(doc,indent=2))
print(f'{len(doc["resolutions"])} identifiers resolved; {len(doc["unresolved"])} unresolved')
