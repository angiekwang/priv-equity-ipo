"""Extract stockholder disclosures from locally downloaded S-1 filings."""

from pathlib import Path
from sample_source_scope import eligible_registration_files
from html import escape
import argparse
import re
from bs4 import BeautifulSoup

DIR = Path(__file__).resolve().parents[1]
FILINGS = DIR / "filings"

# Ownership headings include combined selling-holder sections and source typos.
TITLE = re.compile(
    r"(?:our )?(?:principal|major)(?: and selling)? (?:stockholders?|shareholders?)"
    r"(?: and selling (?:stockholders?|shareholders?))?"
    r"(?: and management shareholdings| and selling security holders)?"
    r"|selling and principal (?:stockholders?|shareholders?)"
    r"|(?:selling (?:stockholders?|shareholders?) and )?"
    r"(?:security|securities) ownership (?:of|and) (?:certain )?"
    r"(?:beneficial (?:owners|ownership)|principal (?:stockholders?|shareholders?))"
    r"(?:,? directors)? and management(?: and related stockholder matters)?"
    r"|(?:security|securities) ownership of management and (?:certain )?beneficial owners"
    r"|(?:stock ownership|ownership of common stock)"
    r"(?: (?:of|by) management and principal (?:stockholders?|shareholders?))?"
    r"|beneficial ownership of .{1,100}trust",
    re.I,
)
SELLING_TITLE = re.compile(r"selling (?:stockholders?|shareholders?|(?:trust )?unitholders?)", re.I)
PURCHASE_TITLE = re.compile(
    r"subscriptions by (?:directors and (?:executive|senior) officers|(?:executive|senior) officers and directors)"
    r"|proposed (?:stock )?purchases (?:of common stock )?by (?:management|officers and directors)"
    r"|participation by management in the offering", re.I
)
SECTION_RANK = {"ownership": 3, "selling_holders": 2, "proposed_purchases": 1}
SECTION_LABEL = {"ownership": "principal stockholders",
                 "selling_holders": "selling holders",
                 "proposed_purchases": "proposed management share purchases"}
STOP = re.compile(
    r"(?:our )?business|risk factors|use of proceeds|dividend policy|capitalization"
    r"|dilution|selected financial data|management|executive compensation"
    r"|director compensation|management.s discussion and analysis.{0,100}"
    r"|compensation of executive officers.{0,80}"
    r"|board (?:composition|committees|leadership).{0,80}|corporate governance"
    r"|(?:our )?classified board(?: of directors)?"
    r"|committees of (?:the|our) board(?: of directors)?"
    r"|certain relationships and related.{0,50}|related.party transactions"
    r"|certain transactions|description of.{0,100}|shares eligible for future sale"
    r"|underwriting.{0,80}|plan of distribution|legal matters|experts"
    r"|index to.{0,60}financial statements|where you can find.{0,80}"
    r"|additional information|selling (?:stockholders?|shareholders?|unitholders?)"
    r"|conflicts of interest(?: and fiduciary duties)?|the partnership agreement"
    r"|supervision and regulation"
    r"|(?:the )?conversion(?: and (?:the )?offering| and plan of reorganization|; plan of distribution)"
    r"|the reorganization and offering|benefits to management from the offering"
    r"|restrictions on (?:acquisition|transfer).{0,120}|comparison of.{0,120}"
    r"|per share market price data.{0,100}|market for.{0,100}"
    r"|(?:our )?dividend policy|legal and tax matters|transfer agent"
    r"|(?:material |certain )?(?:united states|u\.?s\.?) .{0,70}tax.{0,100}"
    r"|(?:material )?(?:federal )?(?:income )?tax considerations.{0,100}",
    re.I,
)


def clean(text):
    return re.sub(r"\s+", " ", text.replace("\u200b", "")).strip()


def heading(text):
    return clean(text).strip(" :–—-.")


def section_kind(text):
    for pattern, kind in [(TITLE, "ownership"), (SELLING_TITLE, "selling_holders"),
                          (PURCHASE_TITLE, "proposed_purchases")]:
        if pattern.fullmatch(heading(text)):
            return kind
    return None


def result_kind(html):
    section = BeautifulSoup(html, "lxml").find("section", attrs={"data-stockholder-kind": True})
    return section["data-stockholder-kind"] if section else "ownership"


