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
# Exit code: that of reproduce.py (0, 1, 3, 4 or 5; see REPRODUCING.md) if it wrote a report.
#   2  usage error     10  docker build failed     11  the container left no matching report
# After 10 and 11 nothing is known about the evidence. The last line, RESULT, says which it was.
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

image=adl-reproduce
container=adl-reproduce-$$
commit= changes=
if [ "$(git -C "$root" rev-parse --show-toplevel 2>/dev/null)" = "$root" ]; then
  commit=$(git -C "$root" rev-parse HEAD)
  changes=$(git -C "$root" -c core.quotepath=false status --porcelain --untracked-files=all)
  if [ -n "$changes" ]; then
    commit="$commit with local changes"
    changes=${changes//$'\n'/; }
  fi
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
mkdir -p "$(dirname "$out")"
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
