#!/usr/bin/env bash
# Tests scripts/release.sh with a real service of its own: another unit, port, directory,
# database and account. It does not touch the production service.
#
#   sudo scripts/test_release.sh
set -euo pipefail
[[ $EUID == 0 ]] || { echo "run it with sudo" >&2; exit 1; }

source_root="$(cd "$(dirname "$0")/.." && pwd)"
owner="$(stat -c %U "$source_root")"
work="$(mktemp -d /var/lib/video-test.XXXXXX)"
service="video-release-test"
unit="/run/systemd/system/$service.service"
api_port=18911
export VIDEO_ROOT="$work/opt" VIDEO_STATE="$work/state/video" VIDEO_SERVICE="$service" VIDEO_USER=nobody \
    VIDEO_ENV_FILE="$work/env" VIDEO_URL=http://127.0.0.1:18912 VIDEO_PUBLIC_URL='' VIDEO_CANDIDATE_PORT=18913 \
    VIDEO_GITHUB_API="http://127.0.0.1:$api_port" VIDEO_WAIT=12
[[ ! -e "$unit" ]] || { echo "$unit exists; another test is running" >&2; exit 2; }

cleanup() {
    systemctl stop "$service" "$service-candidate" 2>/dev/null || true
    rm -f "$unit"; systemctl daemon-reload
    kill "${api_pid:-0}" 2>/dev/null || true
    rm -rf "$work"
}
trap cleanup EXIT

passed=0
fail() { echo "FAIL  $1" >&2; tail -25 "$work/log" >&2; exit 1; }
pass() { echo "ok    $1"; passed=$((passed + 1)); }

chmod 755 "$work"
install -d -o "$owner" "$work/git" "$work/repo"
install -d "$work/state" "$work/api"
install -d -o nobody -g nogroup -m 700 "$VIDEO_STATE"
as_owner() { runuser -u "$owner" -- env HOME="$work/git" GIT_CONFIG_NOSYSTEM=1 "$@"; }
as_owner git init -q --bare "$work/git/origin.git" -b master
tar -C "$source_root" --exclude=./.git --exclude=./.venv --exclude=./staticfiles --exclude=./node_modules \
    --exclude='./db.sqlite3*' --exclude=./output -cf - . | as_owner tar -xf - -C "$work/repo"
git_repo() { as_owner git -C "$work/repo" -c user.name=test -c user.email=test@example.invalid "$@"; }
git_repo init -q -b master
git_repo remote add origin "$work/git/origin.git"

cat > "$VIDEO_ENV_FILE" <<ENV
DJANGO_SECRET_KEY=$(openssl rand -hex 40)
DJANGO_DEBUG=False
DJANGO_ALLOWED_HOSTS=video.micutu.com
ENV
chmod 640 "$VIDEO_ENV_FILE"
cat > "$unit" <<UNIT
[Service]
User=nobody
WorkingDirectory=$VIDEO_ROOT/current
EnvironmentFile=$VIDEO_ENV_FILE
Environment=DJANGO_DATABASE_PATH=$VIDEO_STATE/db.sqlite3 PYTHONDONTWRITEBYTECODE=1
ExecStart=$VIDEO_ROOT/current/.venv/bin/python -m daphne -b 127.0.0.1 -p 18912 websocket_project.asgi:application
UMask=0077
UNIT
systemctl daemon-reload

# GitHub's answer for a commit: the file with its name, or 404.
cat > "$work/api.py" <<'PY'
import http.server, pathlib, sys, urllib.parse
class Api(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        sha = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)["head_sha"][0]
        file = pathlib.Path(sys.argv[1], sha)
        self.send_response(200 if file.exists() else 500); self.end_headers()
        self.wfile.write(file.read_bytes() if file.exists() else b"")
    def log_message(self, *args): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[2])), Api).serve_forever()
