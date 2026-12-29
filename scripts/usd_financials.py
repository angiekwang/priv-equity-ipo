"""Idempotent, source-based USD standardization for sample50; no audit outputs.

Financial levels are USD millions. FRED DEXCAUS/DEXCHUS quote local currency
per USD. Flows multiply the mean of reciprocal daily rates within the actual
period; stocks multiply the last reciprocal rate on/before the statement date.
Equity uses the same closing rate as assets/liabilities for research comparison,
not a reconstruction of historical-rate GAAP translation equity. Already-USD
Compustat/reported convenience translations are retained, never converted twice.
"""
from pathlib import Path
from datetime import datetime,date,timedelta
from decimal import Decimal
from functools import lru_cache
import csv,json
ROOT=Path(__file__).resolve().parents[1]
CORE=['revenue','opincome','netincome','totassets','totliabilities','equity','opcashflow','capex']
STOCKS={'totassets','totliabilities','equity'}
TAGS={'revenue':['RevenueFromSaleOfGoods','Revenue'], 'opincome':['ProfitLossFromOperatingActivities'], 'netincome':['ProfitLoss'], 'totassets':['Assets'], 'totliabilities':['Liabilities'], 'equity':['Equity'], 'opcashflow':['CashFlowsFromUsedInOperatingActivities'], 'capex':['PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities']}
def dt(value):
 for fmt in ['%Y-%m-%d','%m/%d/%Y','%m/%d/%y']:
  try:return datetime.strptime(str(value),fmt).date()
  except ValueError:pass
 return None
@lru_cache(None)
def rates(currency):
 series={'CAD':'DEXCAUS','CNY':'DEXCHUS'}[currency]
 with (ROOT/'cache'/f'{series}.csv').open() as f:
  result=[(date.fromisoformat(row['observation_date']),Decimal(1)/Decimal(row[series])) for row in csv.DictReader(f) if row[series] not in {'','.','NA'}]
 assert result
 return result
def factor(currency,start,end,stock=False):
 if stock:
  dates=[(day,value) for day,value in rates(currency) if day<=end]
  day,value=max(dates);assert (end-day).days<=7
  return value
 start=start or end-timedelta(days=364)
 values=[value for day,value in rates(currency) if start<=day<=end]
 assert len(values)>=max(1,int((end-start).days*.5)),('FX coverage',start,end)
 return sum(values)/Decimal(len(values))
def usd(value,currency,start,end,stock=False):
 return str(Decimal(str(value))*factor(currency,start,end,stock))
