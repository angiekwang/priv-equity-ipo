from pathlib import Path
import sys

# Resolve the shared writer when imported by filename or run from another directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from firmfinancials_io import save_financials
from html import escape
import argparse
import re
import pandas as pd
from bs4 import BeautifulSoup
from s1_edgar import edgar_table, TITLES

DIR = Path(__file__).resolve().parents[1]
CSV = DIR / "basedata/firmlist50.csv"
FILINGS = DIR / "filings"
MONTH_DAY = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+\d{1,2}"
FIELDS = ["totassets", "totliabilities", "equity"]
ANCHORS = FIELDS+["cash"]
BALANCE_TITLE = r"(?:consolidated\s+and\s+combined\s+)?" + TITLES["balance"]


def clean(value):
    """Normalize whitespace."""
    if pd.isna(value):
        return ""
    return re.sub(r"\s+", " ", str(value).replace("\u200b", "")).strip()

def identify_units(text):
    """Return an explicit scale to USD millions."""
    text = clean(text).lower()
    patterns = [
        r"\b(?:in|expressed in|stated in)\s+(?:u\.?s\.?(?:d|\$)?\s*|dollars?\s+in\s+)?(thousands|millions|dollars)\b",
        r"\b(thousands|millions)\s+of\s+(?:u\.?s\.?\s+)?dollars\b",
    ]
    found = [(m.group(1), m.group(0)) for pattern in patterns for m in re.finditer(pattern, text)]
    found += [("thousands",m[0]) for m in re.finditer(r"\b(?:in|amounts?\s+in)\s+0{3}(?:['’]s|s)?\b",text)]
    found += [("dollars",m[0]) for m in re.finditer(r"\bin\s+whole dollars\b",text)]
    scales = {name for name, _ in found}
    if len(scales) != 1:
        return None, "", "units_conflict" if scales else "units_unresolved"
    name = next(iter(scales))
    return {"thousands": .001, "millions": 1., "dollars": .000001}[name], found[0][1], ""

def normalize_label(text):
    text = clean(text).lower().replace("’", "'").replace("&", "and").replace("deficiency","deficit")
    text = re.sub(r"\b(stockholder|shareholder|owner|member|partner|parent)'s\b", r"\1s", text)
    text = text.replace("stockholder's", "stockholders").replace("owner's", "owners").replace("members'", "members").replace("partners'", "partners")
    text = re.sub(r"\.{2,}|…+", " ", text)
    text = re.sub(r"\s*\((?:notes?|includes)\b[^)]*\)", "", text)
    text = re.sub(r"\s*(?:\([0-9a-z]\)|\[[0-9a-z]+\]|[*†‡]+)\s*$", "", text)
    text = re.sub(r"stockholders'|shareholders'|owners'|policyholders'", lambda m: m.group().replace("'", ""), text)
    text = re.sub(r"\s*(?:US\$|\$)\s*$", "", text)
    return clean(text).strip(" .:;")

def is_equity(label):
    return not re.search(r"\bliabilities\b",label) and bool(
        re.search(r"(?:stockholders|shareholders|members|partners|owners|parents|invested|group).*?(?:equity|deficit|investment|capital)",label)
        or re.fullmatch(r"(?:total )?(?:(?:business|division(?:al)?|group|parent company) )?equity(?: \(deficit\))?(?: attributable to .+)?",label)
        or label=="total reserves for policyholders protection")

def plaintext_grid(text):
    """Locate fixed-width columns using monetary rows."""
    lines = text.expandtabs(8).splitlines()
    token = re.compile(r"\$?\s*(?:\(?-?\d[\d,]*(?:\.\d+)?\)?|[—–-]{1,2})")
    observations = []
    for i, line in enumerate(lines):
        if not observations and re.match(MONTH_DAY,line.strip(),re.I):
            continue
        split = re.search(r"\.{2,}\s*|\s{2,}(?=\$?\s*\(?-?\d|[—–-](?:\s|$))", line.rstrip())
        note_number = split and observations and re.fullmatch(r"\(?\d+\)?",line[:split.start()].strip())
        if not split or (not re.search(r"[a-z]", line[:split.start()], re.I) and not note_number):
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
        months = list(re.finditer(MONTH_DAY+r",?",line,re.I))
        full_dates = list(re.finditer(MONTH_DAY+r",?\s+(?:19|20)\d{2}",line,re.I))
        parts = full_dates if len(full_dates)>1 else months if len(months)>1 else list(re.finditer(r"\S(?:.*?\S)?(?=\s{2,}|$)", line))
        for part in parts:
            value = clean(part.group())
            for short,month in [("Jan","January"),("Feb","February"),("Mar","March"),("Apr","April"),("Jun","June"),("Jul","July"),("Aug","August"),("Sep","September"),("Oct","October"),("Nov","November"),("Dec","December")]:
                value = re.sub(r"\b"+short+r"\.?(?=\s+\d)",month,value,flags=re.I)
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
    # Some statements leave the assets/equity total unlabelled.
    for i,line in enumerate(lines[body:],body):
        matches = list(token.finditer(line))
        if i not in known and len(matches)==width and not re.sub(token,"",line).strip():
            known[i] = ("", [(m.end(),m.group().strip()) for m in matches])
    pending = ""
    for i, line in enumerate(lines[body:], body):
        if i in known:
            label, values = known[i]
            row = [clean(pending+" "+label) if label else ""] + [""]*width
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
            if re.match(r"(?:liabilities|stockholders?|shareholders?|members|assets|commitments|contingencies)\b",clean(line),re.I):
                pending = ""
        elif line.strip() and not re.fullmatch(r"[\s=_-]+", line):
            pending = ""
        # Headings must not become part of the next financial label.
        if pending and re.search(r"activities|revenues?$|expenses?$|assets$|liabilities$", pending, re.I):
            pending = ""
    return pd.DataFrame(heading_rows+data_rows)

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

