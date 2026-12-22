#!/usr/bin/env python3
"""Generate SYNTHETIC loan records in mainframe-style fixed-width format.

SYNTHETIC DATA: every record is made up by this script. There are no real loans,
customers, names, SSNs or account numbers. Customer IDs are random 8-digit numbers.

Records are 80 characters wide, as on a mainframe, with implied decimal points.
The layout is documented in docs/record-layout.md and defined in modern/layout.py.
A fixed seed always gives the same file, byte for byte.

Two kinds of output:
  * clean   (--dirty 0): only valid records. This is legacy/loans.dat, the COBOL input.
  * dirty   (default):   the same clean records with a few deliberately broken records
                         inserted, so the parser's validation has something to catch.

Next to every data file it writes <file>.manifest.json: the SYNTHETIC notice, the seed,
which lines were deliberately broken and why, and the source-side control totals
(record count and total principal) that the parser must reconcile to.

Usage:
    python3 scripts/generate_data.py                       # 200 clean + 8 dirty -> data/raw/loans.dat
    python3 scripts/generate_data.py --dirty 0 --out legacy/loans.dat   # clean COBOL input
    python3 scripts/generate_data.py --count 50 --seed 7 --out /tmp/loans.dat
    python3 scripts/generate_data.py --check data/raw/loans.dat         # parse back and summarize
"""

import argparse
import json
import random
import sys
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modern.layout import FIELD_BY_NAME, RECORD_LENGTH, SYNTHETIC_NOTICE  # noqa: E402

CENT = Decimal("0.01")

# The broken-record kinds, in the order they are injected. Each maps to the reason
# code the parser is expected to give it.
DIRTY_KINDS = [
    ("bad_date", "BAD_DATE"),                     # 31 February
    ("letter_in_principal", "NON_NUMERIC"),       # letter O typed for zero
    ("trailing_garbage", "BAD_LENGTH"),           # junk past column 80
    ("filler_garbage", "FILLER_NOT_BLANK"),       # junk inside the reserved FILLER area
    ("invalid_status", "BAD_CODE"),               # STATUS = X
    ("status_mismatch", "STATUS_DPD_MISMATCH"),   # A with 45 days past due
    ("duplicate_loan_id", "DUPLICATE_LOAN_ID"),   # repeats a loan ID from the clean set
    ("spaces_in_rate", "NON_NUMERIC"),            # numeric field blank-padded, not zero-padded
]


def monthly_payment(principal: Decimal, annual_rate: Decimal, term_months: int) -> Decimal:
    """Standard amortizing payment, rounded half-up to the cent."""
    r = annual_rate / 12
    if r == 0:
        return (principal / term_months).quantize(CENT, rounding=ROUND_HALF_UP)
    factor = (1 + r) ** term_months
    return (principal * r * factor / (factor - 1)).quantize(CENT, rounding=ROUND_HALF_UP)


def to_field(value: Decimal, length: int, decimals: int) -> str:
    """Encode a number as zero-padded digits with an implied decimal point."""
    scaled = int((value * (10 ** decimals)).to_integral_value(rounding=ROUND_HALF_UP))
    text = str(scaled).zfill(length)
    if len(text) > length:
        raise ValueError(f"{value} does not fit in {length} digits")
    return text


def make_loan(rng: random.Random, loan_number: int):
    """Return (record, principal). The order of rng calls must not change: it fixes the data."""
    principal = Decimal(rng.randrange(5_000_00, 750_000_00)) / 100
    annual_rate = Decimal(rng.randrange(3_000, 12_500)) / 100_000   # 3.000% to 12.499%
    term = rng.choice([36, 60, 120, 180, 240, 360])
    payment = monthly_payment(principal, annual_rate, term)
    days_past_due = rng.choices([0, rng.randint(1, 29), rng.randint(30, 120)], weights=[85, 10, 5])[0]
    status = "D" if days_past_due >= 30 else "A"
    orig = date(2015, 1, 1) + timedelta(days=rng.randrange(0, 365 * 11))

    record = (
        to_field(Decimal(10_000_000 + loan_number), 8, 0)
        + to_field(Decimal(rng.randrange(20_000_000, 29_999_999)), 8, 0)
        + to_field(principal, 11, 2)
        + to_field(annual_rate, 6, 5)
        + to_field(Decimal(term), 3, 0)
        + to_field(payment, 9, 2)
        + to_field(Decimal(days_past_due), 3, 0)
        + status
        + orig.strftime("%Y%m%d")
    )
    record = record.ljust(RECORD_LENGTH)
    assert len(record) == RECORD_LENGTH, len(record)
    return record, principal


def _put(record: str, field_name: str, text: str) -> str:
    f = FIELD_BY_NAME[field_name]
    assert len(text) == f.length, (field_name, text)
    return record[:f.start - 1] + text + record[f.end:]


