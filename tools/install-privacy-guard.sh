#!/bin/sh
# Run from a trusted checkout. Keep protecting branches which predate this hook.
set -eu
umask 077
cd "$(git rev-parse --show-toplevel)"
root=$(git rev-parse --path-format=absolute --git-common-dir)
if git config --get core.hooksPath >/dev/null; then
    echo 'A custom hooks directory is configured. Integrate the pre-push hook there.' >&2
    exit 1
fi
test -f tools/privacy_guard.py && test -x .githooks/pre-push
command -v python3 >/dev/null
command -v gitleaks >/dev/null
for name in hooks tools; do
    test ! -L "$root/$name"
    mkdir -p "$root/$name"
done
replace_guard() {
    src=$1
    dst=$2
    mode=$3
    marker=$4
    test ! -L "$dst"
    if test -e "$dst" && ! grep -qF "$marker" "$dst"; then
        echo 'Existing hook or scanner found. Nothing unrelated will be overwritten.' >&2
        exit 1
    fi
    temp=$(mktemp "$dst.XXXXXXXX")
    cp "$src" "$temp"
    chmod "$mode" "$temp"
    mv -f "$temp" "$dst"
}
replace_guard tools/privacy_guard.py "$root/tools/privacy_guard.py" 600 'Offline Git privacy gate.'
replace_guard .githooks/pre-push "$root/hooks/pre-push" 700 'maccabi-mcp privacy guard.'
python3 -IB "$root/tools/privacy_guard.py"
echo 'Installed pre-push protection for this clone.'
