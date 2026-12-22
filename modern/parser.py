"""Parse mainframe-style fixed-width loan records into typed Python values.

Every record either becomes a clean, typed loan or a reject with one or more reasons.
Nothing is silently dropped and nothing is silently "fixed": that is the whole point of a
migration parser, because a bank must be able to account for every record it received.

Rules this parser enforces (each has a reason code, listed in REASONS):
  * a record is exactly 80 characters of printable ASCII
  * numeric fields are digits only (COBOL unsigned DISPLAY): no spaces, signs or letters
  * implied decimals are applied exactly with Decimal, never float
  * ORIG-DATE is a real calendar date in YYYYMMDD form, not after the as-of date
  * STATUS is a known code and agrees with DAYS-PAST-DUE (D means 30+ days late)
  * FILLER is blank
  * LOAN-ID is unique within the file
"""

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from modern.layout import (
    DELINQUENCY_BUCKETS,
    DELINQUENT_DAYS,
    FIELD_BY_NAME,
    FIELDS,
    RECORD_LENGTH,
    STATUS_CODES,
)

REASONS = {
    "BAD_LENGTH": "record is not exactly 80 characters",
    "BAD_ENCODING": "record contains non-ASCII or control characters",
    "NON_NUMERIC": "numeric field contains something other than digits 0-9",
    "BAD_DATE": "date field is not a real YYYYMMDD calendar date",
    "FUTURE_DATE": "date is after the file's as-of date",
    "BAD_CODE": "code field holds a value that is not in the code table",
    "STATUS_DPD_MISMATCH": "STATUS disagrees with DAYS-PAST-DUE (D means 30+ days late)",
    "FILLER_NOT_BLANK": "reserved FILLER area is not blank (trailing garbage)",
    "BAD_VALUE": "value is outside the allowed business range",
    "DUPLICATE_LOAN_ID": "LOAN-ID already appeared earlier in the file",
}

# Strict: ASCII digits only. str.isdigit() would also accept characters like "²".
_DIGITS = re.compile(r"[0-9]+")
_PRINTABLE_ASCII = re.compile(r"[ -~]*")


class FieldError(ValueError):
    """A single field failed validation."""

    def __init__(self, code: str, field_name: str, detail: str):
        super().__init__(f"{code} {field_name}: {detail}")
        self.code = code
        self.field_name = field_name
        self.detail = detail


# --- field-level conversions -------------------------------------------------------------

def slice_fields(record: str) -> Dict[str, str]:
    """Cut a record into raw field strings using the layout's 1-based columns."""
    return {f.name: f.slice(record) for f in FIELDS}


def parse_unsigned(raw: str, field_name: str = "field") -> int:
    """Parse a COBOL unsigned DISPLAY number (PIC 9(n)): digits only, zero-padded."""
    if not _DIGITS.fullmatch(raw):
        raise FieldError("NON_NUMERIC", field_name, f"{raw!r} is not all digits")
    return int(raw)


def parse_implied_decimal(raw: str, decimals: int, field_name: str = "field") -> Decimal:
    """Apply an implied decimal point: '00001234567' with 2 decimals -> Decimal('12345.67').

    The decimal point is never stored in the file; the PIC clause (the V in 9(9)V99) says
    where it goes. Decimal.scaleb shifts the point exactly, with no float rounding error.
    """
    digits = parse_unsigned(raw, field_name)
    return Decimal(digits).scaleb(-decimals)


def parse_date(raw: str, field_name: str = "date") -> date:
    """Parse YYYYMMDD into a date, rejecting impossible dates such as 20230231."""
    if len(raw) != 8 or not _DIGITS.fullmatch(raw):
        raise FieldError("BAD_DATE", field_name, f"{raw!r} is not 8 digits")
    try:
        return date(int(raw[0:4]), int(raw[4:6]), int(raw[6:8]))
    except ValueError as exc:
        raise FieldError("BAD_DATE", field_name, f"{raw!r} is not a real date ({exc})") from None


def decode_status(code: str) -> str:
    """Decode the one-letter STATUS code into its meaning."""
    try:
        return STATUS_CODES[code]
    except KeyError:
        raise FieldError("BAD_CODE", "status", f"{code!r} is not one of {sorted(STATUS_CODES)}") from None


def delinquency_bucket(days_past_due: int) -> str:
    for low, high, label in DELINQUENCY_BUCKETS:
        if low <= days_past_due <= high:
            return label
    raise FieldError("BAD_VALUE", "days_past_due", f"{days_past_due} is outside every bucket")


# --- record-level parsing ----------------------------------------------------------------

@dataclass
class Reject:
    line_number: int
    raw_record: str
    reasons: List[Tuple[str, str]]          # (code, detail)
    principal_balance: Optional[Decimal]     # None when the principal itself was unreadable

    @property
    def reason_codes(self) -> List[str]:
        return [code for code, _ in self.reasons]


