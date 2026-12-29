#!/usr/bin/env bash
# Publish one tested commit of master, and go back when it does not work.
#
#   sudo scripts/release.sh              the newest commit of origin/master
#   sudo scripts/release.sh <commit>     that commit (it must be on origin/master)
#   sudo scripts/release.sh --rollback   the release before the live one
#   sudo scripts/release.sh --prepare [commit]   build and check, but do not switch
#
# Each release is a directory with its own source, packages and static files:
# /opt/video/releases/<commit>. Nothing is built or collected in the directory that is
# being served; `current` moves in one rename when the new directory is complete.
#
# The last line says what happened, and the exit code agrees with it:
#    0  DEPLOYED, ROLLED BACK (with --rollback), PREPARED or ALREADY DEPLOYED
#    1  REFUSED: a check failed before the switch; the running release was not touched
#    2  FAILED, PREVIOUS RELEASE RESTORED
#    3  FAILED, NEEDS A PERSON
#   75  BLOCKED: another release is running, or CI has not finished; try again later
set -Eeuo pipefail
umask 022

# Only the test overrides these. sudo removes them from the environment.
ROOT="${VIDEO_ROOT:-/opt/video}"
STATE="${VIDEO_STATE:-/var/lib/video}"
SERVICE="${VIDEO_SERVICE:-video}"
RUN_AS="${VIDEO_USER:-videoapp}"
ENV_FILE="${VIDEO_ENV_FILE:-/etc/video/video.env}"
URL="${VIDEO_URL:-http://127.0.0.1:8121}"
PUBLIC_URL="${VIDEO_PUBLIC_URL-https://video.micutu.com}"
CANDIDATE_PORT="${VIDEO_CANDIDATE_PORT:-18121}"
API="${VIDEO_GITHUB_API:-https://api.github.com/repos/Alexandru2984/Live-Video-vibecoding}"
WAIT="${VIDEO_WAIT:-45}"

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OWNER="$(stat -c %U "$REPO")"
CANDIDATE="$SERVICE-candidate"
work=''

log() { printf '[%s] %s\n' "$(date +%T)" "$*"; }
result() { local code=$1; shift; printf 'RESULT: %s\n' "$*"; exit "$code"; }
refuse() { result 1 "REFUSED: $*. The running release was not touched."; }

# shellcheck disable=SC2317,SC2329  # called by the trap
cleanup() {
    systemctl stop "$CANDIDATE" 2>/dev/null || true
    [[ -z "$work" ]] || rm -rf "$work"
}
trap cleanup EXIT
trap 'refuse "line $LINENO failed: $BASH_COMMAND"' ERR

# Git, pip and collectstatic run code from the repository and from PyPI: never as root.
as_owner() { runuser -u "$OWNER" -- env -i HOME="$(getent passwd "$OWNER" | cut -d: -f6)" PATH=/usr/bin:/bin "$@"; }

# manage.py of a release as the service account, with the production settings and a private
# copy of the database. systemd reads the environment file, so no secret passes through here.
sandboxed() {
    local release=$1; shift
    systemd-run --quiet --collect --pipe --wait -p User="$RUN_AS" -p EnvironmentFile="$ENV_FILE" \
        -p WorkingDirectory="$release" -p Environment=PYTHONDONTWRITEBYTECODE=1 \
        -p UMask=0077 -p ProtectSystem=strict -p ProtectHome=yes -p NoNewPrivileges=yes \
        -p ReadWritePaths="$work" -p PrivateTmp=no \
        /usr/bin/env -u REDIS_URL DJANGO_DATABASE_PATH="$work/db.sqlite3" DJANGO_MEDIA_ROOT="$work/media" \
        "$release/.venv/bin/python" "$@"
}

