"""Tests for the fixed-width loan parser. Run: python3 -m unittest discover -s tests -v

All data here is SYNTHETIC.
"""

import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modern import layout  # noqa: E402
from modern.parser import (  # noqa: E402
    FieldError,
    decode_status,
    delinquency_bucket,
    parse_date,
    parse_implied_decimal,
    parse_lines,
    parse_record,
    parse_unsigned,
    read_records,
    slice_fields,
)

AS_OF = date(2026, 12, 21)

# The documented example values from docs/record-layout.md, assembled into one record.
GOOD = (
    "10000001"        # 1-8    LOAN-ID
    "24518873"        # 9-16   CUSTOMER-ID
    "00012345067"     # 17-27  PRINCIPAL-BAL  $123,450.67
    "006500"          # 28-33  ANNUAL-RATE    0.06500
    "360"             # 34-36  TERM-MONTHS
    "000078034"       # 37-45  MONTHLY-PMT    $780.34
    "000"             # 46-48  DAYS-PAST-DUE
    "A"               # 49     STATUS
    "20190314"        # 50-57  ORIG-DATE
) + " " * 23          # 58-80  FILLER


def put(record: str, name: str, text: str) -> str:
    f = layout.FIELD_BY_NAME[name]
    return record[:f.start - 1] + text + record[f.end:]


class LayoutTests(unittest.TestCase):
    def test_layout_is_contiguous_and_80_wide(self):
        self.assertEqual(layout.FIELDS[0].start, 1)
        self.assertEqual(layout.FIELDS[-1].end, 80)
        for a, b in zip(layout.FIELDS, layout.FIELDS[1:]):
            self.assertEqual(a.end + 1, b.start, f"gap or overlap between {a.name} and {b.name}")

    def test_layout_matches_documentation_table(self):
        doc = (ROOT / "docs" / "record-layout.md").read_text()
        for f in layout.FIELDS:
            cols = f"{f.start}" if f.length == 1 else f"{f.start}–{f.end}"
            self.assertIn(f"| {cols} | {f.cobol_name} | {f.pic} |", doc, f.name)


class SlicingTests(unittest.TestCase):
    def test_good_record_is_80_chars(self):
        self.assertEqual(len(GOOD), 80)

    def test_slices_each_field_at_documented_columns(self):
        raw = slice_fields(GOOD)
        self.assertEqual(raw["loan_id"], "10000001")
        self.assertEqual(raw["customer_id"], "24518873")
        self.assertEqual(raw["principal_balance"], "00012345067")
        self.assertEqual(raw["annual_rate"], "006500")
        self.assertEqual(raw["term_months"], "360")
        self.assertEqual(raw["monthly_payment"], "000078034")
        self.assertEqual(raw["days_past_due"], "000")
        self.assertEqual(raw["status"], "A")
        self.assertEqual(raw["orig_date"], "20190314")
        self.assertEqual(raw["filler"], " " * 23)

    def test_off_by_one_would_be_caught(self):
        # Column 17 is the first digit of the principal, not the last digit of CUSTOMER-ID.
        self.assertEqual(GOOD[16], "0")
        self.assertEqual(layout.FIELD_BY_NAME["principal_balance"].slice(GOOD)[0], GOOD[16])


