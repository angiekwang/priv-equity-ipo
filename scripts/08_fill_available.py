"""Fill supported blanks in the sample50 wide file; create no audit files.

Use existing SEC companyfacts sources and local WRDS exports. Financial amounts
are USD millions. Existing wide values, columns and row order are preserved.
SEC annual facts take precedence; explicitly flagged standardized Compustat
USD annual data fill remaining gaps. Different reporting end dates are not
combined. Ratios use ending assets/equity, and require positive denominators.
Later historical disclosures are permitted and flagged in period-level data.
CRSP returns use the existing daily CIZ export, without a WRDS connection.
Only source documents, the two sample datasets, and this script are written.
"""
from pathlib import Path
from datetime import date,datetime,timedelta
from decimal import Decimal,InvalidOperation
from collections import defaultdict,Counter
import argparse,csv,hashlib,io,json,math,re,sys,os
ROOT=Path(os.environ.get('SAMPLE50_ROOT', str(Path(__file__).resolve().parents[1])))
PROJECT=next(p for p in ROOT.parents if (p/'base_data').is_dir())
WRDS=PROJECT/'pilots/wrds_export_request/received'
DATA=ROOT/'basedata'
CORE=['revenue','opincome','netincome','totassets','totliabilities','equity','opcashflow','capex']
DERIVED=['opmargin','freecashflow']
YEARS=range(-3,6)
STOCKS={'totassets','totliabilities','equity'}
TAGS={
 'revenue':['RevenueFromContractWithCustomerExcludingAssessedTax','Revenues','SalesRevenueNet','SalesRevenueGoodsNet','RevenueFromContractWithCustomerIncludingAssessedTax','Revenue','RevenueFromSaleOfGoods','RevenueFromRenderingOfServices'],
 'opincome':['OperatingIncomeLoss','ProfitLossFromOperatingActivities'],
 'netincome':['ProfitLoss','NetIncomeLoss','ProfitLossAttributableToOwnersOfParent'],
 'totassets':['Assets'], 'totliabilities':['Liabilities'],
 'equity':['StockholdersEquity','StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest','EquityAttributableToOwnersOfParent','Equity'],
 'opcashflow':['NetCashProvidedByUsedInOperatingActivities','CashFlowsFromUsedInOperatingActivities'],
 'capex':['PaymentsToAcquirePropertyPlantAndEquipment','PurchaseOfPropertyPlantAndEquipment','PaymentsToAcquirePropertyPlantAndEquipmentClassifiedAsInvestingActivities'],
}
COMPU={'revenue':'revt','opincome':'oiadp','netincome':'ni','totassets':'at','totliabilities':'lt','equity':'seq','opcashflow':'oancf','capex':'capx'}
FORMS={'10-K','10-K/A','20-F','20-F/A','40-F','40-F/A','S-1','S-1/A','F-1','F-1/A','1-A','1-A/A','N-2','N-2/A','S-11','S-11/A','N-CSR','N-CSR/A'}
EVIDENCE_FIELDS=['wide_selected','recovery_evidence','recovery_publication_timing','recovery_fixed_sources','annualreturn_calendar_year','annualreturn_coverage']


import importlib.util
_spec=importlib.util.spec_from_file_location('sample_period_policy',ROOT/'scripts/05b_reshapedata.py')
_period_policy=importlib.util.module_from_spec(_spec);_spec.loader.exec_module(_period_policy)
def assigned_year(start,end,ipo):
 return _period_policy.financial_year({'period_start':start.isoformat() if start else '', 'period_type':'annual'},end,ipo)

def read(path):
 with path.open(newline='',encoding='utf-8-sig') as f:
  r=csv.DictReader(f);rows=list(r)
  if path.name.endswith('_wide.csv'):
   rows=[{k:('' if str(v).strip() in {'NA','NaN','nan','.'} else v) for k,v in row.items()} for row in rows]
  return rows,r.fieldnames

def dt(s):
 if not s:return None
 for fmt in ['%Y-%m-%d','%m/%d/%y','%m/%d/%Y']:
  try:return datetime.strptime(str(s).strip(),fmt).date()
  except ValueError:pass
 return None

def n(s):
 try:
  v=Decimal(str(s).strip());return v if v.is_finite() else None
 except (InvalidOperation,ValueError):return None

