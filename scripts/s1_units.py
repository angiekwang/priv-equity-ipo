"""Unit evidence from statement captions, never from numeric magnitudes."""
from html import escape
import re
from bs4 import BeautifulSoup
from s1_edgar import TITLES

SCALE = re.compile(
    r"\b(?:in|expressed in|stated in)\s+(?:(?:U\.?S\.?(?:D|\$)?|US dollars?|dollars?|amounts?)\s*(?:in\s+)?)?"
    r"(?P<scale>billions?|millions?|thousands?|(?:whole\s+)?dollars?)\b"
    r"|\b(?P<of>thousands?|millions?|billions?)\s+of\s+(?:(?:US|U\.S\.|Canadian|Australian|Hong Kong)\s+)?dollars?\b"
    r"|(?:\b(?:in|amounts?\s+in)\s*\$?\s*|\(\s*\$\s*)(?P<zeros>0{3})(?:['’]?s)?\b"
    r"|\bin\s+(?P<foreign>(?:Canadian|Australian|Hong Kong|New Zealand|Singapore|Taiwan)\s+dollars?|Renminbi|RMB|CNY|USD|euros?|EUR|pounds sterling|GBP|Japanese yen|JPY)\b"
    r"|(?:^|\()\s*(?:(?:U\.?S\.?\$|USD|\$|£|€|¥|RMB|CNY|CAD|AUD|GBP|EUR|JPY|HK\$|dollars?|amounts?)\s*[,;:-]?\s*)?(?P<bare>thousands|millions|billions)\b"
    r"|(?:^|\()\s*\$?(?P<barezeros>0{3})(?:['’]?s)?\b",
    re.I)
CURRENCY = re.compile(r"\b(?:U\.?S\.?\s*(?:dollars?|\$)|USD|United States dollars?|Argentine Pesos|Argentine pesos|ARS|Canadian dollars?|CAD|Australian dollars?|AUD|Hong Kong dollars?|HKD|HK\$|New Zealand dollars?|NZD|Singapore dollars?|SGD|Taiwan dollars?|TWD|euros?|EUR|pounds sterling|GBP|RMB|Renminbi|CNY|Japanese yen|JPY)(?![A-Za-z])|[£€]", re.I)
ACCOUNT = re.compile(r"\b(?:cash(?: and cash equivalents)?|assets|liabilities|revenues?|sales|net (?:income|loss)|cost of|operating (?:income|loss)|current assets)\b", re.I)


def caption_text(statement):
    """Restrict scale evidence to the heading before numerical account rows.

    A scale mentioned in a footnote, par value or a later statement must never
    determine the financial table's units. Retain exceptions verbatim.
    """
    soup = BeautifulSoup(statement, 'html.parser')
    lines = []
    titles = [re.compile(pattern, re.I) for pattern in TITLES.values()]
    title_seen, in_body = False, False
    for element in soup.find_all(['p', 'h1', 'h2', 'h3', 'h4', 'tr', 'pre', 'center', 'table', 'div']):
        if element.find_parent(class_='statement-heading'):
            continue
        if element.find_parent(['tr', 'pre', 'p']):
            continue
        if element.name == 'table' and element.find('tr'):
            continue
        if element.name in ['div', 'center'] and 'statement-heading' not in element.get('class', []) and element.find(['div', 'p', 'table', 'pre', 'center', 'h1', 'h2', 'h3', 'h4']):
            continue
        texts = element.get_text('\n', strip=True).splitlines() if element.name in ['pre', 'table'] else [element.get_text(' ', strip=True)]
        for text in texts:
            text = re.sub(r'\s+', ' ', text).strip()
            is_title = any(title.search(text) for title in titles)
            if is_title:
                title_seen, in_body = True, False
            if not title_seen and not SCALE.search(text):
                continue
            if in_body:
                continue
            if ACCOUNT.search(text) and re.search(r'\d', text) and not SCALE.search(text) and not is_title:
                in_body = True
                continue
            lines.append(text)
            if len(lines) >= 60:
                return '\n'.join(lines)
    return '\n'.join(lines)


