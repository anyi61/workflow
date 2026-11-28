#!/usr/bin/env bash
# Explicit configuration only. No fallback to default or production settings.
set -euo pipefail
if [[ $# -ne 2 ]]; then
  printf '%s\n' 'usage: init-worktree.sh WORKTREE TEST_CONFIG_RELATIVE_PATH' >&2
  exit 2
fi
cd -- "$1"
root=$(pwd -P)
config=$2
case "$config" in
  ''|/*|[A-Za-z]:*|*\\*|../*|*/../*|*/..|..) printf '%s\n' 'invalid relative test configuration' >&2; exit 2 ;;
esac
[[ -f .git ]] || { printf '%s\n' 'expected linked Git worktree' >&2; exit 2; }
[[ -f "$config" && ! -L "$config" ]] || { printf '%s\n' 'missing test configuration; refusing fallback' >&2; exit 2; }
config_dir=$(cd -- "$(dirname -- "$config")" && pwd -P)
case "$config_dir/" in
  "$root/"*) ;;
  *) printf '%s\n' 'test configuration escapes worktree' >&2; exit 2 ;;
esac
printf '%s\n' "test configuration verified: $config"
