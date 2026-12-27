# Enterprise Document Intake Agent

Reads supplier invoices, extracts structured data, finds the internal policy that applies, and decides `approve`, `reject` or `human_review` with an exact policy citation. Approved invoices are posted to a mock ERP.

All data is synthetic. See [docs/scope.md](docs/scope.md) for the problem, the schema, the decision rules and the success criteria.

**Status:** complete as a prototype. The pipeline runs from a PDF to a document number in a mock ERP and is measured on 86 synthetic invoices. The service is deployed on Vercel and needs an access key; see [docs/deploy.md](docs/deploy.md).

## The problem

An accounts payable team retypes supplier invoices into the ERP and applies company policy from memory. It is slow, mistakes reach the ledger, and months later nobody can say why an invoice was approved.

## Architecture

```mermaid
flowchart TD
  pdf["Invoice PDF"] --> ext["Extraction<br/>LLM, scans are read twice"]
  ext --> facts["Facts<br/>code and registers"]
  facts --> ret["Policy retrieval<br/>pgvector"]
  ret --> dec["Decision and quote<br/>LLM"]
  dec --> ver{"Verification<br/>code"}
  ver -->|approve| erp["Mock ERP<br/>retries, idempotency key"]
  ver -->|reject| sup["Back to the supplier"]
  ver -->|unsure| person["Human queue"]
  erp -->|business error| person
  mcp["AI assistant<br/>MCP server"] -.->|submits| ext
  mcp -.->|asks| ret
  mcp -.->|asks| person
```

The model reads, decides and quotes. Code computes the facts, checks the answer and talks to the ERP. Code can send an invoice to a person; it can never turn an answer into an approval.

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

A Model Context Protocol server gives an assistant fourteen tools:

| Tool | What it does |
|---|---|
| `submit_sample_invoice` | Runs one of the 50 sample PDFs through the whole agent, live |
| `submit_invoice` | Does the same with the values of an invoice that the assistant read or the user made up |
| `scan_document` | Takes a PDF attached in ChatGPT; the agent reads it and decides |
| `open_upload_page`, `get_scan_result` | The same for an assistant that cannot hand over files: a personal upload page, then the result |
| `check_invoice` | Reports the facts about an invoice, with no AI and no decision |
| `search_policies`, `get_policy_section` | Finds the policy closest to a question, or reads one in full |
| `find_supplier`, `get_purchase_order` | Looks up the registers |
| `list_decisions`, `explain_decision`, `summarize_decisions` | Shows what was decided, why, and how often |
| `list_sample_invoices` | Lists the samples and what each one shows |

