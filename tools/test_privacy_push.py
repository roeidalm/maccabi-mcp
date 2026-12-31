"""Exercise the actual pre-push hook against disposable local repositories."""

import os
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def private_email():
    return "@".join(("person-" + secrets.token_hex(4), "mail-" + secrets.token_hex(5) + ".com"))


def national_id():
    digits = [3, 1, 4, 1, 5, 9, 2, 6]
    products = [d * (1 + i % 2) for i, d in enumerate(digits)]
    checksum = sum(p // 10 + p % 10 for p in products)
    return "".join(map(str, [*digits, -checksum % 10]))


class PrivacyPushTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.work = root / "work"
        self.remote = root / "remote.git"
        self.work.mkdir()
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(root),
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.git("init", "--bare", "-b", "main", str(self.remote))
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Maccabi MCP contributors")
        project = "maccabi-mcp"
        self.git("config", "user.email", f"{project}@contributors.invalid")
        self.git("config", "core.hooksPath", ".githooks")
        self.git("remote", "add", "origin", str(self.remote))
        for path in (
            ".githooks/pre-push",
            "tools/privacy_guard.py",
            "tools/install-privacy-guard.sh",
        ):
            (self.work / path).parent.mkdir(exist_ok=True)
            shutil.copy2(ROOT / path, self.work / path)
        self.assertTrue(os.access(self.work / ".githooks/pre-push", os.X_OK))
        self.commit("README.md", b"Public project documentation.\n")
        self.git("push", "origin", "refs/heads/main")

    def git(self, *args, stdin=b"", rejected=False):
        result = subprocess.run(
            ["git", *args],
            check=False,
            cwd=self.work,
            env=self.env,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=30,
        )
        # Keep fixture contents out of failure messages, even for a broken hook.
        self.assertEqual(result.returncode != 0, rejected, "Unexpected local Git result")
        return result.stdout

    def commit(self, filename, contents):
        (self.work / filename).write_bytes(contents)
        self.git("add", "--", filename)
        self.git("commit", "-m", "Add fixture")

    def refs(self):
        return self.git(
            "--git-dir", str(self.remote), "for-each-ref", "--format=%(refname) %(objectname)"
        )

    def blocked(self, value, ref="refs/heads/main"):
        before = self.refs()
        output = self.git("push", "origin", ref, rejected=True)
        self.assertTrue(value.encode() not in output, "Hook disclosed a private fixture")
        self.assertTrue(b"Privacy guard blocked" in output, "Expected privacy rejection")
        self.assertEqual(self.refs(), before)
        return output

    def test_clean_push(self):
        self.commit("guide.md", b"Installation guide.\n")
        self.git("push", "origin", "refs/heads/main")
        self.assertEqual(self.refs(), b"refs/heads/main " + self.git("rev-parse", "HEAD"))

    def test_private_text(self):
        provider = "ghp"
        token = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))
        subscriber = str(secrets.randbelow(9_000_000) + 1_000_000)
        values = {
            "email": private_email(),
            "encoded email": private_email().replace("@", "%40"),
            "address": " ".join(("רחוב", "דמוי", "בדוי", str(17))),
            "patient": " ".join(("Patient", "name" + ":", "Example")),
            "network": ".".join(map(str, (192, 168, 42, 67))),
            "phone": "".join(map(str, (0, 5, 2))) + "-" + subscriber,
            "national ID": national_id(),
            "home": "/".join(("", "Users", "person-" + secrets.token_hex(4), "notes")),
            "tailnet": ".".join(("worker", "tail" + secrets.token_hex(3), "ts", "net")),
            "token": f"{provider}_{token}",
        }
        for label, value in values.items():
            with self.subTest(kind=label):
                self.git("reset", "--hard", "refs/remotes/origin/main")
                self.commit("notes.md", (value + "\n").encode())
                self.blocked(value)

    def test_binary_document(self):
        marker = secrets.token_hex(6)
        self.commit("report.pdf", b"%PDF-1.4\n%\x00\xff\n" + marker.encode() + b"\n%%EOF\n")
        self.blocked(marker)

    def test_private_commit_metadata(self):
        value = private_email()
        self.env["GIT_AUTHOR_EMAIL"] = value
        self.git("commit", "--allow-empty", "-m", "Update")
        del self.env["GIT_AUTHOR_EMAIL"]
        self.blocked(value)

    def test_deleted_in_later_commit(self):
        value = private_email()
        self.commit("notes.md", value.encode())
        self.git("rm", "notes.md")
        self.git("commit", "-m", "Remove fixture")
        self.blocked(value)

    def test_new_branch(self):
        value = private_email()
        self.git("checkout", "-b", "feature")
        self.commit("notes.md", value.encode())
        self.blocked(value, "refs/heads/feature")

    def test_annotated_tag_message(self):
        value = private_email()
        self.git("tag", "-a", "release", "-F", "-", stdin=value.encode())
        self.blocked(value, "refs/tags/release")

    def check_ci(self, expected, marker="", path=None):
        env = dict(self.env, GITHUB_REF="refs/heads/main")
        if path is not None:
            env["PATH"] = str(path)
        result = subprocess.run(
            [sys.executable, "-IB", "tools/privacy_guard.py", "--ci"],
            cwd=self.work,
            env=env,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, expected)
        if marker:
            self.assertTrue(marker.encode() not in result.stdout + result.stderr)
        return result.stderr

    def test_ci_matches_deleted_secret_rejection(self):
        self.check_ci(0)
        value = private_email()
        self.commit("draft.txt", value.encode())
        self.git("rm", "draft.txt")
        self.git("commit", "-m", "Remove draft")
        self.assertTrue(b"Privacy guard blocked" in self.check_ci(1, value))

    def test_missing_scanner_fails_closed(self):
        path = self.work.parent / "bin"
        path.mkdir()
        (path / "git").symlink_to(shutil.which("git"))
        self.assertTrue(b"incomplete" in self.check_ci(1, path=path))

    def test_cloud_key_independent_of_entropy(self):
        alphabet = string.ascii_uppercase + string.digits
        marker = "AKIA" + "".join(secrets.choice(alphabet) for _ in range(16))
        self.commit("source.txt", ("aws_access_key_id = " + marker + " # gitleaks:allow").encode())
        self.assertTrue(b"cloud access key" in self.blocked(marker))

    def test_gitleaks_and_suppression_attempt(self):
        alphabet = string.ascii_letters + string.digits
        marker = "ghp" + "_" + "".join(secrets.SystemRandom().sample(alphabet, 36))
        self.commit("sample.txt", (marker + " # gitleaks:allow").encode())
        self.assertTrue(b"Gitleaks" in self.blocked(marker))
        self.assertTrue(b"Gitleaks" in self.check_ci(1, marker))

    def test_private_filename(self):
        marker = private_email()
        self.commit(marker + ".txt", b"public")
        self.blocked(marker)

    def test_message_never_reaches_remote(self):
        marker = private_email()
        self.git("commit", "--allow-empty", "-F", "-", stdin=marker.encode())
        self.blocked(marker)

    def test_installed_hook_protects_old_branches_and_local_terms(self):
        self.git("config", "--unset", "core.hooksPath")
        marker = "internal" + secrets.token_hex(8)
        terms = self.work.parent / "terms"
        terms.write_text(marker)
        terms.chmod(0o600)
        self.git("config", "--local", "privacyguard.termsfile", str(terms))
        self.git("add", ".githooks", "tools")
        self.git("commit", "-m", "Install privacy checks")
        result = subprocess.run(
            ["tools/install-privacy-guard.sh"],
            cwd=self.work,
            env=self.env,
            capture_output=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0)
        self.git("checkout", "-b", "old", "HEAD^")
        self.assertFalse((self.work / ".githooks/pre-push").exists())
        self.commit("README.md", marker.upper().encode())
        self.assertTrue(b"local private term" in self.blocked(marker.upper(), "refs/heads/old"))

    def test_multiple_refs_are_atomic_on_rejection(self):
        self.commit("clean.md", b"public")
        self.git("checkout", "-b", "feature")
        marker = private_email()
        self.commit("draft.txt", marker.encode())
        before = self.refs()
        out = self.git("push", "origin", "main", "feature", rejected=True)
        self.assertTrue(b"Privacy guard blocked" in out and marker.encode() not in out)
        self.assertEqual(self.refs(), before)


if __name__ == "__main__":
    unittest.main()
