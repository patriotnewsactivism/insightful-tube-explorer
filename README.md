# TubeScribe

AI YouTube transcription and analysis.

- App: [https://tubescribe.donmatthews.live](https://tubescribe.donmatthews.live)
- Worker API: [https://api.tubescribe.donmatthews.live](https://api.tubescribe.donmatthews.live)

Frontend is a Vite app deployed on Vercel (`api/` routes included). The Python worker runs in Docker on Contabo.

See [DEPLOY.md](DEPLOY.md) for Contabo, reverse-proxy, Stripe webhook, and Vercel environment setup.

## Local frontend

```bash
cp .env.example .env   # fill VITE_* values
npm install
npm run dev
```

Set `VITE_WORKER_URL` to your worker (`http://127.0.0.1:8080` locally, or the production API).

## Local worker

```bash
cp .env.example .env   # fill worker secrets
docker compose up -d --build
curl -fsS http://127.0.0.1:8080/health
```
