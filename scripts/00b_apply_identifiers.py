"""Apply SEC name/date-verified identifiers to this sample only."""
from pathlib import Path
import csv,json,sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from firmfinancials_io import save_financials
import io
p=ROOT/'basedata/firmlist50.csv'
with p.open(newline='') as f:r=csv.DictReader(f);fields=r.fieldnames;rows=list(r)
res=json.loads((ROOT/'logs/cik_resolutions.json').read_text())
verified={(r['ticker'],r['offerdate']):r for r in res['resolutions']}
for r in rows:
 v=verified.get((r['ticker'],r['offerdate']))
 if v:
  r['cik']=str(v['cik']);r['cik_resolution_status']='SEC_identity_and_ipo_window_verified'
  r['firmname']=v.get('matched_name') or v.get('official_name') or r['firmname']
 else:r['cik']='';r['cik_resolution_status']='unresolved'
b=io.StringIO(newline='');w=csv.DictWriter(b,fieldnames=fields);w.writeheader();w.writerows(rows)
save_financials(p,b.getvalue())
print(f'{len(verified)}/50 identifiers verified. Unresolved: '+', '.join(r['ticker'] for r in rows if not r['cik']))