def nonblank(s):return s is not None and str(s).strip() not in {'','.','NA','NaN','nan'}
def cik(s):return str(int(float(s))) if nonblank(s) else ''
def suffix(y):return '__tm'+str(-y) if y<0 else '__t0' if y==0 else '__tp'+str(y)
def text(v):return format(v,'f').rstrip('0').rstrip('.') if '.' in format(v,'f') else format(v,'f')
def unique(values):
 vs={str(v).strip() for v in values if nonblank(v)}
 return next(iter(vs)) if len(vs)==1 else ''


def primary_balance_fallback(path, filed, ticker):
 from bs4 import BeautifulSoup
 soup=BeautifulSoup(path.read_text(errors='replace'),'lxml')
 candidates=[]
 for table in soup.find_all('table'):
  body=' '.join(table.stripped_strings)
  if len(body)>30000:continue
  if any(re.match(r'\s*total\s+assets\s*[:.]?\s*\$?\s*\d', ' '.join(tr.stripped_strings), re.I) for tr in table.find_all('tr')) and any(re.match(r'\s*total\s+liabilities\s*[:.]?\s*\$?\s*\d', ' '.join(tr.stripped_strings), re.I) for tr in table.find_all('tr')):candidates.append((len(body),table))
 if not candidates:return []
 smallest=min(n for n,t in candidates);results=[]
 for length,table in candidates:
  if length>smallest*1.5:continue
  prior=' '.join(reversed([str(x).strip() for x in table.find_all_previous(string=True,limit=45)]))
  context=prior[-2500:]+' '+' '.join(table.stripped_strings)[:700]
  month=r'(?:January|February|March|April|May|June|July|August|September|October|November|December)'
  dates=[]
  for v in re.findall(month+r'\s+\d{1,2},?\s+20\d{2}',context,re.I):
   try:d=datetime.strptime(v.replace(',',''),'%B %d %Y').date()
   except ValueError:continue
   if d<=filed and (filed-d).days<=550:dates.append(d)
  # This fallback handles only a single-date, single-value-column balance.
  if not dates:continue
  end=max(dates);values={};bad=False
  headers=' '.join(table.stripped_strings)[:450]
  funds=re.findall(r'\((JMF|JMLP)\)',headers)
  fund_index=funds.index(ticker) if ticker in funds and len(funds)==len(set(funds)) else None
  for tr in table.find_all('tr'):
   cells=[' '.join(c.stripped_strings) for c in tr.find_all(['td','th'],recursive=False)]
   if not cells:continue
   combined=' '.join(cells).replace('\xa0',' ')
   match=re.match(r'\s*(TOTAL\s+ASSETS|TOTAL\s+LIABILITIES|TOTAL\s+NET\s+ASSETS|NET\s+ASSETS|TOTAL\s+TRUST\s+CORPUS|TRUST\s+CORPUS)\s*[:.]?\s*(.*)',combined,re.I)
   if not match:continue
   label=re.sub(r'\s+',' ',match[1].lower());tail=match[2]
   if not re.match(r'\s*\$?\s*\(?-?\d',tail):continue
   amounts=re.findall(r'\(?-?\d[\d,]*(?:\.\d+)?\)?',tail)
   if len(amounts)!=1 and not (fund_index is not None and len(amounts)==len(funds)):bad=True;continue
   raw=amounts[fund_index] if fund_index is not None and len(amounts)==len(funds) else amounts[0];value=Decimal(raw.replace(',','').replace('(','-').replace(')',''))
   metric='totassets' if label=='total assets' else 'totliabilities' if label=='total liabilities' else 'equity'
   if metric in values and values[metric]!=value:bad=True
   values[metric]=value
  if bad or not all(k in values for k in ['totassets','totliabilities','equity']):continue
  scale,unit,error=_RAW_BS.identify_units(context)
  if scale is None:continue
  if abs(values['totassets']-values['totliabilities']-values['equity'])>Decimal('2'):continue
  result={'fiscalend':end.isoformat(),'tolerance':float(Decimal('2')*Decimal(str(scale))),'mezzanine':0,'noncontrolling':0}
  result.update({k:float(v*Decimal(str(scale))) for k,v in values.items()})
  results.append(result)
 return results


_RAW_BS=None

