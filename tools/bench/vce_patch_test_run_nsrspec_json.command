#!/bin/bash
# Verify the historical NSR cohort without installing or launching its code.
set -Eeuo pipefail
IFS=$'\n\t'

# All 12 hashes below are Git blobs from this reviewed, immutable cohort.
DEFAULT_PATCH_REF="a07bf30e68254003344db2b3b287bf3214e602db"
PATCH_REF="${VCE_PATCH_REF:-$DEFAULT_PATCH_REF}"
SMOKE_SHA="dd33e2cba4988894e7142061bf5ec2d77f4cc655"

fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
usage() {
  echo "Usage: $0 --verify-only [--root PATH]"
  echo "Verifies historical source blobs in a scratch directory. Installation is retired."
}

VERIFY_ONLY=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --verify-only) VERIFY_ONLY=1; shift ;;
    --root|--app|--api|--video|--out-parent) [[ $# -ge 2 ]] || fail "$1 requires a path"; shift 2 ;;
    --skip-ab) shift ;;
    --help|-h) usage; exit 0 ;;
    *) fail "Unknown argument: $1" ;;
  esac
done
[[ "$VERIFY_ONLY" == "1" ]] || fail "Historical patch installation is retired. Use the current checkout or --verify-only."
[[ "$PATCH_REF" =~ ^[0-9a-f]{40}$ ]] || fail "VCE_PATCH_REF: нужен полный SHA коммита (40 строчных hex-символов)."
BASE_URL="https://raw.githubusercontent.com/shushpanchik-art/VideoContext-Engine-Apple-Silicon/$PATCH_REF"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/vce-historical-nsr.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

FILES=""
FILES="
VideoContextEngine_v3.19.py dc107c86c30d3dd6069d29251ec60fcbdae271ce
tools/bench/vce_observed_llama_cpp_run.py 9d17f43117ac8b857f08b28a0c206c8f4b663593
tools/bench/vce_run_nsrspec_ab.command 56bc59d653803b9508b778c4dc5084fe35e201b1
tools/bench/vce_runtime_watchdog.py 6d60468a5ba2251d0c639fb917018234d5a0bf89
tools/bench/test_vce_llama_cpp_nsrspec_runner.py bd0e26a4d0369f6f9e9a735d68c0105ec7e2bc54
tools/bench/vce_patch_test_run_nsrspec_ab.command 4e1b23a108bc986131c0ba2b56e78d5d64d2a267
domain_profiles/__init__.py 00c837b7966783e071ec17ebfecf347cfe6dd12d
domain_profiles/nsrspec.py aada467c7060b44487e9d2e3ee038c1b67b7f098
tools/bench/install_vce_mtmd_loader_fix.py 934739bd0b5f70dc26665adc115a181d365330e0
vce_core/__init__.py 04afc9998ab40a0f5c70d0f5d05b0ce04fbd33bd
vce_core/text_reconcile.py 4183c687e74eadfdecb22cda734487fa356c1731
"

# Keep the smoke script in the verified cohort even when analysis is skipped.
SMOKE_REL="tools/bench/vce_llama_json_smoke_test.py"
stage_file() {
  local rel="$1" expected="$2" actual
  mkdir -p "$STAGE/$(dirname "$rel")"
  curl -fsSL "$BASE_URL/$rel" -o "$STAGE/$rel" || fail "Не удалось скачать $rel из $PATCH_REF."
  actual="$(git hash-object --no-filters "$STAGE/$rel")"
  [[ "$actual" == "$expected" ]] || fail "SHA mismatch для $rel: expected=$expected actual=$actual"
}

stage_cohort() {
  local rel sha
  while IFS=' ' read -r rel sha; do
    [[ -n "$rel" ]] || continue
    stage_file "$rel" "$sha"
  done <<< "$FILES"
  stage_file "$SMOKE_REL" "$SMOKE_SHA"
}

stage_cohort
printf 'PATCH_REF=%s\nPATCH_COHORT=VERIFIED\n' "$PATCH_REF"
