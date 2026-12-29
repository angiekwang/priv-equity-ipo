"""Extract cash flows from local consolidated_cash_flow.html files.

Amounts are USD millions; capex is a positive gross fixed-asset cash outlay,
including a disclosed combined PP&E/software/information-systems amount.
Net-only purchases/sales do not establish gross capex. No annualization.
Dollar presentations without a scale caption default to unscaled USD under
the user's policy; cashflow_unit_assumption records that choice for each row.
By default, processes every firm in firmlist50.csv and saves extracted values
back to that CSV. Use --dry-run to disable writing.
Successfully re-extracted firms have their cash flow fields refreshed, including
removal of stale values from obsolete periods. Other financial fields are kept.
Diagnostics are printed to the console; no audit files are created by default.
"""
from pathlib import Path
import sys

# Resolve the shared writer when imported by filename or run from another directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from firmfinancials_io import save_financials
import argparse
import importlib.util
import re
import random
import pandas as pd
from bs4 import BeautifulSoup

HERE = Path(__file__).resolve().parent


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bs = load_module('s1_balance_helpers', '04_s1balancesheet.py')
legacy = load_module('s1_statement_helpers', '04_s1firmfinancials.py')
saver = load_module('s1_saver_helpers', '03_s1financialstatements.py')
CSV, FILINGS = bs.CSV, bs.FILINGS
FIELDS = ['opcashflow', 'capex', 'freecashflow']
UNIT_ASSUMPTION = 'cashflow_unit_assumption'
CAPEX_COMPONENTS = re.compile(
    r'exploration and development|development of oil and (?:natural )?gas properties|'
    r'(?:purchases?|acquisitions?) of oil and (?:natural )?gas properties|'
    r'(?:purchases?|additions) (?:of|to) other property and equipment|'
    r'capital expenditures \(excluding property acquisitions\)|property acquisitions|'
    r'purchases? of property(?:,? plant)? and equipment|purchases? of equipment under operating leases|'
    r'spare satellites and launch costs|property(?:,? plant)?(?:,? and| and) equipment additions|rental equipment additions')


class SharedOrigins(dict):
    """Origin coordinates are read-only here; pandas slices can share them."""
    def __deepcopy__(self, memo):
        return self


def normalize_duration_words(heading):
    """Normalize spelled-out statement durations, including thirty-nine weeks."""
    small = dict(zip(
        'one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split(),
        range(1, 20)))
    tens = {'twenty': 20, 'thirty': 30, 'forty': 40, 'fifty': 50}
    ones = '|'.join(list(small)[:9])
    number = r'(?:' + '|'.join(tens) + r')(?:[ -](?:' + ones + r'))?|(?:' + '|'.join(small) + r')'
    def replace(match):
        words = re.split(r'[ -]', match[1].lower())
        value = sum(small.get(word, tens.get(word, 0)) for word in words)
        return str(value) + ' ' + match[2]
    return re.sub(r'\b(' + number + r')\s+(weeks?|months?)\b', replace, heading, flags=re.I)


def period(heading):
    """Require duration evidence from the cash flow column, not a balance date."""
    heading = bs.clean(heading)
    bases = {word.lower() for word in re.findall(r'\b(predecessor|successor)\b', heading, re.I)}
    if len(bases) > 1 or re.search(r'pro forma|as adjusted|transition|basis unresolved|\bold\s+[a-z]', heading, re.I):
        return None
    heading = re.sub(r'(?<=\w)[‐‑–—-](?=\w)', ' ', heading)
    heading = normalize_duration_words(heading)
    shorthand = re.search(r'(' + bs.MONTH_DAY + r'),?\s*(?:[-–]|\bthrough\b|\bto\b)\s*(' + bs.MONTH_DAY + r'),?\s+((?:19|20)\d{2})', heading, re.I)
    if shorthand:
        heading = (heading[:shorthand.start()] + shorthand[1] + ', ' + shorthand[3]
                   + ' to ' + shorthand[2] + ', ' + shorthand[3] + heading[shorthand.end():])
    end = legacy.reporting_end(heading)
    if not end:
        return None
    explicit = re.findall(bs.MONTH_DAY + r',?\s+(?:19|20)\d{2}', heading, re.I)
    inception = bool(re.search(r'inception', heading, re.I))
    if inception and len(explicit) < 2:
        return None
    words = {'three': 3, 'six': 6, 'nine': 9, 'twelve': 12}
    match = re.search(r'\b(three|six|nine|twelve|\d+)\s+months?\b', heading, re.I)
    months = words.get(match[1].lower(), int(match[1]) if match and match[1].isdigit() else None) if match else None
    weeks = re.search(r'\b(\d+)\s+weeks?\b', heading, re.I)
    if len(explicit) >= 2 and re.search(r'\b(?:from|through|to)\s+' + bs.MONTH_DAY, heading, re.I):
        start = pd.Timestamp(explicit[0])
    elif weeks:
        start = pd.Timestamp(end) - pd.Timedelta(weeks=int(weeks[1])) + pd.Timedelta(days=1)
    else:
        if months is None and re.search(r'\byears? ended|\bfiscal years?', heading, re.I):
            months = 12
        if months is None:
            return None
        # Month-based periods start on the first day of the covered month.
        # Irregular fiscal calendars require an explicit start or week count.
        finish = pd.Timestamp(end)
        if not finish.is_month_end:
            return None
        start = finish + pd.Timedelta(days=1) - pd.DateOffset(months=months)
    days = (pd.Timestamp(end) - start).days + 1
    if days <= 0:
        return None
    kind = ('annual' if months == 12 or (weeks and int(weeks[1]) in (52, 53))
            else 'quarter' if months == 3 or (weeks and int(weeks[1]) == 13) else 'six_months' if months == 6 or (weeks and int(weeks[1]) == 26)
            else 'other_duration')
    if inception:
        kind = 'other_duration'
    return dict(fiscalend=end, period_start=start.strftime('%Y-%m-%d'), period_type=kind,
                accounting_basis=next(iter(bases)) if bases else 'unspecified')


def statement_columns(statement):
    """Exclude unit/year headings and footnote references from monetary columns."""
    frame = statement['frame']
    masked = frame.copy()
    for i, row in frame.head(30).iterrows():
        text = ' '.join(row)
        if re.search(r'\b(?:thousands|millions)(?: of dollars)?\b', text, re.I):
            masked.loc[i] = ''
    body, groups = legacy.statement_columns({**statement, 'frame': masked})
    if body is not None:
        groups = [g for g in groups if not any(
            re.fullmatch(r'notes?', x, re.I) for x in frame.iloc[:body, g['value_col']])]
    return body, groups