def raw_annual_balances(firm):
 global _RAW_BS
 if firm['ticker'] not in {'FTT','GBAB','CBA','JMLP','PRT'}:return []
 if _RAW_BS is None:
  import importlib.util
  sys.path.insert(0,str(ROOT/'scripts'))
  spec=importlib.util.spec_from_file_location('sample_recovery_balance',ROOT/'scripts/04_s1balancesheet.py')
  _RAW_BS=importlib.util.module_from_spec(spec);spec.loader.exec_module(_RAW_BS)
  old_equity=_RAW_BS.is_equity
  _RAW_BS.is_equity=lambda label:old_equity(label) or bool(re.fullmatch(r'(?:total )?net assets(?: applicable to (?:common|shareholders).*)?|(?:total )?trust corpus',label))
  old_units=_RAW_BS.identify_units
  def fund_units(caption):
   scale,unit,error=old_units(caption)
   if error=='units_unresolved':return .000001,'assumed unscaled USD for complete US fund/trust primary balance statement',''
   return scale,unit,error
  _RAW_BS.identify_units=fund_units
 result=[];folder=ROOT/'filings'/f'{firm["ticker"]}_{int(firm["cik"]):010d}'
 for path in sorted(folder.iterdir()):
  if path.suffix.lower() not in {'.htm','.html','.txt'} or not re.search(r'_(?:N-CSR|10-K)(?:-A)?_\d{4}-\d{2}-\d{2}_',path.name):continue
  match=re.search(r'_(\d{4}-\d{2}-\d{2})_',path.name);filed=dt(match[1]);form='N-CSR' if '_N-CSR' in path.name else '10-K'
  try:records=_RAW_BS.extract_file(path,original=True,firm_name=firm['firmname'],latest_date=_RAW_BS.pd.Timestamp(f'{ipo_year(firm)+5}-12-31'))
  except (ValueError,TypeError,IndexError,KeyError) as e:
   print('RAW_BALANCE_UNRESOLVED',firm['ticker'],path.name,type(e).__name__,flush=True);continue
  if not records:records=primary_balance_fallback(path,filed,firm['ticker'])
  for r in records:
   end=dt(r['fiscalend'])
   if not end or not -3<=end.year-ipo_year(firm)<=5 or r.get('conflict') or r.get('extraction_error'):continue
   if all(k in r for k in ['totassets','totliabilities','equity']):
    residual=r['totassets']-r['totliabilities']-r['equity']-r.get('mezzanine',0)-r.get('noncontrolling',0)
    if abs(residual)>r.get('tolerance',.000001):continue
   for metric in ['totassets','totliabilities','equity']:
    if metric not in r or (metric!='equity' and r[metric]<0):continue
    result.append((metric,dict(value=Decimal(str(r[metric])),start=None,end=end,filed=filed,priority=0,tag='primary_fund_or_trust_balance:'+metric,form=form,accession='',source=str(path.relative_to(ROOT)),currency='USD',method='reported_annual_primary_balance',unit_policy='Explicit units where available; otherwise unscaled USD assumption for US fund/trust primary statement; net assets/trust corpus represent equity capital')))
 print('RAW_BALANCE_VALUES',firm['ticker'],len(result),flush=True)
 return result

def sec_facts(firm):
 path=ROOT/'cache'/f'companyfacts_{int(firm["cik"]):010d}.json'
 facts=defaultdict(lambda:defaultdict(list));annual_periods=set();all_currencies=set()
 doc=json.loads(path.read_text()) if path.exists() else {'facts':{}}
 for metric,tags in TAGS.items():
  for taxonomy in ['us-gaap','ifrs-full']:
   for priority,tag in enumerate(tags):
    entry=doc.get('facts',{}).get(taxonomy,{}).get(tag,{})
    for currency,values in entry.get('units',{}).items():
     all_currencies.add(currency)
     if currency!='USD':continue
     for x in values:
      end,start,filed=dt(x.get('end')),dt(x.get('start')),dt(x.get('filed'))
      if not end or not filed or x.get('form') not in FORMS or n(x.get('val')) is None:continue
      if metric in STOCKS:
       if start:continue
      elif not start or not 350<=(end-start).days+1<=380:continue
      else:annual_periods.add((start,end))
      val=n(x['val'])/Decimal(1000000)
      if metric=='capex':val=abs(val)
      facts[end][metric].append(dict(value=val,start=start,end=end,filed=filed,priority=priority,tag=taxonomy+':'+tag,form=x['form'],accession=x.get('accn',''),source=str(path.relative_to(ROOT)),currency='USD',method='reported_SEC_XBRL'))
 for metric,record in raw_annual_balances(firm):
  facts[record['end']][metric].append(record)
  annual_periods.add((None,record['end']))
 return facts,annual_periods,all_currencies


def choose_fact(items,start=None):
 if start:items=[x for x in items if x['start'] is None or x['start']==start]
 if not items:return None
 # Earliest public disclosure, then preferred tag; ambiguous identical-source values withheld.
 best=min(items,key=lambda x:(x['filed'],x['priority']))
 same=[x for x in items if (x['filed'],x['priority'],x['accession'])==(best['filed'],best['priority'],best['accession'])]
 return best if len({x['value'] for x in same})==1 else None


