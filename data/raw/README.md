# data/raw — SYNTHETIC input

**Every file here is SYNTHETIC.** It is made by `scripts/generate_data.py` with a fixed seed
(42). No real loans, customers, names, SSNs or account numbers. Customer IDs are random numbers.

- `loans.dat`: 208 fixed-width records (200 clean + 8 deliberately broken), layout in
  `../../docs/record-layout.md`
- `loans.dat.manifest.json`: the control file. SYNTHETIC label, seed, which lines were broken
  on purpose and why, and the source-side control totals the parser must reconcile to.

Rebuild: `python3 scripts/generate_data.py` (byte-identical every time).