def inception_range(text):
    dates = list(dict.fromkeys(re.findall(bs.MONTH_DAY+r',?\s+(?:19|20)\d{2}', bs.clean(text), re.I)))
    if len(dates) == 2 and re.search(r'inception', text, re.I) and re.search(r'\b(?:to|through)\b', text, re.I):
        bases = ' '.join(dict.fromkeys(re.findall(r'predecessor|successor|as adjusted|pro forma', text, re.I)))
        return f'{bases} from {dates[0]} (inception) to {dates[1]}'


def column_heading(statement, body, col):
    """Use shared duration text only when the whole table states one duration."""
    heading = normalize_duration_words(statement.get('heading_overrides', {}).get(col, legacy.column_heading(statement, body, col)))
    header_text = statement.get('caption', '')+' '+' '.join(statement['frame'].head(body).values.ravel())
    if re.search(r'inception', header_text, re.I):
        _, groups = statement_columns(statement)
        if len(groups) == 1 and inception_range(header_text):
            heading = inception_range(header_text)
    heading = re.sub(r'(?:fiscal )?quarter ended', '3 months ended', heading, flags=re.I)
    if not re.search(bs.MONTH_DAY, heading, re.I):
        header_text = statement.get('caption', '') + ' ' + ' '.join(statement['frame'].head(body).values.ravel())
        years = set(re.findall(r'\b(?:19|20)\d{2}\b', heading))
        if len(years) == 1:
            dates = set(re.findall(bs.MONTH_DAY + r',?\s+' + next(iter(years)), header_text, re.I))
            if len(dates) == 1:
                heading += ' ' + next(iter(dates))
        if not re.search(bs.MONTH_DAY, heading, re.I):
            days = set(re.findall(bs.MONTH_DAY, header_text, re.I))
            if len(days) == 1:
                heading = next(iter(days)) + ' ' + heading
        _, groups = statement_columns(statement)
        dates = list(dict.fromkeys(re.findall(bs.MONTH_DAY + r',?\s+(?:19|20)\d{2}', statement.get('caption', ''), re.I)))
        if len(groups) == 1 and len(dates) == 2 and re.search(r'\b(?:to|through)\s+' + bs.MONTH_DAY, statement.get('caption', ''), re.I):
            heading += ' from ' + dates[0] + ' to ' + dates[1]
            if re.search('inception', statement.get('caption', ''), re.I):
                heading += ' (inception)'
    if legacy.reporting_end(heading) is None:
        # Fixed-width preambles can land entirely in the first value column.
        # Prefer the later, aligned date row over that multi-year caption.
        frame = statement['frame']
        for i, row in frame.head(body).iterrows():
            days = set(re.findall(bs.MONTH_DAY, ' '.join(row), re.I))
            if len(days) >= 2 and re.search(bs.MONTH_DAY, row.iloc[col], re.I):
                local = ' '.join(dict.fromkeys(x for x in frame.iloc[i:body, col] if x))
                if legacy.reporting_end(local):
                    heading = local
    duration = r'(?:(?:three|six|nine|twelve|\d+)[ -]+months?|\d+[ -]+weeks?|years?)[ -]+ended'
    if not re.search(duration, heading, re.I):
        header = ' '.join(statement['frame'].head(body).values.ravel()) + ' ' + statement.get('caption', '')
        durations = {re.sub(r'\s+', ' ', m.lower()) for m in re.findall(duration, normalize_duration_words(header), re.I)}
        if len(durations) == 1 and not re.search(r'\bfrom\b|\bto\b|\bthrough\b|inception|predecessor|successor|' + bs.MONTH_DAY + r'\s*[-–]', heading, re.I):
            heading = next(iter(durations)) + ' ' + heading
    header = ' '.join(statement['frame'].head(body).values.ravel())
    # Entity basis is sometimes stated only above the table, not per column.
    # Do not borrow a table-wide basis when columns already distinguish bases.
    if not re.search(r'predecessor|successor', header, re.I):
        basis = set(re.findall(r'\b(predecessor|successor)\b', statement.get('caption', '').lower()))
        if basis:
            heading = ('basis unresolved' if len(basis) > 1 else next(iter(basis))) + ' ' + heading
    if (re.search(r'predecessor', header, re.I) and re.search(r'successor', header, re.I)
            and not re.search(r'predecessor|successor', heading, re.I)):
        heading = 'basis unresolved ' + heading
    return bs.clean(heading)


def plaintext_cashflow_grid(text):
    """Preserve numeric subtotals and labels continued through a note number."""
    lines = text.expandtabs(8).splitlines()
    pending = []
    for index, line in enumerate(lines):
        split = re.search(r'\.{2,}\s*', line)
        if split and re.search(r'\d|--', line[split.end():]):
            if not re.search(r'[a-z]', line[:split.start()], re.I) and pending:
                label = ' '.join(lines[i].strip() for i in pending)
                label = re.sub(r'\s*\(notes?\b.*', '', label, flags=re.I)
                if label:
                    lines[index] = label[:split.end()-3].ljust(split.end()) + line[split.end():]
                    for i in pending:
                        lines[i] = ''
            pending = []
        elif re.search(r'[a-z]', line, re.I):
            pending.append(index)
        elif line.strip():
            pending = []
    return bs.plaintext_grid('\n'.join(lines))


def source_text(path):
    """Read the local source named by the saved statement's provenance."""
    soup = BeautifulSoup(path.read_text(encoding='utf-8', errors='replace'), 'html.parser')
    tag = soup.find('p', string=re.compile(r'^Source:'))
    if tag is None:
        return None
    source = path.parent / tag.get_text().removeprefix('Source:').strip()
    if not source.is_file() or source.resolve().parent != path.resolve().parent:
        return None
    return bs.clean(BeautifulSoup(source.read_text(encoding='utf-8', errors='replace'), 'html.parser').get_text(' ', strip=True))


def source_units(path, allow_interim=False):
    """Use explicit statements applying to the financial statements as a whole."""
    text = source_text(path)
    if not text:
        return None, '', 'units_unresolved'
    claims = re.findall(
        r'(?:these|the(?: accompanying)?) (?:consolidated |condensed |unaudited |interim )*financial statements (?:of the company )?are (?:stated|presented|expressed) in [^.]{0,30}(?:U\.S\.|US|United States(?: \(U\.S\.\))?) dollars'
        r'|the unaudited interim financial statements included herein[^.]{0,200}stated in US dollars'
        r'|all (?:dollar )?amounts in this report are in (?:U\.S\.|US|United States) dollars'
        r'|financial statements as of ' + bs.MONTH_DAY + r',?\s+(?:19|20)\d{2}\s+in U\.S\. dollars\s+index'
        r'|notes to (?:unaudited |consolidated |condensed )*financial statements\s*\(all amounts in (?:thousands|millions)[^)]*\)', text, re.I)
    if not allow_interim:
        claims = [claim for claim in claims if not re.search(r'\binterim\b|\bunaudited\b', claim, re.I)]
    normalized = ' '.join(re.sub(r'United States(?: \(U\.S\.\))?|U\.S\.', 'US', claim, flags=re.I) for claim in claims)
    scale, units, error = bs.identify_units(normalized)
    return scale, ('source financial-statement policy: '+units) if scale is not None else '', error


