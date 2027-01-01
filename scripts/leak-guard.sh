#!/usr/bin/env bash
# leak-guard: block commits that would leak private data into this repository.
#
#   leak-guard.sh <dir>      scan every file under <dir> (the hooks pass a temporary
#                            copy of the staged or pushed files)
#
# Checks
#   1. Secrets: common API key / token / private key patterns.
#   2. Email addresses other than example.com, *.example, noreply addresses and
#      support@github.com, which Dependabot puts in its sign-off.
#   3. Media and office files outside demo/, templates/ and fixtures/synthetic/.
#      Paths are relative to LEAK_GUARD_TREE when it is set, else to <dir>.
#      Office files that are allowed are unzipped and their text is scanned too.
#   4. Files larger than 5 MB.
#   5. Private denylist (optional): organization and person names kept OUTSIDE this
#      repository, in $REALMINUTE_PRIVATE_GUARD (default ~/.config/realminute/guard):
#        block.txt, block.generated.txt              substring, case-insensitive -> blocks
#        block-words.txt, block-words.generated.txt  whole word, case-sensitive  -> blocks
#        watch.txt, watch.generated.txt              substring, case-insensitive -> warning only
#      The lists never live in the repository, because they contain the very names
#      they protect. Without them only checks 1–4 run (a notice is printed).
#   6. Private fingerprints (when the private folder exists): text copied from real
#      transcripts, minutes or glossaries, matched against fingerprints.bin in the same
#      folder (hashes only, built by a private tool). fingerprint-allow.txt there holds
#      reviewed false positives. Missing fingerprints or helper block (fail closed).
#   7. Data manifest (when the caller sets LEAK_GUARD_TREE to a copy of the files laid out
#      with repository-relative paths, and LEAK_GUARD_MANIFEST to the data-manifest.txt of
#      the commit being checked): every data file must be listed there with the same
#      SHA-256. Only reviewed dummy data may enter the repository.
#   Checks 6 and 7 run scripts/leak_check.py from the same folder as this script.
#
# Exit code: 0 clean or warnings only, 1 blocked.
set -uo pipefail
dir="${1:?usage: leak-guard.sh <dir>}"
guard="${REALMINUTE_PRIVATE_GUARD:-$HOME/.config/realminute/guard}"
helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/leak_check.py"
rc=0
report() { echo "[leak-guard] $1"; shift; printf '%s\n' "$@" | sed 's/^/  /'; }

# Text extracted from allowed office files is scanned alongside the plain files.
office_txt="$(mktemp -d)"; trap 'rm -rf "$office_txt"' EXIT
( cd "$dir" && find . -type f \( -iname '*.docx' -o -iname '*.xlsx' -o -iname '*.pptx' -o -iname '*.hwpx' \) ) |
while IFS= read -r f; do
  mkdir -p "$office_txt/$(dirname "$f")"
  python3 -I - "$dir/$f" > "$office_txt/$f.txt" <<'PY' 2>/dev/null || echo "(unreadable office file)" > "$office_txt/$f.txt"
import re, sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as z:
    for n in z.namelist():
        if n.endswith(('.xml', '.rels', '.txt')):
            print(re.sub(r'<[^>]+>', ' ', z.read(n).decode('utf-8', 'replace')))
PY
done
if ! python3 -I "$helper" decode --src "$dir" --out "$office_txt" 2>/dev/null; then
  report "BLOCK cannot decode UTF-16 text files"; rc=1
fi
scan_dirs=("$dir" "$office_txt")
# LC_ALL=C: at a byte that is not UTF-8, macOS sed stops and grep -o drops the match, so the finding would be lost.
strip() { LC_ALL=C sed -e "s#^$dir/##" -e "s#^$office_txt/##"; }
where() { LC_ALL=C sed -E 's/^(.*:[0-9]+):.*/\1/'; }
mask() { LC_ALL=C sed -E -e "s#$secret_re#[secret]#g" -e "s#$assign_re#\1=[secret]#g"; }

secret_re='(sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{35}|xox[baprs]-[A-Za-z0-9-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|npm_[A-Za-z0-9]{36}|hf_[A-Za-z0-9]{20,}|tskey-[A-Za-z0-9_-]{20,}|GOCSPX-[A-Za-z0-9_-]{20,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:fx|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})'
assign_re="(REALMINUTE_PROXY_SECRET|MINUTES_INTAKE_PULL_TOKEN|MINUTES_INTAKE_KEY_SECRET|OPENCODE_SERVER_PASSWORD|CLOUDFLARE_API_TOKEN|DEEPL_AUTH_KEY)[[:space:]]*=[[:space:]]*[\"']?[A-Za-z0-9_/+=-]{20,}"
if out=$(LC_ALL=C grep -rnoE -I "$secret_re" -- "${scan_dirs[@]}" 2>/dev/null | strip | where) && [[ -n "$out" ]]; then
  report "BLOCK secret-like string" "$out"; rc=1
fi