PY
python3 -I "$work/api.py" "$work/api" "$api_port" & api_pid=$!
ci() { # <commit> <status> <conclusion>
    printf '{"workflow_runs":[{"id":1,"path":".github/workflows/ci.yml","event":"push","status":"%s","conclusion":%s}]}' \
        "$2" "$3" > "$work/api/$1"
}
# commit <message>: publishes the edited tree on origin with a green CI. Sets $rev.
commit() {
    git_repo add -A; git_repo commit -q --allow-empty -m "$1"; git_repo push -q origin HEAD:master
    rev="$(git_repo rev-parse HEAD)"; ci "$rev" completed '"success"'
}
undo() { git_repo rm -rq --cached . ; git_repo checkout -q "$good" -- .; git_repo clean -fdq; }
release() { code=0; "$work/repo/scripts/release.sh" "$@" > "$work/log" 2>&1 || code=$?; }
running() { readlink "/proc/$(systemctl show "$service" -p MainPID --value)/cwd"; }
probe() { python3 "$work/repo/scripts/probe_release.py" "$VIDEO_URL" --static "$VIDEO_ROOT/current/staticfiles" >/dev/null; }
serves() { [[ "$(running)" == "$1" ]] || return 1; probe; }
sql() { runuser -u nobody -- python3 -I -c 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute(sys.argv[2]).fetchall())' "$VIDEO_STATE/db.sqlite3" "$1"; }
# refused <name> <exit code> <text of the result>: nothing changed, and the live release serves.
refused() {
    [[ $code == "$2" ]] || fail "$1: exit code $code instead of $2"
    tail -1 "$work/log" | grep -qF "$3" || fail "$1: the result does not say: $3"
    [[ "$(running)" == "$live" && "$(systemctl show "$service" -p MainPID --value)" == "$pid" ]] || fail "$1: the service was touched"
    [[ "$(readlink -f "$VIDEO_ROOT/current")" == "$live" ]] || fail "$1: the live release changed"
    probe || fail "$1: the live release does not work"
    [[ "$(systemctl is-active "$service-candidate")" != active ]] || fail "$1: a candidate was left running"
    pass "$1"
}
now_live() { live="$VIDEO_ROOT/releases/$rev"; pid="$(systemctl show "$service" -p MainPID --value)"; }

commit "first release"; good="$rev"
runuser -u nobody -- python3 -I -c 'import sqlite3,sys; sqlite3.connect(sys.argv[1]).execute("PRAGMA journal_mode=WAL")' "$VIDEO_STATE/db.sqlite3"
release --prepare
[[ $code == 0 && "$(tail -1 "$work/log")" == "RESULT: PREPARED: $rev" ]] || fail "prepare the first release"
systemctl is-active --quiet "$service" && fail "prepare started the service"
release
[[ $code == 0 ]] || fail "first deployment: exit code $code"
now_live; [[ "$(running)" == "$live" ]] || fail "first deployment: another release runs"
pass "the first release is prepared, migrated and deployed"
release; refused "the same release is not deployed again" 0 "ALREADY DEPLOYED: $rev"

# What CI says, and what it does not say.
commit "next release"
ci "$rev" in_progress null; release; refused "CI is still running" 75 "CI has not finished"
ci "$rev" completed '"failure"'; release; refused "CI failed" 1 "CI failed"
ci "$rev" completed '"cancelled"'; release; refused "CI was cancelled" 1 "CI was cancelled"
printf '{"workflow_runs":[]}' > "$work/api/$rev"; release; refused "CI never started" 75 "CI has not finished"
rm "$work/api/$rev"; release; refused "GitHub does not answer" 75 "cannot be read"
[[ ! -e "$VIDEO_ROOT/releases/$rev" ]] || fail "an untested commit was built"
ci "$rev" completed '"success"'

exec 8>>"/run/lock/$service-release.lock"; flock 8
release; refused "another release is running" 75 "another release"
exec 8>&-

# The incident of 2026-12-29: files that only their owner can read. The build repairs the
# modes by itself, so the damage is done to a finished release here.
as_owner sed -i "s/'OPTIONS': {'file_permissions_mode': 0o644},//" "$work/repo/websocket_project/settings.py"
commit "collected files are private again"
release --prepare; refused "prepare does not switch" 0 "PREPARED"
[[ -z "$(find "$VIDEO_ROOT/releases/$rev/staticfiles" ! -perm -044 -print -quit)" ]] || fail "private static files were published"
pass "private upload permissions do not reach the static files"
style="$(find "$VIDEO_ROOT/releases/$rev/staticfiles" -name '*.*.css' | head -1)"
chmod 600 "$style"; release; refused "a static file the web server cannot read" 1 "wrong file permissions"
chmod 644 "$style"
page="$(curl -s -H 'Host: video.micutu.com' "$VIDEO_URL/" | grep -oE '/static/[^"]+\.css' | head -1)"
mv "$VIDEO_ROOT/releases/$rev/staticfiles/${page#/static/}" "$work/kept"
release; refused "a static file that is missing" 1 "does not work on a copy"
undo

