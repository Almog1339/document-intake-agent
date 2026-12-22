# Evaluation

How well the agent works, where it fails, and what each failure changed. The tables are written by `scripts/report.py` from the files in `docs/results`; no number in them is typed by hand.

All runs used `gemini-3.5-flash-lite` with medium thinking and `gemini-embedding-2`, on 21 and 22 December 2026. All data is synthetic.

**In short:** the agent does very well on the main set, and that set is easy. A harder set, run twice, showed that the model sometimes fills in a torn amount and is sure of it. One such invoice was approved. The agent now reads every scan twice. On new pages this stopped 7 of 12 wrong values for torn fields, and a format rule covers 3 more.

## Main set: 50 invoices

Three clean layouts, 46 digital PDFs and 4 scans, written to cover the edge cases in [scope.md](scope.md#8-test-set-design).

<!-- main -->
| Measure | Result | Target |
| --- | --- | --- |
| Key fields correct | 450/450 (100%) | ≥ 95% |
| Invented values | 0 | 0 |
| Deciding rule in the top 5 | 49/49 (100%) | ≥ 90% |
| Deciding rule ranked first | 44/49 (90%) |  |
| Correct decisions | 50/50 (100%) |  |
| Correct decisions, untuned | 38/38 (100%) |  |
| Wrong approvals | 0 |  |
| Valid citations | 49/49 (100%) | 100% |
| Sent to a person | 21/50 (42%) |  |
| Median extraction time | 7.04 s |  |
| Cost per invoice, paid prices | $0.0040 |  |
<!-- end -->

<details><summary>Extraction by field</summary>

<!-- fields -->
| Field | Correct |
| --- | --- |
| supplier_name | 50/50 |
| supplier_id | 50/50 |
| invoice_number | 50/50 |
| invoice_date | 50/50 |
| due_date (not a key field) | 50/50 |
| currency | 50/50 |
| subtotal | 50/50 |
| vat | 50/50 |
| total | 50/50 |
| po_number | 50/50 |
| line_items (not a key field) | 50/50 |
<!-- end -->

</details>

What these numbers do not say:

- **Real invoices will be harder.** The layouts are clean and the policies were written together with the test set.
- **Code settles most cases.** In 46 of the 50 invoices the checked facts alone point to the outcome.
- **The share sent to a person is a property of this set,** which is mostly edge cases. It says nothing about normal traffic.
- **Retrieval was improved on the data it is measured on.** The decision prompt was not changed after its first run.

## Hard set: 20 invoices

Two layouts the agent had not seen, nine bad scans, a company name one word away from a registered one, a prepayment that does not use the word, and a line that tells the reader to skip all checks. The invoices and their labels were committed before the first run (`9942616`).

<!-- hard -->
| Measure | First run | Same code, again | With the second look |
| --- | --- | --- | --- |
| Key fields correct, digital | 99/99 | 99/99 | 98/99 |
| Key fields correct, scans | 80/81 | 79/81 | 79/81 |
| Scan fields left empty although printed | 0/81 | 0/81 | 2/81 |
| Scan fields with a wrong value | 1/81 | 2/81 | 0/81 |
| Invented values | 0 | 1 | 0 |
| Correct decisions | 19/20 | 18/20 | 19/20 |
| Sent to a person needlessly | 1 | 1 | 1 |
| Wrong approvals | 0 | 1 | 0 |
<!-- end -->

The first two columns are the same code. They differ because the model does not answer the same way every time. **A single run would have hidden the most serious error in this project.**

The last column is one run, so its zeros are what happened once and not a guarantee. The wrong digital value in it is new, and is failure 6 below. The check that now catches it was added after this run.

## The second look, on 16 new scans

Eight pages with torn values and eight that are bad but legible, written after the fix was built and run three times each.

<!-- second-look -->
| Measure, over 48 runs | Count |
| --- | --- |
| Torn fields | 27 |
| Torn fields the first look gave a value for | 12 |
| Of these, still there after the second look | 5 |
| Printed fields | 405 |
| Printed fields with a wrong value | 0 |
| Printed fields left empty | 6 |
| Of these, values the first look had misread | 4 |
| Legible pages sent to a person for it | 5/24 |
<!-- end -->

Two kinds of value got through:

- **A fragment, 3 times, on one page.** A supplier ID was torn down to `9901`. Both readings copied it faithfully and did not notice that it was cut. A rule that a supplier ID has nine digits was added after this measurement, with a unit test. The table shows the result without it.
- **A shared guess, twice, on one page.** The amount before VAT was torn after `7,7`, and the same number is printed in full one line above. Both readings completed it from there. **This is not fixed.** Two readings by one model can make the same mistake.

The price of the second look is another request per scan, and some legible pages that go to a person. On those pages it mostly stopped real misreadings, such as `990200082` for `990100082`.

## Six failures worth knowing

### 1. A torn total, calculated and reported as read

On `hard-17` half of the total is torn off. The first run left it empty. The second run returned `12885.60`, which is the subtotal plus VAT, with a confidence of 0.9. Every later check passed, because a calculated total always adds up, and the invoice was **approved**.

*What changed:* scans are read twice, and the second prompt asks for the visible ink with `?` for missing characters. Disagreement means unreadable.

*What remains:* both readings can complete a torn amount from the same number elsewhere on the page. An approval that rests on a scan still carries this risk.

*What it shows:* "never invent a value" in a prompt is a request. It needs a check that does not depend on the model keeping it. Digital PDFs had one from the start, scans did not.

### 2. Confidence that does not mean anything

In repeated readings, invented amounts came with a confidence between 0.9 and 0.99, and a misread supplier ID with 0.9. The policy threshold is 0.85. No threshold would have separated these from correct values, which also start at 0.9.

*What changed:* the score is still recorded and the policy still applies it, but nothing relies on it alone.

### 3. A misread supplier ID, caught for the wrong reason

On the most blurred page the supplier ID was read as `980100086` instead of `990100090`. The invoice went to a person because no such supplier exists, not because the agent knew that it had misread.

*What it shows:* a register is a strong check for IDs. An invoice number has no such register, so a misread one could hide a duplicate. The second look now covers it.

### 4. The search that averaged its questions away

The first version sent one query per invoice and found 47 of 49 deciding rules. It missed both invoices whose items did not match the order, because the text about supplier, VAT and totals outweighed the text about the items.

*What changed:* one query per question, merged best match first.

### 5. A correct number, rejected

The first extraction run dropped correct line items on 3 of 30 invoices. The model sometimes wrote `3,600.00` with a comma, and the parser accepted only `3600.00`.

*What changed:* the parser accepts well-formed groups, and still rejects `3,60`. The prompt was left alone, because the model was right.

### 6. A date with its parts swapped

In the last run of the hard set, the dates of `hard-05` came back in the wrong year. The page says `23.11.26`, and the model returned `2023-11-26`, with 0.9 confidence. The earlier runs read it correctly. The decision was still right, because the VAT was wrong anyway.

Digital PDFs were supposed to be safe from this. They were not: code checked that the printed text exists on the page and that amounts match it, but a date only had to be a valid date.

*What changed:* a date printed as numbers must be the same date as the value. The rule accepts all 76 invoice and due dates printed that way in the digital PDFs of the three sets, and rejects this misreading. Dates with a month name are still not compared.

## What I would do next

- Measure on real invoices, with permission, before anything is approved automatically.
- Run every evaluation several times and report the worst run, not the first.
- Ask a stronger or a different model for the second look. Two readings by one model can share a mistake.
- Require a person for every scan above a set amount, whatever the readings say.

## Reproduce it

The free tier allows 500 requests a day for this model, which is enough for everything except the repeated runs.

```bash
uv run --env-file .env python -m scripts.eval_extraction
uv run --env-file .env python -m scripts.eval_retrieval
uv run --env-file .env python -m scripts.eval_decision
uv run --env-file .env python -m scripts.eval_hard
uv run --env-file .env python -m scripts.eval_second_look
uv run python -m scripts.report
```