class ImpliedDecimalTests(unittest.TestCase):
    def test_money_two_places(self):
        self.assertEqual(parse_implied_decimal("00012345067", 2), Decimal("123450.67"))

    def test_rate_five_places(self):
        self.assertEqual(parse_implied_decimal("006500", 5), Decimal("0.06500"))

    def test_exact_not_float(self):
        # 0.1 + 0.2 != 0.3 in binary floating point; Decimal keeps cents exact.
        total = parse_implied_decimal("00000000010", 2) + parse_implied_decimal("00000000020", 2)
        self.assertEqual(total, Decimal("0.30"))

    def test_zero_and_maximum(self):
        self.assertEqual(parse_implied_decimal("00000000000", 2), Decimal("0"))
        self.assertEqual(parse_implied_decimal("99999999999", 2), Decimal("999999999.99"))

    def test_rejects_letters_spaces_and_signs(self):
        for raw in ["000O0906688", "  6500", "+06500", "-06500", "0065.0", "00６500", "06²500"]:
            with self.subTest(raw=raw):
                with self.assertRaises(FieldError) as ctx:
                    parse_implied_decimal(raw, 5)
                self.assertEqual(ctx.exception.code, "NON_NUMERIC")

    def test_unsigned_integer(self):
        self.assertEqual(parse_unsigned("360"), 360)
        self.assertEqual(parse_unsigned("000"), 0)


class DateTests(unittest.TestCase):
    def test_valid_date(self):
        self.assertEqual(parse_date("20190314"), date(2019, 3, 14))

    def test_leap_day(self):
        self.assertEqual(parse_date("20240229"), date(2024, 2, 29))

    def test_invalid_dates(self):
        for raw in ["20230231", "20230229", "20231301", "20230000", "00000000", "2023-1-1", "        "]:
            with self.subTest(raw=raw):
                with self.assertRaises(FieldError) as ctx:
                    parse_date(raw)
                self.assertEqual(ctx.exception.code, "BAD_DATE")


class CodeDecodingTests(unittest.TestCase):
    def test_status_codes(self):
        self.assertEqual(decode_status("A"), "ACTIVE")
        self.assertEqual(decode_status("D"), "DELINQUENT")

    def test_unknown_status(self):
        for code in ["X", "a", " ", ""]:
            with self.subTest(code=code):
                with self.assertRaises(FieldError) as ctx:
                    decode_status(code)
                self.assertEqual(ctx.exception.code, "BAD_CODE")

    def test_delinquency_buckets(self):
        self.assertEqual(delinquency_bucket(0), "CURRENT")
        self.assertEqual(delinquency_bucket(1), "1-29 DPD")
        self.assertEqual(delinquency_bucket(29), "1-29 DPD")
        self.assertEqual(delinquency_bucket(30), "30-59 DPD")
        self.assertEqual(delinquency_bucket(89), "60-89 DPD")
        self.assertEqual(delinquency_bucket(90), "90+ DPD")
        self.assertEqual(delinquency_bucket(999), "90+ DPD")


