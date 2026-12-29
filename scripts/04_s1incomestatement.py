"""Extract historical income statement amounts in USD millions.

Reads saved statements and recovers missing primary-statement context from local pre-IPO S-1s.
Defaults to updating firmlist50.csv, with a backup and item-level audit.
Use --sample-size 10 --dry-run for the deterministic initial pilot.
Unsupported values remain missing; zero requires a report or reconciled identity.
"""
from pathlib import Path
import sys

# Resolve the shared writer when imported by filename or run from another directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from firmfinancials_io import save_financials
import argparse
import json
import random
import shutil
from datetime import datetime
import re
from html import unescape
from bs4 import BeautifulSoup
import pandas as pd

# Reuse the physical-column, fixed-width and provenance readers used by cash flows.
import importlib.util
HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('income_flow_helpers', HERE / '04_s1cashflow.py')
flow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flow)
bs, legacy = flow.bs, flow.legacy
CSV, FILINGS = flow.CSV, flow.FILINGS
FIELDS = ['revenue', 'opincome', 'netincome']
STATEMENT = 'consolidated_income_statement.html'
AUDIT = CSV.with_name('income_statement_audit.csv')
PATTERNS = {
    'revenue': r'(?:total )?(?:net |operating )?(?:revenues?|sales)(?:,? net)?|net patient service revenue|contract revenue|collaboration revenue|(?:license|licensing) (?:income|revenue)|(?:total )?net revenues?|(?:total )?net sales and operating revenues',
    'opincome': r'operating (?:income|loss)(?: \((?:income|loss)\))? from continuing operations|\((?:income|loss)\) (?:income|loss) from operations|(?:total |net )?operating (?:\((?:income|loss)\) )?(?:income|loss|profit|earnings)(?: \((?:income|loss)\))?|(?:income|loss|profit|earnings)(?: \((?:income|loss)\))? (?:from|on) operations|(?:income|loss) from operating activities',
    'netincome': r'net (?:income|loss|earnings)(?: \((?:income|loss)\))? for the period|total operating expenses and net loss|net (?:\((?:income|loss)\) (?:income|loss)|(?:income|loss|earnings)(?: \((?:income|loss)\))?|\((?:income|loss)\))(?: and comprehensive (?:income|loss)(?: \((?:income|loss)\))?)?(?: before (?:noncontrolling|non-controlling|minority) interests?)?',
}


class ReadOnlyOrigins(dict):
    """Pandas copies grid metadata per slice; these cell origins never change."""
    def __deepcopy__(self, memo):
        return self


def efficient_grid(frame):
    if 'origins' in frame.attrs:
        frame.attrs['origins']=ReadOnlyOrigins(frame.attrs['origins'])
    return frame


def income_label(value):
    text=bs.normalize_label(value)
    previous=None
    while previous != text:
        previous=text
        text=re.sub(r'\s*(?:\((?:note\s*)?\d+(?:\s*[,;]\s*\d+)*\)|\[\d+\]|[*†‡]+)\s*$','',text,flags=re.I).strip(' ,;:—–-')
    text=re.sub(r'\)\s*/\s*(?=income|loss)',') ',text)
    text=re.sub(r'(?<=[a-z])\((?=(?:income|loss)\))',' (',text)
    return re.sub(r'\)(?=[a-z])',') ',text)


def operand_tag(label):
    label=re.sub(r',? including .*?(?:related parties|affiliates)$','',label)
    patterns={
        'gross':r'gross \(loss\) profit|gross (?:profit|loss|margin)(?: \((?:profit|loss)\))?',
        'cost':r'(?:total )?cost(?:s)? of (?:revenues?|sales|goods sold|products sold)',
        'op_total':r'total operating expenses and net loss|total (?:operating (?:costs and )?expenses|(?:operating )?costs and expenses)|operating expenses',
        'pretax':r'(?:net )?(?:income|loss|earnings)(?: \((?:income|loss)\))? before (?:provision for |benefit from |provision \(benefit\) for )?income taxes',
        'tax':r'income tax provision|(?:provision(?: \(benefit\))? for |benefit(?: \(provision\))? (?:from|for) |\(provision for\) benefit from )?income tax(?:es)?(?: (?:expense|benefit)(?:\s*\((?:expense|benefit)\))?)?|income tax \(expense\) benefit',
        'continuing_net':r'(?:income|loss)(?: \((?:income|loss)\))? from continuing operations',
        'discontinued_net':r'(?:income|loss)(?: \((?:income|loss)\))? from discontinued operations',
        'fair_value_effect':r'decrease \(increase\) in fair value of preferred stock conversion feature',
        'operating_component':r'marketing expenses?|accounting fees|bank charges?|amortization of (?:intangible assets|intangibles)|impairment of (?:goodwill|intangible assets)|research and development(?: expenses| costs)?|warehouse and delivery(?: expenses| costs)?|selling(?: expenses| costs)?|other operating \(income\) expenses?(?:,? net)?',
        'preferred_adjustment':r'preferred stock (?:deemed dividends|accretion)|(?:deemed )?dividends (?:on|to).*preferred.*|accretion (?:of|to).*preferred.*',
        'operating_cost':r'formation costs? and operating expenses|formation and operating (?:costs|expenses)|(?:formation|organizational|organization) (?:costs|expenses)',
        'sga':r'other general and administrative(?: expenses| costs)?|selling,? general and administrative(?: expenses| costs)?|general and administrative(?: expenses| costs)?',
        'interest_income':r'interest (?:and other )?income(?: \(expense\))?(?:,? net)?',
        'interest_expense':r'interest (?:and financing )?(?:expense|costs?)(?:,? net)?',
        'other_net':r'(?:other|non-operating|nonoperating) (?:income|expense)(?: \((?:income|expense)\))?(?:,? net)?',
        'other_total':r'total other (?:income|expense)(?: \((?:income|expense)\))?(?:,? net)?',
    }
    return next((tag for tag,pattern in patterns.items() if re.fullmatch(pattern,label)),None)


