# Deploying the demo

The service runs on [Vercel](https://vercel.com/docs/frameworks/backend/fastapi), next to the website, as a project of its own. The database is [Neon](https://neon.com/pricing), added from Vercel's marketplace. It was first deployed this way on 22 December 2026.

| Limit | Effect |
|---|---|
| Vercel stops an idle service, and Neon pauses an idle database | The website wakes both when a visitor opens the demo |
| One request may take 60 seconds, set in `vercel.json` | A run takes about 7 seconds. When Gemini is overloaded it answers 503 and the service waits and retries; the first live run met two of these and took 22 seconds |
| Gemini's free tier allows 500 requests a day for this model | When it runs out, the website says the service is busy and offers the recorded runs |

## Steps

1. **Create the project:** in Vercel choose Add New, then Project, and import this repository. The first deployment fails until the next steps are done. That is intended: the build stops when `INTAKE_API_KEY` is missing, so the service is never open to everyone.
2. **Add the database:** in the project's Storage tab add Neon, choose its free plan and the Frankfurt region, and connect it to this project. Check the price on that screen before confirming. It sets `DATABASE_URL`.
3. **Add the settings** under Environment Variables, for Production:

   | Name | Value |
   |---|---|
   | `GEMINI_API_KEY` | From Google AI Studio |
   | `INTAKE_API_KEY` | A new random value. The command below (macOS) saves it to a private file and copies it, because Vercel does not show a secret again |
   | `ERP_URL` | `mock` |
   | `MOCK_ERP_KEEP_SECONDS` | `60` |
   | `SITE_URL` | The website's address. MCP submissions show their run there. Without it they return only the decision |

   ```bash
   (umask 077; openssl rand -hex 32 | tr -d '\n' > ~/.intake-api-key) && pbcopy < ~/.intake-api-key
   ```

4. **Redeploy.** The build creates the vector extension and indexes the policies. Later builds embed only the sections that changed.
5. **Connect the website:** in the website's project set `INTAKE_API_URL` to the service's production address and `INTAKE_API_KEY` to the same value as above, then redeploy. The website already needs its Redis store for the limits; without it live runs stay off.

Check it. The first line must answer `200`, the second `401`:

```bash
curl -i https://YOUR-SERVICE.vercel.app/health
```

```bash
curl -i -X POST https://YOUR-SERVICE.vercel.app/invoices
```

## What is different from a company's deployment

With `ERP_URL=mock` the mock ERP runs inside the service and forgets invoices after a minute, so that a sample can be posted again. Each running instance has its own mock, so a duplicate sent to two instances can be missed. A company sets `ERP_URL` to its own ERP. The published samples are always judged as of 1 December 2026, because their dates are printed on them; every other invoice is judged on the real day. There is one shared key and no user accounts.

The Docker image still runs anywhere that runs containers; `docker compose up` starts the same service with the mock ERP as a separate process.