def fixed_sources(wide):
 ccm,_=read(WRDS/'03_ccm_link_history.csv');history,_=read(WRDS/'04_crsp_security_history.csv');sdc,_=read(WRDS/'24a_sdc_ipos_2010_2019.csv')
 evidence={};lives={}
 for firm in wide:
  perm=firm['crsp_perm'];ipo=dt(firm['offerdate']);key=cik(firm['cik']);ev={}
  links=[x for x in ccm if x['LPERMNO']==perm and (not x['cik'] or cik(x['cik'])==key) and x['LINKTYPE'] in {'LC','LU'} and x['LINKPRIM'] in {'P','C'}]
  dated=[x for x in links if (dt(x['LINKDT']) is None or dt(x['LINKDT'])<=ipo+timedelta(days=30)) and (dt(x['LINKENDDT']) is None or dt(x['LINKENDDT'])>=ipo-timedelta(days=30))]
  value=unique(x['GVKEY'] for x in dated or links)
  if value and not firm['gvkey']:firm['gvkey']=value.zfill(6);ev['gvkey']={'source':'local_WRDS/03_ccm_link_history.csv','permno':perm,'basis':'IPO-window primary CCM link' if dated else 'unique primary CCM link'}
  hh=[x for x in history if x['permno']==perm]
  starts=[dt(x['securitybegdt']) for x in hh if dt(x['securitybegdt'])];ends=[dt(x['securityenddt']) for x in hh if dt(x['securityenddt'])]
  if starts and ends:lives[perm]=(min(starts),max(ends))
  atipo=[x for x in hh if dt(x['secinfostartdt']) and dt(x['secinfostartdt'])<=ipo+timedelta(days=14) and (not dt(x['secinfoenddt']) or dt(x['secinfoenddt'])>=ipo-timedelta(days=14))]
  for field,source_field in [('permco','permco'),('naics','naics'),('sic','siccd')]:
   eligible=atipo
   value=unique(x.get(source_field,'') for x in eligible)
   if value in {'0','0000','000000','NOAVAIL'}:value=''
   if value and not firm.get(field):firm[field]=value;ev[field]={'source':'local_WRDS/04_crsp_security_history.csv','permno':perm,'basis':'security record at/near IPO'}
  matches=[]
  for x in sdc:
   code=x['CUSIP9'].strip().upper()
   if code.isdigit():code=code.zfill(9)
   if code[:8]!=firm['cusip8']:continue
   deal=dt(x['MASTER_DEAL_DATE'])
   if x['IPO']=='Yes' and deal and abs((deal-ipo).days)<=14:matches.append(x)
  value=unique(x['ISIN'] for x in matches)
  if value and len(value)==12 and not firm['isin']:firm['isin']=value;ev['isin']={'source':'local_WRDS/24a_sdc_ipos_2010_2019.csv','basis':'IPO deal, exact security CUSIP8, date within 14 days'}
  evidence[perm]=ev
 return evidence,lives



def recover_ownership(wide,metadata):
 import importlib.util
 spec=importlib.util.spec_from_file_location('sample_ownership',ROOT/'scripts/05a_privequitydummy.py')
 module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
 aliases={'AVGR':['Lucas Venture','Black Diamond'],'BITA':['Proudview'],'CBF':['Crestview','Oak Hill'],'CHUY':['Goode Partners'],'GSHTU':['Gores Sponsor II'],'KYTH':['Versant'],'LVGO':['General Catalyst'],'MMI':['Phoenix Investments'],'NRX':['Care Capital'],'OOMA':['Worldview'],'PDD':['Banyan'],'PFMT':['Parthenon'],'TUBE':['Trinity'],'VICI':['Canyon'],'RNDY':['Norwest']}
 for firm in wide:
  if firm['ticker'] not in aliases or firm.get('pe_ownpercent') or not firm.get('pe_name'):continue
  path=ROOT/'filings'/f'{firm["ticker"]}_{int(firm["cik"]):010d}'/'stockholders.html'
  if not path.exists():continue
  result=module.extract(path,aliases[firm['ticker']])
  deduplicated=False
  if firm['ticker']=='RNDY' and result['status']=='review_possible_overlapping_tables':
   mm=result['matches']
   if len(mm)==2 and {x['percent'] for x in mm}=={'7.1'} and all('(4)' in x['holder'] for x in mm):
    result['status']='matched';result['pe_ownpercent']='7.1';deduplicated=True
  if result['status']=='matched' and result['pe_ownpercent']:
   firm['pe_ownpercent']=result['pe_ownpercent']
   metadata[firm['crsp_perm']]['pe_ownpercent']={'source':str(path.relative_to(ROOT)),'method':'sum_nonoverlapping_preoffering_holder_rows_matching_existing_sponsor_names','duplicate_holding_review':'same Norwest funds, same footnote (4), same 7.1 percent; counted once' if deduplicated else '', 'aliases':aliases[firm['ticker']],'matches':[{k:v for k,v in m.items() if k!='value'} for m in result['matches']]}
   print('OWNERSHIP_RECOVERED',firm['ticker'],firm['pe_ownpercent'],flush=True)