def native_dtea():
 # IPO prospectus statements, in CAD millions. Source amounts are validated.
 source=next((ROOT/'filings').glob('DTEA_*/DTEA_F-1-A_0001047469-15-005192_a2224985zf-1a.htm'))
 from bs4 import BeautifulSoup
 body=' '.join(BeautifulSoup(source.read_text(errors='replace'),'lxml').stripped_strings)
 for token in ['Canadian dollars','141,883','108,169','73,058','16,966','14,202','12,432','8,316']:assert token in body,token
 out={
 '2013-01-26':('',dict(revenue='73.058',opincome='3.543',netincome='-4.354',opcashflow='.166',capex='12.400')),
 '2014-01-25':('2013-01-27',dict(revenue='108.169',opincome='7.397',netincome='-6.164',opcashflow='14.202',capex='8.316',totassets='61.946',totliabilities='71.253',equity='-9.307')),
 '2015-01-31':('2014-01-26',dict(revenue='141.883',opincome='11.133',netincome='6.454',opcashflow='16.966',capex='12.432',totassets='79.060',totliabilities='79.106',equity='-.046'))}
 facts=json.loads((ROOT/'cache/companyfacts_0001627606.json').read_text())['facts']['ifrs-full']
 periods=set()
 for tags in TAGS.values():
  for tag in tags:
   for x in facts.get(tag,{}).get('units',{}).get('CAD',[]):
    start,end=dt(x.get('start')),dt(x['end'])
    if start and 350<=(end-start).days<=380 and date(2015,2,1)<=start and end<=date(2021,2,1):periods.add((start,end))
 for start,end in sorted(periods):
  values={}
  for metric,tags in TAGS.items():
   for tag in tags:
    candidates=[x for x in facts.get(tag,{}).get('units',{}).get('CAD',[]) if dt(x['end'])==end and (metric in STOCKS or dt(x.get('start'))==start)]
    if not candidates:continue
    # Earliest historical disclosure avoids silently mixing later restatements.
    earliest=min(x['filed'] for x in candidates);amounts={Decimal(str(x['val']))/Decimal(1000000) for x in candidates if x['filed']==earliest}
    if len(amounts)==1:
     amount=amounts.pop()
     values[metric]=str(abs(amount) if metric=='capex' else amount);break
  # Cached Compustat CAD balances can fill an otherwise missing stock.
  import importlib.util
  sp=importlib.util.spec_from_file_location('_usd_recovery',Path(__file__).with_name('08_fill_available.py'));rec=importlib.util.module_from_spec(sp);sp.loader.exec_module(rec)
  comp=[x for x in rec.compustat()['1627606'] if x['curcd']=='CAD' and abs((dt(x['datadate'])-end).days)<=7]
  if len(comp)==1:
   for metric,key in [('totassets','at'),('totliabilities','lt'),('equity','seq')]:
    if metric not in values and comp[0].get(key) not in {'','.','NA',None}:values[metric]=comp[0][key]
  out[end.isoformat()]=(start.isoformat(),values)
 return out
@lru_cache(None)
def dtea_periods():return native_dtea()
def standardize(rows,fields):
 if not any(row.get('ticker') in {'DTEA','PDD'} for row in rows):return rows,fields
 dtea=[row for row in rows if row.get('ticker')=='DTEA']
 if dtea:
  template=dtea[0]
  from importlib.util import spec_from_file_location,module_from_spec
  spec=spec_from_file_location('_usd_reshape',Path(__file__).with_name('05b_reshapedata.py'));m=module_from_spec(spec);spec.loader.exec_module(m)
  for end_text,(start_text,values) in dtea_periods().items():
   end,start=dt(end_text),dt(start_text)
   matches=[row for row in dtea if dt(row.get('fiscalend'))==end and row.get('period_type')=='annual']
   if not matches:
    row={key:('' if key in m.PERIOD_FIELDS or key in m.CONTROL_FIELDS else template.get(key,'')) for key in fields}
    row.update(fiscalend=end_text,fiscalyear=str(end.year),period_type='annual',wide_selected='1');rows.append(row);dtea.append(row);matches=[row]
   for row in matches:
    row['period_start']=start_text
    for metric in CORE:row[metric]=usd(values[metric],'CAD',start,end,metric in STOCKS) if metric in values else ''
    if row.get('opcashflow') and row.get('capex'):row['freecashflow']=str(Decimal(row['opcashflow'])-Decimal(row['capex']))
 # Historical PDD capex was RMB, even in its selected 2016 row of USD values.
 # Always reconstruct from the immutable original RMB amount, never multiply
 # the saved USD amount again. Other selected PDD values are verified USD.
 for row in rows:
  if row.get('ticker')!='PDD':continue
  end=dt(row.get('fiscalend'))
  if end==date(2016,12,31) and row.get('capex'):
   row['capex']=usd('2.301','CNY',date(2016,1,1),end)
   if row.get('opcashflow'):row['freecashflow']=str(Decimal(row['opcashflow'])-Decimal(row['capex']))
  if end==date(2017,12,31) and row.get('period_type')=='snapshot_only':
   for metric,value in {'totassets':'13314.470','totliabilities':'12109.507','equity':'-991.958'}.items():row[metric]=usd(value,'CNY',None,end,True)
 return rows,fields