def source_calendar(path):
    """Read an issuer's explicit fiscal-calendar policy from its source filing."""
    text = source_text(path)
    if not text:
        return None
    contexts = [text[match.start():match.start()+500] for match in re.finditer(
        r'our fiscal years?|our accounting year|we operate on|we use a.{0,35}fiscal year|the company[’\x27]s fiscal year', text, re.I)]
    rules = set()
    weekdays = {'monday':0, 'tuesday':1, 'wednesday':2, 'thursday':3, 'friday':4, 'saturday':5, 'sunday':6}
    weekday = '|'.join(weekdays)
    for context in contexts:
        context = context.split('. ', 1)[0]
        context = re.split(r'\b(?:fiscal )?quarters?\b', context, flags=re.I)[0]
        for match in re.finditer(r'(' + weekday + r')\s+(?:closest|nearest)\s+(?:to\s+)?(' + bs.MONTH_DAY + r')', context, re.I):
            day = pd.Timestamp(match[2]+', 2000')
            rules.add(('nearest', weekdays[match[1].lower()], day.month, day.day))
        for match in re.finditer(r'last\s+(' + weekday + r')\s+(?:of|in)\s+(?:each calendar year|the calendar year|December)', context, re.I):
            rules.add(('last', weekdays[match[1].lower()], 12, 31))
        for match in re.finditer(r'fiscal year ends\s+(?:on\s+)?(' + bs.MONTH_DAY + r')', context, re.I):
            day = pd.Timestamp(match[1]+', 2000')
            rules.add(('fixed', -1, day.month, day.day))
    if len(rules) != 1:
        return None
    mode, weekday, month, day = next(iter(rules))
    prior_calendar = re.search(r'(?:through and including|until)\s+(' + bs.MONTH_DAY + r',?\s+(?:19|20)\d{2})[^.]{0,100}our fiscal year[^.]{0,120}(?:same as|was) (?:the )?calendar year', text, re.I)
    def endpoint(year):
        if prior_calendar and year <= pd.Timestamp(prior_calendar[1]).year:
            return pd.Timestamp(year=year, month=12, day=31)
        anchor = pd.Timestamp(year=year, month=month, day=day)
        shift = (weekday-anchor.weekday()) % 7
        if mode == 'fixed':
            shift = 0
        elif mode == 'last':
            shift = -((anchor.weekday()-weekday) % 7)
        elif shift > 3:
            shift -= 7
        return anchor + pd.Timedelta(days=shift)
    return endpoint