def derive_record(record,rows,field_audits):
    """Use explicit accounting identities; never replace conflicting reports."""
    import math
    facts={}
    for row in rows:
        if row.get('tag'):
            facts.setdefault(row['tag'],[]).append(row)
    def fact(tag):
        candidates=facts.get(tag,[])
        amounts={r['amount'] for r in candidates}
        return candidates[0] if len(amounts)==1 else None
    def close(left,right,inputs):
        tolerance=sum(r['quantum'] for r in inputs)/2+1e-9
        return math.isclose(left,right,abs_tol=tolerance,rel_tol=0)
    def put(field,amount,formula,inputs,checks):
        if field in record or field_audits[field]['status']!='row_unmatched':
            return
        record[field]=float(amount)
        record[field+'_method']='derived_reconciled'
        detail=dict(formula=formula,inputs=inputs,checks=checks)
        record.setdefault('derivations',{})[field]=detail
        field_audits[field].update(status='derived_reconciled',matches=json.dumps(detail))
    def signed_effect(r):
        if r['tag']=='tax':
            return r['amount'] if re.search(r'benefit\s*\(expense\)|\(expense\) benefit|^\(provision',r['label']) or ('benefit' in r['label'] and not re.search(r'expense|provision',r['label'])) else -r['amount']
        return -abs(r['amount']) if r['tag']=='interest_expense' or (r['tag']=='other_net' and 'expense' in r['label'] and 'income' not in r['label']) else r['amount']
    def bridge_effect(bridge):
        # Some HTML grids carry a blank printed subtotal under the prior label.
        # Recognize it only when all preceding nonoperating items sum to it.
        items=[r for r in bridge if r.get('tag') not in {'tax','continuing_net'}]
        if len(items)>1 and items[-1]['tag'] in {'other_net','other_total'} and close(sum(signed_effect(r) for r in items[:-1]),items[-1]['amount'],items):
            items=items[-1:]
        elif any(r.get('tag')=='other_total' for r in items):
            items=[r for r in items if r.get('tag')=='other_total']
        return sum(signed_effect(r) for r in items)+sum(signed_effect(r) for r in bridge if r.get('tag')=='tax')
    total=fact('op_total')
    if total and total['amount']<0:
        total={**total,'amount':abs(total['amount']),'normalization':'expense magnitude; printed subtotal is negative'}
    op_candidates=[r for r in rows if r.get('op_component')]
    # One physical row can repeat across continuation tables; discard exact
    # duplicate evidence, never distinct values from the same period.
    unique={(r['table'],r['row'],r['amount']):r for r in op_candidates}
    components=list(unique.values())
    if total and not components and record.get('complete_primary_statement') and 'revenue' not in record and not fact('gross') and not fact('cost'):
        preceding=[r for r in rows if r['table']==total['table'] and r['row']<total['row']]
        if preceding and all(r.get('tag') in {'sga','operating_cost','operating_component'} for r in preceding):
            components=preceding
    if not total and record.get('complete_primary_statement') and 'revenue' not in record and not fact('gross') and not fact('cost'):
        ni_rows=[r for r in rows if re.fullmatch(PATTERNS['netincome'],r['label'])]
        if ni_rows:
            ni=ni_rows[0]
            preceding=[r for r in rows if r['table']==ni['table'] and r['row']<ni['row']]
            expenses=[r for r in preceding if r.get('op_component') or r.get('tag') in {'sga','operating_cost','operating_component'}]
            known=all(r in expenses or r.get('tag') in {'interest_income','interest_expense','other_net','other_total','tax'} for r in preceding)
            if expenses and known:
                # Some formation statements present every expense as a signed
                # deduction. Normalize that presentation consistently.
                negative=all(r['amount']<=0 for r in expenses)
                components=[{**r,'amount':-r['amount'] if negative else r['amount']} for r in expenses]
                total=dict(label='derived sum of all explicitly listed operating expenses',raw_value='',amount=sum(r['amount'] for r in components),row=max(r['row'] for r in expenses),table=ni['table'],tag='op_total',quantum=0,synthetic=True)
    total_check='complete explicitly listed operating expenses sum to derived total' if total and total.get('synthetic') else 'expense components sum to printed total'
    verified_total=bool(total and components and not any(re.search(r'interest|income tax',r['label']) for r in components)
                        and close(sum(r['amount'] for r in components),total['amount'],components+[total]))
    # Expense-only primary statements sometimes omit both revenue and the
    # operating-loss subtotal. Require the complete expense and net-income
    # bridges to reconcile before establishing zero revenue.
    if verified_total and total['label']=='total operating expenses and net loss' and 'netincome' in record:
        if close(-total['amount'],record['netincome'],[total]):
            put('opincome',-total['amount'],'combined printed total operating expenses and net loss',[*components,total],['expense components reconcile to combined printed net-loss subtotal'])
    if verified_total and 'revenue' not in record and 'opincome' not in record and 'netincome' in record:
        ni_rows=[r for r in rows if re.fullmatch(PATTERNS['netincome'],r['label'])]
        if ni_rows:
            ni=ni_rows[0]
            scoped=[r for r in rows if r['table']==total['table'] and r['row']<=ni['row'] and not re.fullmatch(PATTERNS['netincome'],r['label'])]
            bridge=[r for r in scoped if r['row']>total['row']]
            classified=all(r.get('op_component') or r.get('tag') in {'op_total','sga','operating_cost','operating_component'} or r.get('tag') in {'interest_income','interest_expense','other_net','other_total','tax','fair_value_effect','continuing_net','discontinued_net'} for r in scoped)
            if classified and not fact('gross') and not fact('cost'):
                effect=bridge_effect(bridge)
                continuing=[r for r in bridge if r.get('tag')=='continuing_net']
                before_discontinued=-total['amount']+bridge_effect([r for r in bridge if r.get('tag')!='discontinued_net'])
                if all(close(before_discontinued,r['amount'],[total,*bridge]) for r in continuing) and close(-total['amount']+effect,record['netincome'],[total,ni,*bridge]):
                    put('opincome',-total['amount'],'negative reconciled operating expenses in expense-only statement',[*components,total,*bridge,ni],['all monetary rows classified',total_check,'operating loss plus nonoperating items reconciles to printed net income'])
    if verified_total and 'opincome' in record and 'revenue' not in record and not fact('cost') and not fact('gross'):
        value=record['opincome']+total['amount']
        if abs(value)<=1e-9:
            put('revenue',0,'established operating income + reconciled total operating expenses',components+[total,dict(label='established operating income',amount=record['opincome'],method=record.get('opincome_method','reported'))],[total_check,'derived operating revenue equals zero'])
    if verified_total and 'opincome' not in record:
        gross=fact('gross')
        if gross:
            put('opincome',gross['amount']-total['amount'],'reported gross profit - reconciled total operating expenses',[gross,total,*components],[total_check])
        elif 'revenue' in record and not fact('cost'):
            put('opincome',record['revenue']-total['amount'],'reported revenue - reconciled total operating expenses',[total,*components],['all reported operating cost components reconcile to total'])
    pretax,tax=fact('pretax'),fact('tax')
    if pretax and tax and not any(re.search(r'discontinued|extraordinary|cumulative effect',r['label']) for r in rows):
        label=tax['label']
        if re.search(r'benefit\s*\(expense\)|\(expense\) benefit|^\(provision',label) or ('benefit' in label and not re.search(r'expense|provision',label)):
            effect=tax['amount']
        else:
            effect=-tax['amount']
        put('netincome',pretax['amount']+effect,'reported pretax income + signed reported income-tax effect',[pretax,tax],['no discontinued, extraordinary or cumulative-effect adjustment rows'])
    # Every operating expense must be classified, and both the pretax and
    # net-income bridges must tie. This also covers a sole SG&A line.
    gross=fact('gross')
    if gross and 'opincome' not in record and 'netincome' in record:
        ni_rows=[r for r in rows if re.fullmatch(PATTERNS['netincome'],r['label']) and abs((-abs(r['amount']) if 'loss' in r['label'] and 'income' not in r['label'] else r['amount'])-record['netincome'])<1e-9]
        if ni_rows and gross['table']==ni_rows[0]['table']:
            ni=ni_rows[0]
            bridge=[r for r in rows if r['table']==gross['table'] and gross['row']<r['row']<ni['row']]
            expense_tags={'sga','operating_cost','operating_component'}
            allowed=expense_tags|{'interest_income','interest_expense','other_net','other_total','pretax','tax'}
            expenses=[r for r in bridge if r.get('tag') in expense_tags]
            if expenses and all(r.get('tag') in allowed for r in bridge):
                nonop=[r for r in bridge if r.get('tag') in {'interest_income','interest_expense','other_net','other_total'}]
                taxes=[r for r in bridge if r.get('tag')=='tax']
                value=gross['amount']-sum(r['amount'] for r in expenses)
                pretax_value=value+bridge_effect(nonop)
                printed_pretax=[r for r in bridge if r.get('tag')=='pretax']
                ties_pretax=all(close(pretax_value,r['amount'],[gross,*bridge]) for r in printed_pretax)
                ties_printed_net=all(close(r['amount']+bridge_effect(taxes),record['netincome'],[r,ni,*taxes]) for r in printed_pretax)
                if ties_pretax and ties_printed_net and close(pretax_value+bridge_effect(taxes),record['netincome'],[gross,ni,*bridge]):
                    put('opincome',value,'reported gross profit - all explicitly listed operating expenses',[gross,*bridge,ni],['all intervening monetary rows classified','operating income plus nonoperating items reconciles to any printed pretax subtotal','pretax income and tax reconcile to printed net income'])
    if 'opincome' in record and 'netincome' not in record:
        comprehensive=[r for r in rows if re.fullmatch(r'net comprehensive (?:income|loss)(?: \((?:income|loss)\))?',r['label'])]
        operating=[r for r in rows if re.fullmatch(PATTERNS['opincome'],r['label'])]
        if len(comprehensive)==1 and len(operating)==1 and comprehensive[0]['table']==operating[0]['table']:
            last,first=comprehensive[0],operating[0]
            bridge=[r for r in rows if r['table']==first['table'] and first['row']<r['row']<last['row']]
            allowed={'interest_income','interest_expense','other_net','other_total','tax','pretax'}
            if bridge and all(r.get('tag') in allowed for r in bridge):
                effects=[r for r in bridge if r.get('tag')!='pretax']
                value=record['opincome']+bridge_effect(effects)
                printed=-abs(last['amount']) if 'loss' in last['label'] and 'income' not in last['label'] else last['amount']
                if close(value,printed,[first,*bridge,last]):
                    put('netincome',value,'reported operating income + fully classified nonoperating and tax effects',[first,*bridge,last],['entire bridge reconciles to printed net comprehensive amount','no unclassified other-comprehensive-income adjustment in the bridge'])
    # Reconstruct consolidated net income from a reported operating subtotal
    # only when the nonoperating bridge and explicit preferred adjustments tie
    # independently to printed common-shareholder income.
    if 'opincome' in record and 'netincome' not in record:
        common=[r for r in rows if re.search(r'net.*(?:income|loss|earnings).*(?:attributable|available|allocable) to.*common',r['label'])]
        operating=[r for r in rows if re.fullmatch(PATTERNS['opincome'],r['label'])]
        if len(common)==1 and len(operating)==1 and common[0]['table']==operating[0]['table']:
            last,first=common[0],operating[0]
            bridge=[r for r in rows if r['table']==first['table'] and first['row']<r['row']<last['row']]
            allowed={'interest_income','interest_expense','other_net','other_total','pretax','tax','preferred_adjustment'}
            preferred=[r for r in bridge if r.get('tag')=='preferred_adjustment']
            if preferred and all(r.get('tag') in allowed for r in bridge):
                nonop=[r for r in bridge if r.get('tag') in {'interest_income','interest_expense','other_net','other_total'}]
                taxes=[r for r in bridge if r.get('tag')=='tax']
                pretax_value=record['opincome']+bridge_effect(nonop)
                value=pretax_value+bridge_effect(taxes)
                common_value=-abs(last['amount']) if 'loss' in last['label'] and 'income' not in last['label'] else last['amount']
                pretax_rows=[r for r in bridge if r.get('tag')=='pretax']
                if all(close(pretax_value,r['amount'],[first,*bridge]) for r in pretax_rows) and close(value-sum(abs(r['amount']) for r in preferred),common_value,[first,*bridge,last]):
                    put('netincome',value,'reported operating income + nonoperating and tax effects, reconciled to common income plus preferred adjustments',[first,*bridge,last],['all intervening monetary rows classified','explicit preferred dividends/accretion bridge reconciles to printed common-shareholder income'])
    for field in FIELDS:
        if field in record:
            record.setdefault(field+'_method','reported')
    if 'derivations' in record:
        record['derivations']=json.dumps(record['derivations'])


