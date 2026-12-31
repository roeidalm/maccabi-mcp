"""Offline Git privacy gate. Inspect actual outgoing objects, never the working tree."""

import argparse
import hashlib
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path
from urllib.parse import unquote

OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
MAX_OBJECT = 8 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
PRIVATE_FILE = re.compile(
    r"^(?:\.env(?:[.-].*)?|\.netrc|\.npmrc|\.pypirc|\.ssh|\.private|\.venv|\.hermes|"
    r"\.codex|credentials?|id_(?:rsa|ed25519|ecdsa|dsa).*|authorized_keys|known_hosts|"
    r"(?:worker|credentials?|secrets?|tokens?|cookies?|storage[_-]?state|patients?|"
    r"peers|sessions?|medical[_-]?records?)\..*|.*\.(?:env|route|html|xml|ipa|apk|sqlite3|local|conf|cred|enc|"
    r"key|pem|p12|pfx|crt|der|kdbx|ovpn|sqlite\d*|db|db-wal|sql|csv|tsv|log|har|"
    r"jsonl|pdf|docx?|xlsx?|dcm|zip|gz|bz2|7z|xz|tar|tgz|bak|png|gif|jpg|jpeg|heic|"
    r"webp|wav|mp3|mp4|mov|pcap))$",
    re.IGNORECASE,
)
EMAIL = re.compile(r"[\w.+%-]+@([\w-]+(?:\.[\w-]+)+)", re.IGNORECASE)
ID = re.compile(r"(?<![\w])\d{9}(?![\w])")
PHONE = re.compile(r"(?<!\w)(?:\+?972[ .-]?|0)(?:5\d|7\d|[23489])[ .-]?\d{3}[ .-]?\d{4}(?!\w)")
IP = re.compile(
    r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])|(?<!\w)[a-f0-9:]*:[a-f0-9:]+:[a-f0-9:]+(?!\w)"
)
RULES = {
    "private path": r"(?:/(?:users|home)/[\w.-]+(?:/|\b)|/root/[\w.-]+|[a-z]:[\\/]users[\\/][^\s\\/]+)",
    "private host": r"\b[a-z0-9][a-z0-9.-]*\.(?:ts\.net|lan|home\.arpa|localdomain|local)(?![\w.-])"
    r"|https?://[a-z0-9.-]+\.internal\b|(?:^|\s)ssh\s+[\w.-]+@[\w.-]+",
    "account identifier": r"(?<!\w)\d{15,23}(?!\w)|discord(?:app)?\.com/(?:channels/\d|api/webhooks/)"
    r"|(?:תעודת זהות|ת[.״']?ז|מספר זהות|patient id|member id)\s*[:#=]?\s*\d{5,}",
    "patient details": r"(?:שם (?:המטופל[ת]?|החבר[ה]?)|כתובת (?:מגורים|המטופל)|תאריך לידה|"
    r"patient[ _-]?name|home[ _-]?address|date[ _-]?of[ _-]?birth|dob)"
    r"""["']?\s*[:=]\s*["']?[\wא-ת]|(?:רחוב|רח[׳'])\s+[א-ת .'-]{2,48}\s+\d{1,4}\b""",
    "private link": r"https?://[^\s/?#@]+@[^\s/]+|[?&](?:access_token|token|sessionid|signature|password|api[_-]?key)=[a-z0-9%+_-]{4,}",
    "cloud access key": r"\b(?:akia|asia)[a-z0-9]{16}\b",
    "secret assignment": r"""(?:[_-](?:secret|token|password|api[_-]?key|access[_-]?key)|authorization)["']?\s*[:=]\s*["']?[a-z0-9_./+=!@-]{10,}""",
    "credential": r"-----begin (?:[a-z0-9 ]+ )?private key-----"
    r"|\b(?:gh[pousr]_|github_pat_|ops_|tskey-|sk-(?:proj-)?|xox[baprs]-)[a-z0-9_=-]{12,}"
    r"|\beyj[\w-]{12,}\.[\w-]{5,}\.[\w-]{5,}|\bbearer\s+[a-z0-9_.=-]{8,}"
    r"""|(?<!\w)(?:password|passwd|secret|(?:access[_-]?|refresh[_-]?)?token|api[_-]?key|"""
    r"""private[_-]?key|session[_-]?cookie|סיסמה)["']?\s*[:=]\s*["']?[a-z0-9_./+=!@-]{8,}""",
    "vault reference": r"\bop://[a-z0-9][a-z0-9_. -]*/[^/\s]+/",
    "medical export": r"""(?:patient[_ ]?(?:id|name)|member[_ ]?id|medical[_ ]?record[_ ]?number|שם מלא|תעודת זהות)["']?\s*[:=]\s*["']?[\wא-ת]{2,}""",
    "private endpoint": r"""(?:dot_host|tailscale_hostname|ssh_host|tailnet|private_host)["']?\s*[:=]\s*["']?[a-z0-9][\w.-]{2,}""",
}
PATTERNS = [(key, re.compile(expr, re.IGNORECASE)) for key, expr in RULES.items()]
# Exceptions pin exact reviewed test lines and two non-secret variable assignments.
FIXTURES = {
    "484476c8d0742102f6ed36bbda3ead92e6c52395ea83ded8ba18dea54f58149f",  # account identifier
    "fb2ec0a8b67fb77cfbcfd41b7e25a19bebc4d44d4b9c1435a3493caafe110f00",  # credential
    "7a400a499bf0437c1a2ab3e942ddb452b9d4c31af315ff6fd7fc6ff083329345",  # credential
    "be8e351ad842d3836f4c7bdcc899e2b2fd58cff2f72ae6509c448c7323deff8f",  # credential
    "1ce30cd312cde755e684c72e7d56ec7ee0fecbfa9a31ea2a953004892fd3cbad",  # credential
    "589227393dc724456d720dc02ed0967a81b386d07dbd6e4f1e9401e7c0cf3d8a",  # patient details
    "b4e90e7b01f2dd5507f45adb787810f514179e99b147b6fab782d651f6311018",  # patient details
    "bbeaef1f128c337d67ffdacf4f9713112320e07720113c57709d2d5cf3f4eb54",  # patient details
    "5e4cce70363d04223252a35d55591294ec0d8063fc91ba737f601385e69509b8",  # patient details
    "3c7174d9a9d5b6e98d9aecb71f9610f02860fa14263d7d154960cbda2e33bdb3",  # patient details
    "868f3ad1a6f03f4c263743fa97933e9492306b05d70b1eec09b4442c4f07fe53",  # personal number
    "0cfc58f48b1a52bdb738f91e0ac21ac877eae23abb49cfd8afe83386e22969a3",  # personal number
    "c447beed480377f52323f3c9634c9a50e7546a41a47c3acd40e6023f64ccd8f7",  # personal number
    "78747d36407cf0117009f759e60620ede9a76f07a63844c397fe4018bc586e38",  # personal number
    "a697e54f940bc6566a20ebe0f6cd3ab82fe788308ef2c24d7c4b995394c321e7",  # personal number
    "05ef36ba74039fb35f93a856702c45f8406f480b8d0d0c57b1ad2cb8ad7c5753",  # personal number
    "ec214c8a0123176cf78e35e6d613fce071e74461912b3d0ea5422e5e7239b758",  # personal number
    "af12de357e10e51e837809935d15ea18b9fd84d5b9df7287eb16fcc0ca582f75",  # personal number
    "4b6588035a40d574501bcbc919fd87c3474e8e82fd99ccd20186a577fbd1172b",  # phone
    "1ac7e46210200df5fec90cb0089942da856572168ef56ed7863cee2a31b1517d",  # phone
    "d423cf9197155939e59fec171e79e83fab0e5dc480929bfa1712c85eed783fe9",  # phone
    "c098257314369970218ae640a62b233e259f8eef16913d3598767703917d208a",  # phone
    "bb65b3cf6a96371e1d8b6016f718c434570f34cca029a0c61f97a2ec771d6066",  # vault reference
    "d5ce450fb3937595d387283c55496344f66ed8431755bf566a80a4c5d2919dc7",  # vault reference
    "b5933c591d060f399fc1df056a7b4535a821b4afef8feb7ce21149f57cc3d163",  # vault reference
    "d02919e8c3bd9f1e28685d050c988447444626f850567feb331a30eefd495926",  # vault reference
    "477609dbbaf24ca777cff550de49288a646645187272e26cb87c0b32b5a18099",  # vault reference
    "e6d18790bef08c616d15ec109e780a2aa12adbb4c52df3abd1d4aecc76325079",  # vault reference
    "c6a630f53ffd02125b7793757908b0e2e18c4773a7562b1d53fd575182370a78",  # vault reference
}