def repair_plaintext_headings(statement, text):
    """Recover explicitly aligned dates omitted by the fixed-width grid parser."""
    body, groups = statement_columns(statement)
    if body is None:
        return
    prefix = re.split(r'\bnet\s+(?:income|loss)\b', text, maxsplit=1, flags=re.I)[0]
    if len(groups) == 1 and inception_range(prefix):
        statement['heading_overrides'] = {groups[0]['value_col']: inception_range(prefix)}
        return
    lines = text.expandtabs(8).splitlines()
    anchors = None
    header = []
    for line in lines:
        split = re.search(r"\.{2,}\s*", line)
        if split and re.search(r"net.*(?:income|loss|earnings)", line[:split.start()], re.I):
            matches = list(re.finditer(r"\$?\s*\(?-?\d[\d,]*(?:\.\d+)?\)?", line[split.end():]))
            if len(matches) == len(groups):
                anchors = [split.end() + m.end() for m in matches]
                break
        header.append(line)
    if anchors is None:
        return
    overrides = {}
    # A centered caption spans several year columns. Nearest-cell assignment
    # loses its first/last dates; use the printed underline bands instead.
    year_rows = []
    for line in header:
        years = list(re.finditer(r'\b(?:19|20)\d{2}\b', line))
        if len(years) == len(groups):
            assignment = [min(range(len(anchors)), key=lambda i: abs(anchors[i] - m.end())) for m in years]
            if len(set(assignment)) == len(groups) and all(abs(anchors[i] - m.end()) <= 12 for i, m in zip(assignment, years)):
                year_rows.append(dict(zip(assignment, [(m.group(), m.end()) for m in years])))
    years = year_rows[-1] if year_rows else {}
    if not years:
        # A "restated" label can move just one year onto the line above.
        column_bands = [list(re.finditer(r'[-_]{3,}', line)) for line in header]
        column_bands = [bands for bands in column_bands if len(bands) == len(groups)]
        column_bands = column_bands[-1] if column_bands else []
        for line in header:
            for match in re.finditer(r'\b(?:19|20)\d{2}\b', line):
                within = [i for i, band in enumerate(column_bands)
                          if band.start()-1 <= (match.start()+match.end())/2 <= band.end()+1]
                i = within[0] if len(within) == 1 else min(range(len(anchors)), key=lambda i: abs(anchors[i]-match.end()))
                local = line[column_bands[i].start():column_bands[i].end()] if len(within) == 1 else line
                residue = re.sub(r'\b(?:19|20)\d{2}\b|restated|unaudited|[\s()_-]', '', local, flags=re.I)
                if residue:
                    continue
                if abs(anchors[i]-match.end()) <= 12:
                    years[i] = (match.group(), match.end())
    raw_day = r'(?:January|Jan\.?|February|Feb\.?|March|Mar\.?|April|Apr\.?|May|June|Jun\.?|July|Jul\.?|August|Aug\.?|September|Sept?\.?|October|Oct\.?|November|Nov\.?|December|Dec\.?)\s+\d{1,2}'
    day_rows = []
    for line in header:
        matches = list(re.finditer(raw_day, line, re.I))
        if len(matches) != len(groups):
            continue
        assignment = [min(range(len(anchors)), key=lambda i: abs(anchors[i]-m.end())) for m in matches]
        if len(set(assignment)) == len(groups) and all(abs(anchors[i]-m.end()) <= 12 for i,m in zip(assignment,matches)):
            day_rows.append(dict(zip(assignment, [pd.to_datetime(m.group()+', 2000').strftime('%B %d') for m in matches])))
    local_days = day_rows[-1] if day_rows else {}
    bands = []
    for index, line in enumerate(header):
        rules = list(re.finditer(r'[-_]{3,}', line))
        if not rules or len(rules) >= len(groups):
            continue
        for rule in rules:
            text_band = ' '.join(line[rule.start():rule.end()] for line in header[max(0, index-5):index])
            bands.append((rule.start()-2, rule.end()+2, text_band))
    # A single common month/day and duration also covers a title listing
    # multiple years ("years ended December 31, 1998, 1999 and 2000").
    common = ' '.join(header)
    if len(set(re.findall(bs.MONTH_DAY, common, re.I))) == 1 or local_days:
        bands.append((0, max(anchors)+1, common))
    duration_pattern = r'(?:\d+\s+(?:months?|weeks?)|years?)\s+ended'
    for left, right, text_band in bands:
        text_band = normalize_duration_words(text_band)
        durations = set(re.findall(duration_pattern, text_band, re.I))
        days = set(re.findall(bs.MONTH_DAY, text_band, re.I))
        if len(durations) != 1 or (len(days) != 1 and not local_days):
            continue
        for i, anchor in enumerate(anchors):
            local = legacy.column_heading(statement, body, groups[i]['value_col'])
            if (i in years and left <= years[i][1] <= right
                    and not re.search(r'predecessor|successor|inception|as adjusted|pro forma|\bold\s|\bfrom\s+' + bs.MONTH_DAY, local, re.I)):
                day = local_days.get(i) or (next(iter(days)) if len(days) == 1 else None)
                if day:
                    overrides[groups[i]['value_col']] = next(iter(durations)) + ' ' + day + ', ' + years[i][0]
    for line in header:
        dates = list(re.finditer(bs.MONTH_DAY + r",?\s+(?:19|20)\d{2}", line, re.I))
        if len(dates) < 2 or re.search(r'\b(?:and|to|through)\b', line, re.I):
            continue
        if any(not re.search(r'\s{2,}', line[a.end():b.start()]) for a,b in zip(dates, dates[1:])):
            continue
        assignment = [min(range(len(anchors)), key=lambda i: abs(anchors[i] - m.end())) for m in dates]
        if len(set(assignment)) != len(dates):
            continue
        if any(abs(anchors[i] - m.end()) > 12 for i, m in zip(assignment, dates)):
            continue
        for i, match in zip(assignment, dates):
            col = groups[i]['value_col']
            overrides[col] = normalize_duration_words(legacy.column_heading(statement, body, col)) + ' ' + match.group()
    # A right-hand interim heading can span several year columns in plaintext.
    for i, line in enumerate(header):
        match = re.search(r"FOR (?:THE )?((?:SIX|THREE|NINE|\d+) MONTHS)", line, re.I)
        if not match:
            continue
        follow = ' '.join(header[i:i+3])
        day = re.search(r"ENDED\s+(" + bs.MONTH_DAY + r")", follow, re.I)
        if not day:
            continue
        for anchor, group in zip(anchors, groups):
            col = group['value_col']
            local = ' '.join(statement['frame'].iloc[:body, col])
            local_years = set(re.findall(r"\b(?:19|20)\d{2}\b", local))
            if anchor >= match.start() and len(local_years) == 1 and not re.search(bs.MONTH_DAY, local, re.I):
                overrides[col] = normalize_duration_words(match[1]) + ' ended ' + day[1] + ', ' + next(iter(local_years))
    # Rebuild complete ranges split across individual column underlines.
    for line in header:
        rules = list(re.finditer(r'[-_]{3,}', line))
        if len(rules) != len(groups):
            continue
        for i, rule in enumerate(rules):
            local = normalize_duration_words(' '.join(part[max(0,rule.start()-1):rule.end()+2] for part in header))
            dates = re.findall(bs.MONTH_DAY + r',?\s+(?:19|20)\d{2}', local, re.I)
            if len(dates) == 2 and re.search(r'\b(?:to|through)\b', local, re.I):
                overrides[groups[i]['value_col']] = local
            elif len(dates) == 1 and len(set(re.findall(duration_pattern, local, re.I))) == 1:
                col = groups[i]['value_col']
                if period(overrides.get(col, legacy.column_heading(statement, body, col))) is None:
                    overrides[col] = local
    for index, line in enumerate(header):
        for marker in re.finditer(r'\b(predecessor|successor)\b', line, re.I):
            center = (marker.start()+marker.end())/2
            spans = [rule for following in header[index+1:index+3]
                     for rule in re.finditer(r'[-_]{3,}', following)
                     if rule.start() <= center <= rule.end()]
            if spans:
                span = spans[0]
                columns = [i for i, anchor in enumerate(anchors)
                           if span.start()-2 <= years.get(i, ('',anchor))[1] <= span.end()+2]
            else:
                closest = min(range(len(anchors)), key=lambda i: abs(anchors[i]-marker.end()))
                columns = [closest] if abs(anchors[closest]-marker.end()) <= 12 else []
            for i in columns:
                col = groups[i]['value_col']
                local = overrides.get(col, legacy.column_heading(statement, body, col))
                overrides[col] = marker[1].lower() + ' ' + local
    for col, heading in overrides.items():
        local = normalize_duration_words(legacy.column_heading(statement, body, col))
        weeks = set(re.findall(r'\b\d+\s+weeks?\b', local, re.I))
        if len(weeks) == 1 and not re.search(r'weeks?', heading, re.I):
            overrides[col] += ' (' + next(iter(weeks)) + ')'
    if len(groups) == 1 and inception_range(' '.join(header)):
        overrides[groups[0]['value_col']] = inception_range(' '.join(header))
    statement['heading_overrides'] = overrides


