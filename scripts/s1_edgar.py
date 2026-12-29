from html import escape, unescape
import re
from bs4 import BeautifulSoup
from edgar.documents import HTMLParser
from edgar.documents.exceptions import HTMLParsingError

PREFIX = r"\b(?:(?:consolidated|combined|condensed|historical|unaudited|audited)(?:\s+and)?\s+)*"
TITLES = {
    "balance": PREFIX + r"(?:balance\s+sheets?|statements?\s+of\s+(?:(?:consolidated|combined|condensed)\s+)*(?:financial\s+(?:position|condition)|net\s+assets|assets(?:,?\s+(?:and\s+)?liabilities)?(?:\s+and\s+trust\s+corpus)?))\b",
    "income": PREFIX + r"(?:statements?\s+of\s+(?:(?:consolidated|combined|condensed)\s+)*(?:\(loss\)\s*income|\(income\)\s*loss|operations|results\s+of\s+operations|(?:comprehensive\s+)?income|earnings|(?:comprehensive\s+)?loss(?:es)?|profit(?:s)?\s+(?:and|or)\s+loss(?:es)?|(?:historical\s+)?revenues?\s+and\s+(?:direct\s+)?(?:operating\s+)?(?:expenses?|costs?))|(?:income|operations|earnings|loss)\s+statements?)\b",
    "cashflow": PREFIX + r"(?:statements?\s+of\s+(?:(?:consolidated|combined|condensed)\s+)*(?:cash\s*flows?|changes\s+in\s+cash(?:\s+and\s+cash\s+equivalents)?)|cash\s*flows?\s+statements?)\b",
}
OTHER_TITLE = re.compile("|".join(TITLES.values()) +
                         r"|statements?\s+of\s+(?:(?:consolidated|combined|condensed)\s+)*(?:(?:changes\s+in|redeemable\s+convertible\s+preferred\s+stock\s+and)\s+)?(?:stockholders|shareholders|comprehensive|members|partners)"
                         r"|notes to (?:the )?(?:(?:consolidated|combined|condensed|historical)\s+)*(?:financial\s+)?statements?", re.I)


UNITS = re.compile(
    r"\b(?:in|expressed in|stated in)\s+(?:(?:US(?:D|\$)?|U\.S\.)\s+|dollars?\s+in\s+)?(?:thousands|millions|(?:whole )?dollars)\b"
    r"|\b(?:thousands|millions)\s+of\s+(?:(?:US|U\.S\.)\s+)?dollars\b"
    r"|\b(?:in|amounts?\s+in)\s+0{3}(?:['’]s|s)?\b", re.I)


def preceding_units(texts, start):
    # Check only nearby captions, without crossing another statement.
    for text in reversed(texts[max(0, start-12):start]):
        if not text.strip():
            continue
        if len(text) > 350 or OTHER_TITLE.search(text):
            break
        if UNITS.search(text):
            return text
        if re.search(r"\d", text) and re.search(r"assets|liabilities|revenues?|cash", text, re.I):
            break
    return ""


def preceding_context(texts, start):
    context = []
    for text in reversed(texts[max(0, start-12):start]):
        if not text.strip():
            continue
        if len(text) > 350 or OTHER_TITLE.search(text):
            break
        if re.search(r'\b(?:opinion|audited|audits?|management|present fairly|responsibility)\b', text, re.I):
            break
        if re.search(r"\b(?:inc\.?|corporation|corp\.?|llc|l\.p\.|limited|subsidiaries)\b", text, re.I) or UNITS.search(text):
            context.insert(0, text)
        elif re.search(r"\d", text) and re.search(r"assets|liabilities|revenues?|cash", text, re.I):
            break
    return "\n".join(f"<p>{escape(text)}</p>" for text in dict.fromkeys(context))


def include_units(html, caption):
    text = heading_text(BeautifulSoup(html, "html.parser"))
    return f"<p>{escape(caption)}</p>\n{html}" if caption and not UNITS.search(text) else html