def extract_file(path, statements=None, period_reference=None):
    records, audit = {}, []
    statements = list(legacy.find_statements(path)) if statements is None else statements
    for st in statements:
        if st['parser'] == 'plaintext' and not st.get('source_context'):
            from bs4 import BeautifulSoup
            pres = BeautifulSoup(path.read_text(encoding='utf-8'), 'html.parser').find_all('pre')
            if st['table_number'] <= len(pres):
                repaired = bs.plaintext_grid(pres[st['table_number']-1].get_text()).map(bs.clean)
                if repaired.shape[1] == st['frame'].shape[1] and repaired.shape[1] <= 6:
                    st['frame'] = repaired
                flow.repair_plaintext_headings(st, pres[st['table_number']-1].get_text())
        frame = efficient_grid(st['frame'])
        body, groups = flow.statement_columns(st)
        if body is None:
            continue
        if st['parser'] == 'plaintext':
            frame = frame.copy()
            for i in range(body):
                for col in range(1, frame.shape[1]):
                    value = frame.iat[i, col]
                    if len(set(re.findall(r'\b(?:19|20)\d{2}\b', value))) > 1 and not re.search(r'\bfrom\b|\bto\b|\bthrough\b', value, re.I):
                        frame.iat[i, col] = ''
            st = {**st, 'frame': frame}
        table_header = ' '.join(frame.head(body).values.ravel())
        if re.search(r'retained earnings|additional paid[ -]in capital|accumulated deficit|stockholders.? equity|members.? equity', table_header, re.I):
            audit.append(dict(source=str(path), table=st['table_number'], status='equity_rollforward_excluded'))
            continue
        label_end = min((min(g['columns']) for g in groups), default=1)
        labels = [income_label(' '.join(dict.fromkeys(x for x in row.iloc[:label_end] if x)))
                  for _, row in frame.iloc[body:].iterrows()]
        reported_labels = list(labels)
        # An unlabelled printed total is usable only when its values reconcile
        # to the preceding revenue components in every physical column.
        components = []
        revenue_section=any(re.fullmatch(r'(?:operating )?revenues?',income_label(x)) for x in frame.iloc[:body,:label_end].values.ravel() if x)
        for position, ((rownum,row), label) in enumerate(zip(frame.iloc[body:].iterrows(),labels)):
            if re.search(r'cost|expense|research and development|gross (?:profit|loss)',label):
                break
            if (re.search(r'revenue|sales',label) or (revenue_section and label not in ['total','total, net',''])) and any(bs.parse_number(''.join(row.iloc[c] for c in g['columns'])) is not None for g in groups):
                components.append((position,row))
            elif ((not label and len(components)>=2) or (revenue_section and label in ['total','total, net'] and components)):
                verified = []
                for group in groups:
                    total = bs.parse_number(''.join(row.iloc[c] for c in group['columns']))
                    parts = [bs.parse_number(''.join(r.iloc[c] for c in group['columns'])) for _,r in components]
                    verified.append(total is not None and all(v is not None for v in parts) and abs(total-sum(parts))<.51)
                if verified and all(verified):
                    labels[position] = 'total revenue'
                    st.setdefault('unlabelled_revenue_rows',set()).add(rownum)
                    break
        if len(components)==1 and not any(re.fullmatch(PATTERNS['revenue'],x) for x in labels):
            labels[components[0][0]] = 'total revenue'
        # Saved files sometimes also contain equity rollforwards or narrative tables.
        if not st.get('source_context') and not any(re.fullmatch(PATTERNS['opincome'], x) for x in labels) and not (
                any(re.fullmatch(PATTERNS['netincome'], x) for x in labels)
                and any(re.search(r'revenues?|sales|interest income|expenses?', x) for x in labels)):
            continue
        header = st['caption'] + ' ' + ' '.join(frame.head(body).values.ravel())
        if re.search(r'parent[ -]company[ -]only', header, re.I):
            audit.append(dict(source=str(path), table=st['table_number'], status='parent_company_only_excluded'))
            continue
        if re.search(r'(?:Canadian|Australian|Hong Kong|Singapore) dollars|\b(?:CAD|AUD|HKD|RMB|Renminbi|EUR)\b|(?:in|of) euros|€|£|¥',header,re.I):
            audit.append(dict(source=str(path),table=st['table_number'],status='foreign_currency_unresolved'))
            continue
        scale, units, error = bs.identify_units(re.sub(r'\bU\.S\.', 'US', header, flags=re.I))
        if scale is None and error=='units_unresolved' and st.get('source_context'):
            # A complete primary statement expressed with dollar signs and no
            # scale caption reports unscaled dollars. Never apply this default
            # to an isolated saved table whose caption may have been dropped.
            table_text=' '.join(frame.values.ravel())
            if '$' in table_text and not re.search(r'thousands|millions|Canadian|Australian|HK\$|C\$|CAD|RMB|Renminbi',header,re.I):
                scale,units,error=.000001,'unscaled dollars in complete primary statement',''
        headings = [flow.column_heading(st, body, g['value_col']) for g in groups]
        irregular_calendar = any(legacy.reporting_end(h) and re.search(r'years? ended', h, re.I)
                                 and not pd.Timestamp(legacy.reporting_end(h)).is_month_end for h in headings)
        for group in groups:
            heading = flow.column_heading(st, body, group['value_col'])
            local_header = ' '.join(frame.iloc[:body, group['value_col']])
            if re.search(r'\bchange\b|\bdifference\b|\bvariance\b', local_header, re.I):
                audit.append(dict(source=str(path), table=st['table_number'], heading=heading, status='comparison_column_excluded'))
                continue
            if st.get('source_context') and legacy.reporting_end(heading) is None:
                days = set(re.findall(bs.MONTH_DAY, bs.clean(st['caption']), re.I))
                local_years = set(re.findall(r'\b(?:19|20)\d{2}\b', local_header))
                if len(days) == 1 and len(local_years) == 1:
                    heading = next(iter(days)) + ' ' + next(iter(local_years))
                    durations = set(re.findall(r'(?:years?|\d+ months?|\d+ weeks?) ended', flow.normalize_duration_words(st['caption']), re.I))
                    if len(durations) == 1:
                        heading = next(iter(durations)) + ' ' + heading
            if st.get('source_context') and len(groups)==1 and legacy.reporting_end(heading) is None:
                caption=st['caption']
                dates=re.findall(bs.MONTH_DAY+r',?\s+(?:19|20)\d{2}',caption,re.I)
                if len(dates)>=2 and re.search(r'\bfrom\b|\bthrough\b|\bto\b',caption,re.I):
                    heading=caption
            if st.get('source_context') and legacy.reporting_end(heading) is None:
                physical=' '.join(dict.fromkeys(x for x in frame.iloc[:body,group['columns']].values.ravel() if x))
                if legacy.reporting_end(physical):
                    heading=physical
                elif not re.search(bs.MONTH_DAY,heading,re.I):
                    days=set(re.findall(bs.MONTH_DAY,table_header,re.I))
                    if len(days)==1:
                        heading=next(iter(days))+' '+heading
                if len(groups)==1 and legacy.reporting_end(heading) is None:
                    scoped=st['caption']+' '+table_header
                    if len(re.findall(bs.MONTH_DAY+r',?\s+(?:19|20)\d{2}',scoped,re.I))>=2 and re.search(r'\bfrom\b|\bto\b|\bthrough\b',scoped,re.I):
                        heading=scoped
            if st.get('source_context') and len(groups)==1:
                scoped=st.get('period_context',st['caption']+' '+table_header)
                date_token=bs.MONTH_DAY+r',?\s+(?:19|20)\d{2}'
                explicit_range=re.search(r'\b(?:from|period)\s+('+date_token+r').{0,100}?\b(?:to|through)\s+('+date_token+r')',scoped,re.I)
                if explicit_range:
                    flags=' '.join(re.findall(r'predecessor|successor|pro forma|as adjusted',heading,re.I))
                    heading=flags+' from '+explicit_range[1]+' to '+explicit_range[2]
            # Bank dates may be split by nonbreaking spaces in the original caption.

            heading = bs.clean(heading)
            if legacy.reporting_end(heading) is None:
                days = set(re.findall(bs.MONTH_DAY, bs.clean(st['caption']), re.I))
                if len(days) == 1:
                    heading = next(iter(days)) + ' ' + heading
            # Common-size statements can put '%' only beside the data cells,
            # with ordinary year/date headings above them.
            next_numeric = min((g['value_col'] for g in groups if g['value_col'] > group['value_col']), default=frame.shape[1])
            trailing = frame.iloc[body:, group['value_col']+1:min(next_numeric, group['value_col']+3)]
            percentage_values = any(re.fullmatch(r'\)?\s*%', str(x)) for x in trailing.values.ravel())
            monetary_heading = re.sub(r'except (?:for )?percentages', '', heading, flags=re.I)
            if percentage_values or re.search(r'%|percent', monetary_heading, re.I):
                audit.append(dict(source=str(path), table=st['table_number'], heading=heading, status='percentage_column_excluded'))
                continue
            basis_words = {word.lower() for word in re.findall(r'\b(predecessor|successor)\b', heading, re.I)}
            basis = next(iter(basis_words)).lower() if len(basis_words) == 1 else ''
            dated_heading = re.sub(r'\b(predecessor|successor)\b', '', heading, flags=re.I) if basis else heading
            explicit_dates = re.findall(bs.MONTH_DAY + r',?\s+(?:19|20)\d{2}', dated_heading, re.I)
            if len(explicit_dates) >= 2:
                dated_heading = re.sub(r'\binception\b', '', dated_heading, flags=re.I)
            if st.get('source_context') and re.search(r'as adjusted', dated_heading, re.I) and not re.search(r'pro forma',table_header,re.I):
                years = [re.findall(r'\b(?:19|20)\d{2}\b', ' '.join(frame.iloc[:body,g['value_col']])) for g in groups]
                flat_years = [v[0] for v in years if len(set(v))==1 and v]
                if len(flat_years)==len(set(flat_years)):
                    dated_heading = re.sub(r'as adjusted','historically restated',dated_heading,flags=re.I)
            fiscal_definition=None
            if not re.search(bs.MONTH_DAY,dated_heading,re.I) and re.search(r'\bfiscal years?\b',dated_heading,re.I):
                named_years=set(re.findall(r'\b(?:19|20)\d{2}\b',dated_heading))
                if len(named_years)==1:
                    named_year=next(iter(named_years))
                    fiscal_definition=st.get('fiscal_calendar',{}).get(named_year)
                    if fiscal_definition:
                        dated_heading='year ended '+pd.Timestamp(fiscal_definition['fiscalend']).strftime('%B %d, %Y')
            coverage = flow.period(dated_heading)

            if coverage:
                coverage['income_basis'] = basis
                if re.search(r'years? ended', dated_heading, re.I) and coverage['period_start'] and 350 <= (pd.Timestamp(coverage['fiscalend']) - pd.Timestamp(coverage['period_start'])).days <= 380:
                    coverage['period_type'] = 'annual'
            # A year-ended heading establishes annual coverage even when the
            # fiscal calendar's exact start is absent (52/53-week retailers).
            if coverage is None and re.search(r'\byears? ended\b', dated_heading, re.I) and not re.search(
                    r'pro forma|as adjusted|predecessor|successor|inception|transition|months?|basis unresolved', dated_heading, re.I):
                end = legacy.reporting_end(dated_heading)
                if end:
                    coverage = dict(fiscalend=end, period_start=None, period_type='annual', income_basis=basis)
            if coverage is None and st.get('source_context') and not re.search(r'pro forma|as adjusted|basis unresolved|inception',dated_heading,re.I):
                match = re.search(r'\b(3|6|9) months? ended', flow.normalize_duration_words(dated_heading),re.I)
                end = legacy.reporting_end(dated_heading)
                if match and end:
                    coverage = dict(fiscalend=end,period_start=None,period_type={3:'quarter',6:'six_months',9:'other_duration'}[int(match[1])],income_basis=basis,_months=int(match[1]))
            entry = dict(source=str(path), original_source=st['original_source'], table=st['table_number'],
                         heading=heading, units=units, scale_to_millions=scale)
            if coverage and irregular_calendar and re.search(r'years? ended', heading, re.I) and not re.search(r'weeks?|\bfrom\b|\bto\b', heading, re.I):
                coverage['period_start'] = None
            if not coverage or scale is None:
                audit.append({**entry, 'status': error or 'period_unresolved'})
                continue
            if fiscal_definition and coverage:
                coverage['period_start']=None
                coverage.update(fiscal_year_label=named_year,period_end_method='explicit_source_fiscal_year_definition',period_end_evidence=fiscal_definition['evidence'])
            key = (coverage['period_start'], coverage['fiscalend'], coverage['income_basis'])
            record = records.setdefault(key, {**coverage, **entry, 'complete_primary_statement':bool(st.get('source_context')), '_candidates': {f: [] for f in FIELDS}, '_rows': []})
            op_section=any(re.fullmatch(r'(?:operating (?:costs and )?expenses|costs and expenses)',income_label(x)) for x in frame.iloc[:body].values.ravel() if x)
            for (rownum, row), label in zip(frame.iloc[body:].iterrows(), labels):
                if len(label)>350:
                    continue
                if re.search(r'pro forma|per (?:common )?share|per unit|earnings per|share and per share', label):
                    break
                raw = ''.join(row.iloc[c] for c in group['columns'])
                number = bs.parse_number(raw)
                tag=operand_tag(label)
                if re.fullmatch(r'operating (?:costs and )?expenses|costs and expenses',label) and number is None:
                    op_section=True
                if re.fullmatch(PATTERNS['opincome'],label) or re.fullmatch(PATTERNS['netincome'],label) or re.match(r'(?:other (?:income|expense)|non-operating|nonoperating|interest|net (?:income|loss)|income tax|loss before|income before)',label):
                    op_section=False
                if number is not None:
                    amount=number*scale
                    if tag in ['gross','pretax','continuing_net','discontinued_net'] and 'loss' in label and 'income' not in label and 'profit' not in label:
                        amount=-abs(amount)
                    if op_section and label=='total':
                        tag='op_total'
                    decimal=re.search(r'\.(\d+)',raw.replace(',',''))
                    quantum=scale*10**(-len(decimal[1]) if decimal else 0)
                    record['_rows'].append(dict(label=label,raw_value=raw,amount=amount,row=int(rownum),table=st['table_number'],tag=tag,units=units,scale_to_millions=scale,op_component=bool(op_section and tag!='op_total' and not re.fullmatch(PATTERNS['opincome'],label)),quantum=quantum))
                for field, pattern in PATTERNS.items():
                    if re.fullmatch(pattern, label):
                        signed = -abs(number) if number is not None and field in ['opincome', 'netincome'] and 'loss' in label and 'income' not in label else number
                        record['_candidates'][field].append(dict(label=reported_labels[rownum-body], matched_label=label, label_method='printed_subtotal_reconciled_to_components' if rownum in st.get('unlabelled_revenue_rows',set()) else 'sole_reported_revenue_line' if label != reported_labels[rownum-body] else 'reported_label', raw_value=raw,units=units,scale_to_millions=scale,
                            amount=signed*scale if signed is not None else None, row=int(rownum), table=st['table_number']))
    accepted = []
    for record in records.values():
        candidates = record.pop('_candidates')
        field_audits={}
        rows=record.pop('_rows')
        for field, matches in candidates.items():
            if field == 'revenue' and matches:
                # A component such as contract revenue must not compete with
                # the explicitly reported consolidated revenue total.
                priority = lambda m: 4 if m.get('matched_label',m['label']).startswith('total net ') else 3 if m.get('matched_label',m['label']).startswith('total ') else 2 if re.search(r'\bnet\b',m.get('matched_label',m['label'])) else 1
                rank = max(map(priority, matches))
                matches = [m for m in matches if priority(m) == rank]
            amounts = {m['amount'] for m in matches if m['amount'] is not None}
            status = 'extracted' if len(amounts) == 1 else 'conflicting_values' if amounts else 'row_unmatched' if not matches else 'value_unresolved'
            if status == 'extracted':
                record[field] = next(iter(amounts))
            field_audits[field]={**{k:v for k,v in record.items() if k not in FIELDS},'variable':field,
                          'status':status,'matches':json.dumps(matches)}
        if field_audits['netincome']['status']=='row_unmatched':
            attributed=[r for r in rows if re.search(r'net.*(?:income|loss|earnings).*attributable to.*(?:common|unit)',r['label'])]
            if attributed:
                audit.append({**{k:v for k,v in record.items() if k not in FIELDS},'status':'consolidated_net_income_not_separately_reported','reported_attribution_rows':json.dumps(attributed)})
        derive_record(record,rows,field_audits)
        audit.extend(field_audits.values())
        if any(f in record for f in FIELDS):
            accepted.append(record)
    if not records:
        audit.append(dict(source=str(path), status='no_eligible_income_period'))
    return reconcile_periods(accepted, audit, period_reference), audit