def extract_file(path):
    """Keep physical columns distinct, including periods sharing an end date."""
    results, audit, sections = {}, [], {}
    policy_units = {}
    statements = list(legacy.find_statements(path))
    soup = BeautifulSoup(path.read_text(encoding='utf-8', errors='replace'), 'html.parser')
    tables = soup.find_all('table')
    if statements and tables and not re.search(bs.MONTH_DAY, statements[0]['caption'], re.I):
        first = tables[statements[0]['table_number']-1]
        prefix = bs.clean(' '.join(str(x) for x in reversed(first.find_all_previous(string=True))))[-1800:]
        if re.search(bs.MONTH_DAY, prefix, re.I):
            statements[0]['caption'] = prefix
    for statement in statements:
        frame = statement['frame']
        if 'origins' in frame.attrs:
            frame.attrs['origins'] = SharedOrigins(frame.attrs['origins'])
    if any(st.get('parser') == 'plaintext' for st in statements):
        pres = soup.find_all('pre')
        for st in statements:
            if st.get('parser') == 'plaintext' and 0 < st['table_number'] <= len(pres):
                text = pres[st['table_number']-1].get_text()
                st['frame'] = plaintext_cashflow_grid(text)
                repair_plaintext_headings(st, text)
    # A single month-end column in a week-based calendar is not evidence of
    # a calendar-year start (e.g. KREM January 31 versus January 30).
    headings = []
    for st in statements:
        body, groups = statement_columns(st)
        if body is not None:
            headings.extend(column_heading(st, body, g['value_col']) for g in groups)
    irregular_annual = any(
        re.search(r'years?[ -]ended', h, re.I)
        and not re.search(r'weeks?|\bfrom\b|\bto\b', h, re.I)
        and legacy.reporting_end(h)
        and not pd.Timestamp(legacy.reporting_end(h)).is_month_end for h in headings)
    reported_ends = {}
    for h in headings:
        if legacy.reporting_end(h) and not re.search(r'basis unresolved|pro forma|as adjusted', h, re.I):
            bases = re.findall(r'\b(predecessor|successor)\b', h.lower())
            basis = bases[0] if len(set(bases)) == 1 else 'unspecified'
            reported_ends.setdefault(basis, set()).add(pd.Timestamp(legacy.reporting_end(h)))
    needs_calendar = any((legacy.reporting_end(h) and period(h) is None
                          or re.fullmatch(r'(?:fiscal year\s+)?(?:19|20)\d{2}', h.strip(), re.I))
                         and not re.search(r'inception|basis unresolved', h, re.I) for h in headings)
    calendar = source_calendar(path) if needs_calendar else None
    for statement in statements:
        frame = statement['frame']
        body, groups = statement_columns(statement)
        if body is None:
            continue
        header = statement['caption'] + ' ' + ' '.join(frame.head(body).values.ravel())
        if re.search(r'parent[ -]company[ -]only', header, re.I):
            audit.append(dict(source=str(path), table=statement['table_number'], status='parent_company_only_excluded'))
            continue
        # Punctuation in an explicit U.S. unit caption does not change its scale.
        scale, units, unit_error = bs.identify_units(re.sub(r'\bU\.S\.', 'US', header, flags=re.I))
        if scale is None and unit_error == 'units_unresolved':
            allow_interim = bool(re.search(r'unaudited', header, re.I) and not re.search(r'years?\s+ended', header, re.I))
            if allow_interim not in policy_units:
                policy_units[allow_interim] = source_units(path, allow_interim)
            scale, units, unit_error = policy_units[allow_interim]
        assumption = 'none; explicit statement or financial-statement policy units'
        if scale is None and unit_error == 'units_unresolved':
            table_text = ' '.join(frame.values.ravel())
            foreign = re.search(r'\b(?:RMB|renminbi|HKD|CAD|AUD|SGD|EUR|GBP|yen|euros|pounds sterling)\b|(?<![A-Za-z])(?:HK|C|A|S)\$', header+' '+table_text, re.I)
            if '$' in table_text and not foreign:
                scale, units, unit_error = .000001, 'assumed unscaled USD', ''
                assumption = 'unscaled USD assumed from dollar presentation without a scale caption; user-authorized'
        label_end = min((min(g['columns']) for g in groups), default=1)
        note_columns = {c for c in range(label_end)
                        if any(re.fullmatch(r'notes?', x, re.I) for x in frame.iloc[:body, c])}
        for group in groups:
            heading = column_heading(statement, body, group['value_col'])
            local_header = bs.clean(' '.join(dict.fromkeys(frame.iloc[:body, group['value_col']])))
            reported_year = re.fullmatch(r'(?:fiscal year\s+)?((?:19|20)\d{2})', local_header, re.I)
            if calendar and reported_year and not re.search(r'inception|\bfrom\s+' + bs.MONTH_DAY, heading, re.I):
                qualifiers = ' '.join(re.findall(r'basis unresolved|predecessor|successor|pro forma|as adjusted', heading, re.I))
                heading = qualifiers + ' year ended ' + calendar(int(reported_year[1])).strftime('%B %d, %Y')
            coverage = period(heading)
            if calendar and reported_year:
                coverage = None
            if (irregular_annual and re.search(r'years?[ -]ended', heading, re.I)
                    and not re.search(r'weeks?|\bfrom\b|\bto\b', heading, re.I)):
                coverage = None
            if (irregular_annual and re.search(r'\b\d+ months? ended', heading, re.I)
                    and not re.search(r'weeks?|\bfrom\b|\bto\b', heading, re.I)):
                coverage = None
            # Consecutive reported annual endpoints establish exact fiscal
            # boundaries even when a 52/53-week year ends before month-end.
            end = legacy.reporting_end(heading)
            if (coverage is None and end
                    and not re.search(r'inception|basis unresolved|pro forma|as adjusted|transition', heading, re.I)
                    and len(set(re.findall(r'\b(predecessor|successor)\b', heading.lower()))) <= 1):
                finish = pd.Timestamp(end)
                duration = re.search(r'\b(\d+) months? ended', heading, re.I)
                months = int(duration[1]) if duration else 12 if re.search(r'years? ended', heading, re.I) else None
                bases = re.findall(r'\b(predecessor|successor)\b', heading.lower())
                basis = bases[0] if len(set(bases)) == 1 else 'unspecified'
                boundaries = reported_ends
                prior = [date for date in boundaries.get(basis, set()) if months and abs((finish-date).days - months*365.25/12) <= 10]
                if calendar and months and not prior:
                    # Use policy only when the printed endpoint agrees with it
                    # for annual columns. Interim dates remain printed dates.
                    boundaries = {calendar(year) for year in range(finish.year-2, finish.year+1)}
                    if months != 12 or finish in boundaries or calendar(finish.year+1) == finish:
                        prior = sorted(set(prior) | {date for date in boundaries if abs((finish-date).days-months*365.25/12) <= 10})
                if len(prior) == 1:
                    coverage = dict(fiscalend=end, period_start=(prior[0]+pd.Timedelta(days=1)).strftime('%Y-%m-%d'),
                                    period_type={12:'annual', 3:'quarter', 6:'six_months'}.get(months, 'other_duration'), accounting_basis=basis)
                elif months is None and calendar and re.search(r'cash.{0,70}beginning of (?:the )?year', ' '.join(frame.values.ravel()), re.I):
                    boundaries = [calendar(year) for year in range(finish.year-2, finish.year+1) if calendar(year) < finish]
                    if boundaries:
                        start = max(boundaries)+pd.Timedelta(days=1)
                        days = (finish-start).days+1
                        if 0 < days <= 380:
                            kind = 'annual' if days >= 350 else 'quarter' if 80 <= days <= 100 else 'six_months' if 170 <= days <= 195 else 'other_duration'
                            coverage = dict(fiscalend=end, period_start=start.strftime('%Y-%m-%d'), period_type=kind, accounting_basis=basis)
            entry = dict(source=str(path), original_source=statement['original_source'],
                         table=statement['table_number'], heading=heading, units=units,
                         cashflow_unit_assumption=assumption)
            if coverage is None or scale is None:
                audit.append({**entry, 'status': unit_error or 'period_unresolved'})
                continue
            if reported_year and coverage['period_type'] == 'annual':
                coverage['fiscalyear'] = reported_year[1]
            key = (coverage['period_start'], coverage['fiscalend'], coverage['period_type'], coverage['accounting_basis'])
            record = results.setdefault(key, {**coverage, **entry, '_values': {}, '_labels': {}, '_restricted_operating': False, '_net_capex': False, '_restricted_capex': False, '_capex_components': {}, '_continuing_cash': set(), '_discontinued_cash': set(), '_discontinued_presentation': False})
            section = sections.get(key, '')
            header_sections = re.findall(r'(operating|investing|investment|financing)\s+activities', header, re.I)
            if header_sections:
                section = header_sections[-1].lower().replace('investment', 'investing')
            previous_label = ''
            restricted_investing = False
            discontinued_section, cash_movement_seen = False, False
            operating_sum, operating_rows, unlabelled_total = 0., 0, None
            for row in frame.to_numpy()[body:]:
                label = bs.normalize_label(' '.join(dict.fromkeys(
                    row[c] for c in range(label_end) if row[c]
                    and c not in note_columns)))
                activity = (re.search(r'(operating|investing|investment|financing) activities', label)
                            or (not re.search(r'(operating|investing|investment|financing) activities', previous_label)
                                and re.search(r'(operating|investing|investment|financing) activities', previous_label + ' ' + label)))
                if activity:
                    next_section = activity[1].replace('investment', 'investing')
                    if next_section == 'investing' and section == 'operating' and unlabelled_total is not None:
                        record['_values'].setdefault('opcashflow', set()).add(unlabelled_total)
                        record['_labels'].setdefault('opcashflow', set()).add('unlabelled operating total reconciled to components')
                    section = next_section
                    if section == 'investing':
                        restricted_investing = bool(re.search(r'continuing operations', label))
                previous_label = label
                label = re.sub(r'^cash flows? from (?:operating|investing|investment|financing) activities\s*[—–:-]+\s*', '', label)
                # Removing unpaid accruals establishes cash spending; it does
                # not net asset-sale proceeds against purchases.
                label = re.sub(r',? net of (?:related payables|changes in (?:related )?(?:accounts|capital) payable)$', '', label)
                raw = ''.join(row[c] for c in group['columns'])
                number = bs.parse_number(raw)
                if (re.match(r'^(?:net )?(?:increase|decrease|change)(?: \([^)]*\))? (?:in )?cash\b', label)
                        or re.match(r'^cash(?: and cash equivalents)?.*(?:end of|ending)', label)):
                    cash_movement_seen = True
                    discontinued_section = False
                if (not cash_movement_seen and number is None
                        and re.match(r'^(?:net )?cash(?: flows?)?.*discontinued operations', label)):
                    discontinued_section = True
                    record['_discontinued_presentation'] = True
                if number is not None and (discontinued_section or 'discontinued operations' in label):
                    if re.fullmatch(r'operating cash flows', label) or re.search(r'net cash.*operating activities', label):
                        record['_discontinued_cash'].add(number*scale)
                        record['_labels'].setdefault('discontinued_operating_cash', set()).add(label)
                        continue
                if section == 'operating' and number is not None:
                    if not label and operating_rows >= 2 and abs(number*scale-operating_sum) <= scale*.5*(operating_rows+1):
                        unlabelled_total = number*scale
                    else:
                        operating_sum += number*scale
                        operating_rows += 1
                field = None
                capex_component = False
                if (section == 'investing' and re.match(r'^\(?(?:net )?(?:purchases?|additions|acquisitions?|payments)\b', label)
                        and re.search(r'property|premises|equipment|fixed assets', label)
                        and re.search(r'\bnet\b', label)):
                    record['_net_capex'] = True
                    record['_labels'].setdefault('net_capex_only', set()).add(label)
                    continue
                if (section in ['', 'operating']
                        and re.search(r'\bnet cash\b|^cash\b', label)
                        and (re.search(r'provided|used', label)
                             or re.fullmatch(r'(?:net )?cash(?: flows?)? from operating activities', label))
                        and re.search(r'operating activities|operations', label)
                        and not re.search(r'adjustments|reconcile|discontinued|financing|investing', label)):
                    if re.search(r'continuing (?:operations|operating activities)', label):
                        record['_restricted_operating'] = True
                        if number is not None:
                            record['_continuing_cash'].add(number*scale)
                        continue
                    field = 'opcashflow'
                elif section == 'investing' and CAPEX_COMPONENTS.fullmatch(label):
                    field, capex_component = 'capex', True
                elif section == 'investing' and (re.fullmatch(legacy.LABELS['capex'], label)
                        or re.fullmatch(r'(?:purchases?|acquisitions?|additions|payments) (?:of|to|for) (?:fixed assets|premises and equipment|equipment(?: and leasehold improvements)?|buildings, machinery and equipment|computers and equipment)', label)
                        or re.fullmatch(r'purchases? of property(?:,? plant)? and equipment in operations', label)
                        or re.fullmatch(r'additions to property', label)
                        or re.fullmatch(r'property(?:,? plant)?(?:,? and| and) equipment expenditures', label)
                        or re.fullmatch(r'capital expenditures for property(?:,? plant)?(?:,? and| and) equipment', label)
                        or re.fullmatch(r'purchases? of property, furniture and equipment', label)
                        or re.fullmatch(r'expenditures for (?:property,? )?plant and equipment', label)
                        or re.fullmatch(r'expenditures for property and equipment', label)
                        or re.fullmatch(r'purchases? of capital assets', label)
                        or re.fullmatch(r'additions to furniture, fixtures and equipment', label)
                        or re.fullmatch(r'acquisitions? of property, equipment and leasehold improvements', label)
                        or re.fullmatch(r'purchases? of furniture, equipment,? and leasehold improvements', label)
                        or re.fullmatch(r'plant construction and other property additions', label)
                        or re.fullmatch(r'additions to leasehold improvements and equipment', label)
                        or re.fullmatch(r'capital expenditures, net of allowance for funds used during construction', label)
                        or re.fullmatch(r'cash paid for property(?:,? plant)?(?:,? and| and) equipment', label)
                        or re.fullmatch(r'cash disbursed for purchases of property(?:,? plant)?(?:,? and| and) equipment', label)
                        or re.fullmatch(r'purchases? of property(?:,? plant)? and equipment, including software licenses', label)
                        or re.fullmatch(r'purchases? of property, equipment,? and (?:software|information systems)', label)
                        or re.fullmatch(r'investment in capitalized software, leasehold improvements and edp equipment', label)):
                    field = 'capex'
                if field is None:
                    continue
                if number is None:
                    continue
                if field == 'capex' and restricted_investing:
                    record['_restricted_capex'] = True
                    continue
                amount = abs(number * scale) if field == 'capex' else number * scale
                if capex_component:
                    record['_capex_components'].setdefault(label, set()).add(amount)
                else:
                    record['_values'].setdefault(field, set()).add(amount)
                record['_labels'].setdefault(field, set()).add(label)
            sections[key] = section
    accepted = []
    for record in results.values():
        restricted = record.pop('_restricted_operating')
        net_capex = record.pop('_net_capex')
        restricted_capex = record.pop('_restricted_capex')
        values = record.pop('_values')
        continuing_cash = record.pop('_continuing_cash')
        discontinued_cash = record.pop('_discontinued_cash')
        discontinued_presentation = record.pop('_discontinued_presentation')
        components = record.pop('_capex_components')
        if 'capex' not in values and components:
            if all(len(amounts) == 1 for amounts in components.values()):
                values['capex'] = {sum(next(iter(amounts)) for amounts in components.values())}
            else:
                audit.append({**record, 'status': 'conflicting_capex_components'})
                continue
        labels = record.pop('_labels')
        if discontinued_presentation and len(discontinued_cash) == 1:
            subtotal = continuing_cash if 'opcashflow' not in values else values['opcashflow'] if not continuing_cash else set()
            if len(subtotal) == 1:
                values['opcashflow'] = {next(iter(subtotal))+next(iter(discontinued_cash))}
                labels.setdefault('opcashflow', set()).add('sum of separately reported continuing and discontinued operating cash flows')
                # The disclosed fixed-asset line covers continuing activities;
                # a discontinued investing total cannot establish gross capex.
                values.pop('capex', None)
                restricted_capex = True
        record['labels'] = repr({k: sorted(v) for k, v in labels.items()})
        if restricted and 'opcashflow' not in values:
            audit.append({**record, 'status': 'operating_scope_unresolved'})
            continue
        if any(len(v) != 1 for v in values.values()):
            audit.append({**record, 'status': 'conflicting_values'})
            continue
        record.update({k: next(iter(v)) for k, v in values.items()})
        if not values:
            audit.append({**record, 'status': 'missing_operating_cash_or_capex'})
            continue
        if not all(k in record for k in ['opcashflow', 'capex']):
            status = ('capex_scope_unresolved' if restricted_capex and 'capex' not in record else
                      'capex_net_only' if net_capex and 'capex' not in record else 'partial_values_missing_operating_cash_or_capex')
            audit.append({**record, 'status': status})
        else:
            record['freecashflow'] = record['opcashflow'] - record['capex']
        accepted.append(record)
    if not accepted and not audit:
        audit.append({'source': str(path), 'status': 'no_parseable_cashflow_table'})
    return accepted, audit


