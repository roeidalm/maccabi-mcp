#!/bin/sh
# Optional household services for an existing installation. No automatic pairing or network changes.
set -eu
test "$(id -u)" = 0
test -x /opt/maccabi-mcp/.venv/bin/python
test -r /opt/maccabi-mcp/src/maccabi_mcp/medical_memory.py
cd "$(dirname "$0")"
for group in maccabi-routing maccabi-lookups maccabi-peers; do
    getent group "$group" >/dev/null || groupadd --system "$group"
done
install -d -m 0700 -o root -g root /etc/maccabi-profiles
install -d -m 0710 -o root -g maccabi-routing /etc/maccabi-routes
install -m 0750 member-admin.py /usr/local/bin/maccabi-household
install -m 0644 maccabi-profile@.service maccabi-profile-dispatch@.service maccabi-profile-dispatch@.socket maccabi-profile-relay@.service maccabi-profile-relay@.socket /etc/systemd/system/
systemctl daemon-reload
