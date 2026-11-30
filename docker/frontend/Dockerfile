FROM node:26.12.1-alpine AS build

WORKDIR /app

COPY frontend/package.json frontend/package-lock.json ./
# Optional build secret `extra_ca` (PEM): extra CA for TLS-intercepting proxies (build time only).
RUN --mount=type=secret,id=extra_ca,required=false \
    if [ -s /run/secrets/extra_ca ]; then export NODE_EXTRA_CA_CERTS=/run/secrets/extra_ca; fi \
    && npm ci

# Includes public/workflow-icons (served as /workflow-icons/*.svg after Vite build)
COPY frontend/ ./
RUN npm run build

FROM nginx:1.31.3-alpine

ENV TZ=Asia/Seoul

RUN --mount=type=secret,id=extra_ca,required=false \
  cat /etc/ssl/certs/ca-certificates.crt /run/secrets/extra_ca > /tmp/build-ca.pem 2>/dev/null \
     || cp /etc/ssl/certs/ca-certificates.crt /tmp/build-ca.pem \
  && SSL_CERT_FILE=/tmp/build-ca.pem apk add --no-cache gettext tzdata \
  && rm -f /tmp/build-ca.pem /etc/nginx/conf.d/default.conf

COPY docker/frontend/nginx-main.conf /etc/nginx/nginx.conf
COPY docker/frontend/nginx.conf.template /etc/nginx/templates/default.conf.template
COPY docker/frontend/docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh \
  && sed -i 's/\r$//' /docker-entrypoint.sh

COPY --from=build /app/dist /usr/share/nginx/html

# OKD restricted SCC: arbitrary UID with GID 0 must write runtime paths.
RUN mkdir -p /tmp/nginx \
    /var/cache/nginx \
    /var/log/nginx \
    /etc/nginx/conf.d \
  && chgrp -R 0 /tmp/nginx /var/cache/nginx /var/log/nginx /etc/nginx/conf.d /usr/share/nginx/html \
  && chmod -R g+rwX /tmp/nginx /var/cache/nginx /var/log/nginx /etc/nginx/conf.d /usr/share/nginx/html

EXPOSE 9001

CMD ["/bin/sh", "/docker-entrypoint.sh"]
