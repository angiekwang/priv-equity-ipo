from pathlib import Path
from sample_source_scope import eligible_registration_files
from html import escape
import re
from bs4 import BeautifulSoup

DIR = Path(__file__).resolve().parents[1]
FILINGS = DIR / "filings"

# Heading variants used in S-1 filings.
SECTIONS = {
    "Management and director backgrounds": (
        r"management|(?:our )?(?:directors? and executive officers?|executive officers? and directors?)"
        r"|(?:our )?(?:board of directors|directors)|biographical information"
    ),
    "Executive compensation": (
        r"executive(?: and director)? compensation|compensation of executive officers"
        r"|compensation discussion and analysis|management compensation"
    ),
    "Director compensation": r"(?:non.employee )?director compensation|compensation of directors",
    "Ownership": (
        r"(?:principal|major|selling) (?:stockholders|shareholders)"
        r"|security ownership of (?:certain )?beneficial owners and management"
        r"|principal and selling (?:stockholders|shareholders)"
    ),
    "Related-party transactions": (
        r"certain relationships and related(?: person| party)? transactions"
        r"|related(?: person| party) transactions|certain transactions"
        r"|certain relationships and transactions"
    ),
    "Board governance": (
        r"corporate governance|board (?:composition|structure|committees|leadership)"
        r"|committees of (?:the|our) board(?: of directors)?|director independence"
        r"|controlled company(?: status| exemption)?|(?:our )?classified board"
    ),
    "Equity incentives": (
        r"(?:equity|stock).{0,35}(?:incentive|compensation|option) plans?"
        r"|(?:equity|stock) incentive plans?|employee benefit plans?"
    ),
}

# Stop before unrelated prospectus sections.
STOP = re.compile(
    r"(?:our )?business|risk factors|use of proceeds|dividend policy|capitalization"
    r"|dilution|selected financial data|summary.{0,35}financial.{0,15}data"
    r"|management.s discussion and analysis.{0,100}"
    r"|description of.{0,80}|shares eligible for future sale"
    r"|underwriting.{0,50}|plan of distribution|legal matters|experts"
    r"|index to.{0,60}financial statements|where you can find.{0,50}", re.I
)


def clean(text):
    return re.sub(r"\s+", " ", text.replace("\u200b", "")).strip()


def section_name(text):
    text = clean(text).strip(" :–—-")
    for name, pattern in SECTIONS.items():
        if re.fullmatch(pattern, text, re.I):
            return name
    return None


def extract_sections(file):
    """Extract section text and tables; skip contents-page links."""
    raw = file.read_text(encoding="utf-8", errors="replace")
    soup = BeautifulSoup(raw, "html.parser")
    pre = soup.find("pre")
    if pre and "<html" in pre.get_text().lower():
        soup = BeautifulSoup(pre.get_text(), "html.parser")
    for image in soup.find_all("img"):
        image.decompose()

    blocks = []
    tags = ["p", "h1", "h2", "h3", "h4", "h5", "h6", "table", "pre", "li"]
    for tag in soup.find_all(tags):
        # Keep complete tables rather than repeating their nested paragraphs.
        if tag.find_parent(tags):
            continue
        text = clean(tag.get_text(" ", strip=True))
        if not text:
            continue
        toc = bool(tag.find("a", href=re.compile(r"^#")))
        heading = len(text) < 200 and not toc
        anchored = bool(tag.get("id") or tag.find("a", attrs={"name": True})
                        or tag.find(attrs={"id": True}))
        blocks.append({"text": text, "html": str(tag),
                       "section": section_name(text) if heading else None,
                       "stop": bool(STOP.fullmatch(text)) if heading else False,
                       "anchored": anchored})

    found = {}
    for start, block in enumerate(blocks):
        name = block["section"]
        if not name:
            continue
        end = start + 1
        while end < len(blocks):
            if blocks[end]["section"] or blocks[end]["stop"]:
                break
            end += 1
        body = blocks[start:end]
        length = sum(len(item["text"]) for item in body)
        if length < 300:
            continue
        # Prefer anchored body sections over repeated summary headings.
        score = (block["anchored"], length)
        if name not in found or score > found[name][0]:
            found[name] = (score, "\n".join(item["html"] for item in body))

    # Older untagged filings: retain spacing in a PRE block.
    if not found:
        plain = soup.get_text("\n") if soup.find(["html", "p"]) else re.sub(r"<[^>]+>", "", raw)
        lines = plain.splitlines()
        for start, line in enumerate(lines):
            name = section_name(line)
            if not name:
                continue
            end = start + 1
            while end < len(lines):
                text = clean(lines[end])
                if section_name(text) or STOP.fullmatch(text):
                    break
                end += 1
            body = "\n".join(lines[start:end])
            if len(clean(body)) >= 300:
                score = (False, len(body))
                if name not in found or score > found[name][0]:
                    found[name] = (score, f"<pre>{escape(body)}</pre>")
    return {name: value[1] for name, value in found.items()}


def main():
    saved = unchanged = missing = 0
    files = {}
    for file in eligible_registration_files():
        match = re.search(r"_(?:S-1|F-1|S-11|N-2|SB-2|S-3|1-A|1-A-POS|1-A POS)(?:-A)?_(\d{10}-\d{2}-\d{6})", file.name)
        if file.is_file() and match:
            files.setdefault((file.parent, match.group(1)), file)

    for count, ((folder, accession), file) in enumerate(files.items(), 1):
        print(f"[{count}/{len(files)}] {folder.name}: {accession}", flush=True)
        sections = extract_sections(file)
        if not sections:
            print("  No matching sections found.", flush=True)
            missing += 1
            continue

        body = "\n".join(
            f"<section><h1>{escape(name)}</h1>{content}</section>"
            for name, content in sections.items()
        )
        html = (
            '<!DOCTYPE html><html><head><meta charset="utf-8">'
            '<title>S-1 management and governance</title></head><body>'
            f'<p>Source: {escape(file.name)}</p>{body}</body></html>'
        )
        output = folder / f"management_{accession}.html"
        if output.exists() and output.read_text(encoding="utf-8") == html:
            unchanged += 1
            print("  Unchanged.", flush=True)
        else:
            output.write_text(html, encoding="utf-8")
            saved += 1
            print("  Saved:", ", ".join(sections), flush=True)

    print(f"\nFilings checked: {len(files)}")
    print(f"Saved or updated: {saved}; unchanged: {unchanged}; no match: {missing}")


if __name__ == "__main__":
    main()
