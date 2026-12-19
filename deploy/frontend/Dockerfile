# Build context: repository root
#   docker build -f deploy/frontend/Dockerfile -t ai-filter-frontend:local .
# Pin both base image digests in a reviewed deployment.
FROM node:22.22.3-alpine AS build
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
ARG VITE_EVENTS_EXTERNAL_URL=
ARG VITE_RESEARCH_URL=
RUN npm run build:api

FROM nginxinc/nginx-unprivileged:1.27-alpine
COPY --from=build /app/dist/ /usr/share/nginx/html/current/
COPY deploy/frontend/nginx.server.conf /etc/nginx/conf.d/default.conf
EXPOSE 8080