def parse_number(text):
    """Parse monetary values and signs."""
    text = clean(text).replace(",", "").replace("US$", "").replace("$", "").replace("−", "-").strip()
    if text in ["—", "–", "-", "--"]:
        return 0.0
    if not re.fullmatch(r"\(?\s*-?\d+(?:\.\d+)?\s*\)?", text):
        return None
    value = float(text.replace("(", "").replace(")", "").replace(" ", ""))
    return -abs(value) if "(" in text else value

def load_firms():
    firms = pd.read_csv(CSV, dtype=str, encoding="utf-8-sig")
    eligible = []
    for _, firm in firms.drop_duplicates(["cik", "firmname", "offerdate"]).dropna(subset=["cik"]).iterrows():
        paths = sorted(FILINGS.glob(f"*_{int(float(firm.cik)):010d}/consolidated_balance_sheet.html"))
        if paths:
            eligible.append((firm, paths[0]))
    by_cik = {str(int(float(firm.cik))): (firm,path) for firm,path in eligible}
    return firms, [pair for _,pair in sorted(by_cik.items())]


def filing_date(raw):
    text = clean(BeautifulSoup(raw[:25000], "html.parser").get_text(" ", strip=True))
    match = re.search(r"as filed.{0,130}?on\s+("+MONTH_DAY+r",?\s+(?:19|20)\d{2})", text, re.I)
    if match:
        return pd.to_datetime(match[1], errors="coerce")
    match = re.search(r"FILED AS OF DATE:\s*(\d{8})", raw[:10000])
    return pd.to_datetime(match[1], format="%Y%m%d") if match else pd.NaT


def entity_key(text):
    text = re.sub(r"\b([A-Z])\s+(?=[A-Z]{2,}\b)",r"\1",text)
    text = re.sub(r"\([^)]*\)","",text.lower()).replace("’", "'").replace("'", "").replace(".", "")
    text = re.sub(r"^.*?financial statements\s*","",text)
    words = re.findall(r"[a-z0-9]+",text)
    ignored = {"the","and","subsidiaries","subsidiary","inc","incorporated","corporation","corp","llc","lp","ltd","limited","company","co","fsb","predecessor","successor"}
    return "".join({"rntnt":"restaurant","grp":"group","int":"international","intl":"international",
                    "amer":"american","pharms":"pharmaceuticals"}.get(w,w) for w in words if w not in ignored)


def issuer_name(raw):
    soup = BeautifulSoup(raw[:60000],"html.parser")
    for node in soup.find_all(["p","font","center"]):
        label = clean(node.get_text(" ",strip=True))
        combined = re.fullmatch(r"(.{3,180}?)\s*\(Exact name of (?:the )?registrant[^)]*\)",label,re.I)
        if combined:
            return clean(combined[1])
        if len(label)>150 or not re.match(r"\(?Exact name of (?:the )?registrant",label,re.I):
            continue
        for previous in node.find_all_previous(["p","b","center"],limit=6):
            name = clean(previous.get_text(" ",strip=True))
            if len(name)<180 and re.search(r"\b(?:inc|corp|corporation|company|ltd|bancorporation|l\.?p)\.?$",name,re.I):
                return name
    text = soup.get_text("\n",strip=True)
    match = re.search(r"([^\n]{3,180})\n+[ \t]*\(?Exact name of (?:the )?registrant",text,re.I)
    return clean(match[1]) if match else ""


def nearby_entity(heading, prefix, brands=()):
    if prefix:
        return prefix
    for node in heading.find_all_previous(["p","b","strong","font","div"],limit=30):
        text = re.sub(r"\b([A-Z])\s+(?=[A-Z]{2,}\b)",r"\1",node.get_text(" ",strip=True))
        if len(text)>180 or not entity_key(text) or re.search(r"\b(?:audited|notes?|statements?|have|were|see|report|contents|directors|stockholders)\b",text,re.I):
            continue
        if entity_key(text) in brands:
            return clean(text)
        if re.search(r"\b(?:inc\.?|incorporated|corporation|bancorporation|bancorp|company|corp\.?|l\.?l\.?c\.?|limited|bank|l\.?p\.?)\b",text,re.I):
            return clean(text)
    context, length = [], 0
    for node in heading.previous_elements:
        if isinstance(node,str) and clean(node):
            context.append(str(node))
            length += len(node)
        if length>5000:
            break
    names = re.findall(r"(?:balance sheets?|statements? of financial (?:condition|position)) of (.{3,200}?) (?:as of|at)\b",clean(" ".join(reversed(context))),re.I)
    if names:
        return names[-1]
    return ""

def audit_dates(heading, brands):
    context, length = [], 0
    for node in heading.previous_elements:
        if isinstance(node,str):
            context.append(str(node))
            length += len(node)
        if length>8000:
            break
    text = clean(" ".join(reversed(context)))
    reports = list(re.finditer(r"balance sheets of (.{3,200}?) (?:as of|at) (.{3,200}?)\s*,?\s+and (?:the )?related",text,re.I))
    for report in reversed(reports):
        if entity_key(report[1]) in brands:
            dates = re.findall(MONTH_DAY+r",?\s+(?:19|20)\d{2}",report[2],re.I)
            return sorted({pd.Timestamp(d).strftime("%Y-%m-%d") for d in dates})
    return []


