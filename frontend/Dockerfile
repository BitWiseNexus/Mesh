# syntax=docker/dockerfile:1

# The Mesh frontend (Next.js), as a small standalone server. Built from this folder:
#
#   docker build -t mesh-frontend frontend
#
# Everything the browser needs to know (NEXT_PUBLIC_*, see .env.example) is compiled into the
# pages, so it is given when *building*, not when starting:
#
#   docker build -t mesh-frontend \
#     --build-arg NEXT_PUBLIC_API_URL=https://api.example.com \
#     --build-arg NEXT_PUBLIC_USE_FIREBASE_EMULATORS=false \
#     --build-arg NEXT_PUBLIC_FIREBASE_PROJECT_ID=my-project ... frontend
#
# Without any, the image talks to a backend and Firebase emulators on this machine.

FROM node:24-bookworm-slim AS deps
WORKDIR /app
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci


FROM node:24-bookworm-slim AS build
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .
ARG NEXT_PUBLIC_API_URL
ARG NEXT_PUBLIC_USE_FIREBASE_EMULATORS=true
ARG NEXT_PUBLIC_FIREBASE_PROJECT_ID
ARG NEXT_PUBLIC_FIREBASE_API_KEY
ARG NEXT_PUBLIC_FIREBASE_AUTH_DOMAIN
ARG NEXT_PUBLIC_FIREBASE_STORAGE_BUCKET
ARG NEXT_PUBLIC_FIREBASE_APP_ID
ARG NEXT_PUBLIC_AUTH_EMULATOR_HOST
ARG NEXT_PUBLIC_FIRESTORE_EMULATOR_HOST
ARG NEXT_PUBLIC_STORAGE_EMULATOR_HOST
ENV NEXT_TELEMETRY_DISABLED=1 \
    NEXT_OUTPUT=standalone
# An argument that wasn't given must be absent, not empty: the app falls back to its default
# only for values that aren't there.
# `public` may be missing: git keeps no empty folders, and the last stage copies it.
RUN for name in $(env | sed -n 's/^\(NEXT_PUBLIC_[A-Z_]*\)=$/\1/p'); do unset "$name"; done \
    && mkdir -p public \
    && npm run build


FROM node:24-bookworm-slim
WORKDIR /app
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    HOSTNAME=0.0.0.0 \
    PORT=3000
COPY --from=build --chown=node:node /app/.next/standalone ./
COPY --from=build --chown=node:node /app/.next/static ./.next/static
COPY --from=build --chown=node:node /app/public ./public
USER node
EXPOSE 3000
CMD ["node", "server.js"]
