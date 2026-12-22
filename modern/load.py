"""Write a ParseResult to the modern schema (SQLite + JSON + rejects CSV) and reconcile it.

Money is stored as INTEGER cents and the interest rate as an INTEGER count of 0.00001
units (the file's own precision), so SQLite never stores money as a binary float.
A view, loans_readable, shows dollars and percentages for people.
"""

import csv
import hashlib
import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Optional

from modern.layout import SYNTHETIC_NOTICE
from modern.parser import REASONS, ParseResult

SCHEMA = """
CREATE TABLE run_metadata (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE loans (
    loan_id               INTEGER PRIMARY KEY,
    customer_id           INTEGER NOT NULL,
    principal_cents       INTEGER NOT NULL CHECK (principal_cents >= 0),
    annual_rate_e5        INTEGER NOT NULL CHECK (annual_rate_e5 >= 0),   -- 6500 = 0.06500 = 6.5%
    term_months           INTEGER NOT NULL CHECK (term_months > 0),
    monthly_payment_cents INTEGER NOT NULL CHECK (monthly_payment_cents >= 0),
    days_past_due         INTEGER NOT NULL CHECK (days_past_due >= 0),
    status_code           TEXT    NOT NULL CHECK (status_code IN ('A', 'D')),
    status                TEXT    NOT NULL,
    delinquency_bucket    TEXT    NOT NULL,
    orig_date             TEXT    NOT NULL,   -- ISO 8601, YYYY-MM-DD
    source_line           INTEGER NOT NULL
);

CREATE TABLE rejects (
    line_number    INTEGER PRIMARY KEY,
    reason_codes   TEXT NOT NULL,
    reason_detail  TEXT NOT NULL,
    principal_cents INTEGER,                 -- NULL when the principal itself was unreadable
    raw_record     TEXT NOT NULL
);

CREATE VIEW loans_readable AS
SELECT loan_id,
       customer_id,
       principal_cents / 100.0        AS principal_dollars,
       annual_rate_e5 / 1000.0        AS annual_rate_pct,
       term_months,
       monthly_payment_cents / 100.0  AS monthly_payment_dollars,
       days_past_due,
       status,
       delinquency_bucket,
       orig_date
FROM loans;
"""


def to_cents(amount: Decimal) -> int:
    cents = amount * 100
    if cents != cents.to_integral_value():
        raise ValueError(f"{amount} has more than 2 decimal places")
    return int(cents)


def to_e5(rate: Decimal) -> int:
    scaled = rate.scaleb(5)
    if scaled != scaled.to_integral_value():
        raise ValueError(f"{rate} has more than 5 decimal places")
    return int(scaled)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def metadata(result: ParseResult) -> dict:
    return {
        "synthetic": "true",
        "notice": SYNTHETIC_NOTICE,
        "source_file": Path(result.source).name,
        "source_sha256": file_sha256(Path(result.source)) if Path(result.source).exists() else "",
        "as_of_date": result.as_of.isoformat(),
        "records_read": str(result.records_read),
        "records_loaded": str(len(result.loans)),
        "records_rejected": str(len(result.rejects)),
    }


def write_sqlite(result: ParseResult, path: Path) -> None:
    path = Path(path)
    if path.exists():
        path.unlink()   # each run rebuilds the database from the source file
    con = sqlite3.connect(path)
    try:
        con.executescript(SCHEMA)
        con.executemany("INSERT INTO run_metadata VALUES (?, ?)", metadata(result).items())
        con.executemany(
            "INSERT INTO loans VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    loan["loan_id"],
                    loan["customer_id"],
                    to_cents(loan["principal_balance"]),
                    to_e5(loan["annual_rate"]),
                    loan["term_months"],
                    to_cents(loan["monthly_payment"]),
                    loan["days_past_due"],
                    loan["status_code"],
                    loan["status"],
                    loan["delinquency_bucket"],
                    loan["orig_date"].isoformat(),
                    loan["source_line"],
                )
                for loan in result.loans
            ],
        )
        con.executemany(
            "INSERT INTO rejects VALUES (?,?,?,?,?)",
            [
                (
                    r.line_number,
                    ";".join(r.reason_codes),
                    " | ".join(detail for _, detail in r.reasons),
                    None if r.principal_balance is None else to_cents(r.principal_balance),
                    r.raw_record,
                )
                for r in result.rejects
            ],
        )
        con.commit()
    finally:
        con.close()