def make_dirty(kind: str, rng: random.Random, loan_number: int, clean_ids):
    """Build one deliberately broken record. Returns (record, principal or None if unreadable)."""
    record, principal = make_loan(rng, loan_number)
    if kind == "bad_date":
        record = _put(record, "orig_date", "20230231")
    elif kind == "letter_in_principal":
        raw = FIELD_BY_NAME["principal_balance"].slice(record)
        record = _put(record, "principal_balance", raw[:3] + "O" + raw[4:])
        principal = None
    elif kind == "trailing_garbage":
        record = record + "**EOF**"
    elif kind == "filler_garbage":
        record = _put(record, "filler", "~~JUNK~~".ljust(23))
    elif kind == "invalid_status":
        record = _put(record, "status", "X")
    elif kind == "status_mismatch":
        record = _put(record, "days_past_due", "045")
        record = _put(record, "status", "A")
    elif kind == "duplicate_loan_id":
        # Line 1 is always clean, so its loan ID is guaranteed to appear earlier in the file.
        record = _put(record, "loan_id", str(clean_ids[0]))
    elif kind == "spaces_in_rate":
        raw = FIELD_BY_NAME["annual_rate"].slice(record)
        record = _put(record, "annual_rate", raw.lstrip("0").rjust(6))
    else:
        raise ValueError(kind)
    return record, principal


def generate(count: int, seed: int, dirty: int):
    """Return (records, manifest). Clean records are identical whatever --dirty is."""
    if not 0 <= dirty <= len(DIRTY_KINDS):
        raise ValueError(f"--dirty must be between 0 and {len(DIRTY_KINDS)}")
    rng = random.Random(seed)
    clean = [make_loan(rng, i) for i in range(1, count + 1)]
    clean_ids = [10_000_000 + i for i in range(1, count + 1)]

    # A separate random stream for the broken records, so they never disturb the clean data.
    dirty_rng = random.Random(seed * 1_000 + 1)
    broken = [
        (kind, expected) + make_dirty(kind, dirty_rng, count + k + 1, clean_ids)
        for k, (kind, expected) in enumerate(DIRTY_KINDS[:dirty])
    ]
    total = count + dirty
    # Spread the broken records through the file at fixed (seeded) positions.
    positions = sorted(dirty_rng.sample(range(1, total), dirty)) if dirty else []

    records, injected = [], []
    clean_iter, broken_iter = iter(clean), iter(broken)
    principal_total, unreadable = Decimal("0"), 0
    for line_number in range(1, total + 1):
        if positions and line_number - 1 == positions[0]:
            positions.pop(0)
            kind, expected, record, principal = next(broken_iter)
            injected.append({"line": line_number, "kind": kind, "expected_reason": expected})
        else:
            record, principal = next(clean_iter)
        records.append(record)
        if principal is None:
            unreadable += 1
        else:
            principal_total += principal

    manifest = {
        "SYNTHETIC": True,
        "notice": SYNTHETIC_NOTICE,
        "generator": "scripts/generate_data.py",
        "seed": seed,
        "clean_records": count,
        "dirty_records": dirty,
        "record_length": RECORD_LENGTH,
        "layout": "docs/record-layout.md",
        "injected_defects": injected,
        "control_totals": {
            "record_count": total,
            "principal_total": str(principal_total),
            "records_with_unreadable_principal": unreadable,
        },
    }
    return records, manifest


def write(records, manifest, out: Path) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(records) + "\n")
    mpath = out.with_name(out.name + ".manifest.json")
    mpath.write_text(json.dumps(manifest, indent=2) + "\n")
    return mpath


def check(path: Path) -> None:
    from modern.parser import parse_file

    result = parse_file(path, date.today())
    print(f"{result.records_read} records read: {len(result.loans)} valid, {len(result.rejects)} rejected")
    print(f"total principal (valid records): ${result.principal_loaded:,.2f}")
    print(f"delinquent (30+ days): {sum(1 for loan in result.loans if loan['status_code'] == 'D')}")
    if result.loans:
        print("first valid record:", result.loans[0])
    for r in result.rejects:
        print(f"  line {r.line_number}: {';'.join(r.reason_codes)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--count", type=int, default=200, help="number of clean records")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--dirty", type=int, default=len(DIRTY_KINDS),
                        help=f"number of deliberately broken records to insert (0-{len(DIRTY_KINDS)})")
    parser.add_argument("--out", type=Path, default=ROOT / "data" / "raw" / "loans.dat")
    parser.add_argument("--check", type=Path, help="parse an existing file and print a summary")
    args = parser.parse_args()

    if args.check:
        check(args.check)
        return

    records, manifest = generate(args.count, args.seed, args.dirty)
    mpath = write(records, manifest, args.out)
    print(f"wrote {len(records)} SYNTHETIC records ({args.count} clean, {args.dirty} deliberately broken) to {args.out}")
    print(f"wrote control file {mpath}")


if __name__ == "__main__":
    main()