def full_statement(raw, firm_name=""):
    brand = entity_key(firm_name)
    original_brand = brand
    # Operating/holding-company names documented in these IPO filings.
    brand = {"shakeshack":"sseholdings", "buckeyegpholdings":"mainlinemanagement",
             "wolverinebancorp":"wolverinebank",
             "chefswarehouse":"chefswarehouseholdings",  # S-1 conversion disclosure.
             "marlinbusinessservices":"marlinleasing",  # S-1 reorganization.
             "copanoenergy":"copanoenergyholdings",  # S-1 name change.
             "beasleybroadcastgroup":"beasleyfmacquisitionrelatedcompanies",  # Corporate reorganization.
             "wellchoice":"empirehealthchoice",  # Insurance conversion.
             "employersholdings":"eigmutualholding",  # Conversion/name change.
             "centurynextfinancial":"bankofruston",  # Mutual-to-stock conversion.
             "carrollbancorp":"carrollcommunitybank",
             "hometrustbancshares":"hometrustbank",
             "hamiltonbancorp":"hamiltonbank",
             "towerinternational":"towerautomotive",  # Corporate conversion.
             "carvana":"carvanagroup",  # Financial-reporting predecessor.
             "bellringbrands":"activenutrition",  # Financial-reporting predecessor.
             "sciplay":"sgsocialholdingii",  # Financial-reporting predecessor.
             "greenhill":"greenhillholdings",  # Reorganization and merger.
             "krispykremedoughnuts":"krispykremedoughnut"}.get(brand,brand)  # Operating predecessor.
    issuer = entity_key(issuer_name(raw))
    brands = {brand}-{''}
    # A cover name cannot establish a link to an unrelated issuer.
    if issuer and any(issuer==b or (len(b)>=8 and issuer.startswith(b)) for b in [brand,original_brand] if b):
        brands.add(issuer)
    if brand=="journal":
        brands.add("journalcommunications")  # IPO reorganization into Journal Communications.
    if original_brand=="beasleybroadcastgroup":
        brands.add("beasleyfmacquisition")
    if not re.search(r"<td\b",raw,re.I):
        plain = re.sub(r"<[^>]*>", "", raw)
        sections = []
        for match in re.finditer(r"(?im)^[ \t]*"+BALANCE_TITLE+r"[ \t]*$", plain):
            if re.match(r"\s*Data\b",plain[match.end():],re.I):
                continue
            companies = [clean(line) for line in plain[max(0,match.start()-1000):match.start()].splitlines()
                         if entity_key(line) in brands]
            if brand and not companies:
                continue
            context = plain[max(0,match.start()-1000):match.start()].splitlines()
            if any(re.fullmatch(r"\(?PARENT[ -]COMPANY(?: ONLY)?\)?",clean(line),re.I) for line in context[-12:]):
                continue
            legal = [clean(line) for line in context if clean(line).isupper() and
                     re.fullmatch(r".{1,160}\b(?:INC\.?|INCORPORATED|CORPORATION|CORP\.?|COMPANY|L\.?P\.?|LLC|LIMITED)(?: AND (?:SUBSIDIARIES|RELATED COMPANIES))?",clean(line))]
            if legal and entity_key(legal[-1]) not in brands:
                continue
            text = plain[match.start():]
            end = re.search(r"(?im)^\s*(?:(?:CONSOLIDATED|COMBINED|UNAUDITED|AUDITED|CONDENSED|AND)\s+)*STATEMENTS?\s+OF\b|^\s*NOTES TO",text[100:])
            text = text[:end.start()+100] if end else text[:30000]
            if re.search(r"(?im)^\s*(?:current )?assets\s*:?\s*$",text):
                sections.append('<section data-entity="'+escape(companies[-1] if companies else firm_name,quote=True)+'"><p>'+escape(clean(match.group()))+'</p><pre>'+escape(text)+'</pre></section>')
        if sections:
            return "\n".join(sections)
    soup = BeautifulSoup(raw, "html.parser")
    sections, seen = [], set()
    for heading in soup.find_all(["p", "b", "strong", "font", "h1", "h2", "h3", "center", "div"]):
        parts, length = [], 0
        for part in heading.stripped_strings:
            length += len(part)+1
            if length>350:
                break
            parts.append(part)
        if length>350:
            continue
        text = clean(" ".join(parts))
        match = re.search(BALANCE_TITLE,text,re.I)
        if not match or len(text)>350:
            continue
        if heading.find("a",href=True) or heading.find_parent("a",href=True):
            continue
        if re.search(r"pro[ -]*forma|as adjusted",text,re.I):
            continue
        prefix, suffix = text[:match.start()].strip(), text[match.end():].strip()
        if prefix and brands and entity_key(prefix) not in brands:
            continue
        date_item = r"(?:"+MONTH_DAY+r"(?:,?\s+(?:19|20)\d{2})?|(?:19|20)\d{2})"
        date_suffix = r"(?:(?:as of|at)\s+)?"+date_item+r"(?:\s*(?:,|and)\s*(?:as of\s+)?"+date_item+r")*(?:\s*\(.*\))*"
        suffix = re.sub(r"\([^)]*\)","",suffix).strip()
        units_suffix = re.match(r"in (?:thousands|millions|dollars)\b",suffix,re.I) and identify_units(suffix)[0] is not None
        if suffix and not units_suffix and not re.fullmatch(r"[—– -]*unaudited",suffix,re.I) and not re.fullmatch(date_suffix,suffix,re.I):
            continue
        company = nearby_entity(heading,prefix,brands)
        if brands and entity_key(company) not in brands:
            continue
        if re.search(r"parent[ -]company",company+" "+text,re.I):
            continue
        table = heading.find_next("table")
        if table is None or id(table) in seen:
            continue
        if not any(re.fullmatch(r"(?:current |total )?assets",clean(c.get_text(" ",strip=True)).lower().strip(":")) for c in table.find_all(["td","th","p","font"])):
            continue
        first_table = table
        pieces = []
        for _ in range(6):
            if table is None:
                break
            pieces.append(str(table))
            text = normalize_label(BeautifulSoup(" ".join(pieces), "html.parser").get_text(" ", strip=True))
            finished = bool(re.search(r"(?:total|net) (?:liabilities(?:,| and).*?(?:equity|deficit|earnings|capital)|(?:stockholders|shareholders|members|partners|owners|invested|group).*?(?:equity|deficit|capital))", text) or re.search(r"(?:members|partners)['’]? equity [\d($-]",text))
            next_table = table.find_next("table")
            if not finished:
                for node in table.next_elements:
                    if node is next_table:
                        break
                    if getattr(node,"name",None) in ["p","b","font","div","center"]:
                        title = clean(node.get_text(" ",strip=True))
                        if len(title)<250 and re.match(TITLES["income"]+"|"+TITLES["cashflow"],title,re.I):
                            finished = True
                            break
            if finished:
                context = [heading.get_text(" ",strip=True)]
                for node in heading.find_all_previous(["p","font","center"],limit=8):
                    nearby = clean(node.get_text(" ",strip=True))
                    if len(nearby)>350 or re.search(r"statements? of|notes to",nearby,re.I):
                        break
                    if identify_units(nearby)[0] is not None:
                        context.insert(0,nearby)
                        break
                for node in heading.next_elements:
                    if node is first_table:
                        break
                    if isinstance(node,str):
                        context.append(node)
                caption = clean(" ".join(context))
                if len(caption)<1200:
                    seen.add(id(first_table))
                    dates = audit_dates(heading,brands) if not re.search(MONTH_DAY,first_table.get_text(" ",strip=True)[:800],re.I) else []
                    sections.append('<section data-entity="'+escape(company,quote=True)+'" data-audit-dates="'+",".join(dates)+'"><p>'+escape(caption)+"</p>"+"\n".join(pieces)+'</section>')
                break
            table = next_table
    return "\n".join(sections) if sections else None


