#!/usr/bin/env bash
# Fetch/check the pinned OhMyCaptcha source without overwriting local changes.
set -euo pipefail

UPSTREAM="https://github.com/shenhao-stu/ohmycaptcha.git"
EXPECTED_COMMIT="0b543d5436700fa3455e634583e2642a8a64159f"
MODE="sibling"
CUSTOM_DIR=""
CHECK_ONLY=0
UPDATE=0

usage() { echo "usage: $0 [--mode bundled|sibling|custom|image] [--dir PATH] [--check] [--update] [--expected-commit SHA]"; }
while (($#)); do
  case "$1" in
    --mode) MODE="$2"; shift 2;;
    --dir) CUSTOM_DIR="$2"; shift 2;;
    --check) CHECK_ONLY=1; shift;;
    --update) UPDATE=1; shift;;
    --expected-commit) EXPECTED_COMMIT="$2"; shift 2;;
    -h|--help) usage; exit 0;;
    *) usage >&2; exit 2;;
  esac
done
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
case "$MODE" in
  bundled) TARGET="$ROOT/sidecars/ohmycaptcha";;
  sibling) TARGET="$(dirname "$ROOT")/ohmycaptcha";;
  custom) [[ -n "$CUSTOM_DIR" ]] || { echo "--dir is required for custom mode" >&2; exit 2; }; TARGET="$CUSTOM_DIR";;
  image) echo "image mode has no local source"; exit 0;;
  *) usage >&2; exit 2;;
esac

check_source() {
  [[ -d "$TARGET/.git" ]] || { echo "missing git source: $TARGET" >&2; return 1; }
  [[ "$(git -C "$TARGET" config --get remote.origin.url || true)" == "$UPSTREAM" ]] || { echo "unexpected origin" >&2; return 1; }
  [[ -f "$TARGET/LICENSE" && -f "$TARGET/main.py" && -d "$TARGET/src" ]] || { echo "missing LICENSE/main.py/src" >&2; return 1; }
  git -C "$TARGET" merge-base --is-ancestor "$EXPECTED_COMMIT" HEAD || { echo "pinned commit is absent: $EXPECTED_COMMIT" >&2; return 1; }
  echo "OhMyCaptcha source OK: $TARGET"
}
if [[ $CHECK_ONLY -eq 1 ]]; then check_source; exit $?; fi
if [[ ! -e "$TARGET" ]]; then
  mkdir -p "$(dirname "$TARGET")"
  git clone "$UPSTREAM" "$TARGET"
elif [[ $UPDATE -ne 1 ]]; then
  echo "source already exists; refusing to overwrite: $TARGET" >&2
  echo "use --check or --update explicitly" >&2
  exit 1
fi
if [[ $UPDATE -eq 1 ]]; then
  git -C "$TARGET" diff --quiet && git -C "$TARGET" diff --cached --quiet || { echo "local changes present; refusing update" >&2; exit 1; }
  git -C "$TARGET" fetch origin
fi
git -C "$TARGET" checkout "$EXPECTED_COMMIT"
check_source
