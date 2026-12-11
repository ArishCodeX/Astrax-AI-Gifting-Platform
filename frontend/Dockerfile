# Astrax frontend: build the static app, then serve it with nginx on the same origin as the API
# (the API sends no CORS headers, so the browser must reach both through one host).
#
#   docker build -t astrax-frontend .
#   docker run -p 8080:80 -e API_UPSTREAM=http://host.docker.internal:8000 astrax-frontend

FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY tsconfig.json vite.config.ts index.html ./
COPY public ./public
COPY src ./src
RUN npm run build

FROM nginx:1.27-alpine
# The official image runs envsubst on /etc/nginx/templates/*.template at start.
ENV API_UPSTREAM=http://api:8000
COPY docker/nginx.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80
HEALTHCHECK --interval=30s --timeout=3s CMD wget -qO- http://127.0.0.1/healthz || exit 1
