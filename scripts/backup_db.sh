#!/bin/bash
# Consistent, verified SQLite backup via the online backup API.
set -euo pipefail
umask 077

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB="${DJANGO_DATABASE_PATH:-$PROJECT_DIR/db.sqlite3}"
BACKUP_DIR="${BACKUP_DIR:-$HOME/backups/video}"
KEEP="${KEEP:-14}"
PYTHON="$PROJECT_DIR/.venv/bin/python"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

if [[ ! "$KEEP" =~ ^[1-9][0-9]*$ ]]; then
    echo 'KEEP must be a positive integer.' >&2
    exit 1
fi

mkdir -p "$BACKUP_DIR"
TEMP_DB="$(mktemp --tmpdir="$BACKUP_DIR" .video-db.XXXXXXXX)"
TEMP_ARCHIVE=""
trap 'rm -f -- "$TEMP_DB" "$TEMP_ARCHIVE"' EXIT
TEMP_ARCHIVE="$(mktemp --tmpdir="$BACKUP_DIR" .video-archive.XXXXXXXX)"

"$PYTHON" - "$DB" "$TEMP_DB" <<'PY'
import sqlite3
import sys
from pathlib import Path

src, dst = sys.argv[1:]
# Read-only mode refuses to create an empty source if the configured path is wrong.
uri = Path(src).resolve(strict=True).as_uri() + '?mode=ro'
with sqlite3.connect(uri, uri=True) as source, sqlite3.connect(dst) as target:
    source.backup(target)
    if target.execute('PRAGMA quick_check').fetchone() != ('ok',):
        raise RuntimeError('SQLite backup integrity check failed.')
    if not target.execute("SELECT 1 FROM sqlite_master WHERE name='chat_chatroom'").fetchone():
        raise RuntimeError('The source is not an initialized chat database.')
PY

gzip -c "$TEMP_DB" > "$TEMP_ARCHIVE"
gzip -t "$TEMP_ARCHIVE"
OUT="$BACKUP_DIR/db-$(date -u +%Y%m%d-%H%M%S)-${TEMP_ARCHIVE##*.}.sqlite3.gz"
mv -- "$TEMP_ARCHIVE" "$OUT"
echo "Backup: $OUT"

# Rotate only completed archives, after the new backup has passed verification.
"$PYTHON" - "$BACKUP_DIR" "$KEEP" <<'PY'
import sys
from pathlib import Path

root = Path(sys.argv[1])
keep = int(sys.argv[2])
archives = [entry for entry in root.glob('db-*.sqlite3.gz')
            if entry.is_file() and not entry.is_symlink()]
archives.sort(key=lambda entry: (entry.stat().st_mtime_ns, entry.name), reverse=True)
for entry in archives[keep:]:
    entry.unlink()
PY
