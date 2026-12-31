#!/usr/bin/env bash
# Build Dockerfile.reproduce, run scripts/reproduce.py in it without a network, and copy the
# output directory out.
#
#   scripts/reproduce-in-container.sh [TIER] [OUTPUT_DIRECTORY]
#
# TIER is governed (default, as an unprivileged user), core, privileged or all. The last two
# run as root inside the container, because they start processes under other user ids.
# OUTPUT_DIRECTORY must not exist; default: reproduction-output.
# Exit code: that of reproduce.py (0 reproduced, 1 not, 3 steps skipped), or docker's own.
set -euo pipefail

tier=${1:-governed}
out=${2:-reproduction-output}
case $tier in
  core | governed) user=reproducer ;;
  privileged | all) user=root ;;
  *) echo "usage: $0 [core|governed|privileged|all] [OUTPUT_DIRECTORY]" >&2; exit 2 ;;
esac
if [ -e "$out" ]; then
  echo "ERROR $out exists" >&2
  exit 2
fi

root=$(cd "$(dirname "$0")/.." && pwd)
image=adl-reproduce
container=adl-reproduce-$$
commit=$(git -C "$root" rev-parse HEAD 2>/dev/null || true)
if [ -n "$commit" ] && [ -n "$(git -C "$root" status --porcelain)" ]; then
  commit="$commit with local changes"
fi

DOCKER_BUILDKIT=1 docker build --platform linux/amd64 --build-arg "SOURCE_COMMIT=$commit" \
  -f "$root/Dockerfile.reproduce" -t "$image" "$root"

trap 'docker rm -f "$container" >/dev/null 2>&1 || true' EXIT
status=0
docker run --platform linux/amd64 --network none --user "$user" --name "$container" \
  "$image" --tier "$tier" || status=$?
docker cp "$container:/out" "$out"
echo "Copied to $out"
exit "$status"