def extract_section(file, require_table=False):
    """Return section HTML, preserving tables and distinguishing proposed purchases."""
    raw = file.read_text(encoding="utf-8", errors="replace")
    # Unwrap escaped complete submissions before isolating the primary S-1;
    # otherwise ownership disclosures in attached exhibits can be selected.
    for _ in range(3):
        document = re.search(
            r"<DOCUMENT>\s*<TYPE>\s*(?:S-1|F-1|S-11|N-2|SB-2|S-3|1-A|1-A-POS|1-A POS)(?:/A)?\s.*?<TEXT>(.*?)</TEXT>", raw, re.I | re.S
        )
        if document:
            raw = document.group(1)
        soup = BeautifulSoup(raw, "lxml")
        pre = soup.find("pre")
        if pre and re.search(r"<html|<document>", pre.get_text(), re.I):
            raw = pre.get_text()
            continue
        break
    for tag in soup.find_all(["img", "script", "style"]):
        tag.decompose()

    # Keep complete tables and list containers, including numbered footnotes.
    tags = ["p", "h1", "h2", "h3", "h4", "h5", "h6", "table", "pre",
            "ul", "ol", "li", "dl", "dt", "dd", "blockquote"]
    blocks = []
    for tag in soup.find_all(tags + ["div", "center"]):
        if tag.find_parent(tags):
            continue
        if tag.name in ["div", "center"] and tag.find(tags + ["div", "center"]):
            continue
        text = heading(tag.get_text(" ", strip=True))
        joined = heading(tag.get_text("", strip=False))
        if section_kind(joined) or STOP.fullmatch(joined):
            text = joined
        if text:
            blocks.append({"text": text, "html": str(tag),
                           "toc": bool(tag.find("a", href=re.compile(r"^#")))})

    candidates = []

    def add_candidate(body, text, kind, title):
        if not valid_section(text):
            return
        html = f'<section data-stockholder-kind="{kind}">{body}</section>'
        table = has_ownership_table(html)
        # This generic title is also used in tax discussions. Require a table
        # for it, rather than treating tax prose as an ownership fallback.
        if heading(title).lower() == "ownership of common stock" and not table:
            return
        if table or not require_table:
            candidates.append((table, SECTION_RANK[kind], len(text), html))

    # A title may occupy adjacent paragraphs (COTL), not just one block.
    starts = {}
    for start, block in enumerate(blocks):
        if block["toc"] or len(block["text"]) >= 220:
            continue
        for width in range(1, 4):
            group = blocks[start:start + width]
            if len(group) < width or any(b["toc"] or len(b["text"]) >= 220 for b in group):
                break
            title = " ".join(b["text"] for b in group)
            kind = section_kind(title)
            if kind:
                starts[start] = (start + width, kind, title)
                break
    for start, (heading_end, kind, title) in starts.items():
        end = heading_end
        while end < len(blocks):
            block = blocks[end]
            if not block["toc"] and len(block["text"]) < 220:
                if STOP.fullmatch(block["text"]):
                    break
                if end in starts and starts[end][1] != kind:
                    break
            end += 1
        add_candidate("\n".join(b["html"] for b in blocks[start:end]),
                      " ".join(b["text"] for b in blocks[heading_end:end]), kind, title)
    if candidates:
        return max(candidates, key=lambda item: item[:3])[3]

    # Older plaintext filings can wrap a heading across multiple lines (RTC).
    for link in soup.find_all("a", href=True):
        if section_kind(link.get_text(" ", strip=True)):
            link.decompose()
    lines = soup.get_text("\n").splitlines()
    starts = {}
    for start, line in enumerate(lines):
        if not heading(line) or len(heading(line)) >= 220:
            continue
        for width in range(1, 5):
            group = lines[start:start + width]
            if len(group) < width or any(len(heading(t)) >= 220 for t in group):
                break
            title = " ".join(heading(t) for t in group if heading(t))
            kind = section_kind(title)
            if kind:
                starts[start] = (start + width, kind, title)
                break
    for start, (heading_end, kind, title) in starts.items():
        end = heading_end
        while end < len(lines):
            if STOP.fullmatch(heading(lines[end])):
                break
            if end in starts and starts[end][1] != kind:
                break
            end += 1
        add_candidate(f"<pre>{escape(chr(10).join(lines[start:end]))}</pre>",
                      "\n".join(lines[heading_end:end]), kind, title)
    return max(candidates, key=lambda item: item[:3])[3] if candidates else None


def valid_section(text):
    # Narrative-only sections can be short and contain no numbers. Require
    # actual text rather than just a page number from a contents-page entry.
    return bool(re.search(r"[A-Za-z]", clean(text)))


