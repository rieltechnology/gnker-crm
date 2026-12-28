FROM node:22-slim

ENV NODE_ENV=production \
    PORT=8791 \
    AUTH_DIR=/data/auth

WORKDIR /app

COPY package.json ./
RUN npm install --omit=dev --no-audit --no-fund && npm cache clean --force

COPY index.mjs ./

# Auth state (Baileys multi-file session) lives on a volume so the
# scanned login survives container rebuilds. /data must be writable
# by the non-root node user.
RUN mkdir -p /data/auth && chown -R node:node /data /app
VOLUME ["/data"]

USER node
EXPOSE 8791

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD node -e "fetch('http://127.0.0.1:'+(process.env.PORT||8791)+'/health').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"

CMD ["node", "index.mjs"]
