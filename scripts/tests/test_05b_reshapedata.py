import importlib.util
import unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location('reshape',Path(__file__).resolve().parents[1] / '05b_reshapedata.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
FIELDS=['cusip','offerdate','offeryear','ticker','yrsinceipo','period_type','fiscalyear',*m.OUTCOMES,*m.METADATA]
def row(**kwargs):
 r=dict.fromkeys(FIELDS,'');r.update(cusip='001234567',offerdate='7/1/15',offeryear='2015',ticker='ABC',period_type='annual',fiscalend='12/31/14',period_start='1/1/14');r.update(kwargs);return r
def run(*rs):return m.reshape(list(rs),FIELDS)
class ReshapeTests(unittest.TestCase):
 def test_zero_and_offsets(self):
  out,header,_=run(row(revenue='0'),row(fiscalend='2020-12-31',period_start='2020-01-01',revenue='3'))
  self.assertEqual(out[0]['revenue__tm1'],'0');self.assertEqual(out[0]['revenue__tp5'],'3');self.assertNotIn('yrsinceipo',header);self.assertNotIn('revenue__tm5',header);self.assertNotIn('revenue__tm4',header)
 def test_short_period_included_and_return_retained(self):
  out,_,a=run(row(period_type='six_months',revenue='40',annualreturn='0.1',fiscalyear='2014'))
  self.assertEqual(out[0]['revenue__tm1'],'40');self.assertEqual(out[0]['annualreturn__tm1'],'0.1')
 def test_compatible_complementary_values(self):
  out,_,_=run(row(revenue='10'),row(opcashflow='2',fiscalend='2014-12-31',period_start='2014-01-01'))
  self.assertEqual(out[0]['revenue__tm1'],'10');self.assertEqual(out[0]['opcashflow__tm1'],'2')
 def test_conflict_and_dependent_ratio(self):
  out,_,_=run(row(opincome='10',revenue='20',totassets='20',opmargin='0.5'),row(opincome='12'))
  self.assertEqual(out[0]['opincome__tm1'],'');self.assertEqual(out[0]['opmargin_tm1'],'');self.assertEqual(out[0]['totassets__tm1'],'20')
 def test_distinct_dates_not_merged(self):
  out,_,_=run(row(revenue='10'),row(revenue='20',fiscalend='12/30/14'))
  self.assertEqual(out[0]['revenue__tm1'],'');self.assertEqual(out[0]['annual_status__tm1'],'ambiguous_period_or_basis')
 def test_basis_not_merged(self):
  out,_,_=run(row(revenue='10',income_basis='predecessor'),row(revenue='10',income_basis='successor'))
  self.assertEqual(out[0]['revenue__tm1'],'')
 def test_missing_start_disclosed(self):
  out,_,_=run(row(revenue='10',period_start=''))
  self.assertEqual(out[0]['revenue__tm1'],'10');self.assertEqual(out[0]['annual_status__tm1'],'annual_start_missing')
 def test_empty_firm_preserved_and_outside_window(self):
  out,_,a=run(row(revenue='99',fiscalend='2009-12-31',period_start='2009-01-01'))
  self.assertEqual(len(out),1);self.assertFalse(any(out[0][(k+m.suffix(y)).replace('opmargin__','opmargin_')] for k in m.OUTCOMES for y in range(-3,6)))
 def test_return_conflict_and_numeric_duplicates(self):
  out,_,_=run(row(annualreturn='.1'),row(annualreturn='0.10',period_type='quarter'))
  self.assertEqual(out[0]['annualreturn__tm1'],'.1')
  out,_,_=run(row(annualreturn='.1'),row(annualreturn='.2',period_type='quarter'))
  self.assertEqual(out[0]['annualreturn__tm1'],'')
 def test_operating_margin_positive_revenue_only(self):
  for revenue,expected in [('20','-0.5'),('0',''),('-20',''),('','')]:
   out,_,_=run(row(opincome='-10',revenue=revenue,opmargin='999'))
   self.assertEqual(out[0]['opmargin_tm1'],expected)
 def test_margin_inputs_must_share_period_and_basis(self):
  out,_,_=run(row(opincome='10',income_basis='predecessor'),row(revenue='20',income_basis='successor'))
  self.assertEqual(out[0]['opmargin_tm1'],'')
class ReviewedPeriodTests(unittest.TestCase):
 def test_majority_days_and_return_independence(self):
  out,_,_=run(row(fiscalend='2015-01-03',period_start='2013-12-29',revenue='10',annualreturn='.2',fiscalyear='2015'))
  self.assertEqual(out[0]['revenue__tm1'],'10')
  self.assertEqual(out[0]['annualreturn__t0'],'.2')
 def test_majority_uses_actual_start(self):
  out,_,_=run(row(fiscalend='2014-07-10',period_start='2013-07-11',revenue='10'))
  self.assertEqual(out[0]['revenue__tm1'],'10')
 def test_full_year_precedes_short_period(self):
  out,_,_=run(row(revenue='10'),row(period_type='quarter',fiscalend='2014-03-31',period_start='2014-01-01',revenue='2'))
  self.assertEqual(out[0]['revenue__tm1'],'10')
 def test_short_inception_supplements_stock_only_selected(self):
  out,_,_=run(row(revenue='',totassets='5',wide_selected='1',period_start=''),row(period_type='other_duration',period_start='2014-12-01',revenue='0',totassets='5'))
  self.assertEqual(out[0]['revenue__tm1'],'0')
  self.assertEqual(out[0]['period_start__tm1'],'2014-12-01')
if __name__=='__main__':unittest.main()

