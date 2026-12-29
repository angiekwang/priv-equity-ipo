"""Protect the manually verified PE/VC decisions and ownership denominators."""
import sys,unittest
from pathlib import Path
from decimal import Decimal
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import pe_backing_review as m
class ManualBackingReview(unittest.TestCase):
 def test_all_50_and_inclusive_combined_indicator(self):
  self.assertEqual(len(m.REVIEW),50)
  for ticker,r in m.REVIEW.items():
   expected='1' if r['pe']=='1' or r['vc']=='1' else '0' if r['pe']=='0' and r['vc']=='0' else ''
   self.assertEqual(r['pe_vc'],expected,ticker)
 def test_founder_holdings_and_venture_funds_are_not_buyout_pe(self):
  self.assertEqual((m.REVIEW['MMI']['pe'],m.REVIEW['MMI']['pe_vc']),('0','0'))
  for t in ['BITA','MGNX','TXTR','PDD']:
   self.assertEqual((m.REVIEW[t]['pe'],m.REVIEW[t]['vc'],m.REVIEW[t]['pe_vc']),('0','1','1'))
 def test_disjoint_sponsors_aggregate_and_overlap_is_not_doubled(self):
  self.assertEqual(Decimal(m.REVIEW['USFD']['pe_ownpercent']),Decimal('98.5'))
  self.assertEqual(Decimal(m.REVIEW['RNDY']['pe_ownpercent']),Decimal('81.3'))
  self.assertEqual(Decimal(m.REVIEW['CBF']['pe_ownpercent']),Decimal('33.95'))
  self.assertEqual(Decimal(m.REVIEW['BCEI']['pe_ownpercent']),Decimal('72.66'))
 def test_other_denominators_and_fund_issuers_are_not_zero_imputed(self):
  for t in ['CELP','PRT','EPRT','WHD']:self.assertEqual(m.REVIEW[t]['pe_ownpercent'],'')
  for t in ['FTT','TCRD','FULL','GBAB','CBA','JMLP']:self.assertEqual(m.REVIEW[t]['pe_vc'],'')
 def test_review_applies_only_to_the_same_issuer_and_ipo(self):
  r=m.REVIEW['ATKR'];row=dict(ticker='ATKR',cik=r['cik'],offerdate=r['ipo_date'],pe='0')
  out,fields=m.apply_reviewed([row],list(row));self.assertEqual(out[0]['pe'],'1');self.assertIn('pe_vc',fields)
  row['offerdate']='2025-01-01';out,_=m.apply_reviewed([row],list(row));self.assertEqual(out[0]['pe'],'0')
if __name__=='__main__':unittest.main()
