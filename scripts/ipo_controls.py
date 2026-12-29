"""Fixed IPO controls; assets retain the source data's USD-million units."""
from decimal import Decimal,InvalidOperation
from datetime import datetime
from pathlib import Path
import csv,math
CONTROL_FIELDS=['logassets_tm1','firm_age_ipo']
def date_value(value):
 for fmt in ['%Y-%m-%d','%m/%d/%y','%m/%d/%Y','%Y%m%d']:
  try:return datetime.strptime(str(value).strip(),fmt).date()
  except ValueError:pass
 return None
def integer(value):
 try:
  x=Decimal(str(value));return int(x) if x.is_finite() and x==x.to_integral_value() else None
 except (InvalidOperation,ValueError,TypeError):return None
def key(row):
 d=date_value(row.get('offerdate',''));c=integer(row.get('cik',''))
 return (c,d) if c and d else None
from functools import lru_cache
@lru_cache(maxsize=4)
def source_rows(path):
 if path.suffix=='.csv':
  with path.open(newline='',encoding='utf-8-sig') as f:return list(csv.DictReader(f))
 import zipfile,xml.etree.ElementTree as ET
 ns={'s':'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
 with zipfile.ZipFile(path) as z:
  strings=[''.join(x.itertext()) for x in ET.fromstring(z.read('xl/sharedStrings.xml')).findall('s:si',ns)]
  parsed=[]
  for row in ET.fromstring(z.read('xl/worksheets/sheet1.xml')).findall('s:sheetData/s:row',ns):
   values={}
   for cell in row.findall('s:c',ns):
    col=''.join(c for c in cell.attrib['r'] if c.isalpha());v=cell.find('s:v',ns);v=v.text if v is not None else ''
    values[col]=strings[int(v)] if cell.get('t')=='s' and v else v
   parsed.append(values)
  header=parsed[0]
  return [{header[k]:v for k,v in row.items() if k in header} for row in parsed[1:]]
def add_founding(rows,fields):
 if 'founding' not in fields:fields.append('founding')
 base=Path(__file__).resolve().parents[1]
 paths=[base/'inputs/firmlist50.csv'] if (base/'inputs/firmlist50.csv').exists() else [base/'basedata/INITIAL_ipolist.xlsx',base/'basedata/firmlist_with_ciks.csv']
 found={};byperm={}
 for source in paths:
  if not source.exists():continue
  for original in source_rows(source):
   row=dict(original);row['offerdate']=row.get('offerdate',row.get('offer date',''))
   value=row.get('Founding','');k=key(row)
   if k:found.setdefault(k,set()).add(value)
   perm=integer(row.get('CRSP Perm',''));d=date_value(row['offerdate'])
   if perm and d:byperm.setdefault((perm,d),set()).add(value)
 for row in rows:
  row.setdefault('founding','')
  perm=integer(row.get('crsp_perm',''));d=date_value(row.get('offerdate',''))
  choices=byperm.get((perm,d),set()) or found.get(key(row),set())
  valid={str(integer(x)) for x in choices if integer(x) and 1000<=integer(x)<=9999}
  if not row['founding'] and len(valid)==1:row['founding']=next(iter(valid))
 return rows,fields
def controls(row):
 values=dict.fromkeys(CONTROL_FIELDS,'')
 try:
  assets=Decimal(str(row.get('totassets__tm1','')))
  if assets.is_finite() and assets>0:values['logassets_tm1']=str(math.log(float(assets)))
 except (InvalidOperation,ValueError,TypeError,OverflowError):pass
 ipo=date_value(row.get('offerdate',''));year=ipo.year if ipo else integer(row.get('offeryear',''));founding=integer(row.get('founding',''))
 if year and founding and 1000<=founding<=year:values['firm_age_ipo']=str(year-founding)
 return values
