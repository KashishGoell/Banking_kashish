#!/usr/bin/env sh
# macOS/Linux/Git Bash equivalent of setup-env.ps1: create .env and fill placeholder platform secrets with random values.
set -eu
cd "$(dirname "$0")/.."
[ -f .env ] || { cp .env.example .env; echo "Created .env from .env.example"; }
rand() { od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'; }
fill() {
  key="$1"; value="$2"
  current="$(grep -E "^$key=" .env | tail -n1 | cut -d= -f2- || true)"
  case "$current" in
    ""|*"<"*|*change-this*|*replace-me*)
      if grep -qE "^$key=" .env; then
        tmp="$(mktemp)"; awk -v k="$key" -v v="$value" -F= 'BEGIN{OFS="="} $1==k{print k"="v; next} {print}' .env > "$tmp" && mv "$tmp" .env
      else echo "$key=$value" >> .env; fi
      echo "Generated $key";;
    *) echo "Kept existing $key";;
  esac
}
fill JWT_SECRET "$(rand 32)"
fill INTERNAL_SERVICE_TOKEN "$(rand 24)"
fill DB_PASSWORD "$(rand 16)"
fill ADMIN_PASSWORD "Adm1n-$(rand 6)"
grep -qE '^ADMIN_EMAIL=' .env || echo "ADMIN_EMAIL=admin@aurora.bank" >> .env
echo "Done. Now set AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY and AZURE_STORAGE_CONNECTION_STRING in .env."
