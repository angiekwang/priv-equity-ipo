from pathlib import Path
import sys

# Resolve the shared writer when imported by filename or run from another directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from firmfinancials_io import save_financials
import re
import time
import argparse
import json
import shutil
from datetime import datetime
import pandas as pd
from bs4 import BeautifulSoup
from s1_edgar import edgar_table

DIR = Path(__file__).resolve().parents[1]
CSV = DIR / "basedata" / "firmlist50.csv"
FILINGS = DIR / "filings"
OUTPUT = CSV
SOURCES = DIR / "basedata" / "firmfinancials_sources.csv"
AUDIT = CSV.with_name("firmfinancials_extraction_audit.csv")
STATEMENT_FILES = {
    "consolidated_balance_sheet.html": "balance",
    "consolidated_income_statement.html": "income",
    "consolidated_cash_flow.html": "cashflow",
}

FIELDS = {
    "balance": ["totassets", "totliabilities", "equity"],
    "income": ["revenue", "opincome", "netincome"],
    "cashflow": ["opcashflow", "capex"],
}
# Accepted line-item labels.
LABELS = {
    "totassets": r"totals? assets",
    "totliabilities": r"total liabilities",
    "equity": r"total (?:stockholders|shareholders|owners|partners|members) \(deficit\) equity|total (?:(?:stockholders|shareholders|owners|partners|members) )?(?:equity|deficit)(?: \((?:deficit|equity)\))?|total (?:stockholders|shareholders|owners|partners|members) \(deficit\)",
    "revenue": r"(?:total )?(?:net |operating )?(?:revenues?|sales)(?:,? net)?",
    "opincome": r"(?:total )?operating (?:income|loss|profit)(?: \((?:income|loss)\))?|(?:income|loss|profit)(?: \((?:income|loss)\))? from operations",
    "netincome": r"net (?:income|loss|earnings)(?: \((?:income|loss)\))?",
    "opcashflow": r"(?:net )?cash (?:and cash equivalents )?(?:\(?(?:provided by|used in|used for|provided from)\)?)(?: \(?(?:provided by|used in)\)?)? (?:operating activities|operations)",
    "capex": r"(?:purchases?|acquisitions?|additions|payments) (?:of|to|for) property(?:,? plant)?(?:,? and| &) equipment(?:,? net)?|capital expenditures(?:[—–,: -]+property(?:,? plant)?(?:,? and| &) equipment)?(?:,? net)?",

}
COMPONENT_LABELS = {
    "noncontrolling_interest": r"(?:total )?(?:noncontrolling|non-controlling|minority) interests?(?: in consolidated subsidiaries)?",
    "redeemable_preferred": r"(?:total )?(?:redeemable|convertible|redeemable convertible) preferred stock",
}

FINANCIAL_FIELDS = [*LABELS, "opmargin", "freecashflow"]

MONTH_DAY = r"(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2}"


def clean(value):
    """Normalize whitespace."""
    if pd.isna(value):
        return ""
    return re.sub(r"\s+", " ", str(value).replace("\u200b", "")).strip()


def load_firms():
    firms = pd.read_csv(CSV, dtype=str, encoding="utf-8-sig")
    firms["ipo_date"] = pd.to_datetime(firms["offerdate"], format="mixed", errors="coerce")
    return firms


def read_filing(file):
    for attempt in range(2):
        try:
            return file.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            if attempt == 0 and error.errno == 60:
                time.sleep(2)
            else:
                print(f"Skipping {file}: {error}", flush=True)
                return None


def select_filings(firm):
    """Find the extracted statement files by CIK."""
    if pd.isna(firm["cik"]) or pd.isna(firm["ipo_date"]):
        return []

    cik = str(int(float(firm["cik"]))).zfill(10)
    files = []
    for folder in sorted(FILINGS.glob(f"*_{cik}")):
        if not folder.is_dir():
            continue
        files.extend(folder / name for name in STATEMENT_FILES if (folder / name).is_file())
    return files