def fixture(line, label):
    return hashlib.sha256((label + "\0" + line).encode()).hexdigest() in FIXTURES


class Incomplete(Exception):
    """A scan failure must not be interpreted as a clean result."""


def git(*args, data=b""):
    return subprocess.run(
        ["git", "--no-replace-objects", *args],
        input=data,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=90,
    ).stdout


def normalized(value):
    value = unicodedata.normalize("NFKC", unquote(value)).casefold()
    return re.sub(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]", "", value)


def local_terms():
    option = subprocess.run(
        ["git", "config", "--local", "--get", "privacyguard.termsfile"],
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=5,
    )
    if option.returncode == 1:
        return ()
    if option.returncode:
        raise Incomplete
    f = Path(os.fsdecode(option.stdout).strip())
    info = f.lstat()
    if (
        not f.is_absolute()
        or not stat.S_ISREG(info.st_mode)
        or info.st_mode & 0o077
        or info.st_uid != os.getuid()
    ):
        raise Incomplete
    terms = tuple(
        normalized(v.strip()) for v in f.read_text(encoding="utf8").splitlines() if v.strip()
    )
    if not terms:
        raise Incomplete
    return terms


def private_ip(line):
    for match in IP.finditer(line):
        try:
            addr = ipaddress.ip_address(match.group())
        except ValueError:
            continue
        # Public network definitions used by the relay, not individual peers.
        if any(
            line.startswith(cidr, match.start())
            for cidr in ("100.64.0.0/10", "fd7a:115c:a1e0::/48")
        ):
            continue
        if addr.is_loopback or addr.is_unspecified:
            continue
        if (
            addr.is_private
            or addr.is_link_local
            or (addr.version == 4 and addr in ipaddress.ip_network("100.64.0.0/10"))
        ):
            return True
    return False