# Compares the models of a release with the copy of the database, then starts it on a private
# port and reads its pages.
works_on_the_copy() {
    local release=$1 i ok=1
    sandboxed "$release" - < "$REPO/scripts/check_schema.py" || return 1
    systemctl stop "$CANDIDATE" 2>/dev/null || true
    systemd-run --quiet --collect --unit="$CANDIDATE" -p User="$RUN_AS" -p EnvironmentFile="$ENV_FILE" \
        -p WorkingDirectory="$release" -p UMask=0077 -p ProtectSystem=strict -p ProtectHome=yes \
        -p NoNewPrivileges=yes -p ReadWritePaths="$work" -p MemoryMax=256M \
        -p IPAddressDeny=any -p IPAddressAllow=localhost \
        /usr/bin/env -u REDIS_URL DJANGO_DATABASE_PATH="$work/db.sqlite3" DJANGO_MEDIA_ROOT="$work/media" \
        PYTHONDONTWRITEBYTECODE=1 "$release/.venv/bin/python" -m daphne -b 127.0.0.1 -p "$CANDIDATE_PORT" \
        websocket_project.asgi:application
    for ((i = 0; i < WAIT; i++)); do
        if curl -fsS -o /dev/null --max-time 2 -H 'Host: video.micutu.com' \
            "http://127.0.0.1:$CANDIDATE_PORT/healthz" 2>/dev/null; then ok=0; break; fi
        systemctl is-active --quiet "$CANDIDATE" || break
        sleep 1
    done
    if ((ok == 0)); then
        python3 -I "$REPO/scripts/probe_release.py" "http://127.0.0.1:$CANDIDATE_PORT" \
            --static "$release/staticfiles" || ok=1
    else
        journalctl -u "$CANDIDATE" -n 15 --no-pager -o cat >&2 || true
    fi
    systemctl stop "$CANDIDATE" 2>/dev/null || true
    return "$ok"
}

# The verdict of GitHub Actions for one commit. Only a finished, successful CI run counts;
# an answer that cannot be read is not a good one.
ci_state() {
    local runs
    runs="$(curl -fsS --max-time 20 "$API/actions/runs?head_sha=$1&per_page=100")" || { echo unavailable; return; }
    jq -r '[.workflow_runs[] | select(.path == ".github/workflows/ci.yml" and .event == "push")]
        | if length == 0 then "missing" else max_by(.id)
          | if .status != "completed" then "pending" else .conclusion end end' <<<"$runs" 2>/dev/null || echo unavailable
}

# A directory is a release only once RELEASE exists, which is written last.
prepare() {
    local revision=$1 release="$ROOT/releases/$1" previous
    if [[ -f "$release/RELEASE" ]]; then log "$revision is already built"; return; fi
    log "Building $revision"
    rm -rf "$release"
    install -d "$ROOT" "$ROOT/releases"
    install -d -o "$OWNER" "$release"
    as_owner git -C "$REPO" archive "$revision" | as_owner tar -x -C "$release"
    previous="$(readlink -f "$ROOT/current" 2>/dev/null || true)"
    if [[ -f "$previous/RELEASE" ]] && cmp -s "$previous/requirements.txt" "$release/requirements.txt" \
        && [[ "$(sed -n 's/^python=//p' "$previous/RELEASE")" == "$(/usr/bin/python3 -V)" ]]; then
        # The same packages as the live release: share its files instead of 200 MB more.
        cp -al "$previous/.venv" "$release/.venv"
    else
        as_owner /usr/bin/python3 -m venv "$release/.venv"
        as_owner "$release/.venv/bin/python" -m pip install --quiet --disable-pip-version-check \
            -r "$release/requirements.txt"
    fi
    as_owner "$release/.venv/bin/python" -m pip check >/dev/null || refuse "the packages of $revision do not fit together"
    as_owner DJANGO_SECRET_KEY=only-for-collecting-static-files DJANGO_DEBUG=False \
        "$release/.venv/bin/python" "$release/manage.py" collectstatic --noinput -v 0
    # A page loaded just before the switch still asks for the files of its own release.
    # Only that release's own files are carried over, so they do not pile up.
    if [[ -f "$previous/staticfiles/staticfiles.json" ]]; then
        jq -r '.paths[]' "$previous/staticfiles/staticfiles.json" | while IFS= read -r file; do
            [[ -e "$release/staticfiles/$file" || ! -f "$previous/staticfiles/$file" ]] \
                || install -D -m 644 "$previous/staticfiles/$file" "$release/staticfiles/$file"
        done
    fi
    # Read by nginx and by the service account, written by nobody.
    chown -R root:root "$release"
    chmod -R u+rwX,go+rX,go-w "$release"
    printf 'revision=%s\npython=%s\nbuilt_at=%s\n' "$revision" "$(/usr/bin/python3 -V)" "$(date -u +%FT%TZ)" \
        > "$release/RELEASE"
}