The two submitting tools return the decision and a link that shows the run on the [demo page](https://www.almogamos.com/document-intake#mcp) for an hour. With a code from that page, the run opens by itself on the page the user already has open. All the other tools only read. Try the public server, with no key and nothing to install:

```bash
claude mcp add --transport http document-intake https://document-intake-agent.vercel.app/mcp
```

In ChatGPT on the web (Business, Enterprise and Edu plans), open [chatgpt.com/plugins](https://chatgpt.com/plugins), press the plus button, choose "Add custom MCP server", paste the address above, choose "No authentication" and create it as a plugin.

Any other assistant that supports remote MCP servers can use the same address. It is open to anyone, so it shows only decisions about the synthetic samples, keeps no submitted invoice, and limits searches to 20 a day for each visitor and 200 in total. Submissions have no limit of their own: they stop when the free daily Gemini quota runs out.

To run it on your own data, with the database running and the policies indexed, connect it from this folder:

```bash
claude mcp add document-intake -- uv run --env-file .env python -m app.mcp_server
```

A question to `search_policies` is sent to Google to be embedded, so the free-tier data rule applies to it as well. The same goes for a submitted invoice.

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
uv run --env-file .env python -m app.index_policies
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

Measure the harder sets, then write the numbers into the report:

```bash
uv run --env-file .env python -m scripts.eval_hard
```

```bash
uv run --env-file .env python -m scripts.eval_second_look
```

```bash
uv run python -m scripts.report
```

Regenerate the test sets:

```bash
uv run python -m scripts.generate_samples && uv run python -m scripts.generate_hard_samples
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
| `app/mcp_server.py` | Tools for AI assistants |
| `app/guide.py` | Answers questions of the demo page's guide, with three read-only MCP tools |
| `app/live_page.py` | Shows an assistant's run on the demo page |
| `app/models` | Shared Pydantic schemas |
| `data/policies` | Synthetic internal policies |
| `data/samples` | 50 synthetic invoices (PDF), each with its ground truth (JSON) |
| `data/registers` | Synthetic suppliers, purchase orders and invoice history |
| `data/hard`, `data/check` | Harder invoices, and scans that test the second look |
| `scripts` | Test set generators, measurements and exports |

## Test set

50 invoices in three layouts: 46 digital PDFs and 4 image-only scans. Expected decisions are 15 approve, 14 reject and 21 human review. The case list is in [docs/scope.md](docs/scope.md#8-test-set-design).

The set is deliberately heavy on edge cases, so its approval rate says nothing about normal traffic.

Labels are checked, not trusted: the tests recompute every expected decision from the ground-truth fields and the registers, separately from the generator, and confirm that each digital PDF prints those fields. The four scans have no text layer and were checked by eye. Whether billed items match the order, whether two names are the same company, and whether a line is an advance payment cannot be recomputed by code, so those labels rest on human reading.

## Results

| Set | Result |
|---|---|
| Main set, 50 invoices | 450/450 key fields, 50/50 decisions, 49/49 valid quotes, no wrong approvals |
| Hard set, 20 invoices | 19/20, then 18/20 with **one wrong approval**, then 19/20 after the fix |
| New scans, 16 pages in 48 runs | 12 torn fields were given a value at first. The second look stopped 7, a format rule covers 3 more, and 2 got through |

**The most useful result is a failure.** A second run of the hard set, with unchanged code, approved an invoice whose total was half torn off: the model had calculated the total and reported it as read, with 0.9 confidence. A single run would have hidden it. Scans are now read twice, which reduces this risk and does not remove it.

The main set is easy, and the policies were written together with it. Real invoices will score lower.

The full report, with every table, six failures and what each one changed: **[docs/evaluation.md](docs/evaluation.md)**.

## Decisions and trade-offs

- **Postgres with pgvector, not a separate vector database.** Policies, registers and vectors live in one system with one backup and one access model. A dedicated vector store would pay off at a scale this project does not have.
- **`/health` queries the database.** A process that is running but cannot reach its data is not healthy. The cost is that a database outage also marks the API unhealthy, so a platform that restarts on failed health checks would need a separate liveness check.
- **Gemini's free tier, for synthetic data only.** It keeps the project free to run. Google may use free-tier content to improve its products, so real invoices must never go through it; an organisation would need the paid tier or a model it hosts itself. The model call is in one file, `app/extraction/extract.py`, so the provider can be replaced.
- **The model must show its evidence.** For every value it also returns the text exactly as printed. Code discards the value if that text is not in the PDF's text layer, or if the two disagree. This stops an invented value even when the model is confident.
- **A scan is read twice, with two different questions.** It has no text layer to check against. The second time the model only transcribes the visible ink and marks what is missing, and a disagreement counts as unreadable. It costs one more request per scan.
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
- **`POST /invoices` is open only on localhost.** When `INTAKE_API_KEY` is set, callers must send it in the `X-Api-Key` header. The website's server holds the key and sends the published samples, a sample with edited fields (`POST /invoices/fields`), or the one PDF a visitor emailed to a personal address that works once. An emailed invoice is not stored (`keep=nothing`).
- **The demo repeats the fact checks in the browser,** so that an edited invoice is checked at once and without the service. The Python code stays the source: `scripts/export_demo.py` exports 150 random cases, and the website's tests fail if the two disagree.
- **The demo page plays recorded runs by default.** They are exported from the saved measurements by `scripts/export_demo.py`, and only the ERP step runs during the export. A visitor always gets an answer, and the free quota is kept for live runs.
- **An assistant can submit an invoice, never decide about it.** There is no tool to approve, reject or post. An assistant can be talked into things, so every invoice goes through the pipeline and its checks. The tools that look things up use a read-only database connection.
- **`submit_invoice` trusts the values it is given.** The assistant read the document, not this agent, so the scan checks do not apply, and the demo page says so. In a company the assistant would hand over the file. The tool does not take a link to a file, because a public server that opens any address it is given can be aimed at private ones.
- **A search result is not a rule that applies.** A vector search always finds the nearest text. Asked about paying in advance, it returns sections about dates, because no policy covers it. The tool's description tells the assistant to say so.
- **uv with a lockfile.** The container and developer machines install the same versions.
- **The container runs as an unprivileged user, and both ports bind to localhost.** The development database password is in the Compose file, so it must not be reachable from the network.

## What an enterprise deployment would add

- **Access:** single sign-on, roles, and separation between the person who approves and the person who pays.
- **Privacy:** a paid model tier or a self-hosted model, retention rules, and masking of personal details in logs and prompts.
- **Audit:** each decision stored with the policy version, prompt version and model that produced it.
- **Human review:** a screen for the queue. Corrections made there become new test cases.
- **Monitoring:** cost per document, the share sent to people, disagreement between readings, and an alert when any of them moves.
- **Rollout:** run beside the current process and compare, then approve automatically below a small amount, digital PDFs first.
