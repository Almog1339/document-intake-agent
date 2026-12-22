# Enterprise Document Intake Agent: Scope (v1)

Status: approved. Stage 2 added four text-judgement cases and policy section AP-04 §4.5.

All companies, people, identifiers, amounts and policies in this repository are invented. Nothing is taken from a real employer or client.

## 1. Problem

An accounts payable (AP) team receives supplier invoices as PDFs. For each one, a clerk retypes the fields into the ERP, checks supplier, purchase order, VAT and duplicates, and remembers which internal policy applies. The work is slow, typing errors reach the ledger, and the reason for a decision is rarely recorded.

**Primary user:** the AP clerk, who should see only the invoices that need judgement, each with a reason.
**Secondary user:** the AP manager or auditor, who needs to see why any invoice was approved or rejected.

The fictional company is **Tamarisk Works Ltd.**, based in Israel. Documents are in English, the base currency is ILS and VAT is 18%.

## 2. Process

| Step | Before | After |
|---|---|---|
| Read the invoice | Clerk retypes fields | LLM extracts JSON; every field has a status and a confidence |
| Check the facts | Clerk looks up supplier, PO and history | Code computes the facts |
| Apply policy | Clerk relies on memory | Relevant policy sections are retrieved; the LLM decides and quotes one |
| Post to ERP | Clerk types it in | API client posts approved invoices |
| Handle exceptions | Mixed in with everything else | Human queue, each item with a reason |
| Audit | Emails and memory | Structured logs under one correlation ID |

## 3. Scope

**In v1**

- One document type: supplier invoice, PDF, one invoice per file, digital or scanned.
- Extraction, validation, policy retrieval, decision with citation, posting to a mock ERP.
- 50 synthetic invoices with ground truth, 10 synthetic policies, and an evaluation report.
- A public demo that runs sample invoices, with a rate limit.

**Not in v1**

- Other document types, email intake, multi-invoice PDFs, Hebrew documents.
- Currency conversion, payment execution, supplier onboarding.
- A review application for the human queue. V1 records the item and its reason.
- SSO, roles, PII controls and retention. The README will describe these as production work.

## 4. Extraction schema

Every header field, and `line_items` as a whole, is wrapped in the same envelope:

```json
{ "value": "INV-20417", "status": "read", "confidence": 0.98 }
```

| `status` | Meaning | `value` |
|---|---|---|
| `read` | Found on the document | The value |
| `absent` | The document does not contain this field | `null` |
| `unreadable` | The field is there but cannot be read reliably | `null` |

`absent` and `unreadable` are kept apart because they lead to different decisions. An invoice with no PO number is returned to the supplier; an invoice whose PO number is smudged goes to a person.

| Field | Type | Key field | Notes |
|---|---|---|---|
| `supplier_name` | string | yes | |
| `supplier_id` | string | yes | 9 digits. Synthetic IDs all start with `99` |
| `invoice_number` | string | yes | Kept exactly as printed |
| `invoice_date` | date, `YYYY-MM-DD` | yes | |
| `due_date` | date, `YYYY-MM-DD` | no | May be absent |
| `currency` | ISO 4217 code | yes | |
| `subtotal` | decimal string | yes | Before VAT |
| `vat` | decimal string | yes | |
| `total` | decimal string | yes | Including VAT |
| `po_number` | string | yes | |
| `line_items[]` | list | no | `description`, `quantity`, `unit_price`, `line_total` |

Amounts are decimals, never floats. Dates printed as numbers only, such as 12/11/2026, are read day first. The confidence threshold for key fields is **0.85**, a starting value to be tuned on measured results in stage 3.

A failed arithmetic or VAT check does **not** lower extraction confidence. Otherwise an invoice with a real supplier error would look like a bad scan and be routed under the wrong policy.

A scan has no text to compare the answer with, so its key fields are read twice with different questions. Readings that disagree make a field unreadable. This was added in stage 7, after a torn total was invented; see [evaluation.md](evaluation.md).

## 5. Reference data

Small synthetic registers, seeded in stage 2:

- **Suppliers:** `supplier_id`, `name`, `status` (`active` / `blocked`)
- **Purchase orders:** `po_number`, `supplier_id`, `description` (what was ordered), `currency`, `remaining_amount` (including VAT), `status` (`open` / `closed`)
- **Invoice history:** `supplier_id`, `invoice_number`, `invoice_date`, `total`

Evaluation and demo runs start from the same seeded history and do not add to it. Otherwise the second run of any sample would be flagged as a duplicate.

The **processing date is fixed at 2026-12-01** for test data and evaluation, so expected decisions do not drift with the calendar.

## 6. How a decision is made