def risks(text, terms):
    if any(term in text for term in terms):
        yield "local private term"
    for label, pattern in PATTERNS:
        if pattern.search(text):
            yield label
    for host in EMAIL.findall(text) if "@" in text else ():
        if host not in {
            "example.org",
            "example.com",
            "example.net",
            "users.noreply.github.com",
        } and not host.endswith((".invalid", ".test")):
            yield "email"
    if PHONE.search(text):
        yield "phone"
    if ID.search(text):
        yield "personal number"
    if private_ip(text):
        yield "network address"


def messages(raw):
    # Git-managed metadata includes timestamps, object hashes and optional signatures.
    # Keep author, committer, tagger, tag name, trailers and the full message.
    header, sep, body = raw.partition("\n\n")
    if not sep:
        raise Incomplete
    lines = []
    for line in header.splitlines():
        if line.startswith(("tree ", "parent ", "object ")):
            continue
        if line.startswith(("author ", "committer ", "tagger ")):
            line = line.replace("GitHub <noreply" + "@github.com>", "GitHub")
            line = re.sub(r" \d+ [+-]\d{4}$", "", line)
        lines.append(line)
    return "\n".join([*lines, body])


def tree_names(raw, hash_bytes):
    offset = 0
    while offset < len(raw):
        end = raw.index(b"\0", offset)
        mode, name = raw[offset:end].split(b" ", 1)
        if mode not in (b"100644", b"100755", b"40000"):
            raise Incomplete
        offset = end + 1 + hash_bytes
        yield name.decode("utf8")
    if offset != len(raw):
        raise Incomplete


