#!/bin/sh
# Run from a reviewed local checkout on a dedicated Ubuntu host as root.
set -eu
test "$(id -u)" = 0
test -x /usr/bin/google-chrome
test -f requirements.txt
test -f src/maccabi_mcp/cli.py
for account in maccabi-mcp maccabi-reader maccabi-public; do
    if ! id -u "$account" >/dev/null 2>&1; then
        useradd --system --user-group --create-home --home-dir "/var/lib/$account" \
            --shell /usr/sbin/nologin "$account"
    fi
    install -d -m 0700 -o "$account" -g "$account" "/var/lib/$account"
done
base=/opt/maccabi-mcp
install -d -m 0755 "$base/src/maccabi_mcp"
python3 -m venv "$base/.venv"
"$base/.venv/bin/pip" install --disable-pip-version-check -q --require-hashes -r requirements.txt
"$base/.venv/bin/pip" check
install -m 0644 src/maccabi_mcp/*.py "$base/src/maccabi_mcp/"
install -m 0755 deploy/maccabi-mcp /usr/local/bin/maccabi-mcp
install -m 0755 deploy/configure-vault /usr/local/sbin/maccabi-configure-vault
install -m 0755 deploy/configure-archive /usr/local/sbin/maccabi-configure-archive
install -m 0644 deploy/maccabi-mcp.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable maccabi-mcp.service
systemctl restart maccabi-mcp.service
