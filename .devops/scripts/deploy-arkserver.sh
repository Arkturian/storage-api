#!/usr/bin/env bash
# Deploy one exact released commit to the arkserver storage-api instance — the
# only instance serving tenant arkturian (api-storage.arkturian.com). Other
# instances (aiserver/oneal, pdrei) are never touched by this script.
#
# Why a local script instead of the CI job: the live directory is NOT a git
# checkout (see DEPLOYED_REVISION.txt there). Code is deployed by file copy,
# so this script copies exactly the files that changed between the deployed
# revision and the target, after verifying that the live files are byte-
# identical to the deployed revision (no unrecorded drift).
#
# Order: lock → preflight → tests → backup → copy → restart → health →
# workers → verify → markers. From the first live mutation until the markers
# are written, ANY failure (copy, restart, health, worker, verify, marker)
# rolls back: files and markers restored from the backup, service and workers
# restarted, health and workers checked.
#
# Workers (#4523): every ACTIVE service unit whose WorkingDirectory is LIVE
# (besides the API) runs this code too and is restarted after the API, one by
# one. A worker counts as up when it is active and keeps its MainPID over
# DEPLOY_WORKER_SETTLE seconds (a Celery import error exits at once). Celery
# shuts down warm on SIGTERM within the unit's TimeoutStopSec; a task still
# running then is killed and redelivered (task_acks_late +
# task_reject_on_worker_lost in celery_app.py). The original exit code is kept; a failed rollback is reported
# loudly. No success marker is written on any failure path.
#
# Usage: deploy-arkserver.sh --expect <sha> [--from <deployed-sha>] [--dry-run]
#   --expect    the exact commit to deploy; must equal origin/main (release.sh
#               passes the SHA it just pushed)
#   --from      deployed revision, needed once while LIVE/.deployed-rev is missing
#   --dry-run   run every check and the tests, print the plan, change nothing
#
# Env: PYTEST_PYTHONPATH  extra PYTHONPATH that provides pytest (the live venv
#                         has none); tests are mandatory, missing pytest aborts.
# Path overrides exist only for the isolated self-test (.devops/tests/):
#   STORAGE_LIVE_DIR STORAGE_DB_PATH STORAGE_BACKUP_ROOT DEPLOY_LOCK_FILE
#   DEPLOY_BACKUP_OWNER DEPLOY_BACKUP_GROUP DEPLOY_HEALTH_TRIES
# DEPLOY_WORKER_SETTLE  seconds a restarted worker must stay up (default 5)

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd -P)"

LIVE="${STORAGE_LIVE_DIR:-/var/www/api-storage.arkturian.com}"
DB="${STORAGE_DB_PATH:-/var/lib/storage-api/storage.db}"
BACKUP_ROOT="${STORAGE_BACKUP_ROOT:-/var/backups/storage-api}"
LOCK_FILE="${DEPLOY_LOCK_FILE:-/run/lock/storage-api-deploy.lock}"
BACKUP_OWNER="${DEPLOY_BACKUP_OWNER:-storageapi}"  # #3230: DB gehört storageapi:storage-db
BACKUP_GROUP="${DEPLOY_BACKUP_GROUP:-storage-db}"
HEALTH_TRIES="${DEPLOY_HEALTH_TRIES:-60}"
SERVICE="storage-api.service"
WORKER_SETTLE="${DEPLOY_WORKER_SETTLE:-5}"
workers=()
HEALTH_URL="http://127.0.0.1:8080/health"
EXPECTED_HOST="arkserver.arkturian.com"

dry_run=false
from_rev=""
expect=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) dry_run=true; shift ;;
    --from) from_rev="${2:?--from needs a revision}"; shift 2 ;;
    --expect) expect="${2:?--expect needs a revision}"; shift 2 ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; exit 1 ;;
  esac
done

step() { printf '\n==> %s\n' "$*"; }

# ------------------------------------------------------- failure handling
# mutated=true from the first write into LIVE until the markers are written.
mutated=false
files=()
B=""
work=""
req_new=""      # #5641: the merged requirements.txt for LIVE, when it changed

health_ok() {
  local i
  for ((i = 0; i < HEALTH_TRIES; i++)); do
    [[ "$(curl -s -o /dev/null -w '%{http_code}' "$HEALTH_URL" || true)" == "200" ]] && return 0
    sleep 1
  done
  return 1
}