def reconcile_periods(records, audit, period_reference=None):
    for record in records:
        if record['period_start'] is not None:
            continue
        end = pd.Timestamp(record['fiscalend'])
        annuals = [pd.Timestamp(r['fiscalend']) for r in records if r['period_type']=='annual' and r['income_basis']==record['income_basis'] and pd.Timestamp(r['fiscalend'])<end]
        if record['period_type']=='annual':
            prior = [p for p in annuals if 350 <= (end-p).days <= 380]
        elif record.get('_months'):
            months=record['_months']
            prior=[p for p in annuals if months*28 <= (end-p).days <= months*31+8]
            if months==3:
                prior += [pd.Timestamp(r['fiscalend']) for r in records if r['period_type']=='quarter' and r['income_basis']==record['income_basis'] and 80 <= (end-pd.Timestamp(r['fiscalend'])).days <= 100]
        else:
            prior=[]
        if len(set(prior))==1:
            record['period_start']=(prior[0]+pd.Timedelta(days=1)).strftime('%Y-%m-%d')
            record['period_start_method']='adjacent_reported_period_end'
    if period_reference is not None and not period_reference.empty:
        ref=period_reference
        for r in records:
            if r['period_start'] is not None:
                continue
            mask=(pd.to_datetime(ref.fiscalend,format='mixed',errors='coerce').eq(pd.Timestamp(r['fiscalend'])) & ref.period_type.eq(r['period_type']) & ref.opcashflow.notna())
            if 'income_basis' in ref:
                mask &= ref.income_basis.fillna('').eq(r['income_basis'])
            starts=pd.to_datetime(ref.loc[mask,'period_start'],format='mixed',errors='coerce').dropna().unique()
            if len(starts)==1:
                days=(pd.Timestamp(r['fiscalend'])-pd.Timestamp(starts[0])).days+1
                months=r.get('_months',12 if r['period_type']=='annual' else None)
                if months and months*28<=days<=months*31+8:
                    r['period_start']=pd.Timestamp(starts[0]).strftime('%Y-%m-%d')
                    r['period_start_method']='existing_csv_same_end_and_duration_with_cashflow'
    accepted=[]
    for r in records:
        if r.pop('_months',None) and r['period_start'] is None:
            audit.append({**r,'status':'fiscal_period_start_unresolved'})
        else:
            accepted.append(r)
    return accepted


