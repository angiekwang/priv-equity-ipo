"""Restrict disclosure extraction to this sample's pre-IPO registration filings."""
from pathlib import Path
import csv,importlib.util
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1]
def eligible_registration_files():
 spec=importlib.util.spec_from_file_location('sample_statement_sources',Path(__file__).with_name('03_s1financialstatements.py'))
 saver=importlib.util.module_from_spec(spec);spec.loader.exec_module(saver)
 seen=set();result=[]
 with (ROOT/'basedata/firmlist50.csv').open() as f:rows=list(csv.DictReader(f))
 for r in rows:
  if not r['cik']:continue
  key=(r['cik'],r['offerdate'])
  if key in seen:continue
  seen.add(key)
  ipo=saver.pd.to_datetime(r['offerdate'],format='mixed')
  for folder in saver.FILINGS.glob(f'*_{int(float(r["cik"])):010d}'):
   result.extend(path for path,filed in saver.select_filings(folder,ipo))
 return sorted(set(result))