discover_workers() {
  # Active service units that run from LIVE, besides the API (#4523).
  local listing u wd
  listing="$(systemctl list-units --type=service --state=active --plain --no-legend --no-pager)" \
    || die "cannot list active units"
  while read -r u _; do
    [[ "$u" == *.service && "$u" != "$SERVICE" ]] || continue
    wd="$(systemctl show -p WorkingDirectory --value "$u")" || die "cannot read WorkingDirectory of $u"
    [[ "$wd" == "$LIVE" ]] && workers+=("$u")
  done <<< "$listing"
  return 0
}

restart_workers() {
  # Restart every worker, then require each to be active with an unchanged
  # MainPID after WORKER_SETTLE seconds. Returns 1 if any is not up.
  local u st now bad=0
  local -A pid=()
  (( ${#workers[@]} )) || return 0
  for u in "${workers[@]}"; do
    if sudo systemctl restart "$u"; then
      pid[$u]="$(systemctl show -p MainPID --value "$u" || true)"
    else
      echo "   worker $u: restart failed" >&2; bad=1
    fi
  done
  sleep "$WORKER_SETTLE"
  for u in "${!pid[@]}"; do
    st="$(systemctl is-active "$u" || true)"
    now="$(systemctl show -p MainPID --value "$u" || true)"
    if [[ "$st" != active || -z "$now" || "$now" == 0 || "$now" != "${pid[$u]}" ]]; then
      echo "   worker $u not up (state $st, MainPID ${pid[$u]:-?} -> ${now:-?})" >&2; bad=1
    fi
  done
  return "$bad"
}

rollback() {
  # Runs with errexit off: every step is attempted, every failure counted.
  local bad=0 f
  echo "↩️  rolling back from $B" >&2
  # The backup is private (700/600, not readable by the invoking user), so
  # every look into it is privileged — an unprivileged test would read
  # "absent" and delete a live file that is in fact backed up.
  if ! sudo test -d "$B/live"; then
    echo "   backup $B/live not found — nothing restored" >&2
    return 1
  fi
  for f in "${files[@]}"; do
    if sudo test -e "$B/live/$f"; then
      sudo cp -p "$B/live/$f" "$LIVE/$f" || bad=1
      sudo cmp -s "$B/live/$f" "$LIVE/$f" || { echo "   not restored: $f" >&2; bad=1; }
    else
      sudo rm -f "$LIVE/$f" || bad=1
    fi
  done
  sudo cp -p "$B/markers/DEPLOYED_REVISION.txt" "$LIVE/DEPLOYED_REVISION.txt" || bad=1
  sudo cmp -s "$B/markers/DEPLOYED_REVISION.txt" "$LIVE/DEPLOYED_REVISION.txt" || bad=1
  local marker
  for marker in .deployed-rev .deployed-commit; do
    if sudo test -e "$B/markers/$marker"; then
      sudo cp -p "$B/markers/$marker" "$LIVE/$marker" || bad=1
    else
      sudo rm -f "$LIVE/$marker" || bad=1
    fi
  done
  sudo systemctl restart "$SERVICE" || { echo "   restart during rollback failed" >&2; bad=1; }
  health_ok || { echo "   health after rollback failed" >&2; bad=1; }
  restart_workers || { echo "   workers after rollback not up" >&2; bad=1; }
  return "$bad"
}

fail() {
  # fail <exit code> <message>: report, roll back if LIVE was touched, exit.
  local rc="$1"; shift
  trap - ERR
  set +e
  echo "❌ $*" >&2
  if [[ "$mutated" == true ]]; then
    if rollback; then
      echo "↩️  rollback complete: previous files and markers restored, service healthy" >&2
    else
      echo "‼️  ROLLBACK FAILED — LIVE may be inconsistent; backup: $B" >&2
    fi
  fi
  exit "$rc"
}
die() { fail 1 "$*"; }
trap 'fail $? "command failed (line $LINENO): $BASH_COMMAND"' ERR
trap 'if [[ -n "$work" ]]; then rm -rf "$work"; fi; if [[ -n "$req_new" ]]; then rm -f "$req_new"; fi' EXIT

merge_requirements() {
  # #5641: LIVE/requirements.txt deliberately differs from the repo (the
  # mac-transcoding-api line is a local path there). A release that only ADDS
  # requirements, each already installed in the LIVE venv, is merged: the new
  # file is the target's with LIVE's deliberate differences carried over. It
  # is backed up and rolled back like every copied file. Nothing is installed
  # here; a missing package, a removed or changed line, or a difference that
  # does not carry over stops the deploy for a decision by hand.
  # #7418: the one exception is a line removed because it moved verbatim into
  # the target's requirements-transcoding.txt (the private package of the
  # core). Its LIVE counterpart leaves requirements.txt with it; the package
  # stays installed, and the new file is copied like any other file.
  # A line may also gain a platform marker (pysqlite3-binary has wheels for
  # Linux only) if it stays the same requirement and the marker holds here.
  req_new="$(mktemp)"
  local msg
  msg="$("$LIVE/venv/bin/python" -I - "$req_new" "$LIVE/requirements.txt" \
      <(git show "$from_rev:requirements.txt") <(git show "$target:requirements.txt") \
      <(git show "$target:requirements-transcoding.txt" 2>/dev/null || true) <<'PY' 2>&1
import difflib, sys
out, live_p, old_p, new_p, moved_p = sys.argv[1:6]
live = open(live_p).read().splitlines()
old = open(old_p).read().splitlines()
new = open(new_p).read().splitlines()
moved = set(open(moved_p).read().splitlines())
try:
    from packaging.requirements import InvalidRequirement, Requirement
except ImportError:
    sys.exit("packaging not importable in the LIVE venv — cannot check new requirements")


def only_gains_marker(before, after):
    """Same package, extras and versions; only a marker is new, and it holds in this venv."""
    try:
        a, b = (Requirement(l.split("#", 1)[0].strip()) for l in (before, after))
    except InvalidRequirement:
        return False
    return ((a.name, a.extras, a.specifier) == (b.name, b.extras, b.specifier)
            and a.url is None and b.url is None and a.marker is None and b.marker is not None and b.marker.evaluate())


marked = {}
for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
    # Only the private git+ requirement (and its comments) may move: a plain
    # package that moved would silently leave requirements.txt (#7418 H1).
    if tag == "delete" and all(l in moved and (l.strip().startswith(("git+", "#")) or not l.strip())
                               for l in old[i1:i2]):
        continue
    if tag == "replace" and i2 - i1 == j2 - j1 and all(map(only_gains_marker, old[i1:i2], new[j1:j2])):
        marked.update(zip(old[i1:i2], new[j1:j2]))
        continue
    if tag not in ("equal", "insert"):
        sys.exit(f"requirements.txt removes or changes lines ({tag} {old[i1:i2]!r}) — deploy that by hand")
carry = {}
for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, live, autojunk=False).get_opcodes():
    if tag == "equal":
        continue
    if tag != "replace" or i2 - i1 != j2 - j1:
        sys.exit(f"LIVE requirements.txt drifts beyond a line-for-line difference ({tag}) — deploy that by hand")
    carry.update(zip(old[i1:i2], live[j1:j2]))
for l in marked:
    if l in carry:
        sys.exit(f"requirements.txt changes {l!r}, where LIVE deliberately differs — deploy that by hand")
added = [l for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
         if tag == "insert" for l in new[j1:j2]]
from importlib import metadata
missing = []
for line in added + list(marked.values()):
    spec = line.split("#", 1)[0].strip()
    if not spec:
        continue
    try:
        req = Requirement(spec)
    except InvalidRequirement:
        sys.exit(f"new requirement {spec!r} is not a plain package spec — deploy that by hand")
    if req.url:
        sys.exit(f"new requirement {spec!r} points to a URL — deploy that by hand")
    try:
        have = metadata.version(req.name)
    except metadata.PackageNotFoundError:
        missing.append(f"{spec} (not installed)")
        continue
    if req.specifier and not req.specifier.contains(have, prereleases=True):
        missing.append(f"{spec} (installed {have})")
if missing:
    sys.exit("not installed in the LIVE venv: " + "; ".join(missing) + " — install by hand first, then deploy again")
with open(out, "w") as f:
    f.write("\n".join(carry.get(l, l) for l in new) + "\n")
gone = [l for l in old if l in moved and l not in new]
print(f"requirements.txt: {len(added)} line(s) added, all installed; {len(carry)} LIVE difference(s) kept"
      + (f"; {len(gone)} line(s) moved to requirements-transcoding.txt" if gone else "")
      + (f"; {len(marked)} line(s) gained a platform marker" if marked else ""))
PY
)" || die "$msg"
  echo "  $msg"
}

# --------------------------------------------------------------------- lock
# One lock for the whole run: two invocations cannot both pass the drift
# check before either mutates LIVE.
exec 9>>"$LOCK_FILE"
flock -n 9 || die "another deploy holds $LOCK_FILE"

# ---------------------------------------------------------------- preflight
step "Preflight"
[[ -n "$expect" ]] || die "--expect <sha> is required (the exact released commit)"
[[ "$(hostname -f 2>/dev/null || hostname)" == "$EXPECTED_HOST" ]] || die "runs only on $EXPECTED_HOST"
[[ -f "$LIVE/main.py" && -f "$LIVE/DEPLOYED_REVISION.txt" ]] || die "$LIVE does not look like the live storage-api"
cd "$REPO_ROOT"
[[ -z "$(git status --porcelain)" ]] || die "working tree not clean"
git fetch -q origin main
target="$(git rev-parse --verify -q "${expect}^{commit}")" || die "unknown commit $expect"
[[ "$(git rev-parse origin/main)" == "$target" ]] || die "origin/main is not $expect — refusing to deploy anything else"
short="$(git rev-parse --short "$target")"

if [[ -z "$from_rev" ]]; then
  [[ -f "$LIVE/.deployed-rev" ]] || die "no $LIVE/.deployed-rev yet — pass --from <deployed sha> once"
  from_rev="$(tr -d '[:space:]' < "$LIVE/.deployed-rev")"
fi
from_rev="$(git rev-parse --verify -q "${from_rev}^{commit}")" || die "unknown deployed revision"
[[ "$from_rev" != "$target" ]] || { echo "Already deployed: $short"; exit 0; }
git merge-base --is-ancestor "$from_rev" "$target" || die "deployed revision is not an ancestor of $short"

# Only runtime code is copied. Repo tooling, docs and tests stay out of LIVE.
mapfile -t changes < <(git diff --name-status --no-renames "$from_rev" "$target")
for line in "${changes[@]}"; do
  status="${line%%$'\t'*}"; path="${line#*$'\t'}"
  case "$path" in
    tests/*|scripts/test_*|docs/*|.github/*|.devops/*|devops|*.md|.gitignore|.env*.example) continue ;;
    requirements.txt) merge_requirements; files+=("requirements.txt"); continue ;;
  esac
  # A deletion whose file is already gone from LIVE needs no decision any more
  # (e.g. tenant_config.json, removed by hand with a backup for #2911). Any
  # deletion of a file that still exists in LIVE stays a manual decision.
  if [[ "$status" == "D" && ! -e "$LIVE/$path" ]]; then
    echo "  $path: deleted in this release and already absent in LIVE — nothing to do"
    continue
  fi
  [[ "$status" == "M" || "$status" == "A" ]] || die "$status $path — deletions need a manual decision"
  files+=("$path")
done

# Every modified file must be byte-identical to the deployed revision, else
# LIVE carries something unrecorded and copying would silently drop it.
for f in "${files[@]}"; do
  [[ "$f" != requirements.txt ]] || continue  # #5641: compared line by line in merge_requirements
  if git cat-file -e "$from_rev:$f" 2>/dev/null; then
    git show "$from_rev:$f" | cmp -s - "$LIVE/$f" || die "drift: $LIVE/$f differs from deployed $from_rev"
  else
    [[ ! -e "$LIVE/$f" ]] || die "drift: $LIVE/$f exists but is new in this release"
  fi
done
discover_workers
echo "deployed: $(git rev-parse --short "$from_rev")   target: $short"
if (( ${#workers[@]} )); then
  echo "workers to restart after the API: ${workers[*]}"
else
  echo "workers to restart after the API: none active in $LIVE"
fi
if [[ ${#files[@]} -gt 0 ]]; then
  printf '  %s\n' "${files[@]}"
else
  echo "  no runtime file changed: no copy; markers advance, restart so /health reports $short"
fi

# -------------------------------------------------------------------- tests
step "Tests on the exact target tree"
work="$(mktemp -d)"; chmod 700 "$work"
git archive "$target" | tar -x -C "$work"
mkdir -p "$work/_sd" "$work/_su"; echo '{}' > "$work/_tc.json"
PYTHONPATH="${PYTEST_PYTHONPATH:-}" "$LIVE/venv/bin/python" -c 'import pytest' 2>/dev/null \
  || die "pytest not importable — set PYTEST_PYTHONPATH (tests are not optional)"
( cd "$work" && PYTHONPATH="${PYTEST_PYTHONPATH:-}" TENANT_CONFIG_PATH="$work/_tc.json" \
    STORAGE_DATA_DIR="$work/_sd" STORAGE_UPLOAD_DIR="$work/_su" \
    "$LIVE/venv/bin/python" -m pytest -q -p no:cacheprovider tests ) || die "tests failed — nothing deployed"

if [[ "$dry_run" == true ]]; then
  echo; echo "Dry run: all checks passed, nothing changed."; exit 0
fi

# ------------------------------------------------------------------- backup
step "Backup"
B="$BACKUP_ROOT/$(date +%Y%m%d-%H%M%S)-$short"
sudo install -d -m 700 -o "$BACKUP_OWNER" -g "$BACKUP_GROUP" "$B"
sudo install -d -m 700 "$B/live" "$B/markers"
for f in "${files[@]}"; do
  [[ -e "$LIVE/$f" ]] || continue
  sudo install -d -m 700 "$B/live/$(dirname "$f")"
  sudo cp -p "$LIVE/$f" "$B/live/$f"
done
sudo cp -p "$LIVE/DEPLOYED_REVISION.txt" "$B/markers/"
[[ ! -e "$LIVE/.deployed-rev" ]] || sudo cp -p "$LIVE/.deployed-rev" "$B/markers/"
[[ ! -e "$LIVE/.deployed-commit" ]] || sudo cp -p "$LIVE/.deployed-commit" "$B/markers/"
# Online backup: consistent even while the service writes (WAL), mode 600.
sudo -u "$BACKUP_OWNER" python3 -I - "$DB" "$B/storage.db" <<'PY'
import os, sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
os.umask(0o077)
s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
d = sqlite3.connect(dst)
s.backup(d); d.close(); s.close()
ok = sqlite3.connect(dst).execute("pragma integrity_check").fetchone()[0]
sys.exit(0 if ok == "ok" else f"backup integrity: {ok}")
PY
echo "$B"

# ---------------------------------------------- live mutation (rollback on)
mutated=true

if [[ ${#files[@]} -gt 0 ]]; then
  step "Copy"
  for f in "${files[@]}"; do
    if [[ "$f" == requirements.txt ]]; then
      sudo tee "$LIVE/$f" < "$req_new" > /dev/null  # #5641: merged, LIVE differences kept
    elif [[ -e "$LIVE/$f" ]]; then
      # Write in place: keeps owner, mode and ACLs of the live file.
      git show "$target:$f" | sudo tee "$LIVE/$f" > /dev/null
    else
      sudo install -d "$LIVE/$(dirname "$f")"
      git show "$target:$f" | sudo install -m 644 /dev/stdin "$LIVE/$f"
    fi
  done
fi

# #3508: the process reads .deployed-rev once at start and reports it in
# GET /health as "commit". So it is written BEFORE the restart, and the
# service restarts on every release, also one without runtime files —
# otherwise /health would keep naming the previous commit. A rollback
# restores the previous file and restarts again.
echo "$target" | sudo tee "$LIVE/.deployed-rev.new" > /dev/null
sudo mv -f "$LIVE/.deployed-rev.new" "$LIVE/.deployed-rev"
# #3583: the release reconciler (kern_erheben.py) reads .deployed-commit and
# treats a source file newer than it as a hand change. It is written after the
# copy for that reason, and on every release. The git HEAD in LIVE is stale.
echo "$target" | sudo tee "$LIVE/.deployed-commit.new" > /dev/null
sudo mv -f "$LIVE/.deployed-commit.new" "$LIVE/.deployed-commit"

step "Restart $SERVICE"
since="$(date '+%Y-%m-%d %H:%M:%S')"
sudo systemctl restart "$SERVICE"
health_ok || die "health check failed after restart"
if sudo journalctl -u "$SERVICE" --since "$since" --no-pager | grep -q "Traceback"; then
  sudo journalctl -u "$SERVICE" --since "$since" --no-pager | tail -40 >&2
  die "traceback after restart"
fi

if (( ${#workers[@]} )); then
  step "Restart workers"
  restart_workers || die "worker not up after restart"
  printf '  %s up\n' "${workers[@]}"
fi

step "Verify"
for f in "${files[@]}"; do
  if [[ "$f" == requirements.txt ]]; then
    cmp -s "$req_new" "$LIVE/$f" || die "verify: $f differs from the merged file after copy"
  else
    git show "$target:$f" | cmp -s - "$LIVE/$f" || die "verify: $f differs after copy"
  fi
done
sudo journalctl -u "$SERVICE" --since "$since" --no-pager | grep -i "migration" || true
# The new process must report the target, never an older or guessed commit.
reported="$(curl -s "$HEALTH_URL" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("commit") or "")' 2>/dev/null || true)"
[[ "$reported" == "$target" ]] || die "health reports commit '${reported:-null}', expected $target"

step "Markers"
note="origin/main @ $short ($(date +%F), deploy-arkserver.sh, backup $B); before: origin/main @ "
sudo sed -i "0,/origin\/main @ /s|origin/main @ |$note|" "$LIVE/DEPLOYED_REVISION.txt"
grep -q "origin/main @ $short " "$LIVE/DEPLOYED_REVISION.txt" || die "DEPLOYED_REVISION.txt not updated"

mutated=false
trap - ERR
echo; echo "✅ $short live on arkserver ($SERVICE). Backup: $B"