1. **Code computes facts:** supplier status, PO status and balance, expected VAT, arithmetic, invoice age, duplicate matches, unreadable or low-confidence fields. Two questions need language understanding and are left to the LLM: whether the billed items are what the PO ordered, and whether two differently written supplier names are the same company. Code passes both texts along instead of a verdict.
2. **Retrieval** builds one query per question from the invoice and those facts, merges the results, and returns up to 5 policy sections above a similarity threshold. AP-01 §1.2, the order of precedence, is a standing instruction and is not retrieved.
3. **The LLM decides** `approve`, `reject` or `human_review`, with a reason and an exact quote from one retrieved section.
4. **Code verifies the result.** It can only move a decision to `human_review`, never to `approve`:
   - the quoted text must appear word for word in the cited, retrieved section;
   - `approve` requires every check demanded by the cited approval section to pass (AP-01 §1.1, or AP-04 §4.2 for small purchases without a PO);
   - `reject` requires at least one computed fact that supports a rejection.

No section above the threshold, or no section that covers the case, means `human_review` with an empty citation and that reason stated.

**When several rules apply** (AP-01 §1.2): unreadable data first, then `reject`, then `human_review`, then `approve`. Unreadable data wins because a rejection must not rest on a value the system may have misread.

### Policy index

| ID | Policy | Sections |
|---|---|---:|
| AP-01 | [Standard Invoice Approval](../data/policies/ap-01-standard-invoice-approval.md) | 2 |
| AP-02 | [Approval Limits](../data/policies/ap-02-approval-limits.md) | 2 |
| AP-03 | [Supplier Verification](../data/policies/ap-03-supplier-verification.md) | 3 |
| AP-04 | [Purchase Orders](../data/policies/ap-04-purchase-orders.md) | 5 |
| AP-05 | [VAT and Amount Validation](../data/policies/ap-05-vat-and-amount-validation.md) | 3 |
| AP-06 | [Invoice Dates](../data/policies/ap-06-invoice-dates.md) | 3 |
| AP-07 | [Foreign Currency Invoices](../data/policies/ap-07-foreign-currency-invoices.md) | 2 |
| AP-08 | [Duplicate Invoices](../data/policies/ap-08-duplicate-invoices.md) | 2 |
| AP-09 | [Invoice Completeness](../data/policies/ap-09-invoice-completeness.md) | 2 |
| AP-10 | [Document Quality and Data Confidence](../data/policies/ap-10-document-quality-and-data-confidence.md) | 2 |

## 7. Integration behaviour

- Approved invoices are posted to a mock ERP, which returns a document number.
- **Technical errors** (timeout, HTTP 5xx) are retried with exponential backoff, up to a fixed limit, then go to a person.
- **Business errors** (for example, the ERP blocked the supplier after our register was synced) are not retried. They go to a person with the ERP's explanation.
- Each post carries an idempotency key. If the ERP saved the invoice but the reply timed out, a retry must not create a second document.
- One correlation ID follows the invoice through every log line.

## 8. Test set design

50 invoices. This table is the specification for the stage 2 ground truth. Mandatory edge cases are in **bold**.

| Case | Count | Deciding fact | Section | Decision |
|---|---:|---|---|---|
| Clean invoice | 7 | All checks pass | AP-01 §1.1 | approve |
| Text: items worded differently from the PO | 1 | Same goods, different words | AP-01 §1.1 | approve |
| Text: abbreviated supplier name | 1 | Same company, shorter name | AP-01 §1.1 | approve |
| **Low-quality scan**, still legible | 1 | All key fields at or above threshold | AP-01 §1.1 | approve |
| **Borderline amount**, just below and exactly 50,000.00 | 2 | Total at or below the limit | AP-01 §1.1 | approve |
| **Past date:** due date passed, invoice recent | 1 | Overdue does not block approval | AP-01 §1.1 | approve |
| Small purchase without PO | 2 | Total at or below 1,500.00 | AP-04 §4.2 | approve |
| **Missing PO number** | 3 | PO absent, total above 1,500.00 | AP-04 §4.1 | reject |
| **Wrong VAT** | 3 | VAT is not 18% of subtotal | AP-05 §5.1 | reject |
| Arithmetic error | 1 | Amounts do not add up | AP-05 §5.2 | reject |
| **Duplicate invoice** | 3 | Same supplier and invoice number in history | AP-08 §8.1 | reject |
| Blocked supplier | 1 | Supplier status is blocked | AP-03 §3.2 | reject |
| Future-dated invoice | 1 | Invoice date after processing date | AP-06 §6.2 | reject |
| **Foreign currency**, not accepted | 1 | Currency is not ILS, USD, EUR or GBP | AP-07 §7.2 | reject |
| Mandatory field absent | 1 | No invoice number on the document | AP-09 §9.1 | reject |
| **Borderline amount**, 50,000.01, and one clearly above | 2 | Total above 50,000.00 | AP-02 §2.1 | human_review |
| Very large amount | 1 | Total above 250,000.00 | AP-02 §2.2 | human_review |
| **Unknown supplier** | 2 | Supplier ID not in register | AP-03 §3.1 | human_review |
| Supplier name mismatch | 1 | ID known, name differs | AP-03 §3.3 | human_review |
| Invalid PO | 1 | PO unknown, closed, or another supplier's | AP-04 §4.3 | human_review |
| Invoice exceeds PO | 1 | Total over PO balance by more than 2% | AP-04 §4.4 | human_review |
| Text: billed items not on the PO | 2 | One invoice fully unrelated, one with a single unrelated line | AP-04 §4.5 | human_review |
| Zero VAT on an ILS invoice | 1 | VAT is 0.00 | AP-05 §5.3 | human_review |
| **Past date:** old invoice | 1 | Invoice more than 180 days old | AP-06 §6.1 | human_review |
| Due date before invoice date | 1 | Dates contradict | AP-06 §6.3 | human_review |
| **Foreign currency**, accepted | 2 | Currency is USD, EUR or GBP | AP-07 §7.1 | human_review |
| Suspected duplicate | 1 | Same supplier and total, dates within 7 days | AP-08 §8.2 | human_review |
| Credit note | 1 | Total is zero or negative | AP-09 §9.2 | human_review |
| **Low-quality scan**, 1 or 2 key fields lost | 2 | Key field unreadable or below 0.85 | AP-10 §10.1 | human_review |
| **Low-quality scan**, 3 or more key fields lost | 1 | Most of the document unreadable | AP-10 §10.2 | human_review |
| Advance payment request | 1 | No policy covers prepayment | none | human_review |