def align_source_headings(statement,text):
    """Recover SGML caption scopes from physically aligned year columns."""
    body,groups=flow.statement_columns(statement)
    if body is None:
        return
    lines=text.expandtabs(8).splitlines()
    token=re.compile(r'\$?\s*\(?-?\d[\d,]*(?:\.\d+)?\)?|[—–-]{1,2}')
    header=[]
    anchors=None
    for line in lines:
        split=re.search(r'\.{2,}\s*',line)
        if split:
            matches=list(token.finditer(line[split.end():]))
            if len(matches)==len(groups):
                anchors=[split.end()+m.end() for m in matches]
                break
        header.append(line)
    if anchors is None:
        return
    scopes=[]
    dates=[]
    year_rows=[]
    spans=[]
    for line in header:
        normalized=flow.normalize_duration_words(line)
        spans.extend((m.start(),m.end()) for m in re.finditer(r'[-=]{18,}',line))
        # Normalization changes character positions for spelled-out durations;
        # retain the original phrase center as the scope anchor.
        for match in re.finditer(r'(?:(?:THREE|SIX|NINE|TWELVE|\d+) MONTHS?|YEARS?|INCEPTION)(?: ENDED)?',line,re.I):
            if not re.search(r'ENDED|INCEPTION',match[0],re.I):
                continue
            scope=flow.normalize_duration_words(match[0])
            scopes.append(((match.start()+match.end())/2,scope))
        dates.extend(((m.start()+m.end())/2,m[0]) for m in re.finditer(bs.MONTH_DAY,line,re.I))
        matches=list(re.finditer(r'\b(?:19|20)\d{2}\b',line))
        if len(matches)>=2:
            year_rows.append(matches)
    if not scopes or not dates or not year_rows:
        return
    years=max(year_rows,key=len)
    assigned={}
    for match in years:
        i=min(range(len(anchors)),key=lambda j:abs(anchors[j]-match.end()))
        if abs(anchors[i]-match.end())<=14:
            assigned[i]=match[0]
    overrides={}
    for i,g in enumerate(groups):
        if i not in assigned:
            continue
        regions=[(a,b) for a,b in spans if a-2<=anchors[i]<=b+2]
        position=sum(min(regions,key=lambda ab:ab[1]-ab[0]))/2 if regions else anchors[i]
        center,scope=min(scopes,key=lambda item:abs(item[0]-position))
        if 'inception' in scope.lower():
            if regions:
                left,right=min(regions,key=lambda ab:ab[1]-ab[0])
                scoped=' '.join(line[max(0,left-2):right+2] for line in header)
                explicit=re.findall(bs.MONTH_DAY+r',?\s+(?:19|20)\d{2}',scoped,re.I)
                if len(explicit)>=2:
                    overrides[g['value_col']]='from '+explicit[0]+' to '+explicit[-1]+' (inception)'
            continue
        _,day=min(dates,key=lambda item:abs(item[0]-center))
        heading=f'{scope} {day}, {assigned[i]}'
        # Never overwrite an explicit pro-forma, adjusted or entity basis flag.
        existing=flow.column_heading(statement,body,g['value_col'])
        flags=' '.join(re.findall(r'pro forma|as adjusted|predecessor|successor',existing,re.I))
        overrides[g['value_col']]=flags+' '+heading
    statement['heading_overrides']=overrides


