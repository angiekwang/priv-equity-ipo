"""Verify synchronized saves without touching the research data."""
import csv
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import firmfinancials_io as sync


def content(revenue='10'):
    b=io.StringIO(newline='')
    w=csv.DictWriter(b,fieldnames=['cusip','offerdate','offeryear','ticker','period_type','fiscalend','period_start','revenue'])
    w.writeheader();w.writerow(dict(cusip='000123456',offerdate='2015-05-01',offeryear='2015',ticker='ABC',period_type='annual',fiscalend='2014-12-31',period_start='2014-01-01',revenue=revenue))
    return b.getvalue().encode()


class SyncedSaves(unittest.TestCase):
    def test_save_and_refresh_custom_companion_without_sidecars(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'example.csv';first=content();sync.save_financials(p,first)
            second=content('12');sync.save_financials(p,second,expected_bytes=sync.normalize_financials(first))
            self.assertEqual(p.read_bytes(),sync.normalize_financials(second))
            with p.with_name('example_wide.csv').open() as f:
                self.assertEqual(list(csv.DictReader(f))[0]['revenue__tm1'],'12')
            self.assertEqual({x.name for x in Path(d).iterdir()},{'example.csv','example_wide.csv'})

    def test_stale_save_changes_neither_file(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'firmfinancials.csv';sync.save_financials(p,content())
            before={x.name:x.read_bytes() for x in Path(d).iterdir()}
            with self.assertRaises(RuntimeError):sync.save_financials(p,content('99'),expected_bytes=b'stale')
            self.assertEqual(before,{x.name:x.read_bytes() for x in Path(d).iterdir()})

    def test_invalid_reshape_changes_neither_file(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'firmfinancials.csv';sync.save_financials(p,content())
            before={x.name:x.read_bytes() for x in Path(d).iterdir()}
            with self.assertRaises(ValueError):sync.save_financials(p,b'cusip,offerdate\n123,bad-date\n')
            self.assertEqual(before,{x.name:x.read_bytes() for x in Path(d).iterdir()})

    def test_second_replace_failure_restores_both_files(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'firmfinancials.csv';sync.save_financials(p,content())
            before={x.name:x.read_bytes() for x in Path(d).iterdir()}
            real_replace=sync.os.replace
            def fail_wide(src,dst):
                if Path(dst).name=='firmfinancials_wide.csv':raise OSError('simulated failure')
                return real_replace(src,dst)
            with patch.object(sync.os,'replace',side_effect=fail_wide):
                with self.assertRaises(OSError):sync.save_financials(p,content('99'))
            self.assertEqual(before,{x.name:x.read_bytes() for x in Path(d).iterdir()})

if __name__=='__main__':unittest.main()