def table_html(table):
    # Preserve EdgarTools cells rather than its inferred numeric DataFrame.
    rows = [*table.headers, *(r.cells for r in table.rows), *(r.cells for r in table.footer)]
    return "<table>" + "".join("<tr>" + "".join(
        f'<td colspan="{c.colspan}" rowspan="{c.rowspan}">{escape(c.text())}</td>'
        for c in row) + "</tr>" for row in rows) + "</table>"


def edgar_table(table):
    try:
        tables = HTMLParser().parse(str(table)).tables
    except HTMLParsingError as error:
        raise ValueError(str(error)) from error
    if len(tables) != 1:
        raise ValueError("Expected one table")
    return BeautifulSoup(table_html(tables[0]), "html.parser").table


def valid_statement(text, kind):
    text = text.lower()
    if kind == 'cashflow' and re.search(r'statements? of cash flows?[^\d]{0,100}parent[ -]company[ -]only', text):
        return False
    words = {"balance": [r"assets", r"liabilities|trust corpus|net assets"],
             "income": [r"income|loss|earnings|revenues?|net (?:increase|decrease)", r"costs?|expenses?|professional fees"],
             "cashflow": [r"operating|investing|financing", r"cash"]}[kind]
    if kind == "cashflow" and not re.search(
            r"net (?:income|loss|earnings)|net \(loss\) income|profit/?\(loss\) after tax|adjustments? to reconcile|cash (?:received from|paid to)", text):
        return False
    if kind == 'income' and re.search(r'statements? of comprehensive (?:income|loss)', text[:600]):
        if not re.search(r'\brevenues?|\bsales\b|\bturnover\b|interest(?: and dividend)? income|operating expenses|research and development', text):
            return False
    return all(re.search(r"\b(?:"+word+r")\b", text) for word in words) and bool(re.search(r"\d", text))


def title_candidate(text, title, plain=False):
    """A title must describe a statement, rather than refer to one in prose."""
    match = title.search(text)
    if not match or len(text) > 650 or match.start() > 150:
        return False
    outside = text[:match.start()] + ' ' + text[match.end():]
    if re.search(r'\bnotes\s+to\b|\baccompanying\b', text[:match.start()], re.I):
        return False
    # "Parent Company" can be part of an issuer's legal name (Roundy's).
    # Reject separate parent accounts, while retaining a named consolidated issuer.
    if re.search(r'parent[ -]company', text, re.I) and not (
            re.search(r'parent company,?\s+(?:inc\.?|corp\.?|llc)\b.*\bconsolidated', text, re.I)):
        return False
    if re.search(r'off[ -]balance|average balance|balance sheet (?:accounts|components|highlights)|related yields|'
                 r'\b(?:selected|summary|summarized|audited the|we have|our capital|reconciliation|EBITDA)\b|'
                 r'\.{3,}|\bF-\d+\b|refer to|see accompanying|derived from|amounts shown|shown in|'
                 r'following table|differ from|present fairly|opinion|responsibility', text, re.I):
        return False
    tail = text[match.end():]
    if re.match(r'\s+(?:data|highlights|components|accounts|assume|are|were|include|reflect|derived|from|have|should|may|will|items)\b', tail, re.I):
        return False
    if re.search(r'\b(?:we|audited|opinion|related|refer|our)\b', text[:match.start()], re.I):
        return False
    if re.search(r'\b(?:components|description|results|quarterly|analysis|overview|comparison)\b', text[:match.start()], re.I):
        return False
    if plain:
        tail = re.sub(r'\([^)]*\)', '', tail).strip(' :.-–—')
        if tail and not re.fullmatch(
                r"(?:and (?:comprehensive (?:income|loss)|retained earnings|(?:changes in )?(?:owners?|members?|partners?|stockholders?|shareholders?)[’']?s? (?:equity|capital|deficit)))"
                r'|(?:as of|for (?:the )?(?:years?|periods?|(?:three|six|nine|twelve|\d+) months?) (?:ended|from))[^.]*\d{4}', tail, re.I):
            return False
    return True


