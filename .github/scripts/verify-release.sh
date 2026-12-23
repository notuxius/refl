#!/usr/bin/env bash
set -euo pipefail

# Before publication, test the current public release. Announcements require the exact new tag.
tag=${1:?Expected a release tag or --latest}
release="$RUNNER_TEMP/latest-release.json"
for delay in 0 2 5; do
  sleep "$delay"
  # --fail makes HTTP 403 eligible for retries on this read-only request.
  curl --fail --silent --show-error --max-time 15 \
    --retry 3 --retry-all-errors --retry-delay 60 --retry-max-time 240 \
    --header "Authorization: Bearer $GH_TOKEN" --header 'Cache-Control: no-cache' \
    --dump-header "$RUNNER_TEMP/release-headers" --output "$release" \
    "$GITHUB_API_URL/repos/$GITHUB_REPOSITORY/releases/latest"
  if jq -e --arg tag "$tag" '
    (if $tag == "--latest" then (.tag_name | test("^v[0-9]+[.][0-9]+[.][0-9]+$")) else .tag_name == $tag end) and
    .draft == false and .prerelease == false and .immutable == true and
    ([.assets[] | select(.name == "Relf.exe" and .state == "uploaded")] |
      length == 1 and .[0].size > 0 and
      (.[0].digest // "" | test("^sha256:[0-9a-fA-F]{64}$")))
  ' "$release" >/dev/null; then
    jq -r '"Verified Relf.exe for " + .tag_name' "$release"
    exit 0
  fi
done
echo "::error::The latest stable release did not match $tag with a verified Relf.exe asset."
exit 1