def normalize_cik(value):
    return str(int(float(value))) if pd.notna(value) and str(value).strip() else ''


def cashflow_paths(firm):
    """Prefer the firm's exact ticker when a CIK has multiple saved aliases."""
    cik = int(normalize_cik(firm.cik))
    paths = sorted(FILINGS.glob(f'*_{cik:010d}/consolidated_cash_flow.html'))
    exact = [path for path in paths if path.parent.name == f'{firm.ticker}_{cik:010d}']
    return exact if exact else paths


def merge_record(firms, firm, record):
    """Attach flows only to identical duration rows or a clean balance snapshot."""
    firms = firms.astype(object)
    if 'accounting_basis' not in firms:
        firms['accounting_basis'] = None
    basis = record.get('accounting_basis', 'unspecified')
    same_basis = firms.accounting_basis.eq(basis)
    if basis == 'unspecified':
        same_basis |= firms.accounting_basis.isna()
    ends = pd.to_datetime(firms.fiscalend, format='mixed', errors='coerce')
    starts = pd.to_datetime(firms.period_start, format='mixed', errors='coerce')
    same = (firms.cik.map(normalize_cik).eq(normalize_cik(firm.cik))
            & firms.offerdate.eq(firm.offerdate) & ends.eq(pd.Timestamp(record['fiscalend'])))
    exact = same & same_basis & starts.eq(pd.Timestamp(record['period_start'])) & firms.period_type.eq(record['period_type'])
    # Never give legacy income/flow data a duration inferred solely from the end date.
    clean_snapshot = same & same_basis & firms.period_type.eq('snapshot_only') & firms[
        ['revenue', 'opincome', 'netincome', *FIELDS]].isna().all(axis=1)
    target = exact if exact.any() else clean_snapshot
    if target.sum() > 1:
        return firms, 'duplicate_matching_rows'
    if not target.any():
        row = firm.copy()
        # A new accounting period has no verified CRSP return yet.
        if 'annualreturn' in row:
            row['annualreturn'] = None
        for field in ['revenue', 'opincome', 'netincome', 'totassets', 'totliabilities',
                      'equity', 'opmargin', *FIELDS]:
            row[field] = None
        # Stocks may be shared across durations with the same end, if unambiguous.
        for field in bs.FIELDS:
            amounts = pd.to_numeric(firms.loc[same & same_basis, field], errors='coerce').dropna().unique()
            if len(amounts) == 1:
                row[field] = str(amounts[0])
        firms = pd.concat([firms, pd.DataFrame([row])], ignore_index=True)
        target = firms.index == len(firms) - 1
    for field in [*FIELDS, 'fiscalend', 'period_start', 'period_type']:
        firms.loc[target, field] = str(record[field]) if field in record else None
    firms.loc[target, 'accounting_basis'] = basis
    firms.loc[target, UNIT_ASSUMPTION] = record.get(UNIT_ASSUMPTION, 'none; explicit statement units')
    firms.loc[target, 'fiscalyear'] = record.get('fiscalyear', record['fiscalend'][:4]) if record['period_type'] == 'annual' else None
    year = record.get('fiscalyear', record['fiscalend'][:4]) if record['period_type'] == 'annual' else record['fiscalend'][:4]
    firms.loc[target, 'yrsinceipo'] = str(int(year) - int(float(firm.offeryear)))
    return firms, 'matched_or_created'