def extract_edgar(raw, kind):
    title = re.compile(TITLES[kind], re.I)
    document = HTMLParser().parse(raw)
    blocks = []
    for node in document.root.walk():
        if node.type.name not in ["HEADING", "PARAGRAPH", "TABLE"]:
            continue
        parent = node.parent
        while parent and parent.type.name != "TABLE":
            parent = parent.parent
        if parent:
            continue
        html = table_html(node) if node.type.name == "TABLE" else f"<p>{escape(node.text())}</p>"
        text = heading_text(BeautifulSoup(html, "html.parser"))
        blocks.append((text, html, node.type.name == "TABLE"))
    audit_positions = [i for i, (text, _, _) in enumerate(blocks) if audit_heading(text)]
    starts = sorted(enumerate(blocks), key=lambda item: (
        not any(0 < item[0] - position < 250 for position in audit_positions),
        not re.search(r'consolidated|combined', item[1][0], re.I)))
    for start, (text, _, _) in starts:
        if not title_candidate(text, title):
            continue
        if len(text) > 650 or not title.search(text) or re.search(r"off[ -]balance|pro forma|as adjusted|statements? of cash flows? data|\b(?:selected|summary|summarized)\b|\.{3,}|\bF-\d+\b|refer to|see accompanying|amounts shown|shown in|following table|differ from|our capital", text, re.I):
            continue
        match = title.search(text)
        if match.start() > 150 or re.search(r'\b(?:see|reconciliation|EBITDA|discretionary)\b', text[:match.start()], re.I):
            continue
        pieces, texts, tables = [], [], 0
        for index in range(start, min(start+150, len(blocks))):
            text, html, is_table = blocks[index]
            if index > start and len(text) < 650 and OTHER_TITLE.search(text) and (not title.search(text) or re.search(r'\bnotes\s+to\b', text, re.I)) and not re.match(r'see\b|the accompanying', text, re.I):
                break
            if not is_table and len(text) > 1800:
                break
            pieces.append(html)
            texts.append(text)
            tables += is_table
        if tables and valid_statement(" ".join(texts), kind):
            return preceding_context([b[0] for b in blocks], start) + "\n" + include_units("\n".join(pieces), preceding_units([b[0] for b in blocks], start))
    return None


def find_statements(file, kinds):
    """Parse a filing once for all requested statement types."""
    raw = primary_document(file.read_text(encoding="utf-8", errors="replace"))
    soup, blocks, texts = statement_blocks(raw)
    document_text = heading_text(soup)
    results = {}
    for kind in kinds:
        # Newly formed investment funds often have no cash flow statement.
        # Avoid a costly second parser when that title is absent everywhere.
        if not re.search(TITLES[kind], document_text, re.I):
            continue
        result = extract_fallback(raw, kind, (soup, blocks, texts))
        if not result:
            try:
                result = extract_edgar(raw, kind)
            except (HTMLParsingError, ValueError, IndexError, TypeError) as error:
                print(f"Statement parsing failed: {file.name} ({error})")
        if result:
            results[kind] = result
    return results


def find_statement(file, kind):
    return find_statements(file, [kind]).get(kind)


def primary_document(raw):
    """Exclude exhibits when a source is an EDGAR complete submission."""
    for _ in range(3):
        document = re.search(r'<DOCUMENT>\s*<TYPE>\s*(?:S-1|F-1|N-2|S-11|SB-2|S-3|1-A(?: POS)?)(?:/A)?\s.*?<TEXT>(.*?)</TEXT>', raw, re.I | re.S)
        if document:
            return document[1]
        if re.search(r'&lt;document&gt;', raw, re.I):
            raw = unescape(raw)
        else:
            break
    return raw


def heading_text(block):
    return re.sub(r"\s+", " ", block.get_text(" ", strip=True)).strip()


def audit_heading(text):
    return (len(text) < 250 and bool(re.match(r'(?:report of independent|independent (?:registered |public |certified )?(?:auditors|accountants))', text.strip(), re.I))
            and not re.search(r'\.{3,}|\bF-\d+\b', text, re.I))