def column_dates(frame, caption="", audited=()):
    # Read each physical value column independently.
    body = next((i for i,row in frame.iterrows()
                 if re.search(r"[a-z]", " ".join(row.iloc[:3]), re.I)
                 and not re.search(MONTH_DAY+r"|years? ended|months? ended|in thousands|in millions", " ".join(row.iloc[:3]), re.I)
                 and any(parse_number(x) is not None for x in row.iloc[1:])), None)
    if body is None:
        return []
    columns = [c for c in range(1, frame.shape[1]) if sum(parse_number(x) is not None for x in frame.iloc[body:,c]) >= 3]
    header_days = set(re.findall(MONTH_DAY," ".join(frame.iloc[:body].values.ravel()),re.I))
    years = sorted({x for x in frame.iloc[:body].values.ravel() if re.fullmatch(r"(?:19|20)\d{2}",x)})
    year_ends = dict(zip(years,audited)) if not header_days and len(years)==len(audited) and all(0<=pd.Timestamp(d).year-int(y)<=1 for y,d in zip(years,audited)) else {}
    # Some banks place the shared years above a separate full-date column.
    full_dates = {}
    caption_dates = set(re.findall(MONTH_DAY+r",?\s+(?:19|20)\d{2}",caption,re.I))
    if len(columns)==1 and len(caption_dates)==1 and not re.search(r"\b(?:19|20)\d{2}\b", " ".join(frame.iloc[:body,columns[0]])):
        full_dates[columns[0]] = pd.to_datetime(next(iter(caption_dates))).strftime("%Y-%m-%d")
    for col in columns:
        matches = re.findall(MONTH_DAY+r",?\s+(?:19|20)\d{2}|\b(?:19|20)\d{2}-\d{2}-\d{2}\b", " ".join(frame.iloc[:body,col]), re.I)
        if matches:
            full_dates[col] = pd.to_datetime(matches[-1]).strftime("%Y-%m-%d")
    shared_date = set(re.findall(MONTH_DAY+r",?\s+(?:19|20)\d{2}", " ".join(frame.iloc[:body].values.ravel()), re.I))
    shared_years = set(re.findall(r"\b(?:19|20)\d{2}\b", " ".join(frame.iloc[:body].values.ravel())))
    if len(shared_date)==1 and shared_years=={str(pd.Timestamp(next(iter(shared_date))).year)}:
        end = pd.Timestamp(next(iter(shared_date)))
        for col in columns:
            years = set(re.findall(r"\b(?:19|20)\d{2}\b", " ".join(frame.iloc[:body,col])))
            if not years or years=={str(end.year)}:
                full_dates.setdefault(col,end.strftime("%Y-%m-%d"))
    remaining = [c for c in columns if c not in full_dates]
    for _,row in frame.iloc[:body].iterrows():
        years = list(dict.fromkeys(x for x in row if re.fullmatch(r"(?:19|20)\d{2}",x)))
        if full_dates and len(years)==len(remaining):
            for col,year in zip(remaining,years):
                days = re.findall(MONTH_DAY," ".join(frame.iloc[:body,col]),re.I)
                if days:
                    full_dates[col] = pd.to_datetime(days[-1]+", "+year).strftime("%Y-%m-%d")
    dates = []
    for col in columns:
        heading = " ".join(dict.fromkeys(x for x in frame.iloc[:body,col] if x))
        if re.search(r"pro[ -]*forma|adjusted|average|yield|rate|%", heading, re.I):
            continue
        year = re.findall(r"\b(?:19|20)\d{2}\b", heading)
        if year and year[-1] in year_ends:
            full_dates[col] = year_ends[year[-1]]
        day = re.findall(MONTH_DAY, heading, re.I)
        if year and not day:
            explicit = {pd.Timestamp(x).strftime("%Y-%m-%d") for x in re.findall(MONTH_DAY+r",?\s+"+year[-1]+r"\b",caption,re.I)}
            if len(explicit)==1:
                full_dates[col] = explicit.pop()
        if not day:
            stated_days = list(dict.fromkeys(re.findall(MONTH_DAY, re.split(BALANCE_TITLE,caption,flags=re.I)[-1], re.I)))
            if len(stated_days)==1:
                day=stated_days
        if not day and len(header_days)==1:
            day = list(header_days)
        if not day:
            for left in range(col-1, 0, -1):
                day = re.findall(MONTH_DAY, " ".join(frame.iloc[:body,left]), re.I)
                if day:
                    break
        if col in full_dates:
            dates.append((col,full_dates[col],body,heading))
            continue
        if year and day:
            end = pd.to_datetime(f"{day[-1]}, {year[-1]}", errors="coerce")
            if pd.notna(end):
                dates.append((col, end.strftime("%Y-%m-%d"), body, heading))
    return dates