def compustat():
 rows,_=read(WRDS/'07_compustat_annual.csv');out=defaultdict(list)
 for r in rows:
  if r['cik'] and r['consol']=='C' and r['datafmt']=='STD' and r['indfmt']=='INDL' and dt(r['datadate']):out[cik(r['cik'])].append(r)
 return out


def daily_returns(wide,lives):
 """Compound complete available calendar-year CIZ histories; do not annualize."""
 import pyarrow as pa
 import pyarrow.csv as pcsv
 import pyarrow.compute as pc
 market,_=read(WRDS/'09_crsp_daily_market.csv');calendar=sorted({dt(x['dlycaldt']) for x in market if dt(x['dlycaldt'])})
 periods={r['crsp_perm']:(int(r['offeryear'])-3,int(r['offeryear'])+5) for r in wide}
 selected=pa.array(list(periods),type=pa.string());data=defaultdict(dict);conflicts=set()
 columns=['PERMNO','DlyCalDt','DlyRet','DlyRetMissFlg']
 stream=pcsv.open_csv(WRDS/'08_crsp_daily_ciz.csv',read_options=pcsv.ReadOptions(block_size=8*1024*1024),convert_options=pcsv.ConvertOptions(include_columns=columns,column_types={k:pa.string() for k in columns}))
 scanned=0
 for batch in stream:
  scanned+=batch.num_rows
  match=pc.is_in(batch.column('PERMNO'),value_set=selected);part=batch.filter(match)
  for r in part.to_pylist():
   perm=r['PERMNO'];day=dt(r['DlyCalDt'])
   if not day or not periods[perm][0]<=day.year<=periods[perm][1]:continue
   value=n(r['DlyRet'])
   if day in data[perm]:
    old=data[perm][day][0]
    if old is not None and value is not None and old!=value:conflicts.add((perm,day.year))
    if old is not None:continue
   data[perm][day]=(value,r['DlyRetMissFlg'])
  if scanned%500000<batch.num_rows:print(f'CRSP source scan: {scanned:,} rows',flush=True)
 out={};reasons=Counter()
 for firm in wide:
  perm=firm['crsp_perm'];beg,finish=lives.get(perm,(date.min,date.max))
  for rel in YEARS:
   year=int(firm['offeryear'])+rel;first,last=max(date(year,1,1),beg),min(date(year,12,31),finish)
   if first>last:reasons['outside_security_trading_life']+=1;continue
   expected=[d for d in calendar if first<=d<=last]
   if not expected:reasons['no_market_calendar_coverage']+=1;continue
   observed={d:v for d,v in data[perm].items() if d.year==year}
   if (perm,year) in conflicts:reasons['conflicting_daily_returns']+=1;continue
   if any(d not in observed for d in expected):reasons['incomplete_daily_history']+=1;continue
   values=[];bad=False
   for day in expected:
    value,flag=observed[day]
    if value is None:
     if day==expected[0] and beg.year==year and day>=beg and (day-beg).days<=7:continue
     bad=True;break
    if value < -1:bad=True;break
    values.append(value)
   if bad or not values:reasons['missing_or_invalid_daily_return']+=1;continue
   product=Decimal(1)
   for v in values:product*=1+v
   result=product-1
   check=math.prod(1+float(v) for v in values)-1
   assert abs(float(result)-check)<=1e-7*max(1,abs(check))
   out[perm,year]={'value':result,'source':'local_WRDS/08_crsp_daily_ciz.csv','trading_start':expected[0].isoformat(),'trading_end':expected[-1].isoformat(),'daily_returns':len(values),'method':'compounded_CIZ_total_returns','partial_year':beg.year==year or finish.year==year}
 print('CRSP available calendar-year returns:',len(out),'unfilled reasons:',dict(reasons),flush=True)
 return out


