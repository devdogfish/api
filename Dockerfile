FROM oven/bun:1.3.14 AS deps
WORKDIR /app
COPY package.json bun.lock ./
RUN bun install --frozen-lockfile

# The two images, one target each (ops.toml).
FROM caddy:2.11.4-alpine AS edge
COPY deploy/home/Caddyfile /etc/caddy/Caddyfile

FROM oven/bun:1.3.14 AS api
WORKDIR /app
ENV NODE_ENV=production
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
  && apt-get install -y --no-install-recommends ffmpeg tesseract-ocr tesseract-ocr-script-latn postgresql-common ca-certificates \
  && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
  && apt-get install -y --no-install-recommends postgresql-client-16 \
  && rm -rf /var/lib/apt/lists/*
COPY --from=deps /app/node_modules ./node_modules
COPY package.json tsconfig.json drizzle.config.ts CODEBASE.md ./
COPY src ./src
COPY scripts ./scripts
COPY drizzle ./drizzle
EXPOSE 3000
CMD ["bun", "run", "src/index.ts"]