@dataclass
class ParseResult:
    source: str
    as_of: date
    records_read: int = 0
    loans: List[dict] = field(default_factory=list)
    rejects: List[Reject] = field(default_factory=list)

    @property
    def principal_loaded(self) -> Decimal:
        return sum((loan["principal_balance"] for loan in self.loans), Decimal("0"))

    @property
    def principal_rejected(self) -> Decimal:
        return sum((r.principal_balance for r in self.rejects if r.principal_balance is not None), Decimal("0"))

    @property
    def unreadable_principal_count(self) -> int:
        return sum(1 for r in self.rejects if r.principal_balance is None)


def _readable_principal(record: str) -> Optional[Decimal]:
    """Best-effort read of PRINCIPAL-BAL, used only for reconciling rejects."""
    f = FIELD_BY_NAME["principal_balance"]
    raw = f.slice(record)
    if len(raw) != f.length:
        return None
    try:
        return parse_implied_decimal(raw, f.decimals)
    except FieldError:
        return None


def parse_record(record: str, as_of: date) -> Tuple[Optional[dict], List[Tuple[str, str]]]:
    """Parse one record. Returns (loan, []) on success or (None, reasons) on failure.

    It collects every problem it can find rather than stopping at the first, so the
    rejects file tells an operations analyst everything wrong with a record in one pass.
    """
    reasons: List[Tuple[str, str]] = []

    if not _PRINTABLE_ASCII.fullmatch(record):
        reasons.append(("BAD_ENCODING", "record has non-printable or non-ASCII characters"))
    if len(record) != RECORD_LENGTH:
        reasons.append(("BAD_LENGTH", f"{len(record)} characters, expected {RECORD_LENGTH}"))
        # Columns cannot be trusted if the record is the wrong length: stop here.
        return None, reasons

    raw = slice_fields(record)
    loan: dict = {}

    def attempt(name, fn):
        try:
            loan[name] = fn()
        except FieldError as exc:
            reasons.append((exc.code, f"{exc.field_name}: {exc.detail}"))

    for f in FIELDS:
        if f.kind == "num":
            if f.decimals:
                attempt(f.name, lambda f=f: parse_implied_decimal(raw[f.name], f.decimals, f.name))
            else:
                attempt(f.name, lambda f=f: parse_unsigned(raw[f.name], f.name))
    attempt("orig_date", lambda: parse_date(raw["orig_date"], "orig_date"))
    loan["status_code"] = raw["status"]
    attempt("status", lambda: decode_status(raw["status"]))

    if raw["filler"].strip():
        reasons.append(("FILLER_NOT_BLANK", f"filler holds {raw['filler'].strip()!r}"))

    # Cross-field and business-range checks, only when the inputs parsed.
    if "orig_date" in loan and loan["orig_date"] > as_of:
        reasons.append(("FUTURE_DATE", f"orig_date {loan['orig_date']} is after as-of {as_of}"))
    if "term_months" in loan and loan["term_months"] == 0:
        reasons.append(("BAD_VALUE", "term_months: term of 0 months"))
    if "days_past_due" in loan and "status" in loan:
        expected = "D" if loan["days_past_due"] >= DELINQUENT_DAYS else "A"
        if loan["status_code"] != expected:
            reasons.append((
                "STATUS_DPD_MISMATCH",
                f"status {loan['status_code']!r} with {loan['days_past_due']} days past due (expected {expected!r})",
            ))
    if "days_past_due" in loan:
        attempt("delinquency_bucket", lambda: delinquency_bucket(loan["days_past_due"]))

    if reasons:
        return None, reasons
    return loan, []


def parse_lines(lines: List[str], source: str, as_of: date) -> ParseResult:
    result = ParseResult(source=source, as_of=as_of)
    seen_ids: Dict[int, int] = {}
    for line_number, record in enumerate(lines, start=1):
        result.records_read += 1
        loan, reasons = parse_record(record, as_of)
        if loan is not None:
            first = seen_ids.get(loan["loan_id"])
            if first is not None:
                reasons = [("DUPLICATE_LOAN_ID", f"loan_id {loan['loan_id']} first seen on line {first}")]
                loan = None
            else:
                seen_ids[loan["loan_id"]] = line_number
        if loan is None:
            result.rejects.append(Reject(line_number, record, reasons, _readable_principal(record)))
        else:
            loan["source_line"] = line_number
            result.loans.append(loan)
    return result


def read_records(path: Path) -> List[str]:
    """Read a fixed-width file into records.

    Read as bytes and decode as latin-1 so that a stray non-ASCII byte becomes a visible
    BAD_ENCODING reject instead of crashing the whole run. A trailing CR (a file that
    passed through Windows) is removed; a final empty line is not a record.
    """
    data = Path(path).read_bytes().decode("latin-1")
    lines = data.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def parse_file(path: Path, as_of: date) -> ParseResult:
    return parse_lines(read_records(path), str(path), as_of)
