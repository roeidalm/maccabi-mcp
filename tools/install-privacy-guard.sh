#!/bin/sh
# Run from a trusted checkout. Keep protecting branches which predate this hook.
set -eu
umask 077
cd "$(git rev-parse --show-toplevel)"
root=$(git rev-parse --path-format=absolute --git-common-dir)
if git config --get core.hooksPath >/dev/null; then
    echo 'A custom hooks directory is configured. Integrate both privacy hooks there.' >&2
    exit 1
fi
test -f tools/privacy_guard.py && test -x .githooks/pre-push && test -x .githooks/pre-commit
command -v python3 >/dev/null
command -v gitleaks >/dev/null
for name in hooks tools; do
    test ! -L "$root/$name"
    mkdir -p "$root/$name"
done
check_destination() {
    dst=$1
    marker=$2
    test ! -L "$dst"
    if test -e "$dst" && ! grep -qF "$marker" "$dst"; then
        echo 'Existing hook or scanner found. Nothing unrelated will be overwritten.' >&2
        exit 1
    fi
}
replace_guard() {
    src=$1
    dst=$2
    mode=$3
    temp=$(mktemp "$dst.XXXXXXXX")
    cp "$src" "$temp"
    chmod "$mode" "$temp"
    mv -f "$temp" "$dst"
}
check_destination "$root/tools/privacy_guard.py" 'Offline Git privacy gate.'
for hook in pre-push pre-commit; do
    check_destination "$root/hooks/$hook" 'maccabi-mcp privacy guard.'
done
python3 -IB tools/privacy_guard.py
python3 -IB tools/privacy_guard.py --staged
replace_guard tools/privacy_guard.py "$root/tools/privacy_guard.py" 600
for hook in pre-push pre-commit; do
    replace_guard ".githooks/$hook" "$root/hooks/$hook" 700
done
echo 'Installed pre-commit and pre-push protection for this clone.'