def table_frame(table):
    if not table.find("td"):
        return plaintext_grid(table.get_text())
    try:
        return html_grid(edgar_table(table))
    except (ValueError, IndexError, TypeError):
        return html_grid(table)


def statement_grid(tables, caption, audited=()):
    # Align continuation tables by dates, never by position across statements.
    rows, dates, headers, previous = [], [], [], None
    for table in tables:
        frame = table_frame(table)
        if frame.empty:
            continue
        periods = column_dates(frame,caption,audited)
        if not periods and previous and frame.shape[1]==previous[0]:
            periods = [(c,end,0,heading) for c,end,_,heading in previous[1]]
        if not periods:
            continue
        previous = (frame.shape[1],periods)
        body = min(r[2] for r in periods)
        first = min(c for c in range(1,frame.shape[1]) if
                    sum(parse_number(x) is not None for x in frame.iloc[body:,c])>=3)
        headers.extend(frame.head(body).values.ravel())
        for _,row in frame.iloc[:body].iterrows():
            label = clean(" ".join(dict.fromkeys(x for x in row.iloc[:first] if x)))
            if re.match(r"(?:liabilities|current liabilities|stockholders|shareholders|members|partners|owners|invested)\b",label,re.I):
                rows.append((label,{}))
        for _,end,_,_ in periods:
            if end not in dates:
                dates.append(end)
        for _,row in frame.iloc[body:].iterrows():
            label = clean(" ".join(dict.fromkeys(x for x in row.iloc[:first] if x)))
            values = {}
            for col,end,_,_ in periods:
                value = row.iloc[col]
                for adjacent in [col-1,col+1]:
                    if 0<adjacent<frame.shape[1] and row.iloc[adjacent] in ["$","(",")"]:
                        value = row.iloc[adjacent]+value if adjacent<col else value+row.iloc[adjacent]
                values[end] = value
            rows.append((label,values))
    grid = pd.DataFrame([["",*dates]]+[[label,*[v.get(d,"") for d in dates]] for label,v in rows]) if dates else pd.DataFrame()
    grid.attrs["unit_headers"] = " ".join(headers)
    return grid


def extract_table(table, caption, frame=None):
    if frame is None:
        frame = table_frame(table)
    if frame.empty:
        return []
    periods = column_dates(frame,caption)
    if not periods:
        return []
    header = caption+" "+frame.attrs.get("unit_headers","")+" "+" ".join(frame.head(periods[0][2]).values.ravel())
    scale, unit_caption, error = identify_units(header)
    if scale is None:
        raise ValueError("Conflicting units captions" if error=="units_conflict" else "Statement units unresolved")
    first = min(c for c in range(1,frame.shape[1]) if
                sum(parse_number(x) is not None for x in frame.iloc[periods[0][2]:,c])>=3)
    records = []
    for col,end,body,heading in periods:
        last_equity_heading = max((i for i,row in frame.iloc[body:].iterrows()
                                   if parse_number(row.iloc[col]) is None
                                   and is_equity(normalize_label(" ".join(dict.fromkeys(x for x in row.iloc[:first] if x))))),default=-1)
        decimals = max((len(match[1]) for value in frame.iloc[body:,col]
                        if parse_number(value) is not None
                        for match in [re.search(r"\.(\d+)",value)] if match),default=0)
        rounding = scale*.5*10**(-decimals)
        values, evidence = {}, {}
        section, after_current = "assets", False
        current, long_total, reported_liabilities = None, None, False
        leaves, mezzanine, minority = [], [], 0.
        investment, outside_stock, minority_within_equity = 0., False, False
        terms = 0
        for row_index,row in frame.iloc[body:].iterrows():
            label = normalize_label(" ".join(dict.fromkeys(x for x in row.iloc[:first] if x)))
            value_text = row.iloc[col]
            if frame.attrs.get("origins"):
                for adjacent in [col-1,col+1]:
                    if 0<adjacent<frame.shape[1] and row.iloc[adjacent] in ["$","(",")"]:
                        value_text = row.iloc[adjacent]+value_text if adjacent<col else value_text+row.iloc[adjacent]
            value = parse_number(value_text)
            equity_label = is_equity(label)
            # Section headings have no money; do not carry them into account names.
            if value is None:
                if re.match(r"(?:current )?liabilities\b",label):
                    section = "liabilities"
                elif equity_label:
                    section, outside_stock = "equity", False
                elif re.search(r"redeemable.*(?:stock|shares)|convertible.*preferred",label) and section=="liabilities":
                    outside_stock = True
                continue
            amount, field = value*scale, None
            if re.search(r"\bliabilities\b",label) and re.search(r"equity|deficit|capital|net investment",label):
                continue
            if row_index>last_equity_heading and re.search(r"\b(?:common|ordinary) (?:stock|shares)\b",label) and not re.search(r"redeem|redemption|liabilit|derivative|payable|put|warrants?",label):
                section, outside_stock = "equity", False
            if section=="assets" and label in ["cash","cash and cash equivalents"]:
                field = "cash"
            elif re.fullmatch(r"totals? assets",label) or (label in ["","total"] and section=="assets"):
                field = "totassets"
            elif label=="total liabilities":
                field, reported_liabilities, section = "totliabilities", True, "liabilities"
                mezzanine, minority = [], 0.
            elif not label and section=="liabilities":
                subtotal = (current or 0)+(long_total if long_total is not None else sum(leaves))+minority
                if abs(amount-subtotal)<=rounding*(terms+2):
                    field, reported_liabilities, minority = "totliabilities", True, 0.
                else:
                    continue
            elif equity_label:
                field, section, outside_stock = "equity", "equity", False
            elif section=="equity" and re.fullmatch(r"controlling interests?",label):
                field = "equity"
            elif re.fullmatch(r"retained earnings(?: - substantially restricted)?",label) and "liabilities and retained earnings" in normalize_label(table.get_text(" ",strip=True)):
                field, section = "equity", "equity"
            elif not label and section=="equity" and ("equity" not in values or abs(amount-values.get("totassets",amount))>rounding):
                field = "equity"
            if field:
                if field=="equity" and re.fullmatch(r"total (?:(?:business|parent company|group|divisional) )?equity",label):
                    investment = 0.
                # Keep parent equity when a following subtotal adds minority interests.
                if field=="equity" and equity_label and minority and "equity" in values and abs(amount-values["equity"]-minority)<=rounding*3:
                    continue
                if field=="equity" and "equity" not in values and minority_within_equity:
                    amount -= minority
                values[field], evidence[field] = amount,label or f"unlabelled {field} total"
                continue
            if re.search(r"(?:non[ -]?controlling|minority) interest",label):
                if "redeemable" in label and not re.search(r"non[ -]?redeemable",label):
                    mezzanine.append(amount)
                else:
                    minority = amount
                    minority_within_equity = section=="equity"
                continue
            if section!="liabilities":
                continue
            if re.search(r"\binvestment\b",label) and not re.search(r"payable|debt|contract|tax|credit",label):
                investment += amount
            elif (outside_stock or re.search(r"\b(?:stock|shares|units)\b|redeemable.*preferred securities",label)) and not re.search(r"liabilit|derivative|payable",label):
                if label.startswith("total"):
                    mezzanine = [amount]
                else:
                    mezzanine.append(amount)
            elif label=="total current liabilities":
                current, leaves, after_current = amount, [], True
                terms += 1
            elif re.fullmatch(r"(?:total )?(?:long.term (?:debt and other liabilities|liabilities)|non.?current liabilities)",label):
                long_total = amount
            elif not reported_liabilities and not label.startswith("total") and not re.search(r"commitments|contingencies",label):
                leaves.append(amount)
                terms += 1
        if "totliabilities" not in values and (current is not None or leaves):
            values["totliabilities"] = (current or 0)+(long_total if long_total is not None else sum(leaves))
            evidence["totliabilities"] = "current total plus non-current components" if after_current else "liability components"
        if investment and "equity" in values:
            values["equity"] += investment
            evidence["equity"] += " plus parent investment"
        records.append(dict(fiscalend=end,**values,units=unit_caption,heading=heading,evidence=evidence,
                            mezzanine=sum(mezzanine),noncontrolling=minority,
                            tolerance=rounding*(4+len(mezzanine)+(terms if not reported_liabilities else 1))))
    return records


