#!/usr/bin/env bash
# Backs up everything that can't be re-downloaded: tenant configs, logs, KB
# originals + docstore, and the Qdrant vectors. Stops kb-service and qdrant for
# a few seconds so the copy is consistent (chat keeps answering without KB
# context during that moment). Usage: ./backup.sh [output-dir]
set -euo pipefail
cd "$(dirname "$0")"
OUT="$(realpath -m "${1:-./backups}")"
STAMP="$(date +%Y%m%d-%H%M%S)"
PROJECT="insight-bot"
mkdir -p "$OUT"

docker compose stop kb-service qdrant
trap 'docker compose start qdrant kb-service' EXIT

for vol in backend-data backend-logs kb-data qdrant-data; do
  docker run --rm -v "${PROJECT}_${vol}:/v:ro" -v "$OUT:/out" alpine \
    tar czf "/out/${vol}-${STAMP}.tgz" -C /v .
  echo "saved $OUT/${vol}-${STAMP}.tgz"
done
# keep the 14 most recent backups of each volume
for vol in backend-data backend-logs kb-data qdrant-data; do
  ls -1t "$OUT/${vol}-"*.tgz 2>/dev/null | tail -n +15 | xargs -r rm -f
done