def identify_units(text):
    """Return an explicit scale to USD millions."""
    text = clean(text).lower()
    patterns = [
        r"\b(?:in|expressed in|stated in)\s+(?:us\$?\s*|dollars?\s+in\s+)?(thousands|millions|dollars)\b",
        r"\b(thousands|millions)\s+of\s+(?:us\s+)?dollars\b",
    ]
    found = [(m.group(1), m.group(0)) for pattern in patterns for m in re.finditer(pattern, text)]
    scales = {name for name, _ in found}
    if len(scales) != 1:
        return None, "", "units_conflict" if scales else "units_unresolved"
    name = next(iter(scales))
    return {"thousands": .001, "millions": 1., "dollars": .000001}[name], found[0][1], ""


def normalize_label(text):
    text = clean(text).lower().replace("’", "'").replace("&", "and")
    text = re.sub(r"\.{2,}|…+", " ", text)
    text = re.sub(r"\s*(?:\([0-9a-z]\)|\[[0-9a-z]+\]|[*†‡]+)\s*$", "", text)
    text = re.sub(r"stockholders'|shareholders'|owners'", lambda m: m.group().replace("'", ""), text)
    text = re.sub(r"\s*(?:US\$|\$)\s*$", "", text)
    return clean(text).strip(" .:;")


def match_financial_item(label, kind):
    label = normalize_label(label)
    return [field for field in FIELDS[kind] if re.fullmatch(LABELS[field], label, re.I)]


