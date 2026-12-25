# TubeScribe production deploy

Frontend: `https://tubescribe.donmatthews.live` (Vite on Vercel, plus `api/` routes).  
Worker API: `https://api.tubescribe.donmatthews.live` (Docker on Contabo, TLS at the reverse proxy).

The worker default URL is `https://api.tubescribe.donmatthews.live`. Override it with `VITE_WORKER_URL` if needed.

## Contabo checklist

1. Point DNS `A`/`AAAA` for `api.tubescribe.donmatthews.live` at the Contabo server.
2. Install Docker Engine and the Compose plugin.
3. Clone this repo and copy `.env.example` to `.env`. Fill in worker secrets (see below). Leave the optional `STRIPE_PRICE_*` lines commented out unless you are overriding the worker defaults with real Stripe price IDs.
4. Start the worker:

```bash
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8080/health
```

5. Put Caddy or Nginx in front of `127.0.0.1:8080` with HTTPS. Keep port 8080 bound to localhost only (`docker-compose.yml` already does this).
6. In the Stripe dashboard, set the webhook URL to `https://api.tubescribe.donmatthews.live/stripe/webhook`.
7. In Vercel, set `VITE_WORKER_URL=https://api.tubescribe.donmatthews.live` and redeploy the frontend.

`restart: unless-stopped` brings the container back after reboot. Compose loads secrets from `.env` via `env_file`. On `docker compose restart`, the worker stops claiming new pipeline jobs, drains in-flight work for up to the Compose `stop_grace_period` (30s), and resets any still-running analyses to `pending` so they are not left stuck in `processing`.

## Required worker env vars

| Variable | Purpose |
| --- | --- |
| `SUPABASE_URL` | Supabase project URL |
| `SUPABASE_SERVICE_ROLE_KEY` | Service role key (server only) |
| `DEEPGRAM_API_KEY` | Primary audio transcription |
| `SUPADATA_API_KEY` | Caption fallback. **Set this on Contabo.** Datacenter IPs are often blocked by YouTube; Supadata avoids that path. Comma-separated keys and `SUPADATA_API_KEY_1`, `_2`, … also work. |
| `SUPADATA_MIN_INTERVAL_SEC` | Optional. Minimum seconds between Supadata API calls per key (default `1.5`). Prevents Free-tier burst HTTP 429s during bulk batches. |
| At least one of `MISTRAL_API_KEY`, `CEREBRAS_API_KEY`, `OPENROUTER_API_KEY`, `GROQ_API_KEY` | AI insights chain |
| `STRIPE_SECRET_KEY` | Checkout / confirm |
| `STRIPE_WEBHOOK_SECRET` | `/stripe/webhook` signature verification |
| `STRIPE_PRICE_MONTHLY` / `STRIPE_PRICE_YEARLY` / `STRIPE_PRICE_LIFETIME` | Optional. Leave unset or blank to use worker defaults. Placeholder values such as `price_...` are ignored. |
| `CORS_ALLOWED_ORIGINS` | Optional. Defaults to `https://tubescribe.donmatthews.live`. Local Vite origins are always allowed. |

Frontend (Vercel) also needs `VITE_SUPABASE_URL`, `VITE_SUPABASE_PUBLISHABLE_KEY`, and `VITE_WORKER_URL`.

## Reverse proxy

Transcription and analysis can run for several minutes. Set the upstream **read timeout to at least 300s**. Pass the raw request body through unchanged — Stripe webhook signatures are computed over the exact bytes.

### Caddy

```caddy
api.tubescribe.donmatthews.live {
  reverse_proxy 127.0.0.1:8080 {
    transport http {
      read_timeout 300s
      write_timeout 300s
    }
  }
}
```

Caddy obtains certificates automatically. Do not rewrite or buffer `/stripe/webhook`.

### Nginx + Certbot

On a fresh host, start with an **HTTP-only** server block. Nginx cannot load `listen 443 ssl` until a certificate exists, and Certbot runs `nginx -t` before it requests one.

Bootstrap config (`/etc/nginx/sites-available/tubescribe-api`):

```nginx
server {
  listen 80;
  listen [::]:80;
  server_name api.tubescribe.donmatthews.live;

  client_max_body_size 20m;

  location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
    proxy_request_buffering off;
    proxy_pass_request_body on;
    proxy_pass_request_headers on;
  }

  # Stripe signs the exact request bytes — do not buffer or rewrite this path.
  location = /stripe/webhook {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
    proxy_request_buffering off;
    proxy_pass_request_body on;
    proxy_pass_request_headers on;
  }
}
```

Enable the site, then obtain certificates:

```bash
sudo ln -sf /etc/nginx/sites-available/tubescribe-api /etc/nginx/sites-enabled/tubescribe-api
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d api.tubescribe.donmatthews.live
```

Certbot adds the TLS listener and certificate directives. After it finishes, keep the same proxy settings on the HTTPS server (read timeout **≥300s**, raw body passthrough for `/stripe/webhook`). A typical post-Certbot block looks like:

```nginx
server {
  listen 443 ssl http2;
  listen [::]:443 ssl http2;
  server_name api.tubescribe.donmatthews.live;

  ssl_certificate /etc/letsencrypt/live/api.tubescribe.donmatthews.live/fullchain.pem;
  ssl_certificate_key /etc/letsencrypt/live/api.tubescribe.donmatthews.live/privkey.pem;

  client_max_body_size 20m;

  location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
    proxy_request_buffering off;
    proxy_pass_request_body on;
    proxy_pass_request_headers on;
  }

  location = /stripe/webhook {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
    proxy_request_buffering off;
    proxy_pass_request_body on;
    proxy_pass_request_headers on;
  }
}

server {
  listen 80;
  listen [::]:80;
  server_name api.tubescribe.donmatthews.live;
  return 301 https://$host$request_uri;
}
```

## Useful commands

```bash
docker compose logs -f worker
docker compose restart worker
docker compose up -d --build   # after pulling new worker code
```