def identify_statement_units(statement, assume_unscaled_dollars=False):
    caption = caption_text(statement)
    # Old EDGAR tables wrap a single caption across several physical lines.
    caption = re.sub(r'\([^)]{0,600}\)', lambda m: re.sub(r'\s+', ' ', m[0]), caption)
    caption = re.sub(r'\b(in)\s*\n\s*(thousands|millions|billions|dollars)', r'\1 \2', caption, flags=re.I)
    evidence, scales = [], set()
    for line in caption.splitlines():
        matches = list(SCALE.finditer(line))
        # "shares in thousands" alone says nothing about monetary amounts.
        if re.search(r'^\W*(?:shares?|per.share)\b', line, re.I):
            continue
        for match in matches:
            # Per-share exceptions can have their own scale, distinct from money.
            if re.search(r'\bexcept\b', line[:match.start()], re.I):
                continue
            token = match['scale'] or match['of'] or match['bare'] or ('thousands' if match['zeros'] or match['barezeros'] else 'dollars')
            value = (10**9 if token.lower().startswith('billion') else
                     10**6 if token.lower().startswith('million') else
                     1000 if token.lower().startswith('thousand') else 1)
            scales.add(value)
            evidence.append(line)
    currencies = set()
    for match in CURRENCY.finditer(caption):
        token = match[0].lower()
        currencies.add('ARS' if 'argentine' in token or token == 'ars' else
                       'CAD' if 'canad' in token or token == 'cad' else
                       'AUD' if 'austral' in token or token == 'aud' else
                       'EUR' if 'eur' in token or token == '€' else 'GBP' if 'pound' in token or token in ['gbp', '£'] else
                       'CNY' if token in ['rmb', 'renminbi', 'cny'] else
                       'HKD' if 'hong kong' in token or token.startswith('hk') else
                       'NZD' if 'new zealand' in token or token == 'nzd' else
                       'SGD' if 'singapore' in token or token == 'sgd' else
                       'TWD' if 'taiwan' in token or token == 'twd' else
                       'JPY' if 'yen' in token or token == 'jpy' else 'USD')
    # A bare dollar sign specifies dollar currency, not its national currency.
    text = BeautifulSoup(statement, 'html.parser').get_text(' ', strip=True)
    currency = ', '.join(sorted(currencies)) if currencies else ('dollars' if '$' in text or re.search(r'\bdollars?\b', caption, re.I) else 'unspecified')
    result = dict(status='units_unresolved', multiplier=None, currency=currency,
                  evidence=list(dict.fromkeys(evidence)), caption=caption,
                  exceptions='; '.join(line for line in evidence if re.search(r'except|per.share', line, re.I)))
    if len(scales) > 1:
        result['status'] = 'units_conflict'
    elif scales:
        result.update(status='explicit', multiplier=next(iter(scales)))
    elif assume_unscaled_dollars and currency in ['USD', 'dollars']:
        result.update(status='assumed_unscaled_dollars', multiplier=1,
                      evidence=['Dollar presentation; no scale caption in statement heading'])
    return result