files_are_readable() {
    local release=$1 closed
    closed="$(runuser -u "$RUN_AS" -- find "$release" ! -readable -print -quit 2>&1)"
    [[ -z "$closed" ]] || { echo "the service account cannot read $closed" >&2; return 1; }
    closed="$(find "$release/staticfiles" \( -type f ! -perm -004 -o -type d ! -perm -005 \) -print -quit)"
    [[ -z "$closed" ]] || { echo "the web server cannot read $closed" >&2; return 1; }
}

# A consistent copy, made by the service account while the service keeps writing.
copy_database() {
    runuser -u "$RUN_AS" -- /usr/bin/python3 -I - "$1" "$2" <<'PY'
import os, sqlite3, sys
from pathlib import Path
os.umask(0o077)
source = sqlite3.connect(Path(sys.argv[1]).resolve(strict=True).as_uri() + '?mode=ro', uri=True)
target = sqlite3.connect(sys.argv[2])
source.backup(target)
if target.execute('PRAGMA quick_check').fetchone() != ('ok',):
    sys.exit('the copy of the database is damaged')
PY
}

running_release() {
    local pid
    pid="$(systemctl show "$SERVICE" -p MainPID --value)"
    if [[ "$pid" -gt 0 ]]; then readlink "/proc/$pid/cwd"; fi
}

activate() {
    point current "$1"
    systemctl restart "$SERVICE" || return 1
}

# Pages, files and database answer, and the process that answers is the new one.
live_and_working() {
    local release=$1 i
    for ((i = 0; i < WAIT; i++)); do
        if python3 -I "$REPO/scripts/probe_release.py" "$URL" --static "$ROOT/current/staticfiles" >/dev/null 2>&1; then
            break
        fi
        sleep 1
    done
    python3 -I "$REPO/scripts/probe_release.py" "$URL" --static "$ROOT/current/staticfiles" || return 1
    [[ "$(running_release)" == "$release" ]] || { echo "the service runs $(running_release)" >&2; return 1; }
}

# The visitor's way also crosses nginx and Cloudflare, which are in no release. A failure
# there is reported, but going back to older code would not repair it.
public_works() {
    local i
    [[ -n "$PUBLIC_URL" ]] || return 0
    for i in 1 2 3; do
        python3 -I "$REPO/scripts/probe_release.py" "$PUBLIC_URL" && return 0
        ((i == 3)) || sleep 5
    done
    return 1
}

point() { ln -sfn "releases/${2##*/}" "$ROOT/.$1.new" && mv -T "$ROOT/.$1.new" "$ROOT/$1"; }

[[ $EUID == 0 ]] || { echo "run it with sudo" >&2; exit 1; }

mode=deploy
case "${1:-}" in
    --rollback) mode=rollback; shift ;;
    --prepare) mode=prepare; shift ;;
    -*) echo "unknown option: $1" >&2; exit 1 ;;
esac

# The kernel drops this lock when the script and the commands it started have ended, also after
# kill -9. There is never a stale lock to delete.
exec 9>>"/run/lock/$SERVICE-release.lock"
flock -n 9 || result 75 "BLOCKED: another release of $SERVICE is running."

current="$(readlink -f "$ROOT/current" 2>/dev/null || true)"
if [[ $mode == rollback ]]; then
    target="$(readlink -f "$ROOT/previous" 2>/dev/null || true)"
    [[ -f "$target/RELEASE" ]] || refuse "no previous release is recorded"
    revision="${target##*/}"
else
    as_owner git -C "$REPO" fetch --quiet origin master || refuse "origin cannot be reached"
    revision="$(as_owner git -C "$REPO" rev-parse --verify --quiet "${1:-origin/master}^{commit}")" \
        || refuse "${1:-origin/master} is not a commit"
    as_owner git -C "$REPO" merge-base --is-ancestor "$revision" origin/master \
        || refuse "$revision is not on origin/master"
    target="$ROOT/releases/$revision"
fi
if [[ $mode != prepare && "$target" == "$current" && "$(running_release)" == "$target" ]]; then
    result 0 "ALREADY DEPLOYED: $revision"
fi

