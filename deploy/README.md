# Home deployment (Atlas `vm api`)

`api.girke.dev` moves from Hostinger to Atlas VM 3500 (quantself ADR 0045, "Girke API on Atlas").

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

1. Atlas: `ssh atlas-ops sudo -n /usr/local/libexec/agent-ops/vm-service 3500 create`, then `... vm-service 3500 up`.
2. Copy `home/` into the VM and run `setup-vm.sh`; approve the printed Tailscale login URL, then run it again.
3. Put the database's `.env` at `/srv/girke-api/.env` (0600) and the Boards files in
   `/srv/girke-api/boards`; `docker compose -f database/compose.yaml up -d`, restore
   the Postgres dump, then add the app to Ops.
4. Gate (Owner sudo once): `sudo bash gate/install.sh girke-api.<tailnet>.ts.net`.
5. Vercel: `cd vercel-edge && vercel deploy --prod`, then add `api.girke.dev` to the project.
