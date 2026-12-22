# Deploying the demo

One container on [Render](https://render.com/docs/free) and a database on [Neon](https://neon.com/pricing). Both free plans were checked on 22 December 2026 and can change.

| Limit | Effect |
|---|---|
| Render stops a free service after 15 idle minutes, and starting takes about a minute | The website wakes the service when a visitor opens the demo |
| Neon pauses after 5 idle minutes | Adds less than a second |
| Gemini's free tier allows 500 requests a day for this model | The website allows 60 live runs a day, 3 per visitor |

## Steps

1. **Neon:** create a project and copy its connection string.
2. **Render:** choose New, then Blueprint, and select this repository. It reads `render.yaml`.
3. Enter the two secrets Render asks for: `DATABASE_URL` from Neon and `GEMINI_API_KEY` from Google AI Studio. Render creates `INTAKE_API_KEY` itself.
4. Wait for the first start. It creates the vector extension and indexes the policies.
5. **Vercel:** in the website's project, set `INTAKE_API_URL` to the Render address and `INTAKE_API_KEY` to the value Render created, then redeploy. The website already needs its Redis store for the limits; without it live runs stay off.

Check it. The first line must answer `200`, the second `401`:

```bash
curl -i https://YOUR-SERVICE.onrender.com/health
```

```bash
curl -i -X POST https://YOUR-SERVICE.onrender.com/invoices
```

## What is different from a company's deployment

The mock ERP runs in the same container and forgets invoices after a minute, so that a sample can be posted again. The processing date is fixed, because the synthetic data belongs to it. There is one shared key and no user accounts.