def fiscal_year_definitions(text):
    """Read explicit date-to-fiscal-year definitions, never assume December 31."""
    pattern=r'('+bs.MONTH_DAY+r',?\s+(?:19|20)\d{2})\s*\(\s*[“\"\']?fiscal year\s+((?:19|20)\d{2})[”\"\']?\s*\)'
    candidates={}
    for match in re.finditer(pattern,text,re.I):
        end=pd.Timestamp(match[1]).strftime('%Y-%m-%d')
        candidates.setdefault(match[2],{})[end]=match[0]
    return {year:dict(fiscalend=next(iter(dates)),evidence=next(iter(dates.values()))) for year,dates in candidates.items() if len(dates)==1}


def original_statements(path):
    """Recover primary statement tables and their omitted headings from local S-1s.

    Unlike a keyword window, this requires a standalone statement title and
    stops at the next financial statement. No units are inferred from amounts.
    """
    raw = path.read_text(encoding='utf-8', errors='replace')
    # SEC text submissions can append HTML exhibits to an SGML primary filing.
    raw = re.split(r'</DOCUMENT>',raw,maxsplit=1,flags=re.I)[0]
    calendar=fiscal_year_definitions(bs.clean(unescape(re.sub(r'<[^>]+>',' ',raw))))
    title = re.compile(r'^(?:(?:unaudited|condensed|consolidated|combined)(?: and)?\s+)*(?:income statements?|statements? of (?:(?:combined|consolidated) operations|operations|(?:comprehensive )?\(loss\) income|(?:comprehensive )?income|earnings|(?:comprehensive )?loss(?:es)?|results of operations))(?:\s*(?:and (?:other )?comprehensive (?:income|loss)|\(loss\)|\(income\)))*\s*$', re.I)
    other = re.compile(r'(?:consolidated|combined|condensed)?\s*statements? of (?:cash|stockholders|shareholders|members|changes|financial position)|balance sheets?|notes to (?:the )?(?:(?:consolidated|combined|condensed) )*financial statements', re.I)
    def entity(text):
        text = bs.clean(text)
        text=re.sub(r'\(a (?:(?:corporation|company) in the development[ -]stage|development[ -]stage (?:corporation|company))\)','',text,flags=re.I).strip()
        if len(text)>180 or len(text.split())>22 or not re.search(r'\b(?:inc\.?|corporation|corp\.?|co\.?|company|llc|limited|subsidiaries|bank|bancorp|holdings?|group)\b', text, re.I):
            return ''
        if re.match(r'^\(?a (?:development[ -]stage|wholly[ -]owned)',text,re.I):
            return ''
        if re.search(r'\b(?:we|our|these|statements|notes|contents|see|refer|have|was|were)\b', text, re.I):
            return ''
        return text if entity_tokens(text) else ''
    def entity_tokens(text):
        return set(re.findall(r'[a-z]+',text.lower())) - set('the and inc incorporated corporation corp co limited llc subsidiaries company companies consolidated combined predecessor successor'.split())
    def same_entity(a,b):
        left,right=entity_tokens(a),entity_tokens(b)
        return left==right and bool(left)
    if not re.search(r'<t[dh]\b', raw, re.I):
        plain = unescape(re.sub(r'<[^>]+>', '', re.sub(r'</TABLE>', '\nINCOME_TABLE_END\n',raw,flags=re.I)))
        lines = plain.splitlines()
        primary_entity = ''
        for start, line in enumerate(lines):
            if not line.strip():
                continue
            heading = bs.clean(line)
            if not title.fullmatch(heading):
                heading=next((bs.clean(' '.join(lines[start:start+n])) for n in [2,3] if title.fullmatch(bs.clean(' '.join(lines[start:start+n])))), '')
                if not heading:
                    continue
            names = [entity(x) for x in lines[max(0,start-8):start] if entity(x)]
            name = names[-1] if names else ''
            if name and not primary_entity:
                primary_entity = name
            if name and primary_entity and not same_entity(name,primary_entity):
                continue
            end = min(start+260, len(lines))
            for i in range(start+2, end):
                if lines[i].strip()=='INCOME_TABLE_END' or other.search(bs.clean(lines[i])) or title.fullmatch(bs.clean(lines[i])):
                    end = i
                    break
            text = '\n'.join(lines[start:end])
            if not re.search(r'net (?:income|loss|earnings)|net \(loss\)', text, re.I):
                continue
            grid_text=re.sub(r'\$(?=\s*[—–-]{1,2}(?:\s|$))',' ',text)
            frame = bs.plaintext_grid(grid_text).map(bs.clean)
            if frame.shape[1] < 2:
                continue
            statement=dict(kind='income', frame=frame, source=path, original_source=path.name,
                       caption=bs.clean(' '.join(lines[max(0,start-15):start+12])),
                       table_number=start+1, parser='plaintext', source_context=True,fiscal_calendar=calendar,period_context=bs.clean(text))
            align_source_headings(statement,text)
            yield statement
        return
    if not re.search(r'income\s+statements?|statements?\s+of\s+(?:(?:combined|consolidated)\s+operations|operations|(?:comprehensive\s+)?\(loss\)\s+income|(?:comprehensive\s+)?income|earnings|(?:comprehensive\s+)?loss)',unescape(re.sub(r'<[^>]+>',' ',raw)),re.I):
        return
    soup = BeautifulSoup(raw, 'lxml')
    for layout in list(soup.find_all('table')):
        if layout.find('table'):
            layout.unwrap()
    for center in list(soup.find_all('center')):
        if center.find('table') or len(center.find_all('p'))>1:
            center.unwrap()
    # Unwrap legacy paragraphs that contain full blocks, as in script 03.
    for paragraph in list(soup.find_all('p')):
        if paragraph.find(['p', 'table']):
            paragraph.unwrap()
    active, context, count = False, [], 0
    recent, primary_entity = [], ''
    for block in soup.find_all(['p','div','center','h1','h2','h3','h4','h5','h6','b','strong','font','table']):
        if block.name in ['b','strong','font'] and block.find_parent(['p','div','center','h1','h2','h3','h4','h5','h6']):
            continue
        if block.name=='div' and block.find(['div','p','table','center']):
            continue
        if block.find_parent(['table','p','center']):
            continue
        text = bs.clean(block.get_text(' ',strip=True))
        if block.name != 'table':
            title_parts=[bs.clean(x) for x in block.stripped_strings]
            if title.fullmatch(text) or (len(text)<400 and any(title.fullmatch(x) for x in title_parts)):
                names = [entity(x) for x in recent[-8:]+[bs.clean(x) for x in block.stripped_strings] if entity(x)]
                name = names[-1] if names else ''
                if name and not primary_entity:
                    primary_entity = name
                active = (bool(name) and same_entity(name,primary_entity)) if primary_entity else True
                nearby_units=[x for x in recent[-6:] if len(x)<200 and flow.saver.UNITS.search(x)]
                context = [name,*nearby_units,text]
            elif other.search(text) and len(text)<350:
                active, context = False, []
            elif active:
                if len(text)>1800:
                    active, context = False, []
                else:
                    context.append(text)
            recent.append(text)
            continue
        if not active:
            # Some issuers put the standalone title inside the table itself.
            first = [bs.clean(r.get_text(' ',strip=True)) for r in block.find_all('tr')[:4]]
            first += [bs.clean(x) for r in block.find_all('tr')[:4] for x in r.stripped_strings]
            if any(title.fullmatch(x) for x in first):
                names = [entity(x) for x in recent[-8:]+[bs.clean(x) for x in block.stripped_strings] if entity(x)]
                name = names[-1] if names else ''
                if name and not primary_entity:
                    primary_entity = name
                active = (bool(name) and same_entity(name,primary_entity)) if primary_entity else True
                nearby_units=[x for x in recent[-6:] if len(x)<200 and flow.saver.UNITS.search(x)]
                context = [name,*nearby_units]
        recent=[]
        if not active or block.find('table'):
            continue
        count += 1
        for cell in block.find_all(['td','th']):
            for attr in ['rowspan','colspan']:
                if attr in cell.attrs and not str(cell.get(attr,'')).isdigit():
                    cell.attrs.pop(attr,None)
        frame = efficient_grid(legacy.html_grid(block)).map(bs.clean)
        if frame.shape[1]<2:
            continue
        yield dict(kind='income',frame=frame,source=path,original_source=path.name,
                   caption=bs.clean(' '.join(context[-12:])),table_number=count,
                   parser='html_source_lxml',source_context=True,fiscal_calendar=calendar)


