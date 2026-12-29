"""Fill firmlist50.csv's annualreturn column with CRSP calendar-year returns.

Install dependency: python3 -m pip install psycopg2-binary
Run: python3 scripts/05_crsp.py --username YOUR_WRDS_USERNAME
Test ten PERMNOs without writing: add --limit 10 --dry-run --details
Default: process all usable PERMNO/year pairs in batches of ten.

Connects directly to WRDS PostgreSQL, avoiding the wrds package's pandas pin
and its incompatibility with Python 3.14. Prompts securely for the password.

Match crsp_perm (PERMNO) and fiscalyear, falling back to fiscalend's year.
Annual return = product(1 + monthly total return) - 1, in decimal units.
Uses crsp.msf_v2 (CIZ), whose returns already include delisting returns.
IPO/delisting years use the available months; these are not annualized.
An observed missing monthly return makes the year's return missing.
An internal gap between monthly observations also makes the return missing.
Rows without a valid identifier/year or CRSP observations remain blank.
Every batch is checked against an independent SQL calculation before saving.
Missing returns in IPO/post-IPO years are diagnosed using CRSP coverage and
monthly return flags, printed to the terminal without additional output files.
Only rows in the verified batch are updated; other existing values are kept.
Each verified batch updates the long CSV and its firmlist50_wide.csv companion.

WRDS CIZ documentation:
https://wrds-www.wharton.upenn.edu/documents/2084/Webinar.pdf
"""

import argparse
import csv
from collections import Counter, defaultdict
from datetime import date, datetime
from getpass import getpass
import io
from math import isclose, isfinite
import os
from pathlib import Path
import sys

# Resolve the shared writer when imported by filename or run from another directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from firmfinancials_io import save_financials


CSV = Path(__file__).resolve().parents[1] / "basedata" / "firmlist50.csv"


def integer(value):
    """Read an integer identifier/year, treating blanks and '.' as missing."""
    try:
        number = float(value)
        return int(number) if number.is_integer() else None
    except (TypeError, ValueError):
        return None


def firm_key(firm):
    permno = integer(firm["crsp_perm"])
    year = integer(firm["fiscalyear"])
    if year is None:
        for fmt in ("%m/%d/%y", "%Y-%m-%d", "%m/%d/%Y"):
            try:
                year = datetime.strptime(firm["fiscalend"], fmt).year
                break
            except ValueError:
                pass
    if permno and permno > 0 and year and 1926 <= year <= date.today().year:
        return permno, year
    return None


def annual_returns(monthly):
    """Compound (PERMNO, date, return) rows; missing observations propagate."""
    gross_returns, missing, seen = {}, set(), set()
    for permno, month, ret in monthly:
        observation = (permno, month.year, month.month)
        if observation in seen:
            raise ValueError("Duplicate CRSP monthly observations; CSV was not updated.")
        seen.add(observation)
        key = (permno, month.year)
        gross_returns.setdefault(key, 1.0)
        if ret is None or not isfinite(float(ret)) or float(ret) < -1:
            missing.add(key)
        else:
            gross_returns[key] *= 1 + float(ret)
    return {key: None if key in missing else gross - 1
            for key, gross in gross_returns.items()}


def calculate_returns(monthly):
    """Return annual values plus coverage diagnostics for audit output."""
    annual = annual_returns(monthly)
    grouped = defaultdict(list)
    for permno, month, ret in monthly:
        grouped[(permno, month.year)].append((month.month, ret))
    results = {}
    for key, observations in grouped.items():
        months = sorted(month for month, ret in observations)
        value = annual[key]
        status = "complete_year" if len(months) == 12 else "partial_year"
        if value is None:
            status = "missing_monthly_return"
        elif len(months) != months[-1] - months[0] + 1:
            value, status = None, "gap_in_months"
        if value is not None and (not isfinite(value) or value < -1):
            raise ValueError(f"Invalid compounded return for {key}: {value}")
        results[key] = {"value": value, "months": len(months), "status": status}
    return results


def fetch_and_check(db, permnos, years):
    """Download monthly data, then verify compounding independently in SQL."""
    params = {"permnos": tuple(permnos),
              "start": date(min(years), 1, 1), "end": date(max(years), 12, 31)}
    where = "permno IN %(permnos)s AND mthcaldt BETWEEN %(start)s AND %(end)s"
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT permno, mthcaldt, mthret FROM crsp.msf_v2 WHERE " + where
            + " ORDER BY permno, mthcaldt", params,
        )
        monthly = cursor.fetchall()
        cursor.execute(
            """
            SELECT permno, EXTRACT(YEAR FROM mthcaldt)::integer AS year,
                   COUNT(*) AS n_months,
                   CASE WHEN COUNT(*) FILTER (WHERE mthret IS NULL OR mthret < -1) > 0
                        THEN NULL
                        WHEN MIN(mthret) = -1 THEN -1.0
                        ELSE EXP(SUM(CASE WHEN mthret > -1
                                         THEN LN(1.0 + mthret::double precision)
                                    END)) - 1.0 END AS annualreturn
            FROM crsp.msf_v2 WHERE """ + where + " GROUP BY 1, 2",
            params,
        )
        sql_results = {(permno, year): (count, value)
                       for permno, year, count, value in cursor.fetchall()}
    results = calculate_returns(monthly)
    if set(results) != set(sql_results):
        raise ValueError("Python/SQL firm-year coverage differs; batch was not saved.")
    for key, item in results.items():
        count, sql_value = sql_results[key]
        if item["months"] != count:
            raise ValueError(f"Python/SQL month counts differ for {key}.")
        if item["status"] == "gap_in_months":
            continue  # SQL product alone does not detect omitted months.
        value = item["value"]
        if (value is None) != (sql_value is None) or (
            value is not None and not isclose(value, float(sql_value),
                                              rel_tol=1e-8, abs_tol=1e-10)
        ):
            raise ValueError(f"Python/SQL returns differ for {key}; batch was not saved.")
    return results