if [[ $mode != rollback ]]; then
    case "$(ci_state "$revision")" in
        success) log "CI passed for $revision" ;;
        pending | missing) result 75 "BLOCKED: CI has not finished for $revision." ;;
        unavailable) result 75 "BLOCKED: the CI result of $revision cannot be read from GitHub." ;;
        cancelled) refuse "CI was cancelled for $revision" ;;
        *) refuse "CI failed for $revision" ;;
    esac
    prepare "$revision"
fi
files_are_readable "$target" || refuse "wrong file permissions in $target"

work="$(mktemp -d "$(dirname "$STATE")/$SERVICE-release.XXXXXX")"
chown "$RUN_AS:" "$work"
copy_database "$STATE/db.sqlite3" "$work/db.sqlite3"
sandboxed "$target" manage.py check --deploy --fail-level WARNING >/dev/null || refuse "the production settings are not valid for $revision"
pending="$(sandboxed "$target" manage.py showmigrations --plan | grep '^\[ \]' || true)"
if [[ -n "$pending" ]]; then
    log "Migrations to apply:"; printf '%s\n' "$pending"
    sandboxed "$target" manage.py migrate --noinput -v 0 || refuse "a migration fails on a copy of the database"
fi
works_on_the_copy "$target" || refuse "$revision does not work on a copy of the database"
if [[ -n "$pending" && -n "$current" ]]; then
    # Code goes back; the database does not. So the running release must work after the migration.
    works_on_the_copy "$current" \
        || refuse "the running release does not work after these migrations, so there would be no way back; see README, \"Releases\""
fi
if [[ $mode == prepare ]]; then
    [[ -n "$current" ]] || ln -s "releases/$revision" "$ROOT/current"
    result 0 "PREPARED: $revision"
fi
[[ "$(systemctl show "$SERVICE" -p WorkingDirectory --value)" == "$ROOT/current" ]] \
    || refuse "$SERVICE.service does not run from $ROOT/current"

if [[ -n "$pending" ]]; then
    install -d -o "$RUN_AS" -m 700 "$STATE/before-migration"
    copy_database "$STATE/db.sqlite3" "$STATE/before-migration/$revision.sqlite3"
    log "Applying the migrations"
    systemd-run --quiet --collect --pipe --wait -p User="$RUN_AS" -p EnvironmentFile="$ENV_FILE" \
        -p WorkingDirectory="$target" -p UMask=0077 -p ProtectSystem=strict -p ProtectHome=yes -p NoNewPrivileges=yes \
        -p ReadWritePaths="$STATE" /usr/bin/env PYTHONDONTWRITEBYTECODE=1 DJANGO_DATABASE_PATH="$STATE/db.sqlite3" \
        "$target/.venv/bin/python" manage.py migrate --noinput -v 0 \
        || result 3 "FAILED, NEEDS A PERSON: a migration of $revision failed on the real database. The running release still serves; the copy from before is in $STATE/before-migration."
fi

# Where to go back to. After an interrupted switch `current` already names the target.
last_previous="$(readlink -f "$ROOT/previous" 2>/dev/null || true)"
back="$current"
[[ "$current" != "$target" ]] || back="$last_previous"

log "Switching to $revision"
trap - ERR
started=$SECONDS
if activate "$target" && live_and_working "$target"; then
    if [[ -f "$back/RELEASE" && "$back" != "$target" ]]; then point previous "$back"; fi
    for old in "$ROOT"/releases/*; do
        [[ "$old" == "$target" || "$old" == "$(readlink -f "$ROOT/previous")" ]] || rm -rf "$old"
    done
    public_works || result 3 "NEEDS A PERSON: $revision runs and works on this host, but $PUBLIC_URL does not. Check nginx and Cloudflare."
    verb=DEPLOYED; [[ $mode != rollback ]] || verb='ROLLED BACK to'
    result 0 "$verb $revision, verified in $((SECONDS - started)) s"
fi
[[ -f "$back/RELEASE" && "$back" != "$target" ]] \
    || result 3 "FAILED, NEEDS A PERSON: $revision does not work and there is no release to go back to."
log "$revision does not work; going back to ${back##*/}"
if activate "$back" && live_and_working "$back"; then
    result 2 "FAILED, PREVIOUS RELEASE RESTORED: $revision did not work; ${back##*/} runs again."
fi
result 3 "FAILED, NEEDS A PERSON: neither $revision nor ${back##*/} works. See: journalctl -u $SERVICE"