def objects(tips):
    if git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise Incomplete
    # Include every ancestor and merge parent, even on a new branch, tag or forced update.
    ids = git(
        "rev-list",
        "--objects",
        "--no-object-names",
        "--stdin",
        data="".join(t + "\n" for t in tips).encode(),
    )
    wanted = ids.decode("ascii").splitlines()
    if not set(tips) <= set(wanted):
        raise Incomplete
    headers = git("cat-file", "--batch-check", data=ids).splitlines()
    if len(headers) != len(wanted):
        raise Incomplete
    total = 0
    for header in headers:
        size = int(header.split()[2])
        total += size
        if size > MAX_OBJECT or total > MAX_TOTAL:
            raise Incomplete
    # Stream the binary batch protocol without trusting filenames or invoking filters.
    with tempfile.TemporaryFile() as fd:
        fd.write(ids)
        fd.seek(0)
        with subprocess.Popen(
            ["git", "--no-replace-objects", "cat-file", "--batch"],
            stdin=fd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as proc:
            for oid, header in zip(wanted, headers):
                if not OID.fullmatch(oid) or proc.stdout.readline() != header + b"\n":
                    raise Incomplete
                actual, kind, size = header.decode("ascii").split()
                if actual != oid:
                    raise Incomplete
                body = proc.stdout.read(int(size))
                if len(body) != int(size) or proc.stdout.read(1) != b"\n":
                    raise Incomplete
                yield oid, kind, body
            if proc.wait(timeout=20):
                raise Incomplete


def targets(pre_push, ci):
    tips, names = set(), set()
    if pre_push:
        for row in sys.stdin.buffer:
            _local, oid, remote, old = row.decode("utf8").strip().split(" ")
            if not OID.fullmatch(oid) or not OID.fullmatch(old):
                raise Incomplete
            if oid.strip("0"):  # Deleting a ref publishes no objects.
                tips.add(oid)
                names.add(remote)
    else:
        tips.add(git("rev-parse", "--verify", "HEAD").decode().strip())
        if ci:
            ref = os.environ["GITHUB_REF"]
            if not ref.startswith("refs/"):
                raise Incomplete
            names.add(ref)
            if ref.startswith("refs/tags/"):
                tips.add(git("rev-parse", "--verify", ref).decode().strip())
            if os.getenv("GITHUB_HEAD_REF"):
                names.add(os.environ["GITHUB_HEAD_REF"])
    if not all(OID.fullmatch(s) for s in tips):
        raise Incomplete
    return tips, names


def secrets(folder):
    # No project allowlists, environment configuration or plaintext findings in logs.
    executable = shutil.which("gitleaks")
    if not executable:
        raise Incomplete
    result = subprocess.run(
        [
            executable,
            "dir",
            "--no-banner",
            "--no-color",
            "--redact=100",
            "--log-level=error",
            "--ignore-gitleaks-allow",
            "--max-decode-depth=5",
            "--report-format=json",
            "--report-path=-",
            "--exit-code=17",
            "objects",
        ],
        cwd=folder,
        env={"PATH": os.environ["PATH"], "HOME": str(folder)},
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=120,
    )
    if result.returncode == 0:
        return []
    if result.returncode != 17:
        raise Incomplete
    findings = []
    for item in json.loads(result.stdout):
        obj = Path(item["File"]).stem
        line = int(item["StartLine"])
        findings.append((obj if OID.fullmatch(obj) else "refs", line, "Gitleaks"))
    if not findings:
        raise Incomplete
    return findings


def scan(tips, names, terms):
    results = set()

    def check(oid, content):
        for line_no, line in enumerate(content.splitlines(), 1):
            clean = normalized(line)
            if len(clean) > 16384:
                results.add((oid, line_no, "oversized line"))
                continue
            for label in risks(clean, terms):
                if label != "local private term" and fixture(line, label):
                    continue
                results.add((oid, line_no, label))

    with tempfile.TemporaryDirectory(prefix="privacy-check-") as raw:
        workspace = Path(raw)
        target = workspace / "objects"
        target.mkdir(mode=0o700)
        ref_text = "\n".join(sorted(names))
        check("refs", ref_text)
        (target / "refs.txt").write_text(ref_text, encoding="utf8")
        for oid, kind, body in objects(tips):
            if kind == "tree":
                entries = list(tree_names(body, len(oid) // 2))
                for name in entries:
                    if PRIVATE_FILE.fullmatch(normalized(name)) or not name.isprintable():
                        results.add((oid, 0, "private filename"))
                text = "\n".join(entries)
            elif kind in {"blob", "tag", "commit"}:
                try:
                    text = body.decode("utf8")
                    if "\0" in text:
                        raise ValueError
                except ValueError:
                    results.add((oid, 0, "binary or non-UTF8"))
                    continue
            else:
                raise Incomplete
            check(oid, messages(text) if kind in {"commit", "tag"} else text)
            (target / (oid + ".txt")).write_text(text, encoding="utf8")
        results.update(secrets(workspace))
    return sorted(results)


def main():
    os.umask(0o077)
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--pre-push", action="store_true")
    mode.add_argument("--ci", action="store_true")
    args = parser.parse_args()
    tips, names = targets(args.pre_push, args.ci)
    if not tips:
        return 0
    findings = scan(tips, names, () if args.ci else local_terms())
    if findings:
        print(
            "Privacy guard blocked publication. Review these Git objects locally.", file=sys.stderr
        )
        for oid, line, label in findings[:12]:
            print(f"  {oid[:12]} line {line} ({label})", file=sys.stderr)
        return 1
    print("Privacy guard passed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001 - fail closed without revealing user data in tracebacks
        sys.exit(
            "Privacy scan incomplete. Check Git history, private settings, Python and Gitleaks."
        )