def save_firms(firms, fields, expected_bytes):
    """Update both financial CSVs, rejecting concurrent changes."""
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    writer.writerows(firms)
    output = buffer.getvalue().encode("utf-8")
    if CSV.read_bytes() != expected_bytes:
        raise RuntimeError("CSV changed during this run; refusing to overwrite it.")
    return save_financials(CSV, output, expected_bytes=expected_bytes)


def diagnose_missing(db, keys):
    """Show source coverage and flags for unresolved IPO/post-IPO returns."""
    if not keys:
        return
    permnos = tuple(sorted({permno for permno, year in keys}))
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT permno, mthcaldt, mthret, mthretflg FROM crsp.msf_v2 "
            "WHERE permno IN %(permnos)s ORDER BY permno, mthcaldt",
            {"permnos": permnos},
        )
        records = cursor.fetchall()
    by_permno = defaultdict(list)
    for permno, month, ret, flag in records:
        by_permno[permno].append((month, ret, flag))
    for permno, year in sorted(keys):
        history = by_permno[permno]
        if not history:
            print(f"  Unresolved PERMNO {permno}, {year}: no monthly CRSP history "
                  "for this identifier; check the PERMNO mapping.", flush=True)
            continue
        period = [(month, ret, flag) for month, ret, flag in history if month.year == year]
        print(f"  Unresolved PERMNO {permno}, {year}: CRSP coverage "
              f"{history[0][0]} through {history[-1][0]}.", flush=True)
        if not period:
            print("    No CRSP observations in the requested calendar year.", flush=True)
        else:
            for month, ret, flag in period:
                print(f"    {month}: mthret={ret}, mthretflg={flag}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", help="WRDS username; otherwise prompt")
    parser.add_argument("--connect-timeout", type=int, default=120,
                        help="Connection timeout in seconds (default: 120, allowing time for Duo)")
    parser.add_argument("--limit", type=int, help="Test only the first N distinct usable PERMNOs")
    parser.add_argument("--batch-size", type=int, default=10, help="PERMNOs per checked batch")
    parser.add_argument("--permnos", type=int, nargs="+", help="Restrict the run to these PERMNOs")
    parser.add_argument("--dry-run", action="store_true", help="Query and check without writing")
    parser.add_argument("--details", action="store_true", help="Print each requested firm-year result")
    parser.add_argument("--summary", action="store_true", help="Summarize the CSV without connecting")
    args = parser.parse_args()
    if args.connect_timeout <= 0 or args.batch_size <= 0 or (args.limit is not None and args.limit <= 0):
        parser.error("Timeout, batch size, and limit must be positive")

    # Keep identifiers, blanks, and all unrelated columns as strings.
    expected_bytes = CSV.read_bytes()
    reader = csv.DictReader(io.StringIO(expected_bytes.decode("utf-8-sig"), newline=""))
    fields = reader.fieldnames
    required = {"crsp_perm", "fiscalyear", "fiscalend", "annualreturn"}
    if not fields or not required.issubset(fields):
        parser.error(f"CSV must contain {sorted(required)}")
    firms = list(reader)
    # Request the full sample window even when no statement row exists.
    # Standalone calendar-return rows do not shift with fiscal-year assignment.
    existing_keys = {firm_key(firm) for firm in firms}
    templates = {}
    for firm in firms:
        permno = integer(firm.get('crsp_perm'))
        ipo_year = integer(firm.get('offeryear'))
        if permno and ipo_year:
            templates.setdefault((permno, ipo_year), firm)
    period_fields = {'yrsinceipo','fiscalend','fiscalyear','annualreturn',
                     'revenue','opincome','opmargin','netincome','totassets',
                     'totliabilities','equity','opcashflow','capex','freecashflow',
                     'period_start','period_type','wide_selected',
                     'annualreturn_calendar_year','logassets_tm1','firm_age_ipo'}
    for (permno, ipo_year), template in templates.items():
        for year in range(ipo_year - 3, ipo_year + 6):
            if (permno, year) in existing_keys:
                continue
            firm = {field: '' if field in period_fields else template.get(field, '')
                    for field in fields}
            firm.update(fiscalyear=str(year),period_type='calendar_return',
                        yrsinceipo=str(year-ipo_year),wide_selected='1',
                        annualreturn_calendar_year=str(year))
            firms.append(firm)
            existing_keys.add((permno, year))
    keys = [firm_key(firm) for firm in firms]
    valid = [key for key in keys if key is not None]
    filled = sum(bool(firm["annualreturn"].strip()) for firm in firms)
    print(f"Input: {len(firms):,} rows; {len(set(valid)):,} usable PERMNO/year pairs; "
          f"{filled:,} populated returns; {len(firms) - len(valid):,} rows without a usable key.",
          flush=True)
    if args.summary:
        return
    if not valid:
        raise ValueError("No valid PERMNO/year pairs; CSV was not updated.")
    permnos = list(dict.fromkeys(permno for permno, year in valid))
    if args.permnos:
        permnos = [permno for permno in permnos if permno in args.permnos]
    if args.limit:
        permnos = permnos[:args.limit]
    if not permnos:
        parser.error("No usable PERMNOs matched this selection")

    try:
        import psycopg2
    except ImportError:
        parser.error("Install the driver first: python3 -m pip install psycopg2-binary")

    username = args.username or input("WRDS username: ").strip()
    # libpq can use an existing .pgpass without exposing it or creating one.
    passfile = Path(os.environ.get("PGPASSFILE", str(Path.home() / ".pgpass")))
    password = os.environ.get("PGPASSWORD")
    if password is None and not passfile.is_file():
        password = getpass("WRDS password: ")
    print(f"Connecting to WRDS (timeout {args.connect_timeout}s). "
          "If you receive a Duo push, approve it on your phone.", flush=True)
    try:
        db = psycopg2.connect(
            host="wrds-pgdata.wharton.upenn.edu", port=9737, dbname="wrds",
            user=username, password=password,
            sslmode="require", connect_timeout=args.connect_timeout,
            options="-c statement_timeout=180000",
        )
    except psycopg2.OperationalError as error:
        raise SystemExit(
            "WRDS connection failed before downloading; CSV was not updated.\n"
            "Complete WRDS website/Duo login on the same computer and network, then retry.\n"
            "If it still times out, check network/VPN access to port 9737.\n"
            f"Database error: {error}"
        ) from None
    finally:
        del password
    counts, changed, checked = Counter(), 0, 0
    ipo_years = {}
    for firm, key in zip(firms, keys):
        year = integer(firm.get("offeryear"))
        if key is not None and year is not None:
            ipo_years[key] = min(ipo_years.get(key, year), year)
    total_batches = (len(permnos) + args.batch_size - 1) // args.batch_size
    try:
        for start in range(0, len(permnos), args.batch_size):
            batch = set(permnos[start:start + args.batch_size])
            batch_keys = sorted({key for key in valid if key[0] in batch})
            number = start // args.batch_size + 1
            print(f"Batch {number}/{total_batches}: fetching and checking {len(batch)} PERMNOs, "
                  f"{len(batch_keys)} requested years...", flush=True)
            results = fetch_and_check(db, sorted(batch), [key[1] for key in batch_keys])
            unresolved = set()
            for key in batch_keys:
                item = results.get(key, {"value": None, "months": 0, "status": "no_crsp_observations"})
                counts[item["status"]] += 1
                checked += 1
                if args.details:
                    print(f"  PERMNO {key[0]} year {key[1]}: {item['value']} "
                          f"({item['status']}, {item['months']} months)", flush=True)
                if item["value"] is None and (
                    item["months"] > 0 or key[1] >= ipo_years.get(key, date.today().year + 1)
                ):
                    unresolved.add(key)
            diagnose_missing(db, unresolved)
            for firm, key in zip(firms, keys):
                if key is None or key[0] not in batch:
                    continue
                value = results.get(key, {}).get("value")
                text = "" if value is None else f"{value:.10g}"
                previous = firm["annualreturn"].strip()
                same = previous == text
                if previous and text:
                    same = isclose(float(previous), value, rel_tol=1e-8, abs_tol=1e-10)
                changed += not same
                if not same:
                    firm["annualreturn"] = text
            if not args.dry_run:
                expected_bytes = save_firms(firms, fields, expected_bytes)
            print(f"Batch {number} verified. "
                  + ("Dry run; no writes." if args.dry_run else "Saved long and wide CSVs."), flush=True)
    finally:
        db.close()
    filled = sum(bool(firm["annualreturn"].strip()) for firm in firms)
    print(f"Checked {checked:,} requested firm-years across {len(permnos)} PERMNOs: {dict(counts)}")
    print(f"{'Would change' if args.dry_run else 'Changed'} {changed:,} rows; "
          f"{filled:,}/{len(firms):,} rows {'would have' if args.dry_run else 'have'} returns.")
    print("No CRSP observations is a data-availability result, not a zero return. "
          "Partial-year returns are not annualized.")


if __name__ == "__main__":
    main()
