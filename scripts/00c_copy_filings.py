"""Copy registration/prospectus source bodies into isolated sample storage.
Original files are read only; no symlinks or hardlinks are created.
"""
from pathlib import Path
import csv,re,shutil,hashlib,json
ROOT=Path(__file__).resolve().parents[1];ORIGINAL=ROOT.parent
copied=[]
with (ROOT/'basedata/firmlist50.csv').open() as f:rows=list(csv.DictReader(f))
for r in rows:
 if not r['cik']:continue
 cik=int(r['cik']);target=ROOT/'filings'/f'{r["ticker"]}_{cik:010d}';target.mkdir(exist_ok=True)
 for base in [ORIGINAL/'exploration/filings',ORIGINAL/'base_data/ipo_filings']:
  for folder in base.glob(f'*_{cik:010d}'):
   for src in folder.iterdir():
    if not src.is_file() or src.suffix.lower() not in ['.htm','.html','.txt']:continue
    if not re.search(r'_(?:S-1|F-1|S-11|N-2|SB-2|S-3|424B\d)(?:-A)?_',src.name):continue
    dst=target/src.name
    if dst.exists():continue
    shutil.copyfile(src,dst)
    digest=hashlib.sha256(src.read_bytes()).hexdigest();assert hashlib.sha256(dst.read_bytes()).hexdigest()==digest
    side=src.with_name(src.name+'.source.json')
    if side.exists():shutil.copyfile(side,dst.with_name(dst.name+'.source.json'))
    copied.append(dict(source=str(src),copy=str(dst),sha256=digest))
(ROOT/'logs/copied_source_manifest.json').write_text(json.dumps(copied,indent=2))
print(f'Copied {len(copied)} original source bodies; checksums match. Original folders are not written.')
