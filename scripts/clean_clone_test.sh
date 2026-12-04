#!/usr/bin/env bash
# Checklist item 2: "README tested on a clean clone".
# Clones the repo into an empty folder, follows the README (setup-env -> fill Azure values -> docker compose up ->
# seed -> smoke tests) on separate ports / project name so it does not disturb a running stack, then tears down.
# Usage: bash scripts/clean_clone_test.sh <empty-dir>   (Azure values are copied from this repo's .env)
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
DEST="${1:?usage: clean_clone_test.sh <empty-dir>}"
LOG="$REPO/docs/evidence/checklist/02-clean-clone-readme-test.txt"
mkdir -p "$(dirname "$LOG")"
step() { echo; echo "\$ $*"; }
{
echo "# README tested on a clean clone"
SRC="${SOURCE:-$REPO}"
step "git clone $SRC aurora-clean"
rm -rf "$DEST/aurora-clean"; git clone -q "$SRC" "$DEST/aurora-clean" && echo "cloned: $(git -C "$DEST/aurora-clean" log --oneline | wc -l) commits, $(git -C "$DEST/aurora-clean" ls-files | wc -l) files"
cd "$DEST/aurora-clean" || exit 1
step "ls -a   # fresh clone: no .env, no data"
ls -a | tr '\n' ' '; echo
step "sh scripts/setup-env.sh   # README section 3"
sh scripts/setup-env.sh
step "# README section 3: fill the Azure values in .env (copied from the configured environment; values hidden)"
for k in AZURE_OPENAI_ENDPOINT AZURE_OPENAI_API_KEY AZURE_STORAGE_CONNECTION_STRING AZURE_OPENAI_CHAT_DEPLOYMENT AZURE_OPENAI_EMBEDDING_DEPLOYMENT PRICE_INPUT_PER_1M PRICE_OUTPUT_PER_1M; do
  v=$(grep -E "^$k=" "$REPO/.env" | tail -1 | cut -d= -f2-)
  if grep -qE "^$k=" .env; then python -c "import sys,re;p='.env';k,v=sys.argv[1],sys.argv[2];t=open(p).read();open(p,'w').write(re.sub(r'(?m)^'+k+'=.*$',lambda m:k+'='+v,t))" "$k" "$v"; else echo "$k=$v" >> .env; fi
  echo "set $k=<hidden>"
done
printf 'WEB_PORT=3002\nGATEWAY_PORT=8082\nQDRANT_PORT=6334\nRABBITMQ_UI_PORT=15673\n' >> .env
echo "ports: web 3002, gateway 8082 (separate project 'aurora-clean' so the main stack keeps running)"
step "docker compose -p aurora-clean up -d --build --wait   # README section 4 (single command)"
docker compose -p aurora-clean up -d --build --wait 2>&1 | grep -E "Healthy|Exited|Error|error" | sort -u | tail -25
step "docker compose -p aurora-clean ps"
docker compose -p aurora-clean ps -a --format 'table {{.Service}}\t{{.Status}}'
step "docker compose -p aurora-clean logs seed   # documents uploaded to Azure Blob + ingestion"
for i in $(seq 1 60); do docker compose -p aurora-clean ps -a --format '{{.Service}} {{.Status}}' | grep -q '^seed Exited' && break; sleep 5; done
docker compose -p aurora-clean logs seed --no-log-prefix 2>&1 | grep '\[seed\]'
step "docker compose -p aurora-clean --profile test run --rm smoke   # README section 5"
docker compose -p aurora-clean --profile test run --rm smoke 2>&1 | grep -E "Environment|\[(PASS|FAIL)\]|checks passed"
step "docker compose -p aurora-clean down -v   # clean up the test copy"
docker compose -p aurora-clean --profile test down -v 2>&1 | tail -1
} > "$LOG" 2>&1
sed -i -E 's/(AccountKey=)[^;]+/\1***REDACTED***/g' "$LOG"
echo "wrote $LOG"; tail -5 "$LOG"
