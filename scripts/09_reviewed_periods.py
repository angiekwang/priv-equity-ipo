"""Reapply source-checked sample recoveries; no audit files or new columns.

Amounts USD millions, actual short-period lengths preserved. The user approved replacing conflicting 2012 CELP and 2017 EPRT
amounts with the corresponding IPO-statement basis. Source values were checked
against complete IPO statements for CELP/EPRT and SEC facts for TXTR.
"""
from pathlib import Path
import csv,io,json,sys
from decimal import Decimal
sys.path.insert(0,str(Path(__file__).resolve().parent))
from firmfinancials_io import save_financials
from importlib.util import spec_from_file_location,module_from_spec
ROOT=Path(__file__).resolve().parents[1]
def main():
    spec=spec_from_file_location('periods',Path(__file__).with_name('05b_reshapedata.py'));m=module_from_spec(spec);spec.loader.exec_module(m)
    path=ROOT/'basedata/firmlist50.csv';before=path.read_bytes()
    reader=csv.DictReader(io.StringIO(before.decode('utf-8-sig')));fields=reader.fieldnames;rows=list(reader)
    # User-approved reconstruction: revenue - (total expenses - interest).
    # Excludes property-disposal gains; includes depreciation and impairment.
    # 2016 is the actual March 30-December 31 inception period, not annualized.
    recovered=[
      ('CELP','2011-12-31','2011-06-01',dict(revenue='2.944',opincome='2.180',netincome='2.162',opcashflow='1.106',capex='10.860',totassets='14.476',totliabilities='5.211',equity='9.265')),
      ('EPRT','2016-12-31','2016-03-30',dict(revenue='15.523',opincome=str(Decimal('15.523')-(Decimal('12.644')-Decimal('0.987'))),netincome='3.750',opcashflow='10.518',capex='0',totassets='466.288',totliabilities='291.638',equity='174.650')),
      ('CELP','2012-12-31','2012-01-01',dict(revenue='12.203',opincome='6.666',netincome='6.595',opcashflow='7.246',capex='15.236',totassets='27.588',totliabilities='2.819',equity='24.769')),
      ('EPRT','2017-12-31','2017-01-01',dict(revenue='54.498',opincome=str(Decimal('54.498')-(Decimal('54.950')-Decimal('22.574'))),netincome='6.296',opcashflow='22.474',capex='0.048',totassets='942.220',totliabilities='760.818',equity='181.402')),
    ]
    # Validate the two downloaded primary statements still contain the source
    # captions/values used by the reviewed recovery before applying constants.
    from bs4 import BeautifulSoup
    for ticker,source,checks in [
      ('CELP','CELP_S-1-A_0001144204-14-000593_submission.txt',['June 1, 2011','12,203','2,944','1,106','10,860']),
      ('EPRT','EPRT_S-11-A_0001193125-18-188657_d528459ds11a.htm',['March 30, 2016','15,523','10,518','174,650','12,644','987','54,498','54,950','22,574'])]:
        folder=next((ROOT/'filings').glob(ticker+'_*'))
        body=' '.join(BeautifulSoup((folder/source).read_text(errors='replace'),'lxml').stripped_strings)
        for token in checks:assert token in body,(ticker,token)
    # Restore the full fiscal 2013 TXTR record, excluding the transition quarter.
    doc=json.loads((ROOT/'cache/companyfacts_0001565337.json').read_text())['facts']['us-gaap']
    tags=dict(revenue='Revenues',opincome='OperatingIncomeLoss',netincome='NetIncomeLoss',opcashflow='NetCashProvidedByUsedInOperatingActivities',capex='PaymentsToAcquirePropertyPlantAndEquipment',totassets='Assets',totliabilities='Liabilities',equity='StockholdersEquity')
    values={}
    for metric,tag in tags.items():
        entries=[x for x in doc[tag]['units']['USD'] if x['end']=='2013-09-30' and x['accn']=='0001565337-13-000029' and (metric in {'totassets','totliabilities','equity'} or x.get('start')=='2012-10-01')]
        amounts={Decimal(str(x['val']))/Decimal(1000000) for x in entries};assert len(amounts)==1,(metric,amounts)
        values[metric]=str(amounts.pop())
    recovered.append(('TXTR','2013-09-30','2012-10-01',values))
    for ticker,end,start,values in recovered:
        candidates=[row for row in rows if row['ticker']==ticker and m.date_value(row.get('fiscalend',''))==m.date_value(end) and row.get('wide_selected')=='1']
        if candidates:row=candidates[0]
        else:
            template=next(row for row in rows if row['ticker']==ticker)
            row={key:('' if key in m.PERIOD_FIELDS or key in m.CONTROL_FIELDS else template.get(key,'')) for key in fields};rows.append(row)
        # No differing financial amount is silently overwritten.
        for metric,value in values.items():
            old=row.get(metric,'')
            approved_replacement = (ticker,end) in {('CELP','2012-12-31'),('EPRT','2017-12-31')}
            if m.present(old) and not approved_replacement:assert Decimal(old)==Decimal(value),(ticker,metric,old,value)
            row[metric]=value
        row.update(fiscalend=end,period_start=start,period_type='annual' if (m.date_value(end)-m.date_value(start)).days >= 350 else 'other_duration',fiscalyear=end[:4],wide_selected='1')
        if ticker=='TXTR':
            # Calendar-return row remains separate; clear no returns here.
            pass
        if row.get('opcashflow') and row.get('capex'):row['freecashflow']=str(Decimal(row['opcashflow'])-Decimal(row['capex']))
    out=io.StringIO(newline='');writer=csv.DictWriter(out,fieldnames=fields);writer.writeheader();writer.writerows(rows)
    save_financials(path,out.getvalue(),expected_bytes=before)
    print('Applied approved IPO-basis replacements. Recovered CELP 2011, EPRT 2016 short periods; TXTR September 2013 annual; refreshed fiscal mapping.')
if __name__=='__main__':main()
