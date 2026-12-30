#!/usr/bin/env bash
# Keep the health database as assets on a dedicated prerelease.
#
#   db_release.sh download <db>   fetch the newest copy; leaves no file if none was ever saved
#   db_release.sh upload <db>     add a new copy and delete all but the newest $HEALTH_KEEP
#
# Needs `gh`, authenticated; uploading needs `contents: write`.
set -euo pipefail

tag=${HEALTH_TAG:-health-data}
keep=${HEALTH_KEEP:-24}

usage() { echo "usage: $0 download|upload <db>" >&2; exit 64; }

# A failed query must stop the script: it is not the same as "nothing saved yet",
# and treating it that way would replace the history with an empty database.
release_exists() {
  local tags
  tags=$(gh release list --limit 1000 --json tagName --jq '.[].tagName') || exit 1
  grep -qxF -- "$tag" <<<"$tags"
}

# Database assets matching a jq filter, oldest first (the names sort by time).
assets() {
  local names
  names=$(gh release view "$tag" --json assets --jq ".assets[] | select($1) | .name") || exit 1
  grep -E '^health-[0-9]{8}T[0-9]{6}Z-[0-9]+\.db$' <<<"$names" | LC_ALL=C sort || true
}

download() {
  local db=$1 found newest
  if ! release_exists; then
    echo "no '$tag' release yet; starting a new database"
    return
  fi
  found=$(assets '.state == "uploaded"')
  if [[ -z $found ]]; then
    echo "no database saved on '$tag' yet; starting a new one"
    return
  fi
  newest=$(tail -n 1 <<<"$found")
  gh release download "$tag" --pattern "$newest" --output "$db" --clobber
  echo "downloaded $newest"
}

upload() {
  local db=$1 name dir found old
  [[ -s $db ]] || { echo "no database at $db" >&2; exit 1; }
  if ! release_exists; then
    gh release create "$tag" --prerelease --latest=false --title "Health database" \
      --notes "Storage for the ROS health collectors (see health/README.md). Not a software release."
  fi
  # A new name each time: replacing an asset deletes the old one before the new one is up.
  name="health-$(date -u +%Y%m%dT%H%M%SZ)-${GITHUB_RUN_ID:-0}.db"
  dir=$(mktemp -d)
  cp -- "$db" "$dir/$name"
  gh release upload "$tag" "$dir/$name"
  rm -rf -- "$dir"
  echo "uploaded $name"
  found=$(assets 'true')
  head -n "-$keep" <<<"$found" | while read -r old; do
    [[ -z $old ]] || gh release delete-asset "$tag" "$old" --yes ||
      echo "warning: could not delete $old" >&2
  done
}

[[ $# -eq 2 ]] || usage
case $1 in
  download | upload) "$1" "$2" ;;
  *) usage ;;
esac
