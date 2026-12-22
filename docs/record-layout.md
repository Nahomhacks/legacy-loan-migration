# Loan record layout (fixed width, 80 characters)

This is the "contract" between the mainframe-style file and the Python code.
Numbers use an **implied decimal point**, as mainframe files do: `00001234567` in a `9(9)V99`
field means `12345.67`.

| Columns | Field | COBOL PIC | Example | Meaning |
|---|---|---|---|---|
| 1–8 | LOAN-ID | 9(8) | `10000001` | Loan number |
| 9–16 | CUSTOMER-ID | 9(8) | `24518873` | Customer number |
| 17–27 | PRINCIPAL-BAL | 9(9)V99 | `00012345067` | $123,450.67 |
| 28–33 | ANNUAL-RATE | 9V9(5) | `006500` | 0.06500 = 6.5% |
| 34–36 | TERM-MONTHS | 9(3) | `360` | Original term |
| 37–45 | MONTHLY-PMT | 9(7)V99 | `000078034` | $780.34 |
| 46–48 | DAYS-PAST-DUE | 9(3) | `000` | Days late |
| 49 | STATUS | X | `A` | A = active, D = delinquent (30+ days) |
| 50–57 | ORIG-DATE | 9(8) | `20190314` | YYYYMMDD |
| 58–80 | FILLER | X(23) | spaces | Reserved |

## In code, and what the parser enforces

The same table is defined once in `modern/layout.py`; a test checks that every row above still
matches it. All numeric fields are unsigned DISPLAY (plain digits 0–9, zero-padded): no packed
(COMP-3) or signed fields in this layout.

Validation rules (reason codes in the rejects file), from `modern/parser.py`:

| Code | Rule |
|---|---|
| BAD_LENGTH | record is exactly 80 characters |
| BAD_ENCODING | printable ASCII only |
| NON_NUMERIC | numeric fields are digits only: no spaces, signs, letters |
| BAD_DATE / FUTURE_DATE | ORIG-DATE is a real YYYYMMDD date, not after the as-of date |
| BAD_CODE | STATUS is A or D |
| STATUS_DPD_MISMATCH | STATUS = D exactly when DAYS-PAST-DUE ≥ 30 |
| FILLER_NOT_BLANK | FILLER is all spaces |
| BAD_VALUE | TERM-MONTHS > 0 |
| DUPLICATE_LOAN_ID | LOAN-ID is unique; the first occurrence loads, later ones are rejected |
