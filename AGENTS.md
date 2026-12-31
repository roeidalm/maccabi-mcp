# Publishing changes

Treat all health information as confidential, even without names or IDs. Keep actual records, notes, credentials, private host details and exports out of files, branch names, commit messages, logs and GitHub discussions. Use generated fixtures only.

Before publishing from a new clone, review [the publication guard](SECURITY.md#publication-guard) and install both hooks with `tools/install-privacy-guard.sh`. Review updates to the guard before reinstalling. Inspect the staged changes and all outgoing commits privately. Run `python3 -IB tools/test_privacy_push.py -v` after changing the guard.

Use the guarded Git client for publication. Do not skip hooks or publish through a web editor or API. Stop on a finding or incomplete scan. Report only the category and a local object reference. Never paste a rejected value into a chat, issue or log.