def filing_unit_context(raw):
    """Search elsewhere for explicit policies governing the financial statements.

    Summary/MD&A table captions are retained as reviewed context, but cannot
    supply the scale of a different table. This avoids applying a summary's
    millions caption to an issuer's statements in dollars or thousands.
    """
    # html.parser retains text after premature closing HTML tags in legacy
    # filings; lxml can silently omit the later financial-statement notes.
    soup = BeautifulSoup(raw, 'html.parser')
    captions, policies = [], []
    for block in soup.find_all(['p', 'div', 'center', 'tr', 'pre']):
        text = re.sub(r'\s+', ' ', block.get_text(' ', strip=True)).strip()
        if len(text) > 900 or not SCALE.search(text):
            continue
        captions.append(text)
        governing = re.search(
            r'(?:financial statements.{0,100}(?:are |have been |is )?(?:presented|expressed|stated|reported))'
            r'|(?:all (?:dollar |monetary )?amounts.{0,100}(?:in|expressed|stated|reported))', text, re.I)
        if governing and not re.search(r'summary|selected|pro forma|following table|table below', text, re.I):
            policy = identify_statement_units('<p>' + escape(text) + '</p>')
            if policy['status'] == 'explicit':
                policies.append(policy)
    # Legacy EDGAR uses line-wrapped plain text outside <p> tags.
    plain = re.sub(r'\s+', ' ', soup.get_text(' ', strip=True))
    for match in re.finditer(r'\b(?:all (?:dollar |monetary )?amounts|(?:these|the accompanying|our) (?:consolidated )?financial statements)\b.{0,180}', plain, re.I):
        text = re.split(r'(?<=[.!?])\s+(?=[A-Z])', match[0])[0]
        if SCALE.search(text) and re.search(r'presented|expressed|stated|reported|all .*amounts', text, re.I):
            policy = identify_statement_units('<p>' + escape(text) + '</p>')
            if policy['status'] == 'explicit':
                policies.append(policy)
    return dict(policies=policies, other_unit_captions=list(dict.fromkeys(captions)))


def resolve_statement_units(statement, context, assume_unscaled_dollars=False):
    units = identify_statement_units(statement)
    if units['status'] != 'units_unresolved':
        return units
    policies = context['policies']
    scales = {p['multiplier'] for p in policies}
    units['filing_unit_captions_reviewed'] = len(context['other_unit_captions'])
    if len(scales) == 1:
        units.update(status='explicit_filing_policy', multiplier=next(iter(scales)),
                     evidence=list(dict.fromkeys(e for p in policies for e in p['evidence'])))
        declared = {p['currency'] for p in policies if p['currency'] not in ['dollars', 'unspecified']}
        if units['currency'] in ['dollars', 'unspecified'] and len(declared) == 1:
            units['currency'] = next(iter(declared))
    elif scales:
        units.update(status='units_conflict', evidence=[e for p in policies for e in p['evidence']])
    elif assume_unscaled_dollars:
        # SEC domestic S-1 statements default to USD only under the user's policy.
        # Preserve a declared non-USD currency instead of converting it silently.
        if units['currency'] not in ['USD', 'dollars', 'unspecified']:
            units.update(status='assumed_unscaled_currency', multiplier=1,
                         evidence=['No scale caption or applicable filing-wide unit policy found; unscaled amounts assumed in the stated currencies'])
        else:
            units.update(status='assumed_unscaled_dollars', multiplier=1, currency='USD',
                         evidence=['No statement scale caption or applicable filing-wide unit policy found; unscaled USD assumed'])
    return units


def annotate_statement_units(statement, units):
    """Expose the same evidence visibly and as machine-readable attributes."""
    scale = {1: 'dollars', 1000: 'thousands', 10**6: 'millions', 10**9: 'billions'}[units['multiplier']]
    if units['multiplier'] == 1 and units['currency'] not in ['USD', 'dollars', 'unspecified']:
        scale = 'whole currency units'
    label = f"Units: {scale}; currency: {units['currency']}. "
    if units['status'] == 'assumed_unscaled_dollars':
        label += 'Unscaled dollars assumed; no scale caption in source. '
    elif units['status'] == 'assumed_unscaled_currency':
        label += 'Unscaled amounts assumed; source currencies preserved. '
    elif units['status'] == 'reviewed_related_statement':
        label += 'Scale inferred from a reviewed related statement. ' + units['review_rationale'] + ' Evidence: ' + '; '.join(units['evidence'])
    else:
        label += 'Source caption: ' + '; '.join(units['evidence'])
    return (f'<p class="statement-units" data-unit-status="{units["status"]}" '
            f'data-unit-multiplier="{units["multiplier"]}" '
            f'data-unit-currency="{escape(units["currency"], quote=True)}">{escape(label)}</p>\n' + statement)