def deduplicate_basis_records(records):
    """A later explicit basis supersedes identical earlier unspecified evidence."""
    result=[]
    for record in records:
        replacements=[other for other in records if not record.get('income_basis') and other.get('income_basis') and all(other.get(k)==record.get(k) for k in ['period_start','fiscalend','period_type']) and pd.Timestamp(other['filing_date'])>=pd.Timestamp(record['filing_date']) and all(field in other and abs(other[field]-record[field])<=1e-9 for field in FIELDS if field in record)]
        if len({other['income_basis'] for other in replacements})!=1:
            result.append(record)
    return result


def extract_firm(firm, recover_sources=True, period_reference=None):
    """Prefer available-at-IPO evidence; retain distinct historical durations."""
    cik = flow.normalize_cik(firm.cik)
    if not cik:
        return [], [{'status':'missing_cik'}]
    folders = sorted(p for p in FILINGS.glob(f'*_{int(cik):010d}') if p.is_dir())
    ipo = pd.to_datetime(firm.offerdate, errors='coerce')
    if pd.isna(ipo):
        return [], [{'status':'ipo_date_unresolved'}]
    selected, audit = {}, []
    def consider(records, filed, method):
        for record in records:
            if pd.isna(filed) or filed>ipo or pd.Timestamp(record['fiscalend'])>ipo:
                audit.append({**record,'status':'source_date_unresolved' if pd.isna(filed) else 'source_after_ipo' if filed>ipo else 'period_after_ipo'})
                continue
            record = {**record,'filing_date':filed,'source_method':method}
            key = (record['period_start'],record['fiscalend'],record['income_basis'])
            prior = selected.get(key)
            quality = (filed, method=='original_primary_statement', sum(f in record for f in FIELDS))
            if prior is None or quality > prior[0]:
                selected[key] = (quality,record)
    for folder in folders:
        recovered_names=set()
        saved = folder/STATEMENT
        if recover_sources:
            sources=flow.saver.select_filings(folder,ipo)
            if not sources:
                audit.append({'source':str(folder),'status':'no_local_preipo_s1'})
            for source,filed in sources:
                try:
                    statements=list(original_statements(source))
                    records,diagnostics=extract_file(source,statements,period_reference)
                except (OSError,ValueError) as error:
                    audit.append({'source':str(source),'status':'source_recovery_failed','reason':str(error)})
                    continue
                audit.extend(diagnostics)
                consider(records,filed,'original_primary_statement')
                if records:
                    recovered_names.add(source.name)
        if saved.exists():
            prefix=saved.read_text(encoding='utf-8',errors='replace')[:3000]
            match=re.search(r'Source:\s*([^<\n]+)',prefix)
            saved_name=unescape(match[1]).strip() if match else ''
            if saved_name in recovered_names:
                continue
            meta=re.search(r'name=["\']source-filing-date["\']\s+content=["\']([^"\']+)',prefix)
            filed=pd.to_datetime(meta[1],errors='coerce') if meta else flow.saver.filing_date(folder/saved_name) if saved_name and (folder/saved_name).exists() else pd.NaT
            if pd.isna(filed) or filed>ipo:
                audit.append({'source':str(saved),'status':'source_date_unresolved' if pd.isna(filed) else 'source_after_ipo'})
                continue
            records,diagnostics=extract_file(saved,period_reference=period_reference)
            audit.extend(diagnostics)
            consider(records,filed,'saved_statement')
    if not selected:
        audit.append({'status':'no_eligible_income_period' if folders else 'filing_folder_missing'})
    chosen=[item[1] for item in selected.values()]
    chosen=[r for r in chosen if not (r['period_type']=='annual' and r['period_start'] is None and any(q['period_type']=='annual' and q['fiscalend']==r['fiscalend'] and q['income_basis']==r['income_basis'] and q['period_start'] is not None for q in chosen))]
    chosen=deduplicate_basis_records(chosen)
    return chosen,audit


def merge_record(firms, firm, record):
    """Write only income fields on identical periods; preserve other statement data."""
    firms = firms.astype(object)
    if 'income_basis' not in firms:
        firms['income_basis'] = None
    samefirm = (firms.cik.map(flow.normalize_cik).eq(flow.normalize_cik(firm.cik)) & firms.offerdate.eq(firm.offerdate))
    ends = pd.to_datetime(firms.fiscalend, format='mixed', errors='coerce')
    starts = pd.to_datetime(firms.period_start, format='mixed', errors='coerce')
    sameend = samefirm & ends.eq(pd.Timestamp(record['fiscalend']))
    basis = record.get('income_basis', '')
    samebasis = firms.income_basis.fillna('').eq(basis)
    if not basis and 'accounting_basis' in firms:
        samebasis &= ~firms.accounting_basis.fillna('').isin(['predecessor','successor'])
    sameend = sameend & samebasis
    target = sameend & (starts.eq(pd.Timestamp(record['period_start'])) if record['period_start'] else starts.isna()) & firms.period_type.eq(record['period_type'])
    if not target.any() and basis and 'accounting_basis' in firms:
        compatible=(samefirm & ends.eq(pd.Timestamp(record['fiscalend'])) & firms.income_basis.fillna('').eq('') & firms.accounting_basis.fillna('').eq(basis) & firms.period_type.eq(record['period_type']))
        compatible &= starts.eq(pd.Timestamp(record['period_start'])) if record.get('period_start') else starts.isna()
        if compatible.any():
            target=compatible
    # A legacy annual row with no explicit start has the same annual coverage.
    if not target.any():
        target = sameend & starts.isna() & firms.period_type.eq('annual') if record['period_type'] == 'annual' else pd.Series(False, index=firms.index)
        if not target.any():
            target = sameend & starts.isna() & firms.period_type.isin(['snapshot_only', 'balance_date']) & firms[FIELDS + ['opcashflow', 'capex']].isna().all(axis=1)
    if target.sum() > 1:
        # Older statement scripts can leave separate stock and cash-flow rows
        # for the same duration. Prefer the existing income row, then a unique
        # cash-flow row; preserve every other row and financial cell.
        for columns in [FIELDS,['opcashflow','capex'],bs.FIELDS]:
            populated=target & firms[columns].notna().any(axis=1)
            if populated.sum()==1:
                target=populated
                break
        if target.sum()>1:
            return firms, 'duplicate_matching_rows'
    if not target.any():
        placeholders = samefirm & ends.isna() & firms[FIELDS + bs.FIELDS + ['opcashflow', 'capex']].isna().all(axis=1)
        if placeholders.sum() == 1:
            target = placeholders
        else:
            row = firm.copy()
            # A new accounting period has no verified CRSP return yet.
            if 'annualreturn' in row:
                row['annualreturn'] = None
            for field in [*FIELDS, *bs.FIELDS, 'opcashflow', 'capex', 'freecashflow', 'opmargin']:
                row[field] = None
            for field in bs.FIELDS:
                values = pd.to_numeric(firms.loc[sameend, field], errors='coerce').dropna().unique()
                if len(values) == 1:
                    row[field] = str(values[0])
            firms = pd.concat([firms, pd.DataFrame([row])], ignore_index=True)
            target = firms.index == len(firms)-1
    for field in FIELDS:
        method=field+'_method'
        if method not in firms:
            firms[method]=None
        firms.loc[target,method]=record.get(method,'reported') if field in record else None
    for field in [*FIELDS, 'fiscalend', 'period_start', 'period_type', 'income_basis']:
        firms.loc[target, field] = str(record[field]) if record.get(field) is not None else None
    firms.loc[target, 'fiscalyear'] = record['fiscalend'][:4] if record['period_type'] == 'annual' else None
    firms.loc[target, 'yrsinceipo'] = str(int(record['fiscalend'][:4])-int(float(firm.offeryear)))
    for output, numerator, denominator in [('opmargin','opincome','revenue')]:
        n = pd.to_numeric(firms.loc[target, numerator], errors='coerce')
        d = pd.to_numeric(firms.loc[target, denominator], errors='coerce')
        firms.loc[target, output] = (n/d.where(d > 0)).astype(object)
    return firms, 'matched_or_created'


