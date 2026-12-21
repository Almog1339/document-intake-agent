# Enterprise Document Intake Agent

Reads supplier invoices, extracts structured data, finds the internal policy that applies, and decides `approve`, `reject` or `human_review` with an exact policy citation. Approved invoices are posted to a mock ERP.

All data is synthetic. See [docs/scope.md](docs/scope.md) for the problem, the schema, the decision rules and the success criteria.

**Status:** stage 6 of 8. The pipeline runs from a PDF to a document number in a mock ERP. Extraction, retrieval and decisions are measured; two of the 50 decisions are still to be run. The demo page is built in the website's repository and not published yet. This service is not deployed yet.

## Run it

Requires Docker.

```bash
docker compose up --build
```

Then check it:

```bash
curl http://localhost:8000/health
```

`200 {"status":"ok","database":"ok"}` means the API is up and can query Postgres. If the database is unreachable the endpoint returns `503`.

## Process an invoice

This needs `GEMINI_API_KEY` in `.env` and the policy index (see Develop). Copy `.env.example` to `.env`, add the key, then start the services again.

```bash
curl -H "Content-Type: application/pdf" --data-binary @data/samples/invoice-020.pdf http://localhost:8000/invoices
```

The answer holds the extracted fields, the checked facts, the retrieved sections, the decision with its quote, and the ERP document number. Follow one invoice through the logs by its correlation ID:

```bash
docker compose logs api | grep "<correlation id>"
```

The human queue is a table:

```bash
docker compose exec db psql -U intake -c "SELECT processed_at, correlation_id, section_id, reason FROM processed_invoices WHERE status = 'human_review'"
```

Make the mock ERP fail, to watch the retries. `fail_next` accepts `error_500`, `timeout` and `lost_reply`; `blocked_suppliers` takes supplier IDs:

```bash
curl -X PUT http://localhost:8001/simulation -H "Content-Type: application/json" -d '{"fail_next": ["timeout", "lost_reply"]}'
```

## Ask it from an AI assistant (MCP)

A Model Context Protocol server gives an assistant four read-only tools: `search_policies`, `get_policy_section`, `check_invoice` and `list_decisions`. With the database running and the policies indexed, connect it to Claude Code from this folder:

```bash
claude mcp add document-intake -- uv run --env-file .env python -m app.mcp_server
```

A question to `search_policies` is sent to Google to be embedded, so the free-tier data rule applies to it as well.

## Develop