class RecordTests(unittest.TestCase):
    def test_good_record_parses_to_typed_values(self):
        loan, reasons = parse_record(GOOD, AS_OF)
        self.assertEqual(reasons, [])
        self.assertEqual(loan["loan_id"], 10000001)
        self.assertEqual(loan["principal_balance"], Decimal("123450.67"))
        self.assertEqual(loan["annual_rate"], Decimal("0.06500"))
        self.assertEqual(loan["monthly_payment"], Decimal("780.34"))
        self.assertEqual(loan["orig_date"], date(2019, 3, 14))
        self.assertEqual(loan["status_code"], "A")
        self.assertEqual(loan["status"], "ACTIVE")
        self.assertEqual(loan["delinquency_bucket"], "CURRENT")

    def assertRejected(self, record, code):
        loan, reasons = parse_record(record, AS_OF)
        self.assertIsNone(loan)
        self.assertIn(code, [c for c, _ in reasons], reasons)

    def test_reject_reasons(self):
        cases = {
            "BAD_LENGTH (trailing garbage)": (GOOD + "**EOF**", "BAD_LENGTH"),
            "BAD_LENGTH (truncated)": (GOOD[:60], "BAD_LENGTH"),
            "BAD_ENCODING": (put(GOOD, "filler", "é" + " " * 22), "BAD_ENCODING"),
            "NON_NUMERIC": (put(GOOD, "principal_balance", "000O0906688"), "NON_NUMERIC"),
            "BAD_DATE": (put(GOOD, "orig_date", "20230231"), "BAD_DATE"),
            "FUTURE_DATE": (put(GOOD, "orig_date", "20990101"), "FUTURE_DATE"),
            "BAD_CODE": (put(GOOD, "status", "X"), "BAD_CODE"),
            "STATUS_DPD_MISMATCH A": (put(GOOD, "days_past_due", "045"), "STATUS_DPD_MISMATCH"),
            "STATUS_DPD_MISMATCH D": (put(GOOD, "status", "D"), "STATUS_DPD_MISMATCH"),
            "FILLER_NOT_BLANK": (put(GOOD, "filler", "~~JUNK~~".ljust(23)), "FILLER_NOT_BLANK"),
            "BAD_VALUE": (put(GOOD, "term_months", "000"), "BAD_VALUE"),
        }
        for label, (record, code) in cases.items():
            with self.subTest(label):
                self.assertRejected(record, code)

    def test_all_reasons_reported_not_just_first(self):
        record = put(put(GOOD, "orig_date", "20230231"), "status", "X")
        _, reasons = parse_record(record, AS_OF)
        self.assertEqual({c for c, _ in reasons}, {"BAD_DATE", "BAD_CODE"})

    def test_duplicate_loan_id_rejects_second_occurrence_only(self):
        result = parse_lines([GOOD, GOOD], "test", AS_OF)
        self.assertEqual(len(result.loans), 1)
        self.assertEqual(result.loans[0]["source_line"], 1)
        self.assertEqual(result.rejects[0].line_number, 2)
        self.assertEqual(result.rejects[0].reason_codes, ["DUPLICATE_LOAN_ID"])
        # The rejected duplicate's principal is still counted, so totals reconcile.
        self.assertEqual(result.principal_rejected, Decimal("123450.67"))

    def test_unreadable_principal_is_counted_separately(self):
        result = parse_lines([put(GOOD, "principal_balance", "000O0906688")], "test", AS_OF)
        self.assertEqual(result.unreadable_principal_count, 1)
        self.assertEqual(result.principal_rejected, Decimal("0"))

    def test_crlf_and_final_newline(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "x.dat"
            p.write_bytes((GOOD + "\r\n" + GOOD + "\r\n").encode("ascii"))
            self.assertEqual(read_records(p), [GOOD, GOOD])


class EndToEndTests(unittest.TestCase):
    """generate -> parse -> load -> reconcile, through the real command-line scripts."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        cls.source = tmp / "raw" / "loans.dat"
        cls.out = tmp / "out"
        gen = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "generate_data.py"), "--out", str(cls.source)],
            capture_output=True, text=True, check=True,
        )
        cls.gen_stdout = gen.stdout
        cls.parse = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "parse_records.py"), str(cls.source),
             "--out", str(cls.out), "--as-of", AS_OF.isoformat()],
            capture_output=True, text=True,
        )
        cls.manifest = json.loads((cls.source.parent / "loans.dat.manifest.json").read_text())
        cls.rec = json.loads((cls.out / "reconciliation.json").read_text())

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_parse_exits_zero_and_reports_reconciled(self):
        self.assertEqual(self.parse.returncode, 0, self.parse.stdout + self.parse.stderr)
        self.assertIn("RESULT: RECONCILED", self.parse.stdout)

    def test_generator_is_reproducible(self):
        with tempfile.TemporaryDirectory() as tmp:
            again = Path(tmp) / "again.dat"
            subprocess.run([sys.executable, str(ROOT / "scripts" / "generate_data.py"), "--out", str(again)],
                           capture_output=True, check=True)
            self.assertEqual(again.read_bytes(), self.source.read_bytes())

    def test_clean_records_match_committed_cobol_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            clean = Path(tmp) / "clean.dat"
            subprocess.run([sys.executable, str(ROOT / "scripts" / "generate_data.py"),
                            "--dirty", "0", "--out", str(clean)], capture_output=True, check=True)
            self.assertEqual(clean.read_bytes(), (ROOT / "legacy" / "loans.dat").read_bytes())

    def test_counts_reconcile(self):
        self.assertEqual(self.rec["records_read"], 208)
        self.assertEqual(self.rec["records_loaded"], 200)
        self.assertEqual(self.rec["records_rejected"], 8)
        self.assertTrue(self.rec["all_checks_passed"], self.rec["checks"])

    def test_principal_reconciles_to_control_total(self):
        p_in = Decimal(self.rec["principal_in"])
        self.assertEqual(p_in, Decimal(self.manifest["control_totals"]["principal_total"]))
        self.assertEqual(p_in, Decimal(self.rec["principal_loaded"]) + Decimal(self.rec["principal_rejected"]))

    def test_exactly_the_injected_defects_are_rejected(self):
        with open(self.out / "rejects.csv", newline="") as fh:
            rows = list(csv.DictReader(fh))
        got = {int(r["line_number"]): r["reason_codes"].split(";") for r in rows}
        expected = {d["line"]: d["expected_reason"] for d in self.manifest["injected_defects"]}
        self.assertEqual(set(got), set(expected))
        for line, code in expected.items():
            self.assertIn(code, got[line], f"line {line}")
        self.assertTrue(all(r["data_label"] == "SYNTHETIC" for r in rows))

    def test_sqlite_types_and_totals(self):
        con = sqlite3.connect(self.out / "loans.sqlite")
        try:
            (count, cents) = con.execute("SELECT COUNT(*), SUM(principal_cents) FROM loans").fetchone()
            self.assertEqual(count, 200)
            self.assertEqual(Decimal(cents).scaleb(-2), Decimal(self.rec["principal_loaded"]))
            types = {row[1]: row[2] for row in con.execute("PRAGMA table_info(loans)")}
            self.assertEqual(types["principal_cents"], "INTEGER")
            self.assertEqual(types["orig_date"], "TEXT")
            (bad,) = con.execute("SELECT COUNT(*) FROM loans WHERE status_code='D' AND days_past_due < 30").fetchone()
            self.assertEqual(bad, 0)
            (n_rejects,) = con.execute("SELECT COUNT(*) FROM rejects").fetchone()
            self.assertEqual(n_rejects, 8)
            meta = dict(con.execute("SELECT key, value FROM run_metadata"))
            self.assertEqual(meta["synthetic"], "true")
        finally:
            con.close()

    def test_json_export_is_labelled_and_exact(self):
        doc = json.loads((self.out / "loans.json").read_text())
        self.assertEqual(doc["metadata"]["synthetic"], "true")
        self.assertIn("SYNTHETIC", doc["metadata"]["notice"])
        self.assertEqual(len(doc["loans"]), 200)
        total = sum(Decimal(loan["principal_balance"]) for loan in doc["loans"])
        self.assertEqual(total, Decimal(self.rec["principal_loaded"]))
        self.assertIsInstance(doc["loans"][0]["principal_balance"], str)  # not a float

    def test_manifest_is_labelled_synthetic(self):
        self.assertIs(self.manifest["SYNTHETIC"], True)
        self.assertIn("SYNTHETIC", self.gen_stdout)

    def test_tampered_file_fails_reconciliation(self):
        """If a record goes missing between source and load, the run must fail loudly."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "loans.dat"
            lines = self.source.read_text().splitlines()
            src.write_text("\n".join(lines[:-1]) + "\n")   # drop the last record
            (tmp / "loans.dat.manifest.json").write_text(json.dumps(self.manifest))
            run = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "parse_records.py"), str(src),
                 "--out", str(tmp / "out"), "--as-of", AS_OF.isoformat()],
                capture_output=True, text=True,
            )
            self.assertEqual(run.returncode, 1)
            self.assertIn("NOT RECONCILED", run.stdout)


if __name__ == "__main__":
    unittest.main()