Totals: 15 approve, 14 reject, 21 human_review.

- **Text judgement in both directions.** Two of the four text cases should be stopped and two should pass, so a system that escalates every difference in wording does not score well.
- **Deliberate policy gap.** No policy covers advance payments. The system should say so, not stretch the nearest rule. The separate "nothing above the similarity threshold" path will be covered by a stage 4 test, because an ordinary invoice will probably always retrieve something.
- **What unreadable means.** In the AP-10 cases the key fields are physically destroyed: cropped, blotted or covered. The still-legible scan has only noise, skew and low contrast. Ground truth therefore does not depend on how well a model reads a blur.
- **Overlapping rules.** One missing-PO invoice is also above 50,000, and one low-quality scan also has wrong VAT, to test the order in section 6. Ground truth lists every section that applies at the deciding level; citing any of them counts as correct.
- **Edge-heavy on purpose.** The human review rate here says how the system handles hard cases. It is not an estimate of automation in normal traffic, and must not be presented as one.

## 9. Success criteria

| Measure | Definition | Target |
|---|---|---|
| Extraction accuracy | Correct key fields / all key fields, exact match after normalising dates and amounts | ≥ 95% |
| Invented values | Fields that are absent from the document or physically destroyed, but for which a value was returned | 0 |
| Retrieval accuracy | Deciding section is in the top 5, over the 49 invoices that have one | ≥ 90% |
| Top-1 retrieval | Deciding section ranked first, over the same 49. A stricter view, since 5 of 25 sections is a generous window | Reported |
| Valid citations | Quote found word for word in the cited section, over all decisions with a citation | 100% |
| Decision accuracy | Decision equals ground truth | Reported; no target set |
| Wrong approvals | `approve` where ground truth is not `approve` | Reported separately, as the costliest error |
| Human review rate, mean time, cost per document | Measured on the full run | Reported |

Results are published as counts beside percentages (for example 47/50), because on 50 documents one error moves the result by two points. The report also analyses the five most instructive failures. If a target is missed, the real number is published.

## 10. Decisions so far

| Decision | Choice | Alternative and trade-off |
|---|---|---|
| Repository | Separate from the website | One repo would mix Python and Next.js and hide the project |
| Language | English documents, Israeli context | Hebrew is closer to local practice but unreadable to many reviewers |
| Decision engine | Hybrid: code computes and verifies, LLM applies policy | LLM only is simpler but exposed to arithmetic errors; rules only cannot recognise a case no rule covers |
| Chunking | One chunk per policy section | Fixed-size chunks can split a rule from its condition and make citations imprecise |
| Foreign currency | Routed to a person, no conversion | Conversion needs a rate source and a rate-date policy |
| LLM provider | Gemini API, free tier | No cost, but free-tier content may be used by Google, so it suits synthetic data only |
| Embeddings | `gemini-embedding-2`, 768 dimensions | One key and no cost; the same free-tier data rule applies |
| Hosting | Vercel for the service, Neon for the database through Vercel's marketplace | The website is already on Vercel. A container host such as Render would run the image unchanged, but its free plan takes about a minute to wake |