Requires [uv](https://docs.astral.sh/uv/), which installs Python 3.12 and the dependencies.

Fast tests, no database needed:

```bash
uv run pytest -m "not integration"
```

All tests, with the database container running:

```bash
docker compose up -d db
```

```bash
uv run pytest
```

The database is published on port 5433, so it does not clash with a Postgres already running on 5432.

Index the policies, with the database container running and `GEMINI_API_KEY` in `.env`:

```bash
uv run --env-file .env python -m scripts.index_policies
```

Measure extraction on the 50 invoices. This calls the Gemini API and needs `GEMINI_API_KEY` in `.env`. A free key from [Google AI Studio](https://aistudio.google.com) is enough. If the daily free limit runs out, run the command again the next day and it continues where it stopped:

```bash
uv run --env-file .env python -m scripts.eval_extraction
```

Measure retrieval, then decisions. Both start from the saved extractions:

```bash
uv run --env-file .env python -m scripts.eval_retrieval
```

```bash
uv run --env-file .env python -m scripts.eval_decision
```

Test retrieval against the real embedding API:

```bash
uv run --env-file .env pytest -m live
```

Regenerate the test set:

```bash
uv run python -m scripts.generate_samples
```

Lint and formatting:

```bash
uv run ruff check . && uv run ruff format --check .
```

## Layout

| Path | Purpose |
|---|---|
| `app/api` | HTTP routes |
| `app/extraction` | PDF to structured fields, with checks against the document |
| `app/rag` | Policy indexing and retrieval |
| `app/decision` | Computed facts, decision engine and verification |
| `app/integrations` | ERP client with retries, and the mock ERP |
| `app/pipeline.py` | Joins the stages, logs them and records the outcome |
| `app/mcp_server.py` | Read-only tools for AI assistants |
| `app/models` | Shared Pydantic schemas |
| `data/policies` | Synthetic internal policies |
| `data/samples` | 50 synthetic invoices (PDF), each with its ground truth (JSON) |
| `data/registers` | Synthetic suppliers, purchase orders and invoice history |
| `scripts` | Test set generator, policy indexing and measurements |

## Test set

50 invoices in three layouts: 46 digital PDFs and 4 image-only scans. Expected decisions are 15 approve, 14 reject and 21 human review. The case list is in [docs/scope.md](docs/scope.md#8-test-set-design).

The set is deliberately heavy on edge cases, so its approval rate says nothing about normal traffic.

Labels are checked, not trusted: the tests recompute every expected decision from the ground-truth fields and the registers, separately from the generator, and confirm that each digital PDF prints those fields. The four scans have no text layer and were checked by eye. Whether billed items match the order, whether two names are the same company, and whether a line is an advance payment cannot be recomputed by code, so those labels rest on human reading.

## Extraction results

Measured on 21 December 2026 with `gemini-3.5-flash-lite`, medium thinking, on all 50 invoices. Full output: [docs/results](docs/results).

| Measure | Result | Target |
|---|---|---|
| Key fields correct | 450/450 | ≥ 95% |
| All fields correct, including due date and line items | 550/550 | |
| Invented values | 0 | 0 |
| Covered key fields reported as unreadable | 5/5 | |
| Median time per invoice | 8.7 s | |
| Cost per invoice at paid-tier prices | $0.002 | |

A second full run returned the same values for all 50 invoices.

How to read these numbers:

- **The test set is easy to read.** Three clean layouts and four simulated scans do not represent real supplier invoices. The result shows that the pipeline works, not that extraction is a solved problem.
- **The confidence score is not informative yet.** The model gave 1.0 to 546 of 550 fields and never went below 0.9, so the 0.85 threshold was never triggered. What protected the covered fields was the `unreadable` status and not the score.
- **One code fix came from this data.** The first run rejected correct line items because the model sometimes wrote `3,600.00` with a comma. The parser now accepts it, and everything was measured again. The prompt was not changed.
- **Time includes waiting for the free service.** It was often overloaded, which raised the mean to 30 s; the median is closer to a normal request. `gemini-3.8-flash` was unavailable on the day and was not measured.

## Retrieval and decision results

Measured on 21 December 2026 with `gemini-embedding-2` and `gemini-3.5-flash-lite`, starting from the saved extractions above.

| Measure | Result | Target |
|---|---|---|
| Deciding section in the top 5 | 49/49 | ≥ 90% |
| Deciding section ranked first | 44/49 | |
| Correct decisions | 48/48, 2 not run yet | |
| Correct decisions on invoices not used for tuning | 36/36 | |
| Correct section cited, or correctly none | 48/48 | |
| Valid citations | 47/47 | 100% |
| Wrong approvals | 0 | |
| Cases only the LLM can stop | 3/3, 1 not run yet | |
| Cost per decision at paid-tier prices | $0.002 | |

Invoices 041 and 050 are missing because the free tier's limit of 500 requests a day ran out.

How to read these numbers:

- **Code settles most cases.** For 46 of the 50 invoices the computed facts alone point to the outcome, and the LLM finds and quotes the rule. Its own judgement decides the other four: two invoices with items the order does not cover, one with another company's name, and one advance payment that no policy covers.
- **The verifier was never needed in this run.** It overrode no answer. That it stops wrong approvals, unsupported rejections and false quotes is shown by unit tests, not by this measurement.
- **Retrieval was improved on the same data it is measured on.** A first version with one combined query per invoice found 47 of 49 and missed both invoices whose items did not match the order. One query per question fixed that. The decision prompt was not changed after its first run.
- **The policies and the test set were written together,** so the wording of the facts is close to the wording of the rules. Real policies would be harder to search.

## Decisions and trade-offs

- **Postgres with pgvector, not a separate vector database.** Policies, registers and vectors live in one system with one backup and one access model. A dedicated vector store would pay off at a scale this project does not have.
- **`/health` queries the database.** A process that is running but cannot reach its data is not healthy. The cost is that a database outage also marks the API unhealthy, so a platform that restarts on failed health checks would need a separate liveness check.
- **Gemini's free tier, for synthetic data only.** It keeps the project free to run. Google may use free-tier content to improve its products, so real invoices must never go through it; an organisation would need the paid tier or a model it hosts itself. The model call is in one file, `app/extraction/extract.py`, so the provider can be replaced.
- **The model must show its evidence.** For every value it also returns the text exactly as printed. Code discards the value if that text is not in the PDF's text layer, or if the two disagree. This stops an invented value even when the model is confident. Scans have no text layer, so there the only protection is the model's own status and confidence.
- **The model returns text, code does the typing.** A malformed date or amount marks that one field as unreadable instead of failing the whole document.
- **Failed documents count as wrong.** If extraction fails, every field of that invoice counts against accuracy.
- **One chunk per policy section.** A fixed-size chunk can cut a rule from its condition, and a citation needs a unit that a person can look up.
- **One query per question.** A single query about everything drifts to the average of its topics. Each problem found by code gets its own search, and results are merged best match first.
- **A similarity floor of 0.6.** In a small check, unrelated text scored up to 0.57 and deciding sections 0.69 or more. If nothing passes, the invoice goes to a person without asking the LLM.
- **Code can only make a decision stricter.** After the LLM answers, code checks that the quote is in the cited section and that the facts support the outcome. If not, the invoice goes to a person. Nothing turns a decision into an approval.
- **Policy limits exist twice,** in the policy text and in `app/decision/limits.py`, because the check on the LLM must not depend on the LLM. A test fails if the two differ.
- **The LLM's own answer is stored beside the final decision,** so its mistakes are visible even when code catches them.
- **Business errors are never retried.** "This supplier is blocked" is an answer, and asking again gives the same one. The invoice goes to a person with the ERP's explanation. Timeouts, dropped connections and 5xx errors say nothing about the invoice, so they are retried up to four times with growing waits.
- **Every attempt carries the same idempotency key.** After a timeout nobody knows whether the ERP saved the invoice. With the key, a retry returns the existing document and does not create a second one.
- **Whatever breaks, the invoice reaches a person.** Any failure ends in the `human_review` status with a reason. Technical details go to the log only.
- **Logs hold statuses, rule IDs, durations and token counts, not invoice contents.** An ERP error message can still name a supplier ID or invoice number.
- **The API retries Gemini for about 15 seconds, batch runs for minutes.** A real run after the daily quota ran out kept the caller waiting 147 seconds, which showed that one setting cannot serve both.
- **`POST /invoices` is open only on localhost.** When `INTAKE_API_KEY` is set, callers must send it in the `X-Api-Key` header. The website's server holds the key, limits runs per visitor and per day, and sends only the published samples or a sample with edited fields (`POST /invoices/fields`), so there is no public file upload.
- **The demo repeats the fact checks in the browser,** so that an edited invoice is checked at once and without the service. The Python code stays the source: `scripts/export_demo.py` exports 150 random cases, and the website's tests fail if the two disagree.
- **The demo page plays recorded runs by default.** They are exported from the saved measurements by `scripts/export_demo.py`, and only the ERP step runs during the export. A visitor always gets an answer, and the free quota is kept for live runs.
- **The MCP server cannot act.** There is no tool to approve, reject or post, and its database connection is read-only as well. An assistant can be talked into things, so a decision always goes through the pipeline and its checks.
- **A search result is not a rule that applies.** A vector search always finds the nearest text. Asked about paying in advance, it returns sections about dates, because no policy covers it. The tool's description tells the assistant to say so.
- **uv with a lockfile.** The container and developer machines install the same versions.
- **The container runs as an unprivileged user, and both ports bind to localhost.** The development database password is in the Compose file, so it must not be reachable from the network.