def revised_comparative(raw, prior, result):
    if entity_key(prior["entity"])!=entity_key(result["entity"]):
        return False
    if result.get("restated") and not prior.get("restated"):
        return True
    if not all(k in prior and k in result for k in FIELDS):
        return False
    changes = [result[k]-prior[k] for k in FIELDS]
    # Debt-issuance-cost reclassification reduces both assets and debt equally.
    consistent = abs(changes[0]-changes[1])<=result["tolerance"] and abs(changes[2])<=result["tolerance"]
    return consistent and bool(re.search(r"debt issuance costs.{0,2200}retrospective.{0,300}prior.period.{0,200}adjust",raw,re.I))


def summary_balances(raw):
    """Explicitly scaled historical figures used to corroborate units."""
    references = {}
    soup = BeautifulSoup(raw,"html.parser")
    for table in soup.find_all("table"):
        if table.find("table"):
            continue
        text = clean(table.get_text(" ",strip=True))
        is_summary = bool(re.search(r"(?:balance\s+sheets?|financial\s+(?:condition|position))\s+data",text,re.I))
        if len(text)>18000 or not (is_summary
                or (re.search(r"total assets|cash and cash equivalents",text,re.I) and re.search(r"equity|deficit|capital",text,re.I))):
            continue
        context, length = [], 0
        for node in table.previous_elements:
            if not isinstance(node,str) or not clean(node):
                continue
            context.append(str(node))
            length += len(node)
            if length>30000:
                break
        caption = clean(" ".join(reversed(context)))
        section_units = list(re.finditer(r"(?:summary|selected)\s+(?:consolidated\s+)?financial(?:\s+and\s+operating)?\s+data\b",caption,re.I))
        scoped_units = caption[section_units[-1].end():] if section_units else ""
        frame = table_frame(table)
        if frame.empty:
            continue
        markers = [i for i,row in frame.iterrows() if re.search(r"balance\s+sheet.*data", " ".join(row),re.I)]
        unit_text = " ".join(frame.head(20).values.ravel())
        if markers:
            last = max((i for i,row in frame.iloc[:markers[0]].iterrows()
                        if re.search(r"[a-z]",row.iloc[0],re.I)
                        and any(parse_number(x) is not None for x in row.iloc[1:])
                        and not re.search(MONTH_DAY," ".join(row),re.I)),default=-1)
            frame = frame.iloc[last+1:].reset_index(drop=True)
        periods = column_dates(frame,caption)
        for col,end,body,_ in periods:
            scale,unit,_ = identify_units(unit_text+" "+" ".join(frame.head(body).values.ravel()))
            if scale is None and is_summary:
                scale,unit,_ = identify_units(scoped_units)
            if scale is None:
                continue
            first = min(c for c in range(1,frame.shape[1]) if sum(parse_number(x) is not None for x in frame.iloc[body:,c])>=3)
            values = {}
            for _,row in frame.iloc[body:].iterrows():
                label = normalize_label(" ".join(dict.fromkeys(x for x in row.iloc[:first] if x)))
                value = parse_number(row.iloc[col])
                if value is None:
                    continue
                field = "totassets" if label=="total assets" else "totliabilities" if label=="total liabilities" else "equity" if is_equity(label) else "cash" if label in ["cash","cash and cash equivalents"] else None
                if field:
                    values[field] = value*scale
            if "totassets" in values:
                values.pop("cash",None)
            if ("totassets" in values or "cash" in values) and len(values)>=2:
                references.setdefault(end,[]).append((values,scale,unit))
    return references


