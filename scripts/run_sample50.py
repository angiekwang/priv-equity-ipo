"""Run the isolated 50-firm extraction. WRDS is intentionally not run.
Run from any directory: python /path/to/sample50/scripts/run_sample50.py
Use --skip-download to rerun only the local extraction stages.
"""
from pathlib import Path
from datetime import datetime,timezone
import argparse,csv,json,os,subprocess,sys
ROOT=Path(__file__).resolve().parents[1];SCRIPTS=ROOT/'scripts';LOGS=ROOT/'logs'
def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--skip-download',action='store_true');args=p.parse_args()
 stages=[]
 if not (ROOT/'basedata/firmlist50.csv').exists():stages.append(('prepare','00_prepare_sample.py',[]))
 if not args.skip_download:
  if not (LOGS/'cik_resolutions.json').exists():stages.extend([('resolve_identifiers','resolve_ipo_ciks.py',['--output',str(LOGS/'cik_resolutions.json')]),('special_case_identifiers','00d_resolve_special_cases.py',[]),('apply_identifiers','00b_apply_identifiers.py',[])])
  if (LOGS/'cik_resolutions.json').exists():
   stages.append(('apply_saved_identifiers','00b_apply_identifiers.py',[]))
  stages.extend([('copy_local_filings','00c_copy_filings.py',[]),('download_missing_filings','fetch_missing_s1.py',['--max-files','3','--cik-resolutions',str(LOGS/'cik_resolutions.json'),'--audit',str(LOGS/'source_recovery.json')])])
 stages.extend([
 ('statement_sources','03_s1financialstatements.py',['--jobs','4']),
 ('sic','03a_sic.py',[]),('balance_sheet','04_s1balancesheet.py',[]),
 ('cash_flow','04_s1cashflow.py',[]),
 ('income_statement','04_s1incomestatement.py',['--workers','4','--audit',str(LOGS/'income_diagnostics.csv')]),
 ('stockholder_sources','03_stockholderstable.py',[]),('management_sections','03_s1management.py',[]),
 ('sponsor_classification','05a_privequitydummy.py',[]),('reviewed_period_recovery','09_reviewed_periods.py',[]),('wide_refresh','05b_reshapedata.py',[])])
 status={'started':datetime.now(timezone.utc).isoformat(),'stages':[]};env=os.environ.copy();env['PYTHONDONTWRITEBYTECODE']='1'
 for name,script,argv in stages:
  item={'stage':name,'status':'running','log':str(LOGS/(name+'.log'))};status['stages'].append(item);(LOGS/'run_status.json').write_text(json.dumps(status,indent=2));print('START '+name,flush=True)
  with Path(item['log']).open('w') as log:
   process=subprocess.Popen([sys.executable,'-B',str(SCRIPTS/script),*argv],cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,env=env);item['pid']=process.pid;(LOGS/'run_status.json').write_text(json.dumps(status,indent=2));code=process.wait()
  item.update(returncode=code,status='completed' if code==0 else 'completed_with_source_gaps' if name=='statement_sources' and code==1 else 'failed')
  (LOGS/'run_status.json').write_text(json.dumps(status,indent=2));print('END '+name+' '+item['status'],flush=True)
  if item['status']=='failed':
   print('\n'.join(Path(item['log']).read_text(errors='replace').splitlines()[-12:]),flush=True)
   if name in ['prepare','resolve_identifiers','apply_identifiers']:raise SystemExit(code)
 status['finished']=datetime.now(timezone.utc).isoformat();(LOGS/'run_status.json').write_text(json.dumps(status,indent=2))
 print('SAMPLE50_FINISHED',flush=True)
if __name__=='__main__':main()
