"""Display missing sample-wide values as NA; preserve valid zeros.

NA means missing/unrecovered or not applicable in the current extraction,
not proof that the value is absent from every underlying filing.
"""
MISSING={'','NA','NaN','nan','.'}
def display_rows(rows):
    return [{k:'NA' if v is None or str(v).strip() in MISSING or (k=='founding' and str(v).strip()=='-99') else v for k,v in row.items()} for row in rows]