def corroborated_units(block, caption, frame, references):
    trial = extract_table(block,caption+" (in whole dollars)",frame)
    matches = set()
    for result in trial:
        for values,precision,_ in references.get(result["fiscalend"],[]):
            fields = set(ANCHORS)&values.keys()&result.keys()
            anchor = "totassets" if "totassets" in fields else "cash"
            if anchor not in fields or len(fields)<2 or values[anchor]<=precision:
                continue
            for multiplier in [1,1000,1000000]:
                if all(abs(result[k]*multiplier-values[k])<=precision*.51+.00000051*multiplier for k in fields):
                    matches.add(multiplier)
    if len(matches)!=1:
        return []
    multiplier = matches.pop()
    accepted = []
    for result in trial:
        for field in [*ANCHORS,"mezzanine","noncontrolling","tolerance"]:
            if field in result:
                result[field] *= multiplier
        result["units"] = "USD millions; scale corroborated by two dated figures in an explicitly scaled same-filing table"
        result["unit_method"] = "same_filing_summary"
        comparable = references.get(result["fiscalend"],[])
        if comparable and not any(all(abs(result[k]-values[k])<=precision*.51+.00000051*multiplier
                                     for k in set(ANCHORS)&values.keys()&result.keys())
                                  for values,precision,_ in comparable):
            continue
        accepted.append(result)
    return accepted


def extract_file(path, original=False, firm_name="", latest_date=None):
    raw = path.read_text(encoding="utf-8",errors="replace")
    source_raw, disclosure, references = raw, None, None
    if original or firm_name:
        raw = full_statement(raw,firm_name)
        if not raw:
            return []
    soup = BeautifulSoup(raw,"html.parser")
    blocks = soup.find_all("section",recursive=False) or [soup]
    records = {}
    for block in blocks:
        caption_tag = block.find("p")
        caption = clean(caption_tag.get_text(" ",strip=True)) if caption_tag else ""
        tables = [t for t in block.find_all("table") if not t.find("table")] or block.find_all("pre")
        audited = tuple(filter(None,block.get("data-audit-dates","").split(","))) if block.name else ()
        frame = statement_grid(tables,caption,audited)
        if frame.empty:
            continue
        if latest_date is not None and not any(pd.Timestamp(d)<=latest_date for d in frame.iloc[0,1:]):
            continue
        try:
            results = extract_table(block,caption,frame=frame)
        except ValueError as error:
            results = []
            if str(error)=="Statement units unresolved":
                if references is None:
                    references = summary_balances(source_raw)
                results = corroborated_units(block,caption,frame,references)
            if not results:
                print(f"  {path.name}: {error}",flush=True)
                results = [dict(fiscalend=d,tolerance=0,extraction_error=str(error)) for d in frame.iloc[0,1:]]
        for result in results:
            end = result["fiscalend"]
            result["entity"] = block.get("data-entity",firm_name) if block.name else firm_name
            result["consolidated"] = bool(re.search(r"consolidated|combined",caption,re.I))
            result["restated"] = bool(re.search(r"restated",caption+" "+" ".join(t.get_text(" ",strip=True)[:250] for t in tables),re.I))
            prior = records.get(end)
            if prior and prior.get("consolidated")!=result["consolidated"]:
                if prior.get("consolidated"):
                    continue
                prior = None
            if prior and any(k in prior and k in result and abs(prior[k]-result[k])>max(prior["tolerance"],result["tolerance"]) for k in FIELDS):
                # A documented later presentation can revise comparative amounts.
                if disclosure is None:
                    disclosure = clean(BeautifulSoup(source_raw,"html.parser").get_text(" ",strip=True))
                if not revised_comparative(disclosure,prior,result):
                    print(f"  {path.name}: unresolved conflicting presentation at {end}; keeping neither",flush=True)
                    records[end] = dict(fiscalend=end,tolerance=0,conflict=True,entity=result["entity"],consolidated=result["consolidated"])
                    continue
                result["presentation"] = "later comparative presentation; restatement/reclassification disclosed"
            if prior and prior.get("conflict"):
                continue
            if all(k in result for k in FIELDS) or prior is None:
                records[end] = result
    return list(records.values())