if out=$(LC_ALL=C grep -rnoE -I "$assign_re" -- "${scan_dirs[@]}" 2>/dev/null | strip |
         grep -viE '=.*(synthetic|example)' | where) && [[ -n "$out" ]]; then
  report "BLOCK value assigned to an app secret" "$out"; rc=1
fi

email_re='[A-Za-z0-9][A-Za-z0-9._%+-]*@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}'
allowed_email='@(example\.(com|org|net)|[A-Za-z0-9.-]+\.example|users\.noreply\.github\.com)$|^noreply@|^support@github\.com$'
if out=$(grep -rnoE -I "$email_re" -- "${scan_dirs[@]}" 2>/dev/null | strip |
         while IFS= read -r line; do addr="${line##*:}"; [[ "$addr" =~ $allowed_email ]] || echo "$line"; done | where) && [[ -n "$out" ]]; then
  report "BLOCK real-looking email address (use example.com or *.example)" "$out"; rc=1
fi

media=$(cd "${LEAK_GUARD_TREE:-$dir}" && find . -type f \( -iname '*.wav' -o -iname '*.mp3' -o -iname '*.m4a' -o -iname '*.webm' \
  -o -iname '*.ogg' -o -iname '*.flac' -o -iname '*.mp4' -o -iname '*.mov' -o -iname '*.hwp' -o -iname '*.hwpx' \
  -o -iname '*.docx' -o -iname '*.xlsx' -o -iname '*.pptx' -o -iname '*.pdf' \) \
  -not -path './demo/*' -not -path './templates/*' -not -path '*/fixtures/synthetic/*' | sed 's#^\./##')
if [[ -n "$media" ]]; then
  report "BLOCK media/office file outside demo/, templates/ or fixtures/synthetic/" "$media"; rc=1
fi

big=$(cd "$dir" && find . -type f -size +5M | sed 's#^\./##')
if [[ -n "$big" ]]; then
  report "BLOCK file larger than 5 MB" "$big"; rc=1
fi

pat() { cat -- "$@" 2>/dev/null | grep -v -e '^#' -e '^[[:space:]]*$'; }
if [[ -d "$guard" ]]; then
  # Substring lists (case-insensitive) and whole-word lists (case-sensitive). *.generated.txt
  # files are produced from private sources by a private tool; the others are kept by hand.
  sub_lists=("$guard/block.txt" "$guard/block.generated.txt")
  word_lists=("$guard/block-words.txt" "$guard/block-words.generated.txt")
  if [[ -n "$(pat "${sub_lists[@]}")" ]] && out=$(grep -rn -i -F -f <(pat "${sub_lists[@]}") -- "${scan_dirs[@]}" 2>/dev/null | strip | mask) && [[ -n "$out" ]]; then
    report "BLOCK private denylist match" "$out"; rc=1
  fi
  if [[ -n "$(pat "${word_lists[@]}")" ]] && out=$(grep -rn -w -F -f <(pat "${word_lists[@]}") -- "${scan_dirs[@]}" 2>/dev/null | strip | mask) && [[ -n "$out" ]]; then
    report "BLOCK private denylist word" "$out"; rc=1
  fi
  watch_lists=("$guard/watch.txt" "$guard/watch.generated.txt")
  if [[ -n "$(pat "${watch_lists[@]}")" ]] && out=$(grep -rn -i -F -f <(pat "${watch_lists[@]}") -- "${scan_dirs[@]}" 2>/dev/null | strip | mask) && [[ -n "$out" ]]; then
    report "WARN private watchlist match — check the context" "$out"
  fi
  if [[ ! -f "$helper" ]]; then
    report "BLOCK helper missing next to leak-guard.sh — fingerprint check cannot run" "$helper"; rc=1
  elif [[ ! -f "$guard/fingerprints.bin" ]]; then
    report "BLOCK private fingerprints missing — build them before committing" "$guard/fingerprints.bin"; rc=1
  else
    out=$(python3 -I "$helper" fingerprint --fingerprints "$guard/fingerprints.bin" \
            --allow "$guard/fingerprint-allow.txt" -- "${scan_dirs[@]}" 2>&1); s=$?
    if (( s != 0 )); then
      report "BLOCK text copied from private source material (real transcript, minutes or glossary)" "$(printf '%s\n' "$out" | strip)"; rc=1
    fi
  fi
else
  echo "[leak-guard] notice: no private denylist at $guard — name and fingerprint checks skipped"
fi

if [[ -n "${LEAK_GUARD_TREE:-}" ]]; then
  if [[ ! -f "$helper" ]]; then
    report "BLOCK helper missing next to leak-guard.sh — data manifest check cannot run" "$helper"; rc=1
  else
    out=$(python3 -I "$helper" manifest --manifest "${LEAK_GUARD_MANIFEST:-}" --tree "$LEAK_GUARD_TREE" 2>&1); s=$?
    if (( s != 0 )); then
      report "BLOCK data file outside data-manifest.txt — only reviewed dummy data may be committed" "$out"; rc=1
    fi
  fi
fi

exit $rc