def plaintext_grid(text):
    """Locate fixed-width columns using monetary rows."""
    lines = text.expandtabs(8).splitlines()
    token = re.compile(r"\$?\s*\(?-?\d[\d,]*(?:\.\d+)?\)?|[—–-]{1,2}")
    observations = []
    for i, line in enumerate(lines):
        split = re.search(r"\.{2,}\s*|\s{2,}(?=\$?\s*\(?-?\d|[—–-](?:\s|$))", line.rstrip())
        if not split or not re.search(r"[a-z]", line[:split.start()], re.I):
            continue
        tail = line[split.end():]
        matches = list(token.finditer(tail))
        if not matches or re.sub(token, "", tail).strip():
            continue
        observations.append((i, line[:split.start()], [(split.end()+m.end(), m.group().strip()) for m in matches]))
    if not observations:
        return pd.DataFrame()
    # Use the most frequent number of value columns.
    counts = {}
    for _, _, values in observations:
        counts[len(values)] = counts.get(len(values), 0) + 1
    width = max(counts, key=lambda n: (counts[n], n))
    reference = [values for _, _, values in observations if len(values) == width]
    centers = [sorted(v[c][0] for v in reference)[len(reference)//2] - 3 for c in range(width)]
    body = observations[0][0]
    heading_rows = []
    header = " ".join(lines[:body])
    shared_day = len(set(re.findall(MONTH_DAY, header, re.I))) == 1
    for line in lines[:body]:
        row = [""] * (width + 1)
        parts = list(re.finditer(r"\S(?:.*?\S)?(?=\s{2,}|$)", line))
        for part in parts:
            value = clean(part.group())
            if not value or re.fullmatch(r"[-_= ]+", value):
                continue
            if len(parts) == 1 and ((re.search(MONTH_DAY, value, re.I) and not re.search(r"\b(?:19|20)\d{2}\b", value) and shared_day)
                                    or (re.search(r"years? ended", value, re.I) and not re.search(r"months?|weeks?", header, re.I))):
                row[1:] = [value] * width
            else:
                center = (part.start()+part.end())/2
                col = min(range(width), key=lambda c: abs(centers[c]-center))
                row[col+1] = clean(row[col+1]+" "+value)
        heading_rows.append(row)
    data_rows = []
    known = {i: (label, values) for i, label, values in observations}
    pending = ""
    for i, line in enumerate(lines[body:], body):
        if i in known:
            label, values = known[i]
            row = [clean(pending+" "+label)] + [""]*width
            pending = ""
            for end, value in values:
                col = min(range(width), key=lambda c: abs(centers[c]-(end-3)))
                if row[col+1]:
                    row[col+1] = "AMBIGUOUS"
                else:
                    row[col+1] = value
            data_rows.append(row)
        elif re.search(r"[a-z]", line, re.I):
            pending = clean(line) if not pending else clean(pending+" "+line)
            data_rows.append([clean(line)]+[""]*width)
        elif line.strip() and not re.fullmatch(r"[\s=_-]+", line):
            pending = ""
        # Headings must not become part of the next financial label.
        if pending and re.search(r"activities|revenues?$|expenses?$|assets$|liabilities$", pending, re.I):
            pending = ""
    return pd.DataFrame(heading_rows+data_rows)


def find_statements(file):
    """Read a previously extracted statement, not the original S-1."""
    raw = read_filing(file)
    if raw is None:
        return
    soup = BeautifulSoup(raw, "html.parser")
    pre = soup.find("pre")
    if pre and "<table" in pre.get_text().lower():
        soup = BeautifulSoup(pre.get_text(), "html.parser")
    kind = STATEMENT_FILES[file.name]
    source_line = soup.find("p", string=re.compile(r"^Source:"))
    original_source = source_line.get_text(" ", strip=True).removeprefix("Source:").strip() if source_line else ""
    tables = soup.find_all("table")
    if not tables:
        tables = soup.find_all("pre")
    previous = None
    prefix = clean(" ".join(str(x) for x in reversed(tables[0].find_all_previous(string=True))))[-1800:] if tables else ""
    for table_number, table in enumerate(tables, 1):
        if table.find("table"):
            continue
        preceding = []
        for sibling in table.previous_siblings:
            if getattr(sibling, "name", None) == "table" or (getattr(sibling, "name", None) and sibling.find("table")):
                break
            preceding.append(sibling.get_text(" ", strip=True) if getattr(sibling, "name", None) else str(sibling))
        before = clean(prefix + " " + " ".join(reversed(preceding)))[-3000:]
        try:
            engine = "plaintext"
            if table.find(["td", "th"]):
                try:
                    frame = html_grid(edgar_table(table))
                    engine = "edgartools"
                except (ValueError, IndexError, TypeError):
                    frame = html_grid(table)
                    engine = "html_fallback"
            else:
                frame = plaintext_grid(table.get_text())
        except (ValueError, IndexError, pd.errors.ParserError):
            continue
        if frame.shape[1] >= 2:
            frame = frame.map(clean)
            statement = {"kind": kind, "frame": frame,
                         "source": file, "original_source": original_source, "caption": before,
                         "table_number": table_number, "parser": engine}
            # Inherit only an identical layout within this extracted statement.
            periods = extract_periods(statement)
            if not periods and engine == "edgartools":
                fallback = {**statement, "frame": html_grid(table), "parser": "html_fallback"}
                fallback_periods = extract_periods(fallback)
                if fallback_periods:
                    statement, periods, frame = fallback, fallback_periods, fallback["frame"]
            body, groups = statement_columns(statement)
            if (not periods and previous and body is not None and body == 0
                    and previous["frame"].shape[1] == frame.shape[1]
                    and [g["columns"] for g in groups] == [p["columns"] for p in previous["periods"]]):
                header = " ".join(frame.head(body+1).values.ravel())
                if not re.search(r"pro forma|as adjusted|months? ended|years? ended|weeks? ended|"+MONTH_DAY, header, re.I):
                    periods = [{**p, "body_start": body} for p in previous["periods"]]
                    statement["inherited_heading"] = True
            statement["periods"] = periods
            if periods:
                previous = statement
            yield statement


def html_grid(table):
    """Expand merged cells without losing column alignment."""
    cells = {}
    origins = {}
    rows = [r for r in table.find_all("tr") if r.find_parent("table") is table]
    for r, row in enumerate(rows):
        col = 0
        for cell in row.find_all(["td", "th"], recursive=False):
            while (r, col) in cells:
                col += 1
            text = clean(cell.get_text(" ", strip=True))
            width = max(1, min(int(cell.get("colspan", 1)), 200))
            height = max(1, min(int(cell.get("rowspan", 1)), len(rows) - r))
            for dr in range(height):
                for dc in range(width):
                    cells[r + dr, col + dc] = text
                    origins[r + dr, col + dc] = (r, col)
            col += width
    width = max((c for r, c in cells), default=-1) + 1
    frame = pd.DataFrame([[cells.get((r, c), "") for c in range(width)] for r in range(len(rows))])
    frame.attrs["origins"] = origins
    return frame


def statement_columns(statement):
    """Locate financial values before interpreting their headings."""
    frame = statement["frame"]
    body = None
    for i, row in frame.iterrows():
        label = " ".join(row.iloc[:3])
        if not re.search(r"[a-z]", label, re.I):
            continue
        if re.search(r"years? ended|months? ended|weeks? ended|January|February|March|April|May|June|July|August|September|October|November|December", label, re.I):
            continue
        if any(parse_number(x) is not None for x in row.iloc[1:]):
            body = i
            break
    if body is None:
        return None, []
    data = frame.iloc[body:body + 80]
    numeric = [c for c in range(1, frame.shape[1])
               if any(parse_number(x) is not None and
                      frame.attrs.get("origins", {}).get((r, c), (r, c))[1] == c
                      for r, x in data.iloc[:, c].items())]
    groups = []
    for col in numeric:
        columns = [col]
        for adjacent in [col - 1, col + 1]:
            if adjacent < 1 or adjacent >= frame.shape[1] or adjacent in numeric:
                continue
            tokens = {x for x in data.iloc[:, adjacent] if x}
            allowed = {"$", "(", "US$"} if adjacent < col else {")"}
            if tokens and tokens <= allowed:
                columns.append(adjacent)
        groups.append({"value_col": col, "columns": sorted(columns)})
    return body, groups


def column_heading(statement, body, col):
    """Keep heading scopes separate for each value column."""
    frame = statement["frame"]
    parts = list(dict.fromkeys(x for x in frame.iloc[:body, col] if x))
    local = " ".join(parts)
    # A caption outside the table may apply to every column.
    caption = statement.get("caption", "")
    if not re.search(MONTH_DAY, local, re.I):
        dates = list(dict.fromkeys(re.findall(MONTH_DAY, caption, re.I)))
        if len(dates) == 1:
            local = dates[0] + " " + local
    duration = r"years? ended|fiscal years?|months? ended|weeks? ended|quarter"
    if not re.search(duration, local, re.I):
        if not re.search(r"six|nine|three|quarter|transition|successor|predecessor", caption, re.I):
            matches = re.findall(r"(?:\d+\s+weeks?|years?|fiscal years?) ended", caption, re.I)
            if matches:
                local = matches[-1] + " " + local
    if not re.search(r"\b(?:19|20)\d{2}\b", local):
        dates = re.findall(rf"{MONTH_DAY},?\s+(?:19|20)\d{{2}}", caption, re.I)
        if len(set(dates)) == 1:
            local += " " + dates[0]
    return clean(local)


def reporting_end(heading):
    """Use the last explicitly stated end date."""
    years = re.findall(r"\b((?:19|20)\d{2})\b", heading)
    days = re.findall(MONTH_DAY, heading, re.I)
    if not years or not days:
        return None
    if len(set(years)) > 1 and not re.search(r"\bfrom\b|\bthrough\b|\bto\b", heading, re.I):
        return None
    end = pd.to_datetime(f"{days[-1]}, {years[-1]}", errors="coerce")
    return None if pd.isna(end) else end.strftime("%Y-%m-%d")


def flow_duration(heading):
    """Classify flows without annualizing interim amounts."""
    if re.search(r"pro forma|as adjusted|transition|predecessor|successor", heading, re.I):
        return None
    months = re.search(r"\b(\d+)\s*months?", heading, re.I)
    weeks_count = re.search(r"\b(\d+)\s*weeks?", heading, re.I)
    if (months and int(months.group(1)) != 12) or (weeks_count and int(weeks_count.group(1)) not in [52, 53]):
        return None
    if re.search(r"three|six|nine|quarter|year.to.date|\bYTD\b|\b(?:3|6|9)\s*months?", heading, re.I):
        return None
    weeks = re.search(r"\b(52|53)\s*weeks?", heading, re.I)
    if weeks:
        return {"period_months": None, "period_weeks": int(weeks.group(1))}
    if re.search(r"\b(?:twelve|12)\s*months?|\byears?\s+ended|\bfiscal years?", heading, re.I):
        return {"period_months": 12, "period_weeks": None}
    return None


def identify_periods(statement, balance=False):
    body, groups = statement_columns(statement)
    if body is None:
        return []
    label_end = min((min(g["columns"]) for g in groups), default=1)
    periods = []
    for group in groups:
        heading = column_heading(statement, body, group["value_col"])
        if re.search(r"pro forma|as adjusted|%|percent", heading, re.I):
            continue
        end = reporting_end(heading)
        duration = {} if balance else flow_duration(heading)
        if end is None or duration is None:
            continue
        # Retain explicit starts; do not infer 52/53-week boundaries.
        explicit = re.findall(rf"{MONTH_DAY},?\s+(?:19|20)\d{{2}}", heading, re.I)
        start = None
        if not balance and len(explicit) >= 2 and re.search(r"\bfrom\b|\bthrough\b|\bto\b", heading, re.I):
            parsed = pd.to_datetime(explicit[0], errors="coerce")
            if pd.notna(parsed):
                start = parsed.strftime("%Y-%m-%d")
                if not 350 <= (pd.Timestamp(end) - parsed).days <= 380:
                    continue
        periods.append({"fiscalend": end, "fiscalyear": int(end[:4]),
                        "columns": group["columns"], "body_start": body,
                        "label_end": label_end, "heading": heading,
                        "period_type": "balance_date" if balance else "annual",
                        "period_start": start, "period_months": None,
                        "period_weeks": None, **duration})
    return periods


def extract_periods(statement):
    return identify_periods(statement, balance=statement["kind"] == "balance")


def parse_number(text):
    """Parse monetary values and signs."""
    text = clean(text).replace(",", "").replace("US$", "").replace("$", "").replace("−", "-").strip()
    if text in ["—", "–", "-", "--"]:
        return 0.0
    if not re.fullmatch(r"\(?\s*-?\d+(?:\.\d+)?\s*\)?", text):
        return None
    value = float(text.replace("(", "").replace(")", "").replace(" ", ""))
    return -abs(value) if "(" in text else value


def extract_values(statement, periods):
    """Extract amounts and retain item-level evidence."""
    frame = statement["frame"]
    body = min((p["body_start"] for p in periods), default=0)
    header = statement.get("caption", "") + " " + " ".join(frame.head(body).values.ravel())
    scale, unit_caption, unit_error = identify_units(header)
    results = []
    for period in periods:
        matches = {field: [] for field in FIELDS[statement["kind"]]}
        components = {}
        section = ""
        for row_number, row in frame.iloc[period["body_start"]:].iterrows():
            label = clean(" ".join(dict.fromkeys(x for x in row.iloc[:period["label_end"]] if x)))
            normalized = normalize_label(label)
            raw_value = " ".join(row.iloc[period["columns"]])
            number = parse_number(raw_value)
            if number is None and re.search(r"pro forma|per share|earnings per share", normalized):
                section = "supplemental"
            if section == "supplemental":
                continue
            fields = match_financial_item(label, statement["kind"])
            if (statement["kind"] == "cashflow" and re.fullmatch(r"operating activities", normalized)
                    and re.search(r"net cash (?:provided|used)", header, re.I)):
                fields.append("opcashflow")
            # Keep accounting components outside the main financial CSV.
            if statement["kind"] == "balance" and number is not None and scale is not None:
                for component, pattern in COMPONENT_LABELS.items():
                    if re.fullmatch(pattern, normalized):
                        components.setdefault(component, []).append(number*scale)
            for field in fields:
                signed = number
                if signed is not None:
                    if field in ["opincome", "netincome"] and "loss" in normalized and "income" not in normalized:
                        signed = -abs(signed)
                    if field == "opcashflow" and "used" in normalized and "provided" not in normalized:
                        signed = -abs(signed)
                    if field == "capex":
                        signed = abs(signed)
                matches[field].append({"label": label, "row": int(row_number), "raw_value": raw_value,
                                       "amount": signed*scale if signed is not None and scale is not None else None})
        values, evidence = {}, {}
        for field, candidates in matches.items():
            valid = [c["amount"] for c in candidates if c["amount"] is not None]
            distinct = set(valid)
            reason = ("row_unmatched" if not candidates else unit_error if scale is None else
                      "value_unresolved" if not valid else "value_conflict" if len(distinct)>1 else "")
            if not reason:
                values[field] = valid[0]
            evidence[field] = {"status": reason or "extracted", "matches": candidates,
                               "heading": period["heading"], "scale_to_millions": scale,
                               "units_caption": unit_caption, "table_number": statement.get("table_number", 1),
                               "parser": statement.get("parser", "html_fallback")}
        results.append({**period, "values": values, "currency": "USD",
                        "kind": statement["kind"], "source": statement["source"],
                        "original_source": statement.get("original_source", ""),
                        "units_identified": scale is not None, "evidence": evidence,
                        "components": {k: v[0] for k,v in components.items() if len(set(v))==1}})
    return results


def matching_coverage(left, right):
    for field in ["period_start", "period_months", "period_weeks"]:
        a, b = left.get(field), right.get(field)
        if a is not None and b is not None and a != b:
            return False
    return left["fiscalend"] == right["fiscalend"]


def combine_result(selected, result):
    """Combine agreeing continuation tables; blank conflicts."""
    key = (result["fiscalend"], result["kind"])
    if key not in selected:
        selected[key] = result
        return
    prior = selected[key]
    if not matching_coverage(prior, result):
        prior["values"] = {}
        prior["coverage_conflict"] = True
        return
    if prior.get("coverage_conflict"):
        return
    conflicts = prior.setdefault("value_conflicts", set())
    for field, value in result["values"].items():
        if field in conflicts:
            continue
        if field in prior["values"] and prior["values"][field] != value:
            prior["values"].pop(field)
            prior["evidence"][field]["status"] = "value_conflict"
            conflicts.add(field)
        else:
            prior["values"][field] = value
            if "evidence" in result:
                prior["evidence"][field] = result["evidence"][field]


def build_panel(firms, audit=None):
    """Extract each firm once, then join statements by reporting date."""
    rows = []
    audit = [] if audit is None else audit
    keys = firms["cik"].fillna("NAME:" + firms["firmname"]) + "|" + firms["offerdate"]
    firms = firms.loc[~keys.duplicated()]
    for count, (_, firm) in enumerate(firms.iterrows(), 1):
        identity = {field: firm[field] for field in ["cik", "ticker"]}
        selected = {}
        files = select_filings(firm)
        for kind in FIELDS:
            if not any(STATEMENT_FILES[f.name] == kind for f in files):
                audit.append({**identity, "kind": kind, "status":
                              "missing_cik" if not clean(firm["cik"]) else "statement_missing"})
        for file in files:
            found = False
            for statement in find_statements(file):
                found = True
                if not statement["periods"]:
                    audit.append({**identity, "source": str(file), "kind": statement["kind"],
                                  "status": "no_eligible_annual_period" if statement["kind"] != "balance" else "date_unresolved"})
                for result in extract_values(statement, statement["periods"]):
                    if pd.Timestamp(result["fiscalend"]) > firm["ipo_date"]:
                        audit.append({**identity, "source": str(file), "kind": result["kind"],
                                      "fiscalend": result["fiscalend"], "status": "after_ipo_excluded"})
                    else:
                        combine_result(selected, result)
            if not found:
                audit.append({**identity, "source": str(file), "kind": STATEMENT_FILES[file.name],
                              "status": "table_unreadable"})
        ends = sorted({end for end, kind in selected})
        for end in ends:
            results = {kind: selected[end, kind] for kind in FIELDS if (end, kind) in selected}
            flows = [results[k] for k in ["income", "cashflow"] if k in results]
            conflict = len(flows) == 2 and not matching_coverage(*flows)
            row = firm.drop(labels="ipo_date").to_dict()
            row.update(dict.fromkeys(FINANCIAL_FIELDS))
            row.update(fiscalend=end, fiscalyear=int(end[:4]),
                       yrsinceipo=int(end[:4])-int(firm["offeryear"]), currency="USD",
                       amount_unit="millions", period_type="annual" if flows else "balance_date")
            if conflict:
                row["flow_coverage_conflict"] = True
            for kind, result in results.items():
                blocked = result.get("coverage_conflict") or (conflict and kind != "balance")
                if not blocked:
                    row.update(result["values"])
                for field in ["heading", "period_start", "period_months", "period_weeks", "period_type", "units_identified"]:
                    row[f"{kind}_{field}"] = result.get(field)
                row[f"{kind}_source"] = result["source"].name
                row[f"{kind}_original_source"] = result["original_source"]
                for field, evidence in result["evidence"].items():
                    audit.append({**identity, "kind": kind, "fiscalend": end, "variable": field,
                                  "source": str(result["source"]), "original_source": result["original_source"],
                                  **evidence, "matches": json.dumps(evidence["matches"]),
                                  "status": "coverage_conflict" if blocked else evidence["status"]})
            if flows and not conflict:
                for field in ["period_start", "period_months", "period_weeks"]:
                    row[field] = next((f[field] for f in flows if f.get(field) is not None), None)
            if row["equity"] is not None:
                row["equity_method"] = "reported"
            if "balance" in results:
                row["balance_components"] = json.dumps(results["balance"].get("components", {}))
            if all(row[f] is not None for f in ["totassets", "totliabilities", "equity"]):
                row["accounting_residual"] = row["totassets"]-row["totliabilities"]-row["equity"]
            for output, numerator, denominator in [
                ("opmargin", "opincome", "revenue"),
            ]:
                if row[numerator] is not None and row[denominator] is not None and row[denominator] > 0:
                    row[output] = row[numerator] / row[denominator]
            if row["opcashflow"] is not None and row["capex"] is not None:
                row["freecashflow"] = row["opcashflow"]-row["capex"]
            rows.append(row)
        print(f"[{count}/{len(firms)}] {firm['firmname']} ({firm['ticker']}, CIK {firm['cik']}): {len(ends)} reporting dates", flush=True)
    return pd.DataFrame(rows)


def update_existing(firms, panel):
    """Update years and preserve unmatched rows."""
    def firm_key(row):
        cik = clean(row.get("cik"))
        identifier = str(int(float(cik))) if cik else clean(row.get("firmname"))
        date = pd.to_datetime(row.get("offerdate"), format="mixed", errors="coerce")
        return (identifier, str(date.date()) if pd.notna(date) else clean(row.get("offerdate")))

    def period_key(row):
        end = pd.to_datetime(row.get("fiscalend"), errors="coerce")
        return str(end.date()) if pd.notna(end) else clean(row.get("fiscalend"))

    updates = {
        (firm_key(row), period_key(row)): row.to_dict()
        for _, row in panel.iterrows()
    }
    matched_firms = {key[0] for key in updates}
    records = []
    for _, original in firms.drop(columns="ipo_date", errors="ignore").iterrows():
        key = (firm_key(original), period_key(original))
        # Replace blank-period placeholders.
        placeholder = not key[1] and not clean(original.get("fiscalyear"))
        if placeholder and key[0] in matched_firms:
            continue
        record = original.to_dict()
        if key in updates:
            replacement = updates.pop(key)
            record.update({k: v for k, v in replacement.items() if clean(v) != ""})
            # Clear stale amounts when the new period cannot support them.
            for field in FINANCIAL_FIELDS:
                if field in replacement:
                    record[field] = replacement[field]
        records.append(record)
    records.extend(updates.values())
    columns = list(dict.fromkeys([
        *firms.drop(columns="ipo_date", errors="ignore").columns, *panel.columns
    ]))
    return pd.DataFrame(records, columns=columns)


def rebuild_financials(firms, panel):
    """Preserve one metadata row for firms without new results."""
    keys = firms["cik"].fillna("NAME:"+firms["firmname"]) + "|" + firms["offerdate"]
    base = firms.loc[~keys.duplicated()].drop(columns="ipo_date", errors="ignore").copy()
    for field in [*FINANCIAL_FIELDS, "fiscalend", "fiscalyear", "yrsinceipo"]:
        if field in base:
            base[field] = None
    return update_existing(base, panel)


def validate_records(panel):
    if panel.empty:
        return
    fields = list(LABELS)
    present = panel[fields].notna()
    print(f"Financial values: {present.any(axis=1).sum()} rows for {panel.loc[present.any(axis=1), 'cik'].nunique()} firms.")
    print(f"All eight inputs: {present.all(axis=1).sum()} rows for {panel.loc[present.all(axis=1), 'cik'].nunique()} firms.")
    duplicate = panel.duplicated(["cik", "offerdate", "fiscalend"]).sum()
    print(f"Duplicate firm-period rows: {duplicate}")
    if "accounting_residual" in panel:
        gap = pd.to_numeric(panel["accounting_residual"], errors="coerce")
        assets = pd.to_numeric(panel["totassets"], errors="coerce")
        flagged = gap.abs() > assets.abs().mul(.01).clip(lower=.01)
        print(f"Accounting residuals above 1% of assets: {flagged.sum()} (check preferred stock/noncontrolling interests)")
    for field in LABELS:
        print(f"  {field}: {panel[field].notna().sum()} populated rows")


def save_results(firms, panel, audit, rebuild=False):
    expected_bytes = OUTPUT.read_bytes() if OUTPUT.exists() else None
    columns = firms.drop(columns="ipo_date", errors="ignore").columns.tolist()
    financial = panel.reindex(columns=columns)
    updated = rebuild_financials(firms, financial) if rebuild else update_existing(firms, financial)
    identifiers = [c for c in ["cik", "firmname", "fiscalyear", "fiscalend"] if c in panel]
    sources = panel[identifiers + [c for c in panel if c not in columns]]
    if SOURCES.exists() and not rebuild:
        prior = pd.read_csv(SOURCES, dtype=str)
        sources = pd.concat([prior, sources], ignore_index=True).drop_duplicates(subset=identifiers, keep="last")
    # Back up before replacing existing results.
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    for file in [OUTPUT, SOURCES, AUDIT]:
        if file.exists():
            shutil.copy2(file, file.with_name(f"{file.stem}.backup-{stamp}{file.suffix}"))
    for file, data in [(SOURCES, sources), (AUDIT, pd.DataFrame(audit)), (OUTPUT, updated)]:
        if file == OUTPUT:
            save_financials(file, data.to_csv(index=False), expected_bytes=expected_bytes)
        else:
            temporary = file.with_suffix(".tmp.csv")
            data.to_csv(temporary, index=False)
            temporary.replace(file)
    print(f"Updated {OUTPUT}: {len(updated)} rows. Backups use suffix {stamp}.")
    print(f"Sources: {SOURCES}\nExtraction diagnostics: {AUDIT}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rebuild", action="store_true", help="Rebuild financials without retaining old extracted values")
    parser.add_argument("--dry-run", action="store_true", help="Report results without changing CSVs")
    args = parser.parse_args()
    firms = load_firms()
    audit = []
    panel = build_panel(firms, audit)
    validate_records(panel)
    if args.dry_run:
        print("Dry run: no CSVs changed.")
        return
    if panel.empty:
        print("No reporting periods extracted. No files changed.")
        return
    save_results(firms, panel, audit, args.rebuild)


if __name__ == "__main__":
    main()