def source_filing_date(statement_path, source_name):
    """Read 03's provenance metadata; fall back to the original cover page."""
    soup = BeautifulSoup(statement_path.read_text(encoding='utf-8', errors='replace'), 'html.parser')
    dates = {tag.get('content', '') for tag in soup.find_all('meta', attrs={'name': 'source-filing-date'})}
    if len(dates) > 1:
        raise ValueError('Conflicting source-filing-date metadata')
    if dates:
        date = pd.to_datetime(next(iter(dates)), format='%Y-%m-%d', errors='coerce')
        if pd.notna(date):
            return date
    source = statement_path.parent / source_name
    return saver.filing_date(source) if source.is_file() else pd.NaT


def merge_records(firms, firm, records):
    """Refresh one eligible firm's flows atomically; retain other financial data."""
    if not records:
        return firms, []
    staged = firms.copy().astype(object)
    mask = (staged.cik.map(normalize_cik).eq(normalize_cik(firm.cik))
            & staged.offerdate.eq(firm.offerdate))
    staged.loc[mask, FIELDS] = None
    if UNIT_ASSUMPTION in staged:
        staged.loc[mask, UNIT_ASSUMPTION] = None
    statuses = []
    for record in records:
        staged, status = merge_record(staged, firm, record)
        statuses.append(status)
    if any(status != 'matched_or_created' for status in statuses):
        return firms, ['firm_merge_aborted_due_to_duplicate_rows'] * len(records)
    return staged, statuses


