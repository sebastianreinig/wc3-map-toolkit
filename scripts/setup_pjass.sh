#!/usr/bin/env bash
# Build lep/pjass from source and fetch common.j / Blizzard.j into <toolkit>/tools/jass/.
#
#   bash scripts/setup_pjass.sh                      # pjass + current-patch headers
#   bash scripts/setup_pjass.sh --legacy-headers DIR # also copy your own 1.26 headers
#   bash scripts/setup_pjass.sh --force              # re-download the headers
#
# Current-patch headers come from the public lep/jassdoc repository
# (branch/tag from $JASSDOC_REF, default master); its /** */ doc blocks are removed.
# Patch 1.26 headers are not downloaded: extract common.j and Blizzard.j from
# your own 1.26 installation (Scripts\ in war3patch.mpq) and pass the folder
# with --legacy-headers. They are copied to tools/jass/1.26/.
#
# Requirements: git, curl, python3, GNU make, a C compiler, flex and bison >= 3.0
# (macOS ships bison 2.3: 'brew install bison' and this script picks it up).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOLKIT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
JASS_DIR="${TOOLKIT_ROOT}/tools/jass"
PJASS_REPO="https://github.com/lep/pjass.git"
JASSDOC_RAW="https://raw.githubusercontent.com/lep/jassdoc/${JASSDOC_REF:-master}"

LEGACY_DIR=""
FORCE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --legacy-headers)
      [ $# -ge 2 ] || { echo "error: --legacy-headers needs a directory" >&2; exit 2; }
      LEGACY_DIR="$2"; shift 2 ;;
    --force) FORCE=1; shift ;;
    -h|--help) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "error: unknown option $1" >&2; exit 2 ;;
  esac
done

find_header() {
  # find_header DIR NAME -> path of NAME in DIR, matched case-insensitively
  local dir="$1" name="$2" f
  for f in "${dir}"/*; do
    if [ -f "$f" ] && [ "$(basename "$f" | tr '[:upper:]' '[:lower:]')" = "$(echo "$name" | tr '[:upper:]' '[:lower:]')" ]; then
      echo "$f"; return 0
    fi
  done
  return 1
}

if [ -n "${LEGACY_DIR}" ]; then
  [ -d "${LEGACY_DIR}" ] || { echo "error: not a directory: ${LEGACY_DIR}" >&2; exit 1; }
  legacy_common="$(find_header "${LEGACY_DIR}" common.j)" || { echo "error: no common.j in ${LEGACY_DIR}" >&2; exit 1; }
  legacy_blizzard="$(find_header "${LEGACY_DIR}" Blizzard.j)" || { echo "error: no Blizzard.j in ${LEGACY_DIR}" >&2; exit 1; }
fi

for tool in git curl make python3; do
  command -v "${tool}" >/dev/null 2>&1 || { echo "error: '${tool}' is required" >&2; exit 1; }
done
for prefix in /opt/homebrew/opt/bison /usr/local/opt/bison; do
  if [ -x "${prefix}/bin/bison" ]; then
    export PATH="${prefix}/bin:${PATH}"
    break
  fi
done
command -v bison >/dev/null 2>&1 || { echo "error: bison >= 3.0 is required" >&2; exit 1; }
command -v flex >/dev/null 2>&1 || { echo "error: flex is required" >&2; exit 1; }
BISON_MAJOR="$(bison --version | head -n 1 | sed -E 's/.* ([0-9]+)\..*/\1/')"
if [ "${BISON_MAJOR}" -lt 3 ] 2>/dev/null; then
  echo "error: bison >= 3.0 is required, found $(bison --version | head -n 1)" >&2
  echo "       macOS: brew install bison" >&2
  exit 1
fi
CC="${CC:-$(command -v clang || command -v gcc || command -v cc)}"

mkdir -p "${JASS_DIR}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

if [ "${FORCE}" -eq 1 ] || [ ! -f "${JASS_DIR}/common.j" ] || [ ! -f "${JASS_DIR}/Blizzard.j" ]; then
  echo "Downloading common.j and Blizzard.j from lep/jassdoc..."
  curl -fsSL "${JASSDOC_RAW}/common.j" -o "${TMP_DIR}/common.doc.j"
  curl -fsSL "${JASSDOC_RAW}/Blizzard.j" -o "${TMP_DIR}/Blizzard.doc.j"
  # jassdoc annotates natives with /** ... */ blocks, which are not valid JASS.
  # Drop them (keeping line numbers) so pjass and the game-side syntax match.
  python3 - "${TMP_DIR}/common.doc.j" "${JASS_DIR}/common.j" "${TMP_DIR}/Blizzard.doc.j" "${JASS_DIR}/Blizzard.j" <<'PYEOF'
import sys

def strip_block_comments(text):
    out, i, n = [], 0, len(text)
    while i < n:
        ch = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(text[i:j])
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append("\n" * text.count("\n", i, j))
            i = j
        elif ch in "\"'":
            j = i + 1
            while j < n and text[j] != ch:
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)

for src, dst in zip(sys.argv[1::2], sys.argv[2::2]):
    with open(src, "rb") as f:
        text = f.read().decode("latin-1")
    with open(dst, "wb") as f:
        f.write(strip_block_comments(text).encode("latin-1"))
PYEOF
else
  echo "Keeping existing headers in ${JASS_DIR} (use --force to re-download)"
fi

echo "Building pjass..."
git clone --quiet --depth 1 "${PJASS_REPO}" "${TMP_DIR}/pjass"
make -C "${TMP_DIR}/pjass" CC="${CC}" pjass >/dev/null
cp "${TMP_DIR}/pjass/pjass" "${JASS_DIR}/pjass"
chmod +x "${JASS_DIR}/pjass"

if [ -n "${LEGACY_DIR}" ]; then
  mkdir -p "${JASS_DIR}/1.26"
  cp "${legacy_common}" "${JASS_DIR}/1.26/common.j"
  cp "${legacy_blizzard}" "${JASS_DIR}/1.26/Blizzard.j"
  echo "Copied patch 1.26 headers to ${JASS_DIR}/1.26/"
  if ! "${JASS_DIR}/pjass" "${JASS_DIR}/1.26/common.j" "${JASS_DIR}/1.26/Blizzard.j" >/dev/null 2>&1; then
    echo "warning: pjass reports errors for the 1.26 headers; check the files you provided" >&2
  fi
fi

if ! smoke="$("${JASS_DIR}/pjass" "${JASS_DIR}/common.j" "${JASS_DIR}/Blizzard.j" 2>&1)"; then
  echo "error: pjass cannot parse the headers in ${JASS_DIR}:" >&2
  echo "${smoke}" | tail -n 5 >&2
  exit 1
fi
echo "[OK] $("${JASS_DIR}/pjass" -v 2>&1 | head -n 1) installed in ${JASS_DIR}"
echo "     headers: $(echo "${smoke}" | tail -n 1)"