def extract_firm(firm, downloaded):
    ipo = pd.to_datetime(firm.offerdate)
    originals, later, undated = [], [], []
    for path in downloaded.parent.iterdir():
        if not path.is_file() or path.suffix.lower() not in [".htm", ".html", ".txt"] or not re.search(r"_(?:S-1|F-1|S-11|N-2|SB-2|S-3|1-A|1-A-POS|1-A POS)(?:-A)?_", path.name):
            continue
        try:
            with path.open(encoding="utf-8",errors="replace") as source:
                raw = source.read(25000)
        except OSError as error:
            print(f"  {firm.ticker} / {path.name}: {error}; skipping this file",flush=True)
            continue
        date = filing_date(raw)
        if pd.notna(date) and date <= ipo:
            originals.append((date,path))
        elif pd.notna(date):
            later.append((date,path))
        else:
            undated.append(path)
    # Prefer financials available at IPO; keep the downloaded table as fallback.
    sources = [(p,True) for _,p in sorted(originals, reverse=True)] + [(downloaded,False)]
    accepted, missing, notices = {}, set(), set()
    for path,original in sources:
        try:
            records = extract_file(path,original,firm.firmname,ipo)
        except (ValueError,OSError) as error:
            print(f"  {firm.ticker} / {path.name}: {error}; trying another source",flush=True)
            continue
        for result in records:
            end = result["fiscalend"]
            if pd.Timestamp(end)>ipo or end in accepted:
                continue
            missing.add(end)
            if not all(k in result for k in FIELDS):
                if (end,"incomplete") not in notices:
                    print(f"  {firm.ticker} {end}: incomplete/conflicting observation; trying another source",flush=True)
                    notices.add((end,"incomplete"))
                continue
            gap = result["totassets"]-result["totliabilities"]-result["equity"]-result["mezzanine"]-result["noncontrolling"]
            if abs(gap)>result["tolerance"] or result["totassets"]<0 or result["totliabilities"]<0:
                if (end,"balance") not in notices:
                    print(f"  {firm.ticker} {end}: reconciliation gap {gap:.6f} million; trying another source",flush=True)
                    notices.add((end,"balance"))
                continue
            result["source"] = path.name
            result["filing_date"] = next((d for d,p in originals+later if p==path),pd.NaT)
            accepted[end] = result
        if accepted and missing.issubset(accepted):
            break
    records = sorted(accepted.values(),key=lambda r:r["fiscalend"])
    if missing-accepted.keys():
        print(f"  {firm.ticker}: unresolved reporting dates: {', '.join(sorted(missing-accepted.keys()))}",flush=True)
    primary = downloaded.parent / records[0]["source"] if records else downloaded
    return primary, records


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--ticker", help="Limit this sample run to a ticker")
    args = parser.parse_args()
    firms, eligible = load_firms()
    if args.ticker:
        eligible = [(firm, path) for firm, path in eligible if firm.ticker == args.ticker]
    rows = []
    completed = 0
    for count,(firm,path) in enumerate(eligible,1):
        try:
            source, records = extract_firm(firm,path)
        except (ValueError, OSError) as error:
            print(f"[{count}/{len(eligible)}] {firm.ticker}: not saved — {error}",flush=True)
            continue
        print(f"[{count}/{len(eligible)}] {firm.ticker} / CIK {firm.cik} / {firm.firmname}: {len(records)} complete balance dates", flush=True)
        uncertain = sum(pd.isna(r["filing_date"]) or r["filing_date"]>pd.to_datetime(firm.offerdate) for r in records)
        if uncertain:
            print(f"  Source warning: {uncertain} snapshots use later or undated filings.",flush=True)
        completed += bool(records)
        for result in records:
            print(f"  {result['fiscalend']}: assets={result['totassets']:.6f}, liabilities={result['totliabilities']:.6f}, equity={result['equity']:.6f} (USD millions); {result['source']}", flush=True)
            if result.get("presentation"):
                print("   ",result["presentation"],flush=True)
            rows.append((firm,result))
    print(f"Complete: {completed}/{len(eligible)} firms; {len(rows)} balance-sheet dates.")
    if not args.dry_run and rows:
        save_results(pd.read_csv(CSV,dtype=str,encoding="utf-8-sig"), rows)


def save_results(firms, rows):
    expected_bytes = CSV.read_bytes() if CSV.exists() else None
    # Balance sheets establish an end date, never a duration.
    for column in ["period_start", "period_type"]:
        if column not in firms:
            firms[column] = None
    for firm,result in rows:
        dates = pd.to_datetime(firms.fiscalend,format="mixed",errors="coerce")
        mask = firms.cik.eq(firm.cik) & firms.offerdate.eq(firm.offerdate) & dates.eq(pd.Timestamp(result["fiscalend"]))
        # Do not attach balances to flows whose periods are still unknown.
        flows = firms[["revenue","opincome","netincome","opcashflow","capex"]].notna().any(axis=1)
        starts = pd.to_datetime(firms.period_start,format="mixed",errors="coerce")
        known_period = starts.notna() & starts.le(dates) & firms.period_type.isin(
            ["annual", "six_months", "quarter", "other_duration"])
        mask &= known_period | ~flows
        if not mask.any():
            row = firm.copy()
            # A new accounting period has no verified CRSP return yet.
            if 'annualreturn' in row:
                row['annualreturn'] = None
            for field in ["revenue","opincome","netincome","totassets","totliabilities","equity","opcashflow","capex","opmargin","freecashflow"]:
                row[field] = None
            row["period_start"] = None
            row["period_type"] = "snapshot_only"
            row["fiscalyear"] = None
            firms = pd.concat([firms,pd.DataFrame([row])],ignore_index=True)
            mask = firms.index == len(firms)-1
        for field in FIELDS:
            firms.loc[mask,field] = str(result[field])
        firms.loc[mask,"fiscalend"] = result["fiscalend"]
        snapshots = mask & ~known_period.reindex(firms.index,fill_value=False)
        firms.loc[snapshots,"period_start"] = None
        firms.loc[snapshots,"period_type"] = "snapshot_only"
        firms.loc[snapshots,"fiscalyear"] = None
        firms.loc[mask,"yrsinceipo"] = str(pd.Timestamp(result["fiscalend"]).year-int(firm.offeryear))
        for ratio,numerator,denominator in [("opmargin","opincome","revenue")]:
            num = pd.to_numeric(firms.loc[mask,numerator],errors="coerce")
            den = pd.to_numeric(firms.loc[mask,denominator],errors="coerce")
            firms.loc[mask,ratio] = (num/den.where(den>0)).map(lambda x: str(x) if pd.notna(x) else None)
    save_financials(CSV, firms.to_csv(index=False), expected_bytes=expected_bytes)
    print("Updated",CSV)
    return firms


if __name__ == "__main__":
    main()