def is_statement_title(block, title, text=None):
    text = heading_text(block) if text is None else text
    match = title.search(text)
    if not title_candidate(text, title):
        return False
    if not match or len(text) > 650 or re.match(r"\s+data\b", text[match.end():], re.I):
        return False
    if re.search(r'\b(?:we|audited|opinion|related|refer|our)\b', text[:match.start()], re.I):
        return False
    if re.match(r'\s+(?:assume|are|were|include|reflect|derived|from|have|should|may|will|items)\b', text[match.end():], re.I):
        return False
    if match.start() > 150 or re.search(r'\b(?:see|reconciliation|EBITDA|discretionary)\b', text[:match.start()], re.I):
        return False
    if block.find("a", href=re.compile(r"^#")):
        return False
    # Reject contents entries and narrative references.
    if re.search(r"off[ -]balance|balance sheet accounts|\b(?:selected|summary|summarized)\b|\.{3,}|\bF-\d+\b|see accompanying|refer to|derived from|amounts shown|shown in|following table|differ from|our capital", text, re.I):
        return False
    return bool(
        match.start() == 0 or block.find(["b", "strong"])
        or block.get("align", "").lower() == "center"
        or re.search(r'text-align\s*:\s*center|font-weight\s*:\s*(?:bold|[7-9]00)', block.get('style', ''), re.I)
        or block.name in ["h1", "h2", "h3", "h4"]
    )


