# Home deployment (VM 3800, `services`)

`api.girke.dev` runs on `services`, released by Ops.

```text
client -> api.girke.dev (CNAME to Vercel) -> Vercel project girke-api-edge (vercel-edge/)
       -> https://gate.tail555ca5.ts.net:10000 (Gate Funnel) -> Gate Caddy 127.0.0.1:8803 (gate/)
       -> tailnet girke-api:8080 (tailscale serve to 127.0.0.1:8081) -> edge Caddy -> girke-api:3000 | Boards files
```

Same pattern as `meet.girke.dev`. Measured through Vercel: request bodies of 120 MB pass;
the proxy gives up after 120 s, so long media must use async transcription jobs.
An unauthenticated upload over ~5 MB gets 502 instead of 401, because the API answers
before reading the body.

## Release

Ops releases every push to `main` (`../ops.toml`, "Release" in `../README.md`).

## Setup

1. On `services`: the Tailscale node `girke-api` (`tag:girke-api`) with `tailscale serve --bg --tcp=8080 tcp://127.0.0.1:8081`,
   the firewall and the way to Whisper (devdogfish/quantself, `scripts/infra/services/stacks/girke-api`).
2. The database's `.env` at `/srv/girke-api/.env` (0600: `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`) and the Boards
   files in `/srv/girke-api/boards`; `docker compose -f database/compose.yaml up -d`, restore the Postgres dump.
3. `ops apps add devdogfish/api --machine services --domain api.girke.dev:8081:public`, then its values.
4. Gate (Owner sudo once): `sudo bash gate/install.sh girke-api.<tailnet>.ts.net`.
5. Vercel: `cd vercel-edge && vercel deploy --prod`, then add `api.girke.dev` to the project.

Gate keeps connections open. After the forward is changed they still lead to the old port until what listens there stops.
