"""Write SICs from the earliest available S-1/S-1/A to firmlist50.csv.

Run with --dry-run to inspect results without changing firmlist50.csv.
Existing SICs are refreshed only where a local filing supplies a clear code.
"""

import argparse
import csv
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from sample_source_scope import eligible_registration_files
import sys

# Resolve the shared writer when imported by filename or run from another directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from firmfinancials_io import save_financials
import re

DIR = Path(__file__).resolve().parents[1]
FILINGS = DIR / "filings"
CSV = DIR / "basedata" / "firmlist50.csv"
FILING = re.compile(r"_(?:S-1|F-1|S-11|N-2|SB-2|S-3|1-A|1-A-POS|1-A POS)(?:-A)?_(\d{10})-(\d{2})-(\d{6})(?:_|\.)")
# Text tables can interleave EIN/state captions between these words.
LABEL = re.compile(
    r"\b(?:Primary\s+)?Standard\b.{0,100}?\bIndustr(?:ial|y)\b"
    r".{0,100}?\bClassification\b", re.I,
)
CODE = re.compile(r"(?<![\w.\-])\d{4}(?![\w.\-])")
NAME = re.compile(r"\(\s*(?:Exact\s+)?Name\b[^)]{0,250}\)", re.I)


class CoverText(HTMLParser):
    """Read visible text, skipping potentially large inline-XBRL headers."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.length = 0
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        style = dict(attrs).get("style", "") or ""
        if (tag in {"head", "script", "style", "ix:header"}
                or (tag == "div" and re.search(r"display\s*:\s*none", style, re.I))
                or (self.hidden and tag == self.hidden[-1])):
            self.hidden.append(tag)

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)
            self.length += len(data.strip())


def read_cover(file):
    """Read only the opening text, rather than parse the filing's financials."""
    parser = CoverText()
    prefix = ""
    with file.open(encoding="utf-8", errors="replace") as handle:
        while parser.length < 12000:
            chunk = handle.read(16384)
            if not chunk:
                break
            if not prefix:
                prefix = chunk
            parser.feed(chunk)
    text = " ".join(parser.parts)
    # Some extracted copies wrap escaped HTML in a <pre> element.
    if re.search(r"<(?:html|table|td|p)\b", text, re.I):
        parser = CoverText()
        parser.feed(unescape(text))
        text = " ".join(parser.parts)
    text = re.sub(r"\s+", " ", text.replace("\u200b", " "))
    return prefix, text[:12000]


def extract(file):
    """Return (four-character SIC, source method, source excerpt)."""
    prefix, text = read_cover(file)
    failure = (None, "no_cover_label", "")
    for label in LABEL.finditer(text):
        # SEC submission metadata has a colon; it is a separate fallback below.
        if text[label.end():].lstrip().startswith(":"):
            continue
        before = text[max(0, label.start() - 350):label.start()]
        captions = list(NAME.finditer(before))
        if captions:
            before = before[captions[-1].end():]
        else:
            # Exclude the Act year on covers without an exact-name caption.
            before = re.split(r"Securities\s+Act\s+of\s+\d{4}", before, flags=re.I)[-1]
        codes = set(CODE.findall(before))
        evidence = text[max(0, label.start() - len(before)):label.end() + 60].strip()
        if len(codes) == 1:
            return codes.pop(), "cover", evidence
        if len(codes) > 1:
            return None, "ambiguous_cover", evidence
        failure = (None, "invalid_cover_code" if re.search(r"\b\d{5,6}\b", before)
                   else "missing_cover_code", evidence)

    # Older submissions sometimes omit the cover SIC or print a six-digit NAICS.
    header = re.search(
        r"STANDARD\s+INDUSTRIAL\s+CLASSIFICATION\s*:[^\[]*\[\s*(\d{4})\s*\]",
        prefix, re.I,
    )
    if header:
        return header.group(1), "sec_header", re.sub(r"\s+", " ", header.group(0))
    return failure


def extract_sic(file):
    return extract(file)[0]


def normalize_cik(value):
    value = str(value or "").strip()
    return str(int(value.split(".")[0])) if re.fullmatch(r"\d+(?:\.0+)?", value) else ""


def filing_order(file):
    match = FILING.search(file.name)
    year = int(match[2])
    return (1900 + year if year >= 70 else 2000 + year, int(match[3]), file.name)


def index_filings(ciks):
    allowed = set(eligible_registration_files())
    files = {}
    for folder in sorted(FILINGS.iterdir()):
        match = re.search(r"_(\d{10})$", folder.name)
        if not folder.is_dir() or not match:
            continue
        cik = normalize_cik(match[1])
        if cik in ciks:
            files.setdefault(cik, []).extend(
                file for file in folder.iterdir()
                if file.is_file() and file in allowed and FILING.search(file.name)
            )
    return {cik: sorted(paths, key=filing_order) for cik, paths in files.items() if paths}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    expected_bytes = CSV.read_bytes()
    import io
    with io.StringIO(expected_bytes.decode("utf-8-sig"), newline="") as handle:
        reader = csv.DictReader(handle)
        fields = list(reader.fieldnames)
        rows = list(reader)
    if "sic" not in fields:
        fields.append("sic")
    firm_rows = {}
    for row in rows:
        cik = normalize_cik(row["cik"])
        if cik:
            firm_rows.setdefault(cik, []).append(row)
    files = index_filings(firm_rows.keys())
    results = {}
    unresolved = []
    for cik, group in sorted(firm_rows.items(), key=lambda item: int(item[0])):
        sic, method = None, "no_local_s1"
        # Prefer the earliest registration so later business changes do not
        # replace the SIC reported in the original IPO-era filing.
        for file in files.get(cik, []):
            sic, method, _ = extract(file)
            if sic:
                break
        results[cik] = sic
        if cik in files and not sic:
            unresolved.append((group[0]["ticker"], method))
    changed = 0
    for row in rows:
        sic = results.get(normalize_cik(row["cik"]))
        if sic and sic != row.get("sic", ""):
            row["sic"] = sic
            changed += 1
    if changed and not args.dry_run:
        handle = io.StringIO(newline="")
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        save_financials(CSV, handle.getvalue(), expected_bytes=expected_bytes)
    resolved = sum(bool(sic) for sic in results.values())
    print(f"Resolved {resolved}/{len(files)} firms with local S-1s; {changed} CSV rows {'would change' if args.dry_run else 'updated'}.")
    print(f"No local S-1: {len(firm_rows.keys() - files.keys())} firms.")
    for ticker, method in unresolved:
        print(f"Unresolved: {ticker} ({method})")
    print(f"Rows without a usable CIK: {sum(not normalize_cik(row['cik']) for row in rows)}")


if __name__ == "__main__":
    main()