def has_ownership_table(html):
    """Identify ownership data, excluding bullet lists and footnote tables."""
    soup = BeautifulSoup(html, "lxml")
    section = soup.find("section", attrs={"data-stockholder-kind": True})
    kind = section["data-stockholder-kind"] if section else "ownership"
    for table in soup.find_all("table"):
        rows = [row for row in table.find_all("tr")
                if row.find_parent("table") is table]
        # Read column labels before the first holder row, including blank
        # spacer rows used in SEC HTML tables.
        header = []
        for row in rows:
            text = clean(row.get_text(" ", strip=True))
            if not text:
                continue
            header.append(text)
            if len(header) == 4:
                break
        labels = " ".join(header)
        columns = bool(re.search(
            r"shares? (?:beneficially |of |owned|held)|beneficial(?:ly)? (?:own|hold)"
            r"|(?:stock|units?) (?:beneficially (?:owned|held)|(?:owned|held)(?: beneficially)?)"
            r"|(?:number|percent(?:age)?) of (?:shares|stock|ownership)"
            r"|name of (?:the )?(?:selling )?(?:stockholder|shareholder|(?:trust )?unitholder|beneficial owner)"
            r"|ownership of (?:trust )?units"
            r"|\bclass [a-z]\s*(?:\(\d+\))?\s*%",
            labels, re.I,
        ))
        if kind == "proposed_purchases":
            # Benefit-plan valuation tables can follow a summary of proposed
            # purchases. A subscriptions table identifies individual purchasers.
            columns = bool(re.search(r"\bname\b", labels, re.I)
                           and re.search(r"shares|subscriptions|purchases", labels, re.I)
                           and re.search(r"number|percent|amount|proposed", labels, re.I))
        data = False
        for row in rows:
            cells = row.find_all(["td", "th"], recursive=False)
            # Ownership data has numeric/placeholder value cells, not merely
            # numbers embedded in a sentence describing a footnote or bullet.
            values = [clean(cell.get_text(" ", strip=True)) for cell in cells[1:]]
            if re.search(r"[A-Za-z]", row.get_text()) and any(
                re.fullmatch(r"\(?[\d,]+(?:\.\d+)?\)?\s*%?(?:\s*\(\d+\))?|\*+|[—–-]+|%", value)
                for value in values
            ):
                data = True
                break
        if columns and data and len(rows) >= 2:
            return True
    # Space-aligned tables in older plain-text/PRE filings.
    for pre in soup.find_all("pre"):
        text = pre.get_text()
        if re.search(r"beneficial(?:ly)? (?:own|hold)|shares? (?:owned|held)|selling (?:stock|share)holders",
                     clean(text), re.I):
            if any(re.search(r"[A-Za-z].*\S {2,}[\d,*—–-]", line)
                   for line in text.splitlines()):
                return True
    return False


def filing_order(file):
    """Order dated filenames first by filing date, otherwise by accession."""
    match = re.search(r"_(\d{4}-\d{2}-\d{2})_", file.name)
    accession = re.search(r"_(\d{10})-(\d{2})-(\d{6})", file.name)
    year = int(accession.group(2))
    year += 1900 if year >= 70 else 2000
    date = match.group(1) if match else f"{year}-00-00"
    return date, int(accession.group(3))


def select_section(filings):
    """Prefer current ownership; use accurately labeled related tables if absent."""
    fallback = related_table = None
    for file in sorted(filings, key=filing_order, reverse=True):
        section = extract_section(file)
        if not section:
            print(f"  {file.name}: section not found", flush=True)
            continue
        kind = result_kind(section)
        if has_ownership_table(section):
            print(f"  {file.name}: {SECTION_LABEL[kind]} table found", flush=True)
            if kind == "ownership":
                return file, section
            # A newer selling-holder or subscription disclosure must not hide
            # an actual ownership table available in an older amendment.
            if related_table is None or SECTION_RANK[kind] > SECTION_RANK[result_kind(related_table[1])]:
                related_table = (file, section)
        else:
            print(f"  {file.name}: section found, no table; trying next S-1", flush=True)
            if fallback is None or SECTION_RANK[kind] > SECTION_RANK[result_kind(fallback[1])]:
                fallback = (file, section)
    if related_table:
        return related_table
    if fallback:
        print("  No ownership table in any S-1; using the full section.", flush=True)
    return fallback


def main(firm_names=None):
    saved = unchanged = missing = 0
    firms = {}
    for file in eligible_registration_files():
        ticker = file.parent.name.rsplit("_", 1)[0]
        if firm_names and file.parent.name not in firm_names and ticker not in firm_names:
            continue
        if file.is_file() and re.search(r"_(?:S-1|F-1|S-11|N-2|SB-2|S-3|1-A|1-A-POS|1-A POS)(?:-A)?_\d{10}-\d{2}-\d{6}", file.name):
            firms.setdefault(file.parent, []).append(file)

    for count, (folder, filings) in enumerate(firms.items(), 1):
        print(f"[{count}/{len(firms)}] {folder.name}", flush=True)
        result = select_section(filings)
        if not result:
            missing += 1
            print("  Principal stockholders section not found in any S-1.", flush=True)
            continue
        file, section = result
        label = SECTION_LABEL[result_kind(section)]
        html = (
            '<!DOCTYPE html><html><head><meta charset="utf-8">'
            f'<title>S-1 {label}</title></head><body>'
            f'<p>Source: {escape(file.name)}</p>{section}</body></html>'
        )
        output = folder / "stockholders.html"
        if output.exists() and output.read_text(encoding="utf-8") == html:
            unchanged += 1
            print("  Unchanged.", flush=True)
        else:
            output.write_text(html, encoding="utf-8")
            saved += 1
            print(f"  Saved: {output.name} (source: {file.name})", flush=True)

    print(f"\nFirms checked: {len(firms)}")
    print(f"Saved or updated: {saved}; unchanged: {unchanged}; no match: {missing}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--firms", nargs="+", help="Only process these tickers or firm folder names")
    main(parser.parse_args().firms)
