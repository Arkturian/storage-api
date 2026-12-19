#!/usr/bin/env bash
# Isolated self-test for .devops/scripts/deploy-arkserver.sh.
#
# Never touches real services, files or databases: everything lives in a
# temp dir; sudo/systemctl/curl/journalctl/hostname/tee are fakes on PATH;
# git uses a local bare repo as origin; the "DB" is a throwaway SQLite file.
#
# Usage: PYTEST_PYTHONPATH=<dir with pytest> .devops/tests/test-deploy-arkserver.sh
#        (PYTHON=<interpreter> optional, default python3)

set -uo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
SCRIPT="$HERE/../scripts/deploy-arkserver.sh"
PY="${PYTHON:-python3}"
T="$(mktemp -d)"; chmod 700 "$T"
trap 'sudo -n rm -rf "$T/backups" 2>/dev/null; rm -rf "$T"' EXIT
pass=0; failn=0
ok()  { echo "  ✓ $*"; pass=$((pass + 1)); }
bad() { echo "  ✗ $*"; failn=$((failn + 1)); }

# ------------------------------------------------------------------ fakes
mkdir -p "$T/bin"
cat > "$T/bin/sudo" <<'EOF'
#!/usr/bin/env bash
# Default: drop sudo, run as the invoking user. With FAKE_REAL_SUDO=1 (case K)
# file operations run under REAL sudo so the private backup is truly
# unreadable to the invoking user — but only an allowlist of commands, only
# on paths inside the test dir, and systemctl/journalctl always stay fakes.
user=""
while [[ "${1:-}" == -* ]]; do case "$1" in -u) user="$2"; shift 2 ;; *) shift ;; esac; done
case "$1" in systemctl|journalctl) exec "$FAKE_BIN/$1" "${@:2}" ;; esac
[[ "${FAKE_REAL_SUDO:-0}" == 1 ]] || exec "$@"
case "$1" in install|cp|rm|mv|tee|sed|test|cmp|python3) ;; *) echo "fake sudo: $1 not allowed" >&2; exit 97 ;; esac
for a in "${@:2}"; do
  if [[ "$a" == /* && "$a" != "$FAKE_ROOT"/* && "$a" != /dev/stdin ]]; then
    echo "fake sudo: path outside test dir: $a" >&2; exit 98
  fi
done
exec /usr/bin/sudo -n ${user:+-u "$user"} "$@"
EOF
cat > "$T/bin/systemctl" <<'EOF'
#!/usr/bin/env bash
# restart: pops the next exit code from $FAKE/restart_rc (one per line; empty → 0).
# Workers (#4523): $FAKE/units holds "<unit> <WorkingDirectory> <state>" lines,
# @LIVE@ stands for STORAGE_LIVE_DIR. $FAKE/crash names a unit whose first
# is-active after a restart reports "activating" (crashed at import).
echo "systemctl $*" >> "$FAKE/events"
case "$1" in
  list-units)
    [[ -s "$FAKE/units" ]] && awk '$3=="active"{print $1" loaded active running fake"}' "$FAKE/units"
    exit 0 ;;
  show)
    unit="${*: -1}"
    case " $* " in
      *" WorkingDirectory "*) awk -v u="$unit" '$1==u{print $2}' "$FAKE/units" | sed "s|@LIVE@|$STORAGE_LIVE_DIR|" ;;
      *" MainPID "*) echo 4242 ;;
    esac
    exit 0 ;;
  is-active)
    if [[ -s "$FAKE/crash" && "$(cat "$FAKE/crash")" == "$2" ]]; then : > "$FAKE/crash"; echo activating; exit 3; fi
    echo active; exit 0 ;;
esac
rc=0
if [[ -s "$FAKE/restart_rc" ]]; then rc="$(head -n1 "$FAKE/restart_rc")"; sed -i 1d "$FAKE/restart_rc"; fi
# A started process reads .deployed-rev once (#3508); $FAKE/stuck_rev simulates
# one that keeps reporting an old commit.
if [[ "$rc" == 0 ]]; then
  if [[ -s "$FAKE/stuck_rev" ]]; then cp "$FAKE/stuck_rev" "$FAKE/started_rev"
  else cat "$STORAGE_LIVE_DIR/.deployed-rev" > "$FAKE/started_rev" 2>/dev/null || : > "$FAKE/started_rev"; fi
fi
exit "$rc"
EOF
cat > "$T/bin/curl" <<'EOF'
#!/usr/bin/env bash
# With -w: the status code. Without: the /health body with the commit the
# running process read at start.
if [[ " $* " == *" -w "* ]]; then printf '%s' "$(cat "$FAKE/health" 2>/dev/null || echo 200)"; exit 0; fi
c="$(tr -d '[:space:]' < "$FAKE/started_rev" 2>/dev/null)"
printf '{"status":"healthy","service":"storage-api","commit":%s}' "$([[ -n "$c" ]] && echo "\"$c\"" || echo null)"
EOF
cat > "$T/bin/journalctl" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
cat > "$T/bin/hostname" <<'EOF'
#!/usr/bin/env bash
echo arkserver.arkturian.com
EOF
cat > "$T/bin/tee" <<'EOF'
#!/usr/bin/env bash
# Fails (after a partial write) when the target matches $FAKE/fail_tee.
for a in "$@"; do
  if [[ -s "$FAKE/fail_tee" && "$a" == *"$(cat "$FAKE/fail_tee")" ]]; then
    echo "partial" > "$a"; echo "tee: simulated write error" >&2; exit 5
  fi
done
exec /usr/bin/tee "$@"
EOF
chmod 755 "$T/bin/"*

# -------------------------------------------------------- repo + "origin"
git init -q --bare "$T/origin.git"
git init -q -b main "$T/repo"
cd "$T/repo"
git config user.email t@t; git config user.name t
mkdir -p .devops/scripts storage tests
cp "$SCRIPT" .devops/scripts/
echo v1 > main.py; echo v1 > storage/routes.py; echo m > models.py
printf 'def test_ok():\n    assert True\n' > tests/test_ok.py
git add -A; git commit -qm c1; C1="$(git rev-parse HEAD)"
echo v2 > main.py; echo v2 > storage/routes.py
git commit -qam c2; C2="$(git rev-parse HEAD)"
git remote add origin "$T/origin.git"; git push -q origin main

# ------------------------------------------------------------ per-case env
fresh_live() {
  sudo -n rm -rf "$T/backups" 2>/dev/null
  rm -rf "$T/live" "$T/backups" "$T/fake"
  mkdir -p "$T/live/storage" "$T/live/venv/bin" "$T/backups" "$T/fake"
  echo v1 > "$T/live/main.py"; echo v1 > "$T/live/storage/routes.py"; echo m > "$T/live/models.py"
  printf 'Code == storage-api origin/main @ %s (seed).\n' "${C1:0:7}" > "$T/live/DEPLOYED_REVISION.txt"
  ln -s "$(command -v "$PY")" "$T/live/venv/bin/python"
  "$PY" -c "import sqlite3; c=sqlite3.connect('$T/db.sqlite'); c.execute('create table if not exists x(a)'); c.commit()"
}
run() {
  PATH="$T/bin:$PATH" FAKE="$T/fake" FAKE_BIN="$T/bin" FAKE_ROOT="$T" \
  STORAGE_LIVE_DIR="$T/live" STORAGE_DB_PATH="$T/db.sqlite" STORAGE_BACKUP_ROOT="$T/backups" \
  DEPLOY_LOCK_FILE="$T/lock" DEPLOY_BACKUP_OWNER="${BOWNER:-$(id -un)}" DEPLOY_BACKUP_GROUP="${BGROUP:-$(id -gn)}" \
  DEPLOY_HEALTH_TRIES=2 \
    "$T/repo/.devops/scripts/deploy-arkserver.sh" "$@" > "$T/out" 2>&1
}
live_is_v1() {
  [[ "$(cat "$T/live/main.py")" == v1 && "$(cat "$T/live/storage/routes.py")" == v1 ]]
}
no_marker() {
  [[ ! -e "$T/live/.deployed-rev" && ! -e "$T/live/.deployed-commit" ]] && grep -q "(seed)" "$T/live/DEPLOYED_REVISION.txt" \
    && ! grep -q deploy-arkserver.sh "$T/live/DEPLOYED_REVISION.txt"
}

echo "A) restart fails (exit 42), rollback succeeds"
fresh_live; printf '42\n0\n' > "$T/fake/restart_rc"
run --expect "$C2" --from "$C1"; rc=$?
[[ $rc -eq 42 ]] && ok "original exit code 42 kept" || bad "exit $rc, expected 42"
live_is_v1 && ok "files restored" || bad "files not restored"
no_marker && ok "no success marker" || bad "marker written"
[[ "$(grep -c restart "$T/fake/events")" -eq 2 ]] && ok "rollback restarted the service" || bad "restart count $(grep -c restart "$T/fake/events")"
grep -q "rollback complete" "$T/out" && ok "rollback reported" || bad "no rollback report"

echo "B) mid-copy write error on the second file"
fresh_live; echo storage/routes.py > "$T/fake/fail_tee"
run --expect "$C2" --from "$C1"; rc=$?
[[ $rc -ne 0 ]] && ok "fails (exit $rc)" || bad "exit 0"
live_is_v1 && ok "first (already copied) and partial file restored" || bad "files: $(cat "$T/live/main.py")/$(cat "$T/live/storage/routes.py")"
no_marker && ok "no success marker" || bad "marker written"
grep -q "rollback complete" "$T/out" && ok "rollback reported" || bad "no rollback report"

echo "C) restart keeps failing: rollback failure surfaced"
fresh_live; printf '42\n42\n' > "$T/fake/restart_rc"
run --expect "$C2" --from "$C1"; rc=$?
[[ $rc -eq 42 ]] && ok "original exit code 42 kept" || bad "exit $rc"
grep -q "ROLLBACK FAILED" "$T/out" && ok "rollback failure reported" || bad "rollback failure hidden"
live_is_v1 && ok "files still restored" || bad "files not restored"
no_marker && ok "no success marker" || bad "marker written"

echo "D) health fails after restart"
fresh_live; echo 503 > "$T/fake/health"
run --expect "$C2" --from "$C1"; rc=$?
[[ $rc -ne 0 ]] && ok "fails (exit $rc)" || bad "exit 0"
live_is_v1 && ok "files restored" || bad "files not restored"
grep -q "ROLLBACK FAILED" "$T/out" && ok "unhealthy rollback reported as failed" || bad "rollback health not checked"
no_marker && ok "no success marker" || bad "marker written"

echo "E) --expect differs from origin/main"
fresh_live
run --expect "$C1" --from "$C1"; rc=$?
[[ $rc -ne 0 ]] && grep -q "refusing to deploy anything else" "$T/out" && ok "refused" || bad "exit $rc"
live_is_v1 && no_marker && [[ ! -e "$T/fake/events" ]] && ok "nothing touched" || bad "touched"

echo "F) lock held by another run"
fresh_live
exec 8>>"$T/lock"; flock -n 8
run --expect "$C2" --from "$C1"; rc=$?
exec 8>&-
[[ $rc -ne 0 ]] && grep -q "another deploy holds" "$T/out" && ok "refused while locked" || bad "exit $rc"
live_is_v1 && [[ ! -e "$T/fake/events" ]] && ok "nothing touched" || bad "touched"

echo "G) --expect missing"
fresh_live
run --from "$C1"; rc=$?
[[ $rc -ne 0 ]] && grep -q "expect <sha> is required" "$T/out" && ok "refused" || bad "exit $rc"

echo "L) restarted process reports another commit than the target (#3508)"
fresh_live; echo "$C1" > "$T/fake/stuck_rev"
run --expect "$C2" --from "$C1"; rc=$?
[[ $rc -ne 0 ]] && grep -q "health reports commit '$C1', expected $C2" "$T/out" && ok "refused" || { bad "exit $rc"; tail -5 "$T/out"; }
live_is_v1 && ok "files restored" || bad "files not restored"
no_marker && ok "no success marker, .deployed-rev rolled back" || bad "marker written"
rm -f "$T/fake/stuck_rev"

echo "M) workers (#4523): active units in LIVE restart after the API, others untouched"
fresh_live
printf 'w1.service @LIVE@ active\nw2.service @LIVE@ inactive\nother.service /elsewhere active\nstorage-api.service @LIVE@ active\n' > "$T/fake/units"
DEPLOY_WORKER_SETTLE=0 run --expect "$C2" --from "$C1"; rc=$?
[[ $rc -eq 0 ]] && ok "exit 0" || { bad "exit $rc"; tail -8 "$T/out"; }
grep -q "workers to restart after the API: w1.service$" "$T/out" && ok "plan names w1 only" || bad "plan: $(grep 'workers to restart' "$T/out")"
grep -q "^systemctl restart w1.service$" "$T/fake/events" && ok "w1 restarted" || bad "w1 not restarted"
! grep -qE "^systemctl restart (w2|other)\.service" "$T/fake/events" && ok "inactive and foreign units untouched" || bad "touched w2/other"
[[ "$(grep -c '^systemctl restart storage-api.service$' "$T/fake/events")" -eq 1 ]] && ok "API restarted once" || bad "API restarts $(grep -c 'restart storage-api' "$T/fake/events")"
[[ "$(grep -n 'restart' "$T/fake/events" | head -1)" == *storage-api.service ]] && ok "API before workers" || bad "order wrong"

echo "N) a worker does not come up: rollback restores files and restarts it again"
fresh_live
printf 'w1.service @LIVE@ active\n' > "$T/fake/units"; echo w1.service > "$T/fake/crash"
DEPLOY_WORKER_SETTLE=0 run --expect "$C2" --from "$C1"; rc=$?
[[ $rc -ne 0 ]] && grep -q "worker w1.service not up" "$T/out" && ok "fails, names the worker" || { bad "exit $rc"; tail -8 "$T/out"; }
live_is_v1 && ok "files restored" || bad "files not restored"
no_marker && ok "no success marker" || bad "marker written"
[[ "$(grep -c '^systemctl restart w1.service$' "$T/fake/events")" -eq 2 ]] && ok "rollback restarted the worker" || bad "w1 restarts $(grep -c 'restart w1' "$T/fake/events")"
grep -q "rollback complete" "$T/out" && ok "rollback reported" || bad "no rollback report"

echo "O) dry run names the workers and restarts nothing"
fresh_live
printf 'w1.service @LIVE@ active\n' > "$T/fake/units"
run --dry-run --expect "$C2" --from "$C1"; rc=$?
[[ $rc -eq 0 ]] && grep -q "workers to restart after the API: w1.service$" "$T/out" && ok "plan shown" || { bad "exit $rc"; tail -5 "$T/out"; }
! grep -q "restart" "$T/fake/events" 2>/dev/null && ok "nothing restarted" || bad "restarted in dry run"
live_is_v1 && no_marker && ok "nothing changed" || bad "changed"

echo "H) success"
fresh_live
run --expect "$C2" --from "$C1"; rc=$?
[[ $rc -eq 0 ]] && ok "exit 0" || { bad "exit $rc"; tail -20 "$T/out"; }
[[ "$(cat "$T/live/main.py")" == v2 && "$(cat "$T/live/storage/routes.py")" == v2 ]] && ok "files are v2" || bad "files not v2"
[[ "$(cat "$T/live/.deployed-rev")" == "$C2" ]] && ok ".deployed-rev = target" || bad ".deployed-rev wrong"
[[ "$(cat "$T/live/.deployed-commit")" == "$C2" ]] && ok ".deployed-commit = target (#3583)" || bad ".deployed-commit wrong"
[[ ! "$T/live/main.py" -nt "$T/live/.deployed-commit" && ! "$T/live/storage/routes.py" -nt "$T/live/.deployed-commit" ]] && ok ".deployed-commit not older than the copied files" || bad "copied file newer than .deployed-commit"
grep -q "origin/main @ ${C2:0:7} " "$T/live/DEPLOYED_REVISION.txt" && ok "DEPLOYED_REVISION updated" || bad "DEPLOYED_REVISION not updated"
[[ "$(cat "$T/fake/started_rev")" == "$C2" ]] && ok "restarted process reports the target (#3508)" || bad "/health reports $(cat "$T/fake/started_rev")"
b="$(ls -d "$T"/backups/*)"; [[ "$(stat -c %a "$b")" == 700 && "$(stat -c %a "$b/storage.db")" == 600 ]] && ok "backup 700/600" || bad "backup modes $(stat -c %a "$b" "$b/storage.db" | tr '\n' ' ')"

echo "I) second run: already deployed, nothing touched"
: > "$T/fake/events"
run --expect "$C2"; rc=$?
[[ $rc -eq 0 ]] && grep -q "Already deployed" "$T/out" && [[ ! -s "$T/fake/events" ]] && ok "idempotent" || bad "exit $rc"

echo "J) tooling-only release: no copy, markers advance, restart so /health names c3"
cd "$T/repo"; echo "# tool" >> .devops/scripts/deploy-arkserver.sh; git commit -qam c3; C3="$(git rev-parse HEAD)"; git push -q origin main; cd - > /dev/null
: > "$T/fake/events"
run --expect "$C3"; rc=$?
[[ $rc -eq 0 ]] && ok "exit 0" || { bad "exit $rc"; tail -5 "$T/out"; }
[[ "$(grep -c restart "$T/fake/events")" -eq 1 ]] && ok "one restart" || bad "restart count $(grep -c restart "$T/fake/events")"
[[ "$(cat "$T/live/main.py")" == v2 && "$(cat "$T/live/.deployed-rev")" == "$C3" ]] && ok "files unchanged, marker = c3" || bad "state wrong"
[[ "$(cat "$T/fake/started_rev")" == "$C3" ]] && ok "/health reports c3" || bad "/health reports $(cat "$T/fake/started_rev")"
[[ "$(cat "$T/live/.deployed-commit")" == "$C3" ]] && ok ".deployed-commit = c3 on a tooling-only release" || bad ".deployed-commit wrong"

echo "K) private backup unreadable to the invoking user (real sudo, root 700): restart fails, rollback restores"
if /usr/bin/sudo -n true 2>/dev/null; then
  cd "$T/repo"; echo v4 > main.py; echo v4 > storage/routes.py; git commit -qam c4; C4="$(git rev-parse HEAD)"; git push -q origin main; cd - > /dev/null
  fresh_live; echo "$C3" > "$T/live/.deployed-rev"; echo "$C3" > "$T/live/.deployed-commit"
  echo v2 > "$T/live/main.py"; echo v2 > "$T/live/storage/routes.py"
  printf '42\n0\n' > "$T/fake/restart_rc"
  FAKE_REAL_SUDO=1 BOWNER=root BGROUP=root run --expect "$C4"; rc=$?
  b="$(sudo -n ls -d "$T"/backups/* 2>/dev/null | head -1)"
  [[ -n "$b" && ! -r "$b" ]] && ok "backup really unreadable to $(id -un)" || bad "backup readable or missing: $b"
  [[ $rc -eq 42 ]] && ok "original exit code 42 kept" || { bad "exit $rc"; tail -8 "$T/out"; }
  [[ "$(cat "$T/live/main.py" 2>/dev/null)" == v2 && "$(cat "$T/live/storage/routes.py" 2>/dev/null)" == v2 ]] \
    && ok "files restored from the private backup (not deleted)" || bad "files: $(cat "$T/live/main.py" 2>&1)/$(cat "$T/live/storage/routes.py" 2>&1)"
  [[ "$(cat "$T/live/.deployed-rev")" == "$C3" && "$(cat "$T/live/.deployed-commit")" == "$C3" ]] && grep -q "(seed)" "$T/live/DEPLOYED_REVISION.txt" && ok "markers restored" || bad "markers wrong"
  grep -q "rollback complete" "$T/out" && ok "rollback reported" || bad "no rollback report"
else
  echo "  - skipped: needs passwordless sudo"; failn=$((failn + 1))
fi

# #5641: requirements.txt. LIVE keeps a deliberate line-for-line difference
# (here: the git+ line is a local path). Seed LIVE at C5 by hand for each case.
cd "$T/repo"
printf 'fastapi>=0.1\ngit+https://example.invalid/mac-transcoding-api.git@dev\n' > requirements.txt
git add requirements.txt; git commit -qm c5; C5="$(git rev-parse HEAD)"; git push -q origin main
cd - > /dev/null
seed_c5() {
  fresh_live
  for f in main.py storage/routes.py models.py; do git -C "$T/repo" show "$C5:$f" > "$T/live/$f"; done
  printf 'fastapi>=0.1\n/var/code/mac-transcoding-api\n' > "$T/live/requirements.txt"
  echo "$C5" > "$T/live/.deployed-rev"; echo "$C5" > "$T/live/.deployed-commit"
}
live_req_c5() { [[ "$(cat "$T/live/requirements.txt")" == $'fastapi>=0.1\n/var/code/mac-transcoding-api' ]]; }

echo "P) requirements.txt adds an installed package: merged, LIVE difference kept"
cd "$T/repo"; printf 'packaging>=1\n' >> requirements.txt; git commit -qam c6; C6="$(git rev-parse HEAD)"; git push -q origin main; cd - > /dev/null
seed_c5
run --expect "$C6"; rc=$?
[[ $rc -eq 0 ]] && ok "exit 0" || { bad "exit $rc"; tail -8 "$T/out"; }
[[ "$(cat "$T/live/requirements.txt")" == $'fastapi>=0.1\n/var/code/mac-transcoding-api\npackaging>=1' ]] \
  && ok "new line added, local path kept" || bad "LIVE requirements: $(tr '\n' '|' < "$T/live/requirements.txt")"
grep -q "1 line(s) added, all installed; 1 LIVE difference(s) kept" "$T/out" && ok "reported" || bad "no report"
b="$(ls -d "$T"/backups/* | tail -1)"; [[ "$(cat "$b/live/requirements.txt")" == $'fastapi>=0.1\n/var/code/mac-transcoding-api' ]] \
  && ok "old LIVE file backed up" || bad "backup missing"

echo "Q) requirements.txt adds a package that is not installed: stops, nothing touched"
cd "$T/repo"; printf 'packaging>=999\n' >> requirements.txt; git commit -qam c7; C7="$(git rev-parse HEAD)"; git push -q origin main; cd - > /dev/null
seed_c5
run --expect "$C7"; rc=$?
[[ $rc -ne 0 ]] && grep -q "not installed in the LIVE venv: packaging>=999" "$T/out" && ok "refused, names the package" || { bad "exit $rc"; tail -5 "$T/out"; }
live_req_c5 && [[ "$(cat "$T/live/.deployed-rev")" == "$C5" ]] && [[ ! -e "$T/fake/events" ]] && ok "nothing touched" || bad "touched"

echo "R) requirements.txt removes a line: stops for a decision by hand"
cd "$T/repo"; printf 'git+https://example.invalid/mac-transcoding-api.git@dev\n' > requirements.txt; git commit -qam c8; C8="$(git rev-parse HEAD)"; git push -q origin main; cd - > /dev/null
seed_c5
run --expect "$C8"; rc=$?
[[ $rc -ne 0 ]] && grep -q "removes or changes lines" "$T/out" && ok "refused" || { bad "exit $rc"; tail -5 "$T/out"; }
live_req_c5 && [[ ! -e "$T/fake/events" ]] && ok "nothing touched" || bad "touched"

# #7418: the private package moves verbatim from requirements.txt into
# requirements-transcoding.txt. Exactly that removal is accepted.
c5_commit() {  # <name> <requirements.txt> [<requirements-transcoding.txt>]
  cd "$T/repo"; git rm -q --cached --ignore-unmatch requirements-transcoding.txt; rm -f requirements-transcoding.txt
  printf '%s' "$2" > requirements.txt
  if [[ $# -ge 3 ]]; then printf '%s' "$3" > requirements-transcoding.txt; git add requirements-transcoding.txt; fi
  git add requirements.txt; git commit -qm "$1"; git rev-parse HEAD; git push -q origin main; cd - > /dev/null
}

echo "S) the git+ line moves into requirements-transcoding.txt: merged, LIVE path line leaves with it"
C9="$(c5_commit c9 $'fastapi>=0.1\n' $'# moved\ngit+https://example.invalid/mac-transcoding-api.git@dev\n')"
seed_c5
run --expect "$C9"; rc=$?
[[ $rc -eq 0 ]] && ok "exit 0" || { bad "exit $rc"; tail -8 "$T/out"; }
[[ "$(cat "$T/live/requirements.txt")" == 'fastapi>=0.1' ]] && ok "LIVE requirements.txt without the moved line" \
  || bad "LIVE requirements: $(tr '\n' '|' < "$T/live/requirements.txt")"
cmp -s <(git -C "$T/repo" show "$C9:requirements-transcoding.txt") "$T/live/requirements-transcoding.txt" \
  && ok "requirements-transcoding.txt copied to LIVE" || bad "requirements-transcoding.txt not in LIVE"
grep -q "1 line(s) moved to requirements-transcoding.txt" "$T/out" && ok "move reported" || bad "no move report"

echo "T) the git+ line is removed without requirements-transcoding.txt: stops, nothing touched"
C10="$(c5_commit c10 $'fastapi>=0.1\n')"
seed_c5
run --expect "$C10"; rc=$?
[[ $rc -ne 0 ]] && grep -q "removes or changes lines" "$T/out" && ok "refused" || { bad "exit $rc"; tail -5 "$T/out"; }
live_req_c5 && [[ ! -e "$T/fake/events" ]] && ok "nothing touched" || bad "touched"

echo "U) a line removed that requirements-transcoding.txt does not carry: stops, nothing touched"
C11="$(c5_commit c11 $'git+https://example.invalid/mac-transcoding-api.git@dev\n' $'git+https://example.invalid/mac-transcoding-api.git@dev\n')"
seed_c5
run --expect "$C11"; rc=$?
[[ $rc -ne 0 ]] && grep -q "removes or changes lines" "$T/out" && ok "refused" || { bad "exit $rc"; tail -5 "$T/out"; }
live_req_c5 && [[ ! -e "$T/fake/events" ]] && ok "nothing touched" || bad "touched"

echo "V) a plain package line moved into requirements-transcoding.txt: stops (only git+ may move), nothing touched"
C12="$(c5_commit c12 $'git+https://example.invalid/mac-transcoding-api.git@dev\n' $'fastapi>=0.1\n')"
seed_c5
run --expect "$C12"; rc=$?
[[ $rc -ne 0 ]] && grep -q "removes or changes lines" "$T/out" && ok "refused" || { bad "exit $rc"; tail -5 "$T/out"; }
live_req_c5 && [[ ! -e "$T/fake/events" ]] && ok "nothing touched" || bad "touched"

# #7418: a line gains a platform marker (pysqlite3-binary exists for Linux only).
GIT_LINE='git+https://example.invalid/mac-transcoding-api.git@dev'
C13="$(c5_commit c13 "packaging>=1"$'\n'"$GIT_LINE"$'\n')"
seed_c13() {  # [<first LIVE line>]
  seed_c5
  printf '%s\n/var/code/mac-transcoding-api\n' "${1:-packaging>=1}" > "$T/live/requirements.txt"
  echo "$C13" > "$T/live/.deployed-rev"; echo "$C13" > "$T/live/.deployed-commit"
}
refuses_c13() {  # <commit> <message> [<first LIVE line>]
  seed_c13 "${3:-}"; cp "$T/live/requirements.txt" "$T/before"
  run --expect "$1"; rc=$?
  [[ $rc -ne 0 ]] && grep -q "$2" "$T/out" && ok "refused" || { bad "exit $rc"; tail -5 "$T/out"; }
  cmp -s "$T/before" "$T/live/requirements.txt" && [[ ! -e "$T/fake/events" ]] && ok "nothing touched" || bad "touched"
}

echo "W) a line gains a marker that holds here: merged, LIVE difference kept"
C14="$(c5_commit c14 'packaging>=1; sys_platform == "linux"'$'\n'"$GIT_LINE"$'\n')"
seed_c13
run --expect "$C14"; rc=$?
[[ $rc -eq 0 ]] && ok "exit 0" || { bad "exit $rc"; tail -8 "$T/out"; }
[[ "$(cat "$T/live/requirements.txt")" == 'packaging>=1; sys_platform == "linux"'$'\n/var/code/mac-transcoding-api' ]] \
  && ok "marker in LIVE, local path kept" || bad "LIVE requirements: $(tr '\n' '|' < "$T/live/requirements.txt")"
grep -q "1 line(s) gained a platform marker" "$T/out" && ok "reported" || bad "no report"

echo "X) the marker does not hold here: stops, nothing touched"
C15="$(c5_commit c15 'packaging>=1; sys_platform == "win32"'$'\n'"$GIT_LINE"$'\n')"
refuses_c13 "$C15" "removes or changes lines"

echo "Y) a marker and another version at once: stops, nothing touched"
C16="$(c5_commit c16 'packaging>=2; sys_platform == "linux"'$'\n'"$GIT_LINE"$'\n')"
refuses_c13 "$C16" "removes or changes lines"

echo "Z) LIVE deliberately differs at the marked line: stops, nothing touched"
C17="$(c5_commit c17 'packaging>=1; sys_platform == "linux"'$'\n'"$GIT_LINE"$'\n')"
refuses_c13 "$C17" "LIVE deliberately differs" "packaging>=1,<99"

echo "AA) the marked line points to a URL: stops, nothing touched"
C18="$(c5_commit c18 $'packaging\n'"$GIT_LINE"$'\n')"
C19="$(c5_commit c19 'packaging @ https://example.invalid/p.whl ; sys_platform == "linux"'$'\n'"$GIT_LINE"$'\n')"
C13="$C18"; refuses_c13 "$C19" "removes or changes lines" "packaging"

echo; echo "passed: $pass  failed: $failn"
[[ $failn -eq 0 ]]