def loan_to_json(loan: dict) -> dict:
    """Decimals become strings so no precision is lost to JSON floats."""
    return {
        "loan_id": loan["loan_id"],
        "customer_id": loan["customer_id"],
        "principal_balance": str(loan["principal_balance"]),
        "annual_rate": str(loan["annual_rate"]),
        "term_months": loan["term_months"],
        "monthly_payment": str(loan["monthly_payment"]),
        "days_past_due": loan["days_past_due"],
        "status_code": loan["status_code"],
        "status": loan["status"],
        "delinquency_bucket": loan["delinquency_bucket"],
        "orig_date": loan["orig_date"].isoformat(),
        "source_line": loan["source_line"],
    }


def write_json(result: ParseResult, path: Path) -> None:
    doc = {"metadata": metadata(result), "loans": [loan_to_json(loan) for loan in result.loans]}
    Path(path).write_text(json.dumps(doc, indent=2) + "\n")


def write_rejects(result: ParseResult, path: Path) -> None:
    with open(path, "w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["data_label", "line_number", "reason_codes", "reason_detail", "principal_balance", "raw_record"])
        for r in result.rejects:
            writer.writerow([
                "SYNTHETIC",
                r.line_number,
                ";".join(r.reason_codes),
                " | ".join(detail for _, detail in r.reasons),
                "" if r.principal_balance is None else str(r.principal_balance),
                r.raw_record,
            ])


def sqlite_principal_total(path: Path):
    """Return (principal total, row count) read back from the database itself."""
    con = sqlite3.connect(path)
    try:
        (cents,) = con.execute("SELECT COALESCE(SUM(principal_cents), 0) FROM loans").fetchone()
        (count,) = con.execute("SELECT COUNT(*) FROM loans").fetchone()
    finally:
        con.close()
    return Decimal(cents).scaleb(-2), count


def reconcile(result: ParseResult, db_path: Path, manifest: Optional[dict] = None) -> dict:
    """Prove nothing was lost: every record and every dollar is accounted for."""
    loaded = len(result.loans)
    rejected = len(result.rejects)
    principal_in = result.principal_loaded + result.principal_rejected
    db_total, db_count = sqlite_principal_total(db_path)

    checks = [
        ("read = loaded + rejected", result.records_read == loaded + rejected),
        ("SQLite row count = loaded", db_count == loaded),
        ("SQLite principal total = loaded principal", db_total == result.principal_loaded),
    ]
    if manifest is not None:
        control = manifest["control_totals"]
        checks += [
            ("read = source control count", result.records_read == control["record_count"]),
            ("principal in = source control total", principal_in == Decimal(control["principal_total"])),
            ("unreadable principals = source control",
             result.unreadable_principal_count == control["records_with_unreadable_principal"]),
        ]

    by_reason = {}
    for r in result.rejects:
        for code in r.reason_codes:
            by_reason[code] = by_reason.get(code, 0) + 1

    return {
        "synthetic": True,
        "notice": SYNTHETIC_NOTICE,
        "source_file": Path(result.source).name,
        "records_read": result.records_read,
        "records_loaded": loaded,
        "records_rejected": rejected,
        "principal_in": str(principal_in),
        "principal_loaded": str(result.principal_loaded),
        "principal_rejected": str(result.principal_rejected),
        "rejects_with_unreadable_principal": result.unreadable_principal_count,
        "sqlite_principal_total": str(db_total),
        "rejects_by_reason": dict(sorted(by_reason.items())),
        "checks": [{"check": name, "passed": ok} for name, ok in checks],
        "all_checks_passed": all(ok for _, ok in checks),
    }


def format_summary(rec: dict) -> str:
    money = lambda s: f"${Decimal(s):>16,.2f}"
    lines = [
        "RECONCILIATION SUMMARY  (SYNTHETIC DATA, not real loans)",
        f"  source file            {rec['source_file']}",
        f"  records read           {rec['records_read']:>6}",
        f"  records loaded         {rec['records_loaded']:>6}",
        f"  records rejected       {rec['records_rejected']:>6}",
        f"  principal in           {money(rec['principal_in'])}",
        f"  principal loaded       {money(rec['principal_loaded'])}",
        f"  principal rejected     {money(rec['principal_rejected'])}",
        f"  rejects with unreadable principal: {rec['rejects_with_unreadable_principal']}",
        "  rejects by reason:",
    ]
    for code, n in rec["rejects_by_reason"].items():
        lines.append(f"    {code:<22} {n:>3}  {REASONS[code]}")
    lines.append("  checks:")
    for c in rec["checks"]:
        lines.append(f"    [{'PASS' if c['passed'] else 'FAIL'}] {c['check']}")
    lines.append("  RESULT: " + ("RECONCILED" if rec["all_checks_passed"] else "NOT RECONCILED"))
    return "\n".join(lines)
