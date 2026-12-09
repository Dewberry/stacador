#!/usr/bin/env bash

set -euo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
SOURCE="$REPO_ROOT/docs/diagrams/stacador.drawio"
DIAGRAMS="$REPO_ROOT/docs/diagrams"

DRAWIO="${DRAWIO:-}"
DRAWIO_IMAGE="${DRAWIO_IMAGE:-rlespinasse/drawio-desktop-headless:latest}"
if [[ -n "$DRAWIO" ]]; then
    DRAWIO_CMD=("$DRAWIO")
elif command -v drawio >/dev/null 2>&1; then
    DRAWIO_CMD=(drawio)
elif command -v draw.io >/dev/null 2>&1; then
    DRAWIO_CMD=(draw.io)
elif command -v docker >/dev/null 2>&1 && docker image inspect "$DRAWIO_IMAGE" >/dev/null 2>&1; then
    DRAWIO_CMD=(docker run --rm -v "$REPO_ROOT:/data" "$DRAWIO_IMAGE")
    SOURCE="/data/docs/diagrams/stacador.drawio"
    DIAGRAMS="/data/docs/diagrams"
else
    printf 'Draw.io CLI not found. Install it, set DRAWIO, or load the Docker image %s.\n' "$DRAWIO_IMAGE" >&2
    exit 1
fi

command -v "${DRAWIO_CMD[0]}" >/dev/null 2>&1 || [[ -x "${DRAWIO_CMD[0]}" ]] || {
    printf 'Draw.io CLI is not executable: %s\n' "${DRAWIO_CMD[0]}" >&2
    exit 1
}

"${DRAWIO_CMD[@]}" -x -f svg --embed-svg-fonts false -p 1 -o "$DIAGRAMS/team-workflow.svg" "$SOURCE"
"${DRAWIO_CMD[@]}" -x -f svg --embed-svg-fonts false -p 2 -o "$DIAGRAMS/folder-structure.svg" "$SOURCE"
