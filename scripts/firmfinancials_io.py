"""Save the period-level financial CSV and its IPO-relative wide companion.

Both CSVs are prepared before either is replaced. Writers coordinate using
an advisory lock on this module (no additional lock/audit file). Stale source
snapshots are rejected, and ordinary commit failures restore previous contents.
Two files cannot be replaced in one filesystem operation; abrupt process/system
termination between replacements may require rerunning 05b_reshapedata.py.
"""
import csv
from contextlib import contextmanager
import fcntl
import importlib.util
import io
import os
from pathlib import Path
import tempfile


@contextmanager
def _lock():
    with Path(__file__).open('rb') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _wide_content(content, columns=None, row_order=None):
    spec = importlib.util.spec_from_file_location('_financials_reshaper', Path(__file__).with_name('05b_reshapedata.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    reader = csv.DictReader(io.StringIO(content.decode('utf-8-sig'), newline=''))
    rows, fields, _ = module.reshape(list(reader), reader.fieldnames)
    if columns is not None:
        if not set(columns).issubset(fields):
            raise ValueError('Cannot discard unsupported custom wide columns.')
        columns=[k for k in columns if k.split('__')[0] not in {'oproa','netroa','roe'}]
        for k in list(columns):
            if k.startswith('opincome__'):
                name=k.replace('opincome__','opmargin_')
                if name not in columns: columns.insert(columns.index(k)+1,name)
        for field in ['founding','logassets_tm1','firm_age_ipo']:
            if field not in columns: columns.append(field)
        if 'pe_vc' in fields and 'pe_vc' not in columns:
            columns.insert(columns.index('pe')+1,'pe_vc')
        fields = columns
        rows = [{k:r[k] for k in fields} for r in rows]
    if row_order:
        rank={(entry[0],module.date_value(entry[1])):i for i,entry in enumerate(row_order)}
        issuer_rank={(entry[2],module.date_value(entry[1])):i for i,entry in enumerate(row_order) if len(entry)>2 and entry[2]}
        rows.sort(key=lambda r:issuer_rank.get((r.get('cik',''),module.date_value(r['offerdate'])),rank.get((r['cusip'],module.date_value(r['offerdate'])),len(rank))))
    from wide_presentation import display_rows
    rows=display_rows(rows)
    buffer = io.StringIO(newline='')
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode('utf-8')


def normalize_financials(content):
    """Refresh operating margin from matched period inputs; require positive revenue."""
    from decimal import Decimal, InvalidOperation
    reader=csv.DictReader(io.StringIO(content.decode('utf-8-sig')))
    fields=list(reader.fieldnames);rows=list(reader)
    from usd_financials import standardize
    rows,fields=standardize(rows,fields)
    from pe_backing_review import apply_reviewed
    rows,fields=apply_reviewed(rows,fields)
    DROP = {'oproa', 'roe', 'netroa'}
    fields=[k for k in fields if k not in DROP]
    if 'opmargin' not in fields: fields.append('opmargin')
    for row in rows:
        for k in DROP: row.pop(k,None)
        row['opmargin']=''
        try:
            num,den=Decimal(row.get('opincome','')),Decimal(row.get('revenue',''))
            if num.is_finite() and den.is_finite() and den>0: row['opmargin']=str(num/den)
        except (InvalidOperation,ValueError,TypeError): pass
    spec=importlib.util.spec_from_file_location('_control_reshape',Path(__file__).with_name('05b_reshapedata.py'))
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    rows,fields=module.add_founding(rows,fields)
    wide,_,_=module.reshape(rows,fields)
    events={(r['cusip'],module.date_value(r['offerdate'])):r for r in wide}
    for field in module.CONTROL_FIELDS:
        if field not in fields:fields.append(field)
    for row in rows:
        event=events.get((row['cusip'],module.date_value(row['offerdate'])),{})
        row.update({k:event.get(k,'') for k in module.CONTROL_FIELDS})
    out=io.StringIO(newline='');w=csv.DictWriter(out,fieldnames=fields);w.writeheader();w.writerows(rows)
    return out.getvalue().encode('utf-8')


def _stage(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.' + path.name + '.', suffix='.tmp', delete=False) as handle:
        name = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            name.unlink(missing_ok=True)
            raise
    return name


def save_financials(path, content, expected_bytes=None):
    """Save serialized long data and <stem>_wide.csv, or change neither on validation failure.

    Callers with a read/modify/write snapshot must pass expected_bytes to avoid
    overwriting another writer's changes. Return the bytes saved to the long CSV.
    Custom input paths receive a wide companion in the same directory.
    """
    path = Path(path)
    wide = path.with_name(path.stem + '_wide.csv')
    content = content.encode('utf-8') if isinstance(content, str) else content
    content = normalize_financials(content)
    with _lock():
        old = path.read_bytes() if path.exists() else None
        if expected_bytes is not None and old != expected_bytes:
            raise RuntimeError('CSV changed during this run; neither financial file was updated.')
        columns = row_order = None
        if wide.exists():
            with wide.open(newline='', encoding='utf-8-sig') as handle:
                existing = csv.DictReader(handle)
                columns = existing.fieldnames
                row_order = [(r['cusip'],r['offerdate'],r.get('cik','')) for r in existing]
        wide_content = _wide_content(content, columns=columns, row_order=row_order)
        old_wide = wide.read_bytes() if wide.exists() else None
        staged = []
        replaced = []
        try:
            staged = [(path, _stage(path, content))]
            staged.append((wide, _stage(wide, wide_content)))
            if (path.read_bytes() if path.exists() else None) != old:
                raise RuntimeError('CSV changed while preparing output; neither financial file was updated.')
            for destination, temp in staged:
                os.replace(temp, destination)
                replaced.append(destination)
        except BaseException:
            for destination in reversed(replaced):
                previous = old if destination == path else old_wide
                if previous is None:
                    destination.unlink(missing_ok=True)
                else:
                    restore = _stage(destination, previous)
                    try:
                        os.replace(restore, destination)
                    finally:
                        restore.unlink(missing_ok=True)
            raise
        finally:
            for _, temp in staged:
                temp.unlink(missing_ok=True)
    return content
