FROM node:22-slim

ENV NODE_ENV=production
WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci --omit=dev

COPY . .
# data/ (tenant configs) and logs/ are mounted as named volumes by compose;
# a named volume is seeded from the image's content on first start, so the
# bundled data/tenants/*.json are available on a fresh deployment.
RUN mkdir -p logs data && chown -R node:node /app
USER node

EXPOSE 3001
CMD ["node", "server.js"]
