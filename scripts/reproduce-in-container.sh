#!/usr/bin/env bash
# Build Dockerfile.reproduce, run scripts/reproduce.py in it without a network, and copy the
# output directory out.
#
#   scripts/reproduce-in-container.sh [TIER] [OUTPUT_DIRECTORY]
#
# TIER is governed (default, as an unprivileged user), core, privileged or all. The last two
# run as root inside the container, because they start processes under other user ids.
# OUTPUT_DIRECTORY must not exist; default: runs/container-TIME in the checkout. runs/ is ignored
# by Git and by the image build. Elsewhere in the checkout the output is refused: it would make
# the tree of the next run differ from its commit.
#
# The commit comes from the Git checkout this script is in. In a directory without .git, such as an
# unpacked archive, it is what the caller states in ADL_SOURCE_COMMIT (40 or 64 hex digits). In a
# checkout that variable is ignored. The report says "commit not checked" in both cases, because
# the image has no Git; a stated commit is only as good as whoever stated it.
#
# Exit code: that of reproduce.py (0, 1, 3, 4 or 5; see REPRODUCING.md) if it wrote a report.
#   2  usage error     10  docker build failed     11  the container left no matching report
#  12  nothing was built or run: the output path cannot be created, or Git cannot read the checkout
# After 10, 11 and 12 nothing is known about the evidence. The last line, RESULT, says which it was.
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd -P)
tier=${1:-governed}
out=${2:-$root/runs/container-$(date -u +%Y%m%dT%H%M%SZ)}
case $tier in
  core | governed) user=reproducer ;;
  privileged | all) user=root ;;
  *) echo "usage: $0 [core|governed|privileged|all] [OUTPUT_DIRECTORY]" >&2; exit 2 ;;
esac
if [ -e "$out" ]; then
  echo "ERROR $out exists" >&2
  exit 2
fi
case $out in /*) ;; *) out=$PWD/$out ;; esac
existing=$(dirname "$out")
while [ ! -d "$existing" ]; do existing=$(dirname "$existing"); done
case $(cd "$existing" && pwd -P)/${out#"$existing"/} in
  "$root"/runs/*) ;;
  "$root" | "$root"/*) echo "ERROR inside the checkout, the output must be below runs/" >&2; exit 2 ;;
esac

not_started() {
  echo "RESULT $1; nothing was built or compared" >&2
  exit 12
}
parent=$(dirname "$out")
mkdir -p "$parent" || not_started "the output path $out cannot be created"
[ -w "$parent" ] && [ -x "$parent" ] || not_started "the output path $out cannot be created: $parent is not writable"

image=adl-reproduce
container=adl-reproduce-$$
commit= changes=
if [ "$(git -C "$root" rev-parse --show-toplevel 2>/dev/null)" = "$root" ]; then
  commit=$(git -C "$root" rev-parse HEAD) || not_started "Git cannot name the commit of $root"
  changes=$(git -C "$root" -c core.quotepath=false status --porcelain --untracked-files=all) \
    || not_started "Git cannot read the state of $root"
  if [ -n "${ADL_SOURCE_COMMIT:-}" ]; then
    echo "NOTE ADL_SOURCE_COMMIT is ignored: this is a Git checkout" >&2
  fi
  if [ -n "$changes" ]; then
    commit="$commit with local changes"
    changes=${changes//$'\n'/; }
  fi
elif [ -e "$root/.git" ] || [ -L "$root/.git" ]; then
  # Not an archive. Git may be missing, or refuse a checkout that belongs to another user.
  not_started "$root has a .git, but Git cannot read the checkout"
elif [ -n "${ADL_SOURCE_COMMIT:-}" ]; then
  commit=$ADL_SOURCE_COMMIT
  if ! [[ $commit =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]]; then
    echo "ERROR ADL_SOURCE_COMMIT must be a full commit hash, 40 or 64 lower-case hex digits" >&2
    exit 2
  fi
  echo "NOTE commit $commit is stated by the caller and not checked" >&2
fi

status=0
DOCKER_BUILDKIT=1 docker build --platform linux/amd64 --build-arg "SOURCE_COMMIT=$commit" \
  --build-arg "SOURCE_CHANGES=$changes" -f "$root/Dockerfile.reproduce" -t "$image" "$root" || status=$?
if [ "$status" -ne 0 ]; then
  echo "RESULT docker build failed ($status); nothing was compared" >&2
  exit 10
fi

trap 'docker rm -f "$container" >/dev/null 2>&1 || true' EXIT
docker run --platform linux/amd64 --network none --user "$user" --name "$container" \
  "$image" --tier "$tier" || status=$?
docker cp "$container:/out" "$out" || true
# The report states the exit code it belongs to. Without it, the code came from Docker, a kill
# or a crash and says nothing about the evidence.
stated=$(sed -n 's/^  "exit_code": \([0-9]*\),\{0,1\}$/\1/p' "$out/reproduction-report.json" 2>/dev/null || true)
if [ "$stated" != "$status" ]; then
  echo "RESULT no report for this run (container exit $status, report: ${stated:-none}); nothing is concluded" >&2
  exit 11
fi
echo "Copied to $out"
echo "RESULT reproduce.py exited $status: $(sed -n 's/^  "result": "\(.*\)",$/\1/p' "$out/reproduction-report.json")"
exit "$status"