git_repo rm -q chat/templates/registration/login.html 2>/dev/null \
    || git_repo rm -q "$(cd "$work/repo" && find . -name login.html -not -path './.venv/*' | head -1)"
commit "a template is missing"; release; refused "a missing template" 1 "does not work on a copy"
undo
echo 'import package_that_is_not_installed' | as_owner tee -a "$work/repo/chat/views.py" >/dev/null
commit "a package is missing"; release; refused "a missing package" 1 "production settings are not valid"
undo

last="$(find "$work/repo/chat/migrations" -name '0*.py' -printf '%f\n' | sort | tail -1)"; last="${last%.py}"
migration() { # <operations>
    as_owner tee "$work/repo/chat/migrations/9000_test.py" >/dev/null <<PY
from django.db import migrations
class Migration(migrations.Migration):
    dependencies = [('chat', '$last')]
    operations = [$1]
PY
}
applied() { [[ "$(sql "SELECT count(*) FROM django_migrations WHERE name='9000_test'")" == "[($1,)]" ]]; }
migration "migrations.RunSQL('ALTER TABLE no_such_table ADD COLUMN x int')"
commit "a migration that fails"; release; refused "a migration that fails" 1 "a migration fails on a copy"
applied 0 || fail "a failed migration was recorded"
migration "migrations.RunSQL('ALTER TABLE chat_chatroom RENAME COLUMN name TO title')"
as_owner sed -i "s/    name = models.CharField(max_length=100, unique=True)/    name = models.CharField(max_length=100, unique=True, db_column='title')/" "$work/repo/chat/models.py"
commit "a migration the live release cannot use"; release
refused "a migration without a way back" 1 "no way back"
applied 0 || fail "an incompatible migration was applied"
migration "migrations.RunSQL('DROP TABLE chat_polloption')"
commit "a migration that drops a table in use"; release
refused "a migration that drops a table in use" 1 "does not work on a copy"
undo

# Works beside the live release, fails in its place.
as_owner sed -i "1i import sys\nif '18913' not in sys.argv: raise SystemExit('broken in production')" "$work/repo/websocket_project/asgi.py"
commit "fails after the switch"; release
[[ $code == 2 ]] || fail "failure after the switch: exit code $code instead of 2"
tail -1 "$work/log" | grep -qF "PREVIOUS RELEASE RESTORED" || fail "failure after the switch: wrong result"
serves "$live" || fail "failure after the switch: the previous release is not back"
pid="$(systemctl show "$service" -p MainPID --value)"
pass "a release that fails after the switch is taken back"
undo

# Interrupted while it is being checked.
commit "interrupted"
"$work/repo/scripts/release.sh" > "$work/log" 2>&1 & releasing=$!
for _ in $(seq 300); do systemctl is-active --quiet "$service-candidate" && break; sleep 0.1; done
kill -KILL "$releasing"; wait "$releasing" 2>/dev/null || true
systemctl stop "$service-candidate" 2>/dev/null || true
serves "$live" || fail "a killed release touched the service"
# A command that the killed script had started keeps the lock until it ends.
flock -w 60 "/run/lock/$service-release.lock" true || fail "a killed release left the lock behind"
pass "a killed release does not touch the service"

migration "migrations.RunSQL('ALTER TABLE chat_chatroom ADD COLUMN extra int')"
before="$live"
commit "a compatible migration"; release
[[ $code == 0 && "$(tail -1 "$work/log")" == "RESULT: DEPLOYED $rev"* ]] || fail "deployment with a migration: exit code $code"
now_live; serves "$live" || fail "deployment with a migration: another release runs"
applied 1 || fail "the migration was not applied"
[[ -s "$VIDEO_STATE/before-migration/$rev.sqlite3" ]] || fail "there is no copy from before the migration"
[[ "$(readlink -f "$VIDEO_ROOT/previous")" == "$before" ]] || fail "the previous release was not recorded"
[[ "$(find "$VIDEO_ROOT/releases" -mindepth 1 -maxdepth 1 | wc -l)" == 2 ]] || fail "old releases were not removed"
pass "a compatible migration is applied before the switch"

release --rollback
[[ $code == 0 ]] || fail "rollback: exit code $code"
serves "$before" || fail "rollback: the previous release is not back"
pass "the previous release comes back and works with the newer database"
echo "$passed release tests passed"
