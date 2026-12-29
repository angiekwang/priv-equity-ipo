"""Normalize the preserved input and build sample-specific identifier candidates.
Only this sample folder is written. The original project is read-only input.
"""
from pathlib import Path
from datetime import datetime
import csv,collections,json,re,shutil
ROOT=Path(__file__).resolve().parents[1]
ORIGINAL=ROOT.parent
DATA=ROOT/'basedata'
MISSING={'','NA','N/A','.','nan','NaN'}
def clean(x):return '' if x.strip() in MISSING else x.strip()
def date(s):
 for fmt in ['%Y-%m-%d','%m/%d/%y','%m/%d/%Y']:
  try:return datetime.strptime(s,fmt).date().isoformat()
  except ValueError:pass
 raise ValueError(s)
def main():
 with (ROOT/'inputs/firmlist50.csv').open(newline='',encoding='utf-8-sig') as f:sample=list(csv.DictReader(f))
 assert len(sample)==50
 fields=['offerdate','offeryear','firmname','sample_firmname','ticker','cusip','cusip8','cik','naics','isin','permco','gvkey','sic','crsp_perm','pe','pe_name','pe_ownpercent','vc','dual','post_issue_shares','founding','cik_resolution_status','yrsinceipo','fiscalend','fiscalyear','annualreturn','revenue','opincome','netincome','totassets','totliabilities','equity','opcashflow','capex','opmargin','freecashflow','period_start','period_type','income_basis','accounting_basis','cashflow_unit_assumption','revenue_method','opincome_method','netincome_method']
 candidates=collections.defaultdict(set)
 for p in [ORIGINAL/'base_data/cik-cusip-maps.csv',ORIGINAL/'exploration/basedata/cik-cusip-maps.csv']:
  with p.open(newline='',encoding='utf-8-sig') as f:
   for r in csv.DictReader(f):
    if clean(r.get('cik','')):candidates[r['cusip8'].strip().upper().zfill(8)].add(str(int(float(r['cik']))))
 master={}
 with (ORIGINAL/'exploration/basedata/firmfinancials.csv').open() as f:
  for r in csv.DictReader(f):
   if clean(r.get('cik','')):master[r['cusip8'].strip().upper().zfill(8),date(r['offerdate'])]=str(int(float(r['cik'])))
 rows=[];mapping=[]
 for r in sample:
  out=dict.fromkeys(fields,'')
  for old,new in [('IPO name','firmname'),('Ticker','ticker'),('cusip','cusip'),('cusip8','cusip8'),('naics','naics'),('isin','isin'),('CRSP Perm','crsp_perm'),('PE','pe'),('VC','vc'),('Dual','dual'),('Post-issue shares','post_issue_shares'),('Founding','founding')]:out[new]=clean(r[old])
  out['sample_firmname']=out['firmname'];out['offerdate']=date(r['offerdate']);out['offeryear']=str(int(r['offeryear']));out['cusip8']=out['cusip8'].upper().zfill(8);out['cik_resolution_status']='pending_identity_and_date_check'
  key=out['cusip8'];cs=set(candidates[key])
  if clean(r['cik']):cs.add(str(int(float(r['cik']))))
  if (key,out['offerdate']) in master:cs.add(master[key,out['offerdate']])
  for base in [ORIGINAL/'exploration/filings',ORIGINAL/'base_data/ipo_filings']:
   for p in base.glob(out['ticker']+'_*'):
    if p.is_dir() and re.search(r'_\d+$',p.name):cs.add(str(int(p.name.rsplit('_',1)[1])))
  mapping.extend(dict(cik=c,cusip8=key) for c in sorted(cs));rows.append(out)
 with (DATA/'firmlist50.csv').open('w',newline='') as f:
  w=csv.DictWriter(f,fieldnames=fields);w.writeheader();w.writerows(rows)
 with (DATA/'cik-cusip-maps.csv').open('w',newline='') as f:
  w=csv.DictWriter(f,fieldnames=['cik','cusip8']);w.writeheader();w.writerows(mapping)
 print(f'Prepared {len(rows)} firms and {len(mapping)} candidate CUSIP/CIK pairs; all candidate identifiers await verification.')
if __name__=='__main__':main()
