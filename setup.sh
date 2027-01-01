#!/usr/bin/env bash
# Sets up and starts Torva on Linux or macOS. Needs Docker, nothing else. Safe to run again.
#
#   ./setup.sh          ask the questions, download the models, start
#   ./setup.sh --yes    no questions: use .env as it is (it is created from .env.example when missing)
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

step() { printf '\n== %s\n' "$*"; }
die() { printf '\nSetup stopped: %s\n' "$*" >&2; exit 1; }

ASK=1
case "${1:-}" in
  "") ;;
  --yes) ASK=0 ;;
  *) die "unknown option $1 (there is only --yes)" ;;
esac

command -v docker >/dev/null || die "Docker is not installed. Get it from https://docs.docker.com/get-docker/ and run this again."
docker compose version >/dev/null 2>&1 || die "Docker Compose is missing. Install the docker-compose-plugin package."
docker info >/dev/null 2>&1 || die "Docker does not answer. Start Docker Desktop, or on Linux run: sudo usermod -aG docker \$USER   then log out and in again."

[ -f .env ] || cp .env.example .env
chmod 600 .env
mkdir -p data
# ./data belongs to you, so the container runs as you.
for pair in "PUID=$(id -u)" "PGID=$(id -g)"; do
  grep -v "^${pair%%=*}=" .env > .env.new || [ $? -eq 1 ]
  echo "$pair" >> .env.new
  chmod 600 .env.new
  mv .env.new .env
done

step "1 of 4  Building Torva (a few minutes the first time)"
docker compose build torva

step "2 of 4  Settings"
if [ "$ASK" = 1 ]; then
  docker compose run --rm --no-deps -v "$PWD:/setup" torva python -m server.setup_wizard --docker --dir /setup
fi
docker compose run --rm --no-deps torva python -m server.config_check || die "fix the lines marked PROBLEM in .env, then run ./setup.sh --yes"

step "3 of 4  Speech models"
docker compose run --rm --no-deps torva python -m server.fetch_models || die "the models could not be downloaded. Run this again; finished files are kept."

step "4 of 4  Starting"
if grep -q '^COMPOSE_PROFILES=.*llm' .env; then
  echo "The bundled language model is downloaded now, about 2 GB (plus the Ollama image on a first install). To watch: docker compose logs -f ollama"
fi
docker compose up -d --wait || die "Torva did not come up. The reason is in: docker compose logs torva"

PORT="$(docker compose port torva 8765 | sed 's/.*://')"
if [ "$(uname)" = Darwin ]; then
  ADDRESS="$(ipconfig getifaddr en0 || ipconfig getifaddr en1 || echo localhost)"
else
  ADDRESS="$(ip -4 route get 1.1.1.1 | awk '{ for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1) }')"
fi
cat <<EOF

Torva is running.

  Try it now      http://${ADDRESS:-localhost}:${PORT}
  On a display    open  http://${ADDRESS:-localhost}:${PORT}/app  in its browser to install the app
                  or over adb:  docker compose run --rm torva scripts/display.sh <address of the display> --install
  Change things   edit .env, then  docker compose up -d --force-recreate
EOF