def main():
 parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--skip-returns',action='store_true');parser.add_argument('--dry-run',action='store_true');args=parser.parse_args()
 wide_path=DATA/'firmlist50_wide.csv';long_path=DATA/'firmlist50.csv'
 original_wide=wide_path.read_bytes();original_long=long_path.read_bytes()
 wide,wide_fields=read(wide_path);long,long_fields=read(long_path)
 before=[dict(r) for r in wide];prior_evidence={}
 for r in long:
  if r.get('wide_selected')=='1' and r.get('fiscalyear'):
   prior_evidence[r['cusip'],r['offerdate'],int(float(r['fiscalyear']))]=json.loads(r.get('recovery_evidence') or '{}')
 fixed=[k for k in wide_fields if '__' not in k]
 new_fields=[k for k in EVIDENCE_FIELDS if k not in long_fields];long_fields=long_fields+new_fields
 for r in long:
  for k in new_fields:r[k]=''
 metadata,lives=fixed_sources(wide)
 for row in long:
  perm=row.get('crsp_perm','')
  if perm in metadata and row.get('recovery_fixed_sources'):
   metadata[perm]={**json.loads(row['recovery_fixed_sources']),**metadata[perm]}
 recover_ownership(wide,metadata);comp=compustat();returns={} if args.skip_returns else daily_returns(wide,lives)
 reasons=Counter();filled=Counter();selection={};source_counts=Counter();foreign=[];year_gaps=defaultdict(list)
 for firm in wide:
  perm=firm['crsp_perm'];ipo=dt(firm['offerdate']);key=cik(firm['cik']);facts,periods,currencies=sec_facts(firm)
  cr=[dict(r) for r in comp[key]]
  sec_ends={end for start,end in periods}
  for row in cr:
   nominal=dt(row['datadate']);near=[end for end in sec_ends if abs((end-nominal).days)<=7]
   row['_source_datadate']=row['datadate']
   if len(near)==1:row['datadate']=near[0].isoformat()
  if cr and not any(r['curcd']=='USD' for r in cr):foreign.append(firm['ticker'])
  for rel in YEARS:
   tag=suffix(rel);year=ipo.year+rel;ev=dict(prior_evidence.get((firm['cusip'],firm['offerdate'],year),{}));candidate_ends=set()
   for start,end in periods:
    if assigned_year(start,end,ipo)==year:candidate_ends.add(end)
   metadata_path=ROOT/'cache'/f'{int(firm["cik"])}.json'
   fiscal_mmdd=json.loads(metadata_path.read_text()).get('fiscalYearEnd','') if metadata_path.exists() else ''
   for point,metrics in facts.items():
    if assigned_year(None,point,ipo)==year and point.strftime('%m%d')==fiscal_mmdd and any(x['form'].startswith('N-CSR') for items in metrics.values() for x in items):candidate_ends.add(point)
   for r in cr:
    if assigned_year(None,dt(r['datadate']),ipo)==year and r['curcd']=='USD' and any(nonblank(r.get(k,'')) for k in COMPU.values()):candidate_ends.add(dt(r['datadate']))
   anchored=dt(firm.get('fiscalend'+tag,''))
   end=anchored if anchored else next(iter(candidate_ends)) if len(candidate_ends)==1 else None
   if not end:
    reason='multiple_annual_end_dates' if candidate_ends else 'no_USD_annual_source_for_year'
    reasons[reason]+=1;year_gaps[firm['ticker']].append(f'{year}:{reason}')
   start=dt(firm.get('period_start'+tag,''))
   if end and not start:
    starts={a for a,b in periods if b==end}
    if len(starts)==1:start=next(iter(starts))
   current=[r for r in cr if dt(r['datadate'])==end and r['curcd']=='USD'] if end else []
   # Prefer a unique GVKEY matching the historical CCM link.
   if firm.get('gvkey'):
    current=[r for r in current if r['gvkey'].zfill(6)==firm['gvkey'].zfill(6)]
   if len(current)>1:
    signatures={tuple(r.get(k,'') for k in COMPU.values()) for r in current}
    if len(signatures)>1:current=[];reasons['conflicting_Compustat_records']+=1
   comp_row=current[0] if current else None
   prev=[]
   if comp_row:
    prev=[dt(r['datadate']) for r in cr if r['gvkey']==comp_row['gvkey'] and r['curcd']=='USD' and nonblank(r['at']) and dt(r['datadate'])<end and 350<=(end-dt(r['datadate'])).days<=380]
   if not start and len(set(prev))==1:start=prev[0]+timedelta(days=1)
   financial_sic=6000<=int(firm.get('sic') or 0)<=6799
   for metric in CORE:
    column=metric+tag
    if nonblank(firm.get(column,'')) or not end:continue
    # Preserve the user-approved reconstruction in 09_reviewed_periods.py; do not substitute a database definition.
    if firm['ticker']=='EPRT' and year in {2016,2017} and metric=='opincome':continue
    chosen=choose_fact(facts[end][metric],start=start) if metric in facts[end] else None
    if chosen:
     firm[column]=text(chosen['value']);e={k:(v.isoformat() if isinstance(v,date) else text(v) if isinstance(v,Decimal) else v) for k,v in chosen.items()};e['retrospective']=chosen['filed']>ipo and rel<0;ev[metric]=e;filled[metric]+=1;source_counts['SEC_XBRL']+=1;continue
    if not comp_row or (metric not in STOCKS and not start):continue
    # An annual database flow cannot fill an inception/transition-period cell.
    if metric not in STOCKS and start and (end-start).days<350:continue
    # Do not invent an industrial revenue/operating-income definition for funds/banks.
    if financial_sic and metric in {'revenue','opincome'}:continue
    value=n(comp_row.get(COMPU[metric],''))
    if value is None:continue
    if metric=='capex':value=abs(value)
    firm[column]=text(value);ev[metric]={'value':text(value),'source':'local_WRDS/07_compustat_annual.csv','tag':COMPU[metric],'currency':'USD','method':'Compustat_standardized_USD','filed':'not_available_in_export','not_point_in_time':True,'end':end.isoformat(),'start':start.isoformat() if start else '', 'source_datadate':comp_row.get('_source_datadate',''),'date_alignment':'unique SEC annual end within seven days of standardized database date'};filled[metric]+=1;source_counts['Compustat_USD']+=1
   has_financial=any(nonblank(firm.get(k+'_'+tag.lstrip('_') if k=='opmargin' else k+tag,'')) for k in CORE)
   if end and has_financial and not firm.get('fiscalend'+tag):firm['fiscalend'+tag]=end.isoformat();filled['fiscalend']+=1
   if start and has_financial and not firm.get('period_start'+tag):firm['period_start'+tag]=start.isoformat();filled['period_start']+=1
   for result,num,den in [('opmargin','opincome','revenue')]:
    if nonblank(firm.get((result+'_'+tag.lstrip('_') if result=='opmargin' else result+tag),'')):continue
    a,b=n(firm.get(num+tag,'')),n(firm.get(den+tag,''))
    if a is not None and b is not None and b>0:
     firm[(result+'_'+tag.lstrip('_') if result=='opmargin' else result+tag)]=text(a/b);filled[result]+=1;ev[result]={'method':'derived_on_same_annual_end','formula':num+'/'+den}
    elif a is not None and b is not None and b<=0:reasons[result+'_nonpositive_denominator']+=1
   if not firm.get('freecashflow'+tag):
    a,b=n(firm.get('opcashflow'+tag,'')),n(firm.get('capex'+tag,''))
    if a is not None and b is not None:firm['freecashflow'+tag]=text(a-b);filled['freecashflow']+=1;ev['freecashflow']={'method':'derived_on_same_annual_end','formula':'opcashflow-capex'}
   ret=returns.get((perm,year))
   if ret and not firm.get('annualreturn'+tag):firm['annualreturn'+tag]=text(ret['value']);filled['annualreturn']+=1;ev['annualreturn']={k:text(v) if isinstance(v,Decimal) else v for k,v in ret.items()}
   if has_financial or firm.get('annualreturn'+tag):selection[firm['cusip'],firm['offerdate'],year]=(firm,dict(ev),end,start)
 # Populate fixed metadata on all existing source rows, preserving wide edits.
 by_event={(r['cusip'],dt(r['offerdate'])):r for r in wide}
 by_issuer={(cik(r['cik']),dt(r['offerdate'])):r for r in wide}
 assert len(by_issuer)==50
 for r in long:
  f=by_event.get((r['cusip'],dt(r['offerdate']))) or by_issuer.get((cik(r['cik']),dt(r['offerdate'])))
  if not f:raise ValueError('Unmatched source issuer/event')
  if r['cusip']!=f['cusip']:
   metadata[f['crsp_perm']]['cusip']={'source':'existing_user_wide_file','method':'restore existing security identifier by exact SEC CIK and IPO date; long identifier had been read as scientific notation'}
  for k in fixed:
   if k in long_fields:r[k]=f[k]
  # A single selected annual record controls the wide view; detailed original periods remain intact.
  r['wide_selected']=''
 canonical=[]
 for (cusip,offerdate,year),(firm,ev,end,start) in selection.items():
  tag=suffix(year-ipo_year(firm));row=dict.fromkeys(long_fields,'')
  for k in fixed:
   if k in row:row[k]=firm[k]
  for k in CORE+DERIVED+['annualreturn']:
   row[k]=firm.get(k+'_'+tag.lstrip('_') if k=='opmargin' else k+tag,'')
  row.update(fiscalend=firm.get('fiscalend'+tag,''),period_start=firm.get('period_start'+tag,''),fiscalyear=str(year),yrsinceipo=str(year-ipo_year(firm)),period_type=('other_duration' if start and (end-start).days<350 else 'annual') if end else 'calendar_return',wide_selected='1',accounting_basis='unspecified',recovery_evidence=json.dumps(ev,separators=(',',':')),recovery_fixed_sources=json.dumps(metadata[firm['crsp_perm']],separators=(',',':')))
  row['recovery_publication_timing']='Includes later historical disclosures/standardized retrospective database values; see recovery_evidence' if any(e.get('retrospective') or e.get('not_point_in_time') for e in ev.values()) else 'See recovery_evidence for source dates; existing values preserved'
  row['annualreturn_calendar_year']=str(year) if row.get('annualreturn') else ''
  if 'annualreturn' in ev:row['annualreturn_coverage']=json.dumps(ev['annualreturn'],separators=(',',':'))
  for k in ['revenue','opincome','netincome']:
   if row[k]:row[k+'_method']=ev.get(k,{}).get('method','existing_wide_value')
  canonical.append({k:row.get(k,'') for k in long_fields})
 # Replace previous selected rows on reruns rather than growing the file indefinitely.
 prior=[r for r in long if not r.get('recovery_evidence') and r.get('wide_selected')!='1']
 long_out=prior+canonical
 assert len(wide)==50 and len({(r['cusip'],r['offerdate']) for r in wide})==50
 assert all(a[k]==b[k] for a,b in zip(before,wide) for k in wide_fields if nonblank(a[k])), 'An existing populated cell changed'
 if not args.dry_run:
  assert wide_path.read_bytes()==original_wide and long_path.read_bytes()==original_long,'Concurrent input change'
  sys.path.insert(0,str(ROOT/'scripts'))
  from firmfinancials_io import save_financials,_wide_content
  buffer=io.StringIO(newline='');writer=csv.DictWriter(buffer,fieldnames=long_fields);writer.writeheader();writer.writerows(long_out)
  payload=buffer.getvalue().encode()
  rendered=_wide_content(payload,columns=wide_fields,row_order=[(r['cusip'],r['offerdate']) for r in wide])
  actual=list(csv.DictReader(io.StringIO(rendered.decode())))
  actual=[{k:(v if nonblank(v) else '') for k,v in row.items()} for row in actual]
  planned=[{k:r.get(k,'') for k in wide_fields} for r in wide]
  if actual!=planned:
   differences=[(a['ticker'],k,a.get(k),b.get(k)) for a,b in zip(actual,wide) for k in wide_fields if a.get(k)!=b.get(k)]
   print('RESHAPE_DIFFERENCES',len(actual),len(wide),differences[:15],flush=True)
   raise ValueError('Refusing to save inconsistent long/wide values')
  save_financials(long_path,payload,expected_bytes=original_long)
 print('FILLED_BY_VARIABLE',json.dumps(dict(filled)),flush=True)
 print('NEW_CORE_VALUE_SOURCES',dict(source_counts),'ANNUAL_GAP_REASONS',dict(reasons),'NATIVE_NONUSD_ONLY',foreign,flush=True)
 for y in YEARS:
  tag=suffix(y);print('COVERAGE',tag,{k:sum(nonblank(r.get(k+tag,'')) for r in wide) for k in CORE+['annualreturn']},flush=True)
 print('BEFORE_FILLED',sum(nonblank(r[k]) for r in before for k in wide_fields),'AFTER_FILLED',sum(nonblank(r[k]) for r in wide for k in wide_fields),'LONG_ROWS',len(long_out),flush=True)
 print('UNRECOVERED_YEARS',json.dumps(dict(year_gaps)),flush=True)

def ipo_year(firm):return int(firm['offeryear'])
if __name__=='__main__':main()