def select_firms(firms, sample_size=None, offset=0, ticker=None):
    """Full CSV by default; only explicitly requested samples require saved HTML."""
    selected = firms.drop_duplicates(['cik', 'offerdate', 'firmname'])
    if ticker:
        selected = selected[selected.ticker.eq(ticker)]
    if sample_size is None:
        if offset:
            raise ValueError('--sample-offset requires --sample-size')
        return selected
    candidates = []
    for _, firm in selected.iterrows():
        try:
            cik = int(normalize_cik(firm.cik))
        except (ValueError, OverflowError):
            continue
        if list(FILINGS.glob(f'*_{cik:010d}/consolidated_cash_flow.html')):
            candidates.append(firm)
    candidates.sort(key=lambda row: (int(normalize_cik(row.cik)), row.offerdate))
    random.Random(42).shuffle(candidates)
    if sample_size < 1 or offset < 0 or offset + sample_size > len(candidates):
        raise ValueError(f'Invalid sample range; {len(candidates)} eligible firms')
    return pd.DataFrame(candidates[offset:offset + sample_size])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--sample-size', type=int)
    selection.add_argument('--all', dest='all_firms', action='store_true', help='Process every firm in the CSV (the default)')
    parser.add_argument('--sample-offset', type=int, default=0)
    selection.add_argument('--ticker', help='Process one ticker')
    parser.add_argument('--write', action='store_true', help='Save extracted values (the default)')
    parser.add_argument('--allow-later-sources', action='store_true',
                        help='Allow pre-IPO periods reported in confirmed post-IPO filings')
    parser.add_argument('--allow-undated-sources', action='store_true')
    parser.add_argument('--dry-run', action='store_true', help='Inspect results without updating the CSV')
    parser.add_argument('--audit', type=Path, help='Optionally save diagnostics to this CSV; default is console only')
    args = parser.parse_args()
    if args.write and args.dry_run:
        parser.error('--write and --dry-run are mutually exclusive')
    if args.sample_offset and args.sample_size is None:
        parser.error('--sample-offset requires --sample-size')
    input_signature = (CSV.stat().st_mtime_ns, CSV.stat().st_size)
    firms = pd.read_csv(CSV, dtype=str)
    try:
        selected = select_firms(firms, args.sample_size, args.sample_offset, args.ticker)
    except ValueError as error:
        parser.error(str(error))
    audit = []
    count = 0
    batches = []
    for index, (_, firm) in enumerate(selected.iterrows(), 1):
        print(f'[{index}/{len(selected)}] {firm.ticker}: extracting cash flow values', flush=True)
        try:
            cik = int(normalize_cik(firm.cik))
        except (ValueError, OverflowError):
            audit.append(dict(ticker=firm.ticker, status='missing_or_invalid_cik'))
            continue
        if pd.isna(pd.to_datetime(firm.offerdate, errors='coerce')):
            audit.append(dict(ticker=firm.ticker, status='missing_or_invalid_ipo_date'))
            continue
        paths = cashflow_paths(firm)
        if len(paths) != 1:
            audit.append(dict(ticker=firm.ticker, status='missing_or_multiple_statement_files'))
            continue
        try:
            records, rejected = extract_file(paths[0])
            source_name = records[0]['original_source'] if records else ''
            filed = source_filing_date(paths[0], source_name)
        except (OSError, ValueError) as error:
            print(f'  {firm.ticker}: extraction failed: {error}', flush=True)
            audit.append(dict(ticker=firm.ticker, status='extraction_failed', reason=str(error)))
            continue
        audit.extend(dict(ticker=firm.ticker, **r) for r in rejected)
        warning = 'undated_source' if pd.isna(filed) else 'source_after_ipo' if filed > pd.to_datetime(firm.offerdate) else ''
        eligible = [record for record in records if pd.Timestamp(record['fiscalend']) <= pd.to_datetime(firm.offerdate)
                    and (warning != 'source_after_ipo' or args.allow_later_sources)
                    and (warning != 'undated_source' or args.allow_undated_sources)]
        firms, statuses = merge_records(firms, firm, eligible)
        if eligible and all(status == 'matched_or_created' for status in statuses):
            batches.append((firm, eligible))
        statuses = iter(statuses)
        for record in records:
            if pd.Timestamp(record['fiscalend']) > pd.to_datetime(firm.offerdate):
                status = 'period_after_ipo'
            elif warning == 'source_after_ipo' and not args.allow_later_sources:
                status = 'source_after_ipo_excluded'
            elif warning == 'undated_source' and not args.allow_undated_sources:
                status = 'undated_source_excluded'
            else:
                status = next(statuses)
                count += status == 'matched_or_created'
            audit.append(dict(ticker=firm.ticker, status=status, filing_date=filed, source_warning=warning, **record))
            print(f"{firm.ticker} {record['period_start']} to {record['fiscalend']} {record['period_type']} ({record.get('accounting_basis', 'unspecified')}): CFO={record.get('opcashflow', float('nan')):g}, capex={record.get('capex', float('nan')):g}, FCF={record.get('freecashflow', float('nan')):g}; {status}; {warning}", flush=True)
    if args.audit:
        pd.DataFrame(audit).to_csv(args.audit, index=False)
    for item in audit:
        if item['status'] not in ['matched_or_created', 'period_after_ipo', 'source_after_ipo_excluded', 'undated_source_excluded']:
            print(f"  {item['ticker']}: {item['status']}; {item.get('heading', '')}")
    if not args.dry_run and count:
        signature = (CSV.stat().st_mtime_ns, CSV.stat().st_size)
        if signature != input_signature:
            print('CSV changed during extraction; applying results to the latest rows.', flush=True)
            firms = pd.read_csv(CSV, dtype=str)
            count = 0
            for firm, records in batches:
                firms, statuses = merge_records(firms, firm, records)
                count += sum(status == 'matched_or_created' for status in statuses)
                if any(status != 'matched_or_created' for status in statuses):
                    print(f'{firm.ticker}: concurrent update produced duplicate rows; cash flows not replaced', flush=True)
            if (CSV.stat().st_mtime_ns, CSV.stat().st_size) != signature:
                raise RuntimeError('CSV changed again while merging; no results saved. Rerun after other writers finish.')
        expected_bytes = CSV.read_bytes()
        if (CSV.stat().st_mtime_ns, CSV.stat().st_size) != signature:
            raise RuntimeError('CSV changed while preparing output; no results saved. Rerun after other writers finish.')
        save_financials(CSV, firms.to_csv(index=False), expected_bytes=expected_bytes)
    print(f'{count} cash flow periods; {"dry run; CSV unchanged" if args.dry_run else "saved" if count else "no values saved; CSV unchanged"}.' + (f' Audit: {args.audit}' if args.audit else ''))


if __name__ == '__main__':
    main()
