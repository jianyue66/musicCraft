#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec "$ROOT/.midigpt-venv/bin/python" "$ROOT/services/midi_worker/server.py" "$@"
