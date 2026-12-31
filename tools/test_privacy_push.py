"""Exercise both Git hooks and the CI scanner against disposable local repositories."""

import json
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


def sample(*parts, separator=" "):
    """Keep complete record fragments out of the tracked test source."""
    return separator.join(map(str, parts))


def clinical_samples():
    """Compose fictitious records at runtime, without names or account identifiers."""
    number = secrets.randbelow(90) + 10
    decimal = f"{number}.{secrets.randbelow(10)}"
    condition = sample("מצב", "בדוי")
    return {
        "English lab with units": sample("Glucose", decimal, "mg/dL"),
        "English lab without units": sample("HbA1c", decimal, separator=": "),
        "Hebrew lab with units": sample("גלוקוז", decimal, "מ״ג/ד״ל"),
        "Hebrew lab without units": sample("המוגלובין", decimal, separator=": "),
        "English diagnostic field": sample("Diagnosis", "Fictional condition", separator=": "),
        "Hebrew diagnostic field": sample("אבחנה", condition, separator=": "),
        "medication dose": sample("Metformin", number, "mg", "twice daily"),
        "referral text": sample("הפניה", "לבדיקת", "דם"),
        "personal medical note": sample(sample("אוב", "חנתי", separator=""), "עם", condition),
        "first person": sample("יש", "לי", "אלרגיה", "בדויה"),
        "free text": sample("I have", "asthma", "in this fictional example"),
    }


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
        tip = self.git("rev-parse", ref).decode().strip()
        output = self.git("push", "origin", ref, rejected=True)
        self.assertTrue(value.encode() not in output, "Hook disclosed a private fixture")
        self.assertTrue(b"Privacy guard blocked" in output, "Expected privacy rejection")
        self.assertEqual(self.refs(), before)
        # A failed ref update alone would not prove that the object stayed local.
        self.git("--git-dir", str(self.remote), "cat-file", "-e", tip, rejected=True)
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

    def blocked_by_both(self, marker):
        # Check CI first so a missed detection cannot contaminate the next push fixture.
        self.assertTrue(b"Privacy guard blocked" in self.check_ci(1, marker))
        self.blocked(marker)

    def test_clinical_text_without_identity(self):
        for kind, value in clinical_samples().items():
            with self.subTest(kind=kind):
                self.git("reset", "--hard", "refs/remotes/origin/main")
                self.commit("draft.txt", (value + "\n").encode())
                self.blocked_by_both(value)

    def test_structured_clinical_data_without_identity(self):
        number = secrets.randbelow(90) + 10
        lab = {"test": "Glucose", "result": number, "unit": "mg/dL"}
        observation = {
            "resourceType": sample("Obser", "vation", separator=""),
            "status": "final",
            "valueQuantity": {"value": number, "unit": lab["unit"]},
        }
        for kind, payload, marker in (
            ("lab", json.dumps(lab), lab["test"]),
            ("FHIR", json.dumps(observation, indent=2), observation["resourceType"]),
            ("nested test", json.dumps([{"items": [lab]}], indent=2), lab["test"]),
            ("pasted export", "Example\n" + json.dumps(lab), lab["test"]),
            ("escaped field", json.dumps({sample("אב", "חנה", separator=""): "בדוי"}), "u05"),
        ):
            with self.subTest(kind=kind):
                self.git("reset", "--hard", "refs/remotes/origin/main")
                self.commit("data.json", payload.encode())
                self.blocked_by_both(marker)

    def test_split_clinical_field(self):
        marker = "fictional-" + secrets.token_hex(4)
        self.commit("draft.md", sample("Diagnosis", marker, separator=":\n").encode())
        self.blocked_by_both(marker)

    def test_clinical_commit_message(self):
        result = sample("תוצאת", "בדיקת", "הדם", "שלי:", secrets.randbelow(90) + 10)
        self.git("commit", "--allow-empty", "-F", "-", stdin=result.encode())
        self.blocked_by_both(result)

    def test_clinical_export_filename_only(self):
        filename = sample("lab", "results", "export", separator="_") + ".json"
        self.commit(filename, b"{}\n")
        self.blocked_by_both(filename)

    def test_removed_clinical_history(self):
        value = clinical_samples()["English lab with units"]
        self.commit("draft.txt", value.encode())
        self.git("rm", "draft.txt")
        self.git("commit", "-m", "Remove draft")
        self.blocked_by_both(value)

    def test_public_clinical_documentation(self):
        # Both text and JSON must still work for generic public API documentation.
        guide = (
            "Search the public directory for doctors or laboratories.\n"
            "Lab reports may show glucose in mg/dL or HbA1c as a percentage.\n"
            "The interface describes diagnoses, medication doses and referrals.\n"
            "אפשר לחפש בדיקות דם, הפניות ותוצאות מעבדה לפי שם הבדיקה.\n"
        )
        self.commit("guide.md", guide.encode())
        self.commit("data.json", json.dumps({"fields": ["test", "result", "unit"]}).encode())
        self.check_ci(0)
        self.git("push", "origin", "refs/heads/main")
        self.assertEqual(self.refs(), b"refs/heads/main " + self.git("rev-parse", "HEAD"))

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

    def install_hooks(self):
        self.git("config", "--unset", "core.hooksPath")
        shutil.copy2(ROOT / ".githooks/pre-commit", self.work / ".githooks/pre-commit")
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

    def test_installed_pre_commit_uses_index_and_rejects_private_data(self):
        self.install_hooks()
        before = self.git("rev-parse", "HEAD")
        draft = self.work / "README.md"
        clean = "Public reference manual.\n"
        values = [
            clinical_samples()["Hebrew lab without units"],
            private_email(),
            "ghp" + "_" + secrets.token_hex(18),
        ]
        for value in values:
            draft.write_text(value)
            self.git("add", "README.md")
            draft.write_text(clean)
            output = self.git("commit", "-m", "Update guide", rejected=True)
            self.assertIn(b"Privacy guard blocked", output)
            self.assertTrue(value.encode() not in output)
            self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.git("add", "README.md")
        draft.write_text(private_email())
        self.git("commit", "-m", "Publish only the staged version")
        self.assertTrue(self.git("show", "HEAD:README.md") == clean.encode())
        self.git("push", "origin", "main")

    def test_installed_hook_protects_old_branches_and_local_terms(self):
        marker = "internal" + secrets.token_hex(8)
        terms = self.work.parent / "terms"
        terms.write_text(marker)
        terms.chmod(0o600)
        self.git("config", "--local", "privacyguard.termsfile", str(terms))
        self.install_hooks()
        self.git("checkout", "-b", "old", "HEAD^")
        self.assertFalse((self.work / ".githooks/pre-push").exists())
        # Seed a disposable commit to exercise the *installed pre-push* hook independently.
        (self.work / "README.md").write_bytes(marker.upper().encode())
        self.git("add", "README.md")
        self.git("commit", "--no-verify", "-m", "Add fixture")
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