def statement_blocks(raw):
    """Prepare blocks once; retain the legacy parser's handling of broken HTML."""
    soup = BeautifulSoup(raw, "html.parser")
    pre = soup.find("pre")
    if pre and "<table" in pre.get_text().lower():
        soup = BeautifulSoup(unescape(pre.get_text()), "html.parser")
    for image in soup.find_all("img"):
        image.decompose()

    # Broken legacy markup can wrap an entire document in nested paragraphs.
    # Unwrap only those containers; retain their real headings and tables.
    for paragraph in list(soup.find_all("p")):
        if paragraph.find(["p", "table"]):
            paragraph.unwrap()

    # Preserve document order without duplicating table contents.
    blocks = [
        block for block in soup.find_all(
            ["p", "h1", "h2", "h3", "h4", "h5", "h6", "table", "pre", "center", "div"]
        )
        if not block.find_parent(["table", "p", "pre", "center"])
        and not (block.name == 'div' and block.find(['div', 'p', 'table', 'pre', 'center', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6']))
    ]
    # Some filings put "CONSOLIDATED STATEMENTS", "OF", and "INCOME" in
    # separate paragraphs. Join only short partial headings, retaining markup.
    joined, index = [], 0
    while index < len(blocks):
        block = blocks[index]
        text = heading_text(block)
        merged = False
        if len(text) < 200 and re.search(r'\b(?:statements?(?:\s+of)?|consolidated|combined|condensed|statements?\s+of\s+(?:historical\s+)?revenues?)\s*$', text, re.I) and not OTHER_TITLE.search(text) and not re.search(r'notes|integral|accompanying|financial\s+statements', text, re.I):
            for end in range(index + 1, min(index + 4, len(blocks))):
                if blocks[end].name in ['table', 'pre'] or len(heading_text(blocks[end])) > 200:
                    break
                candidate = ' '.join(heading_text(b) for b in blocks[index:end+1])
                if OTHER_TITLE.search(candidate):
                    merged_html = '<div class="statement-heading">' + ''.join(str(b) for b in blocks[index:end+1]) + '</div>'
                    joined.append(BeautifulSoup(merged_html, 'html.parser').div)
                    index, merged = end + 1, True
                    break
        if not merged:
            joined.append(block)
            index += 1
    return soup, joined, [heading_text(block) for block in joined]


def extract_fallback(raw, kind, prepared=None):
    """Start at the statement title, including captions before the table."""
    TITLE = re.compile(TITLES[kind], re.I)
    is_statement = lambda text: valid_statement(text, kind)
    soup, blocks, block_texts = prepared or statement_blocks(raw)
    starts = [i for i, block in enumerate(blocks) if is_statement_title(block, TITLE, block_texts[i])]
    # Prefer standalone financial headings over titles inside summary tables.
    starts.sort(key=lambda i: blocks[i].name == "table")
    # Prefer issuer consolidated/combined statements to acquired-entity accounts.
    starts.sort(key=lambda i: not re.search(r'consolidated|combined', block_texts[i], re.I))
    audit_positions = [i for i, text in enumerate(block_texts) if audit_heading(text)
                       and not blocks[i].find('a', href=re.compile(r'^#'))]
    starts.sort(key=lambda i: not any(0 < i - position < 250 for position in audit_positions))
    other_title = OTHER_TITLE

    for start in starts:
        title = block_texts[start]
        if re.search(r"pro\s+forma|as adjusted", title[:TITLE.search(title).end()], re.I):
            continue
        pieces = []
        texts = []
        table_seen = False
        for index in range(start, min(start + 150, len(blocks))):
            block = blocks[index]
            text = block_texts[index]
            is_table = block.name in ['table', 'pre'] or block.find('table') is not None
            # Stop before a different statement or a new contents-page entry.
            if index > start and other_title.search(text) and len(text) < 650 and not re.match(r'see\b|the accompanying', text, re.I):
                if not TITLE.search(text) or re.search(r'\bnotes\s+to\b', text, re.I):
                    break
            if not is_table and len(text) > 1800:
                break
            pieces.append(str(block))
            texts.append(text)
            table_seen |= is_table
        if table_seen and is_statement(" ".join(texts)):
            return preceding_context(block_texts, start) + "\n" + include_units("\n".join(pieces), preceding_units(block_texts, start))

    # Never flatten a tabular HTML document into text: that loses its columns.
    if soup.find(["td", "th"]):
        return None

    # Plain text: start at the actual title line, not a nearby keyword.
    plain = soup.get_text("\n") if soup.find(["html", "p", "pre"]) else re.sub(r"<[^>]*>", "", raw)
    lines = plain.splitlines()
    audit_positions = [i for i, text in enumerate(lines) if audit_heading(text)]
    starts = sorted(enumerate(lines), key=lambda item: (
        not any(0 < item[0] - position < 1000 for position in audit_positions),
        not re.search(r'\b(?:consolidated|combined)\b', item[1], re.I)))
    for start, line in starts:
        title = re.sub(r"\s+", " ", line).strip()
        candidate = title
        if not TITLE.search(candidate):
            candidate = " ".join(lines[start:start + 3]).strip()
        if not TITLE.match(candidate) or not title_candidate(candidate, TITLE, plain=True):
            continue
        match = TITLE.match(candidate)
        if re.match(r'\s+data\b', candidate[match.end():], re.I):
            continue
        if re.match(r'\s+(?:assume|are|were|include|reflect|derived|from|have|should|may|will|items)\b', candidate[match.end():], re.I):
            continue
        # A wrapped "Data" line is still a summary heading.
        following = ' '.join(lines[start:start + 4])
        if re.search(TITLES[kind] + r'\s+data\b', following, re.I):
            continue
        if re.search(r"pro\s+forma|as adjusted|\b(?:selected|summary|summarized)\b|\.{3,}|\bF-\d+\b", candidate, re.I):
            continue
        block = []
        for current in lines[start:start + 2500]:
            if len(block) > 5 and other_title.search(current) and (not TITLE.search(current) or re.search(r'\bnotes\s+to\b', current, re.I)) and not re.match(r'\s*(?:see\b|the accompanying)', current, re.I):
                break
            block.append(current)
        text = "\n".join(block)
        if is_statement(text):
            caption = preceding_units(lines, start)
            text = caption + "\n" + text if caption and not UNITS.search(text) else text
            return f"<pre>{escape(text)}</pre>"
    return None


def filing_order(filepath):
    match = re.search(r"\d{10}-(\d{2})-(\d{6})", filepath.name)

    if not match:
        return (0, 0)

    year = int(match.group(1))
    year += 1900 if year >= 70 else 2000

    return (year, int(match.group(2)))
