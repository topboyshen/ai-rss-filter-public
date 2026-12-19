# Build context: repository root
#   docker build -f deploy/frontend/Dockerfile \
#     --build-arg GIT_COMMIT=$(git rev-parse HEAD) \
#     --build-arg GIT_BRANCH=$(git rev-parse --abbrev-ref HEAD) \
#     -t ai-filter-frontend:local .
# Pin both base image digests in a reviewed deployment.
FROM node:22.22.3-alpine AS build
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
ARG VITE_EVENTS_EXTERNAL_URL=
ARG VITE_RESEARCH_URL=
ARG GIT_COMMIT=unknown
ARG GIT_BRANCH=unknown
RUN AI_FILTER_BUILD_COMMIT="${GIT_COMMIT}" \
    AI_FILTER_BUILD_BRANCH="${GIT_BRANCH}" \
    VITE_EVENTS_EXTERNAL_URL="${VITE_EVENTS_EXTERNAL_URL}" \
    VITE_RESEARCH_URL="${VITE_RESEARCH_URL}" \
    npm run build:api \
 && npm run verify:release-build \
 && npm run check:bundle

FROM nginxinc/nginx-unprivileged:1.27-alpine
ARG GIT_COMMIT=unknown
ARG GIT_BRANCH=unknown
LABEL org.opencontainers.image.revision="${GIT_COMMIT}" \
      org.opencontainers.image.ref.name="${GIT_BRANCH}"
COPY --from=build /app/dist-api/ /usr/share/nginx/html/current/
COPY deploy/frontend/nginx.server.conf /etc/nginx/conf.d/default.conf
EXPOSE 8080
