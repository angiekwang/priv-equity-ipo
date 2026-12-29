import unittest
from unittest.mock import patch
from datetime import date
from decimal import Decimal
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import usd_financials as m
class CurrencyTests(unittest.TestCase):
 def test_flow_uses_mean_of_usd_per_local_rates(self):
  points=[(date(2014,1,2),Decimal('.5')),(date(2014,1,3),Decimal('.25'))]
  with patch.object(m,'rates',return_value=points):
   self.assertEqual(m.usd('100','CAD',date(2014,1,2),date(2014,1,3)),'37.500')
 def test_stock_uses_latest_prior_rate(self):
  points=[(date(2014,1,2),Decimal('.5')),(date(2014,1,3),Decimal('.25')),(date(2014,1,6),Decimal('.1'))]
  with patch.object(m,'rates',return_value=points):
   self.assertEqual(Decimal(m.usd('100','CAD',None,date(2014,1,5),True)),Decimal('25'))
 def test_conversion_preserves_flow_margin(self):
  points=[(date(2014,1,2),Decimal('.5'))]
  with patch.object(m,'rates',return_value=points):
   a=Decimal(m.usd('-10','CAD',date(2014,1,2),date(2014,1,2)))
   b=Decimal(m.usd('100','CAD',date(2014,1,2),date(2014,1,2)))
   self.assertEqual(a/b,Decimal('-.1'))
if __name__=='__main__':unittest.main()