def commit_records(pending):
    """Rebase reviewed records onto the latest shared CSV and save atomically."""
    # Parsing can take minutes; rebase onto the current shared CSV at commit.
    # Never overwrite updates made by another statement extractor meanwhile.
    import hashlib
    latest_bytes = CSV.read_bytes()
    latest_digest = hashlib.sha256(latest_bytes).digest()
    import io
    latest = pd.read_csv(io.BytesIO(latest_bytes), dtype=str)
    for firm, record in pending:
        latest, status = merge_record(latest, firm, record)
        if status != 'matched_or_created':
            raise RuntimeError('CSV changed during extraction: ' + status)
    firms = latest
    if hashlib.sha256(CSV.read_bytes()).digest() != latest_digest:
        raise RuntimeError('CSV changed during reconciliation; rerun to preserve concurrent updates')
    backup = CSV.with_name(f'{CSV.stem}.backup-income-{datetime.now():%Y%m%d-%H%M%S-%f}.csv')
    shutil.copy2(CSV, backup)
    save_financials(CSV, firms.to_csv(index=False), expected_bytes=latest_bytes)
    print(f'Backup: {backup}')
    return firms, backup


def write_coverage(diagnostics, selected, audit_path=AUDIT, batch_size=10):
    """Summarize selected outputs separately from attempted-source diagnostics."""
    coverage_rows, gaps = [], []
    for position, (_, firm) in enumerate(selected.iterrows()):
        identity=dict(ticker=firm.ticker,cik=firm.cik,offerdate=firm.offerdate,firmname=firm.firmname)
        items=diagnostics[diagnostics.firmname.eq(firm.firmname) & diagnostics.offerdate.eq(firm.offerdate)] if not diagnostics.empty else pd.DataFrame()
        saved=items[items.status.eq('matched_or_created')] if not items.empty else pd.DataFrame()
        amounts=saved.reindex(columns=FIELDS)
        statuses=set(items.status) if not items.empty else set()
        if len(saved):
            missing={field:int(amounts[field].isna().sum()) for field in FIELDS}
            issues='; '.join(f'{field}: {number} missing periods' for field,number in missing.items() if number)
            input_status='selected_periods_partial' if any(missing.values()) else 'selected_periods_complete'
            for _,record in saved.iterrows():
                for field in FIELDS:
                    if pd.isna(record.get(field)):
                        gaps.append({**identity,**{key:record.get(key) for key in ['period_start','fiscalend','period_type','income_basis','source','filing_date']},'variable':field,'status':'no_supported_value'})
        else:
            issues='; '.join(sorted(statuses or {'no_results'}))
            input_status=next((status for status in ['missing_cik','filing_folder_missing','no_local_preipo_s1','extraction_failed'] if status in statuses),'no_supported_income_period')
        coverage_rows.append({**identity,'review_batch':position//batch_size+1,'input_status':input_status,
            'attempted_source_issues':json.dumps({status:int(items.status.eq(status).sum()) for status in sorted(statuses & {'period_unresolved','units_unresolved','conflicting_values','fiscal_period_start_unresolved','source_recovery_failed'})}),
            'periods':len(saved),'complete_periods':int(amounts.notna().all(axis=1).sum()),
            **{field:int(amounts[field].notna().sum()) for field in FIELDS},'issues':issues})
    coverage=pd.DataFrame(coverage_rows)
    coverage.to_csv(audit_path.with_name(audit_path.stem+'_coverage.csv'),index=False)
    pd.DataFrame(gaps,columns=['ticker','cik','offerdate','firmname','period_start','fiscalend','period_type','income_basis','source','filing_date','variable','status']).to_csv(audit_path.with_name(audit_path.stem+'_gaps.csv'),index=False)
    if not coverage.empty:
        batches=coverage.groupby('review_batch').agg(firms=('firmname','size'),firms_with_values=('periods',lambda x:int(x.gt(0).sum())),periods=('periods','sum'),complete_periods=('complete_periods','sum'),revenue=('revenue','sum'),opincome=('opincome','sum'),netincome=('netincome','sum'))
        batches.to_csv(audit_path.with_name(audit_path.stem+'_batches.csv'))
    return coverage


def extract_job(job):
    firm, reference, recover_sources = job
    try:
        return extract_firm(firm, recover_sources, reference)
    except (OSError, ValueError) as error:
        return [], [{'status':'extraction_failed','reason':str(error)}]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sample-size', type=int)
    parser.add_argument('--ticker')
    parser.add_argument('--cik', help='Comma-separated CIKs; combined with --ticker as a union')
    parser.add_argument('--available-only', action='store_true', help='Review firms with a saved statement or local S-1')
    parser.add_argument('--workers', type=int, default=4, help='Independent local filing readers (default: 4)')
    parser.add_argument('--batch-size', type=int, default=10)
    parser.add_argument('--sample-offset', type=int, default=0)
    parser.add_argument('--saved-only', action='store_true', help='Disable local S-1 context recovery')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--write', action='store_true', help='Default behavior')
    parser.add_argument('--audit', type=Path, default=AUDIT)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error('--workers must be positive')
    if args.batch_size < 1:
        parser.error('--batch-size must be positive')
    if args.sample_offset < 0 or (args.sample_offset and args.sample_size is None):
        parser.error('--sample-offset requires --sample-size and must be nonnegative')
    if args.sample_size is not None and args.sample_size < 1:
        parser.error('--sample-size must be positive')
    if args.dry_run and args.write:
        parser.error('--write and --dry-run are mutually exclusive')
    firms = pd.read_csv(CSV, dtype=str)
    selected = firms.drop_duplicates(['cik','offerdate','firmname'])
    if args.ticker or args.cik:
        mask=selected.ticker.isin(args.ticker.split(',')) if args.ticker else pd.Series(False,index=selected.index)
        if args.cik:
            requested={flow.normalize_cik(value) for value in args.cik.split(',')}
            mask |= selected.cik.map(flow.normalize_cik).isin(requested)
        selected=selected[mask]
    if args.available_only:
        available=[]
        for i,firm in selected.iterrows():
            cik=flow.normalize_cik(firm.cik)
            if cik:
                folders=list(FILINGS.glob(f'*_{int(cik):010d}'))
                if any((p/STATEMENT).exists() or any(p.glob('*_S-1*')) for p in folders):
                    available.append(i)
        selected=selected.loc[available]
    if args.sample_size:
        candidates = [i for i,f in selected.iterrows() if flow.normalize_cik(f.cik) and list(FILINGS.glob(f'*_{int(flow.normalize_cik(f.cik)):010d}/{STATEMENT}'))]
        random.Random(42).shuffle(candidates)
        selected = selected.loc[candidates[args.sample_offset:args.sample_offset+args.sample_size]]
    audit, count, pending = [], 0, []
    jobs=[]
    for _,firm in selected.iterrows():
        cik=flow.normalize_cik(firm.cik)
        reference=firms[firms.cik.map(flow.normalize_cik).eq(cik) & firms.offerdate.eq(firm.offerdate)]
        jobs.append((firm,reference,not args.saved_only))
    from concurrent.futures import ProcessPoolExecutor
    executor=ProcessPoolExecutor(max_workers=args.workers) if args.workers>1 else None
    results=executor.map(extract_job,jobs) if executor else map(extract_job,jobs)
    for position, ((_, firm), (records, diagnostics)) in enumerate(zip(selected.iterrows(),results)):

        if position % args.batch_size == 0:
            print(f'Batch {position//args.batch_size+1}: firms {position+1}-{min(position+args.batch_size,len(selected))} of {len(selected)}',flush=True)
        identity = dict(ticker=firm.ticker, cik=firm.cik, offerdate=firm.offerdate, firmname=firm.firmname)
        audit.extend({**identity,**d} for d in diagnostics)
        for record in records:
            status = ''
            filed = record['filing_date']
            if not status:
                firms, status = merge_record(firms, firm, record)
                count += status == 'matched_or_created'
                if status == 'matched_or_created':
                    pending.append((firm.copy(), record.copy()))
            audit.append({**identity,**record,'status':status,'filing_date':filed})
        print(f'{firm.ticker}: {len(records)} periods; ' + ', '.join(f'{f}={sum(f in r for r in records)}' for f in FIELDS), flush=True)
    if executor:
        executor.shutdown()
    diagnostics = pd.DataFrame(audit)
    args.audit.parent.mkdir(parents=True, exist_ok=True)
    diagnostics.to_csv(args.audit, index=False)
    write_coverage(diagnostics, selected, args.audit, args.batch_size)
    if not diagnostics.empty:
        print(diagnostics.status.value_counts().to_string())
    if count and not args.dry_run:
        commit_records(pending)
    print(f'{count} periods; {"dry run" if args.dry_run else "saved"}; audit: {args.audit}')


if __name__ == '__main__':
    main()
