"""Offline synthetic gateway projections."""

import copy
import unittest

from agent_output import minimize


class OutputTest(unittest.TestCase):
    def test_private_review_is_complete(self):
        row = {
            "document_id": "SECRET",
            "profile": "SECRET",
            "status": "partial",
            "saved_at": "2026-01-01",
            "valid_from": "2025-01-02",
            "valid_until": "2026-01-01",
            "issues": ["partial"],
            "tests": ["a", "b"],
            "instructions": ["bring form", "שתן ראשון של הבוקר", "08:15–09:45"],
        }
        source = {
            "profile": "SECRET",
            "account": {"tag": "SECRET"},
            "status": "partial",
            "next_offset": 1,
            "coverage": "Partial",
            "referrals": [row],
        }
        before = copy.deepcopy(source)
        out = minimize("review_referrals", {}, source)
        self.assertNotIn("SECRET", str(out))
        self.assertEqual(out["referrals"][0]["instructions"], row["instructions"])
        self.assertEqual(out["referrals"][0]["issues"], row["issues"])
        self.assertEqual(out["referrals"][0]["tests"], row["tests"])
        self.assertEqual(out["next_offset"], 1)
        self.assertEqual(source, before)

    def test_documents(self):
        out = minimize(
            "list_documents", {}, {"documents": [{"document_id": "item", "email": "SECRET"}]}
        )
        self.assertEqual(out["documents"], [{"document_id": "item"}])
        result = {
            "status": "ok",
            "offset": 0,
            "next_offset": 1,
            "total_bytes": 4,
            "base64": "QQ==",
            "profile": "SECRET",
        }
        args = {"document_id": "item"}
        self.assertEqual(minimize("read_document_chunk", args, result)["base64"], "QQ==")
        for r in [dict(result, status="document_approval_required"), dict(result, offset=3)]:
            self.assertNotIn("base64", minimize("read_document_chunk", args, r))
        self.assertNotIn("base64", minimize("read_document_chunk", {}, result))

    def test_lab_values(self):
        row = {
            "name": "T",
            "date": "day",
            "value": "SECRET",
            "unit": "unit",
            "reference_range": "range",
            "id": "PRIVATE",
        }
        result = {"status": "ok", "latest": row, "matches": [row], "count": 1}
        for value in [None, False, 1, "true"]:
            out = minimize("find_lab_results", {"include_values": value}, result)
            self.assertNotIn("SECRET", str(out))
            self.assertEqual(out["latest"], {"name": "T", "date": "day"})
        out = minimize("find_lab_results", {"include_values": True}, result)
        self.assertEqual(out["latest"]["value"], "SECRET")
        self.assertNotIn("PRIVATE", str(out))

    def test_public_and_live(self):
        result = {
            "doctor": "ד״ר רופא",
            "slots": [{"date": "a", "time": "09:00", "patient": "SECRET"}],
            "date": "a",
            "times": ["08:00"],
            "profile": "SECRET",
            "phone": "SECRET",
        }
        self.assertEqual(minimize("search_doctors", {}, result), result)
        out = minimize("list_clinic_slots", {}, result)
        self.assertNotIn("SECRET", str(out))
        self.assertEqual(out["doctor"], result["doctor"])
        self.assertEqual(out["times"], ["08:00"])
        self.assertEqual(out["slots"], [{"date": "a", "time": "09:00"}])
        out = minimize(
            "prepare_booking",
            {},
            dict(result, review_id="abc", action="book", status="pending_owner_review"),
        )
        self.assertEqual(out["review_id"], "abc")
        self.assertEqual(out["action"], "book")
        self.assertNotIn("SECRET", str(out))

    def test_recall(self):
        notes = [
            {"topic": "A", "summary": "older", "updated_at": "2024", "profile": "SECRET"},
            {"topic": "B", "summary": "latest", "updated_at": "2025", "phone": "SECRET"},
        ]
        r = {"status": "ok", "items": notes, "warning": "unverified"}
        out = minimize("recall_medical_context", {}, r)
        self.assertNotIn("SECRET", str(out))
        self.assertEqual([n["summary"] for n in out["items"]], ["latest"])
        self.assertTrue(out["truncated"])
        out = minimize("recall_medical_context", {"topic": "a"}, r)
        self.assertEqual([n["summary"] for n in out["items"]], ["older"])
        self.assertEqual(out["warning"], "unverified")
        out = minimize("remember_medical_context", {}, dict(r, replaced=True, summary="SECRET"))
        self.assertTrue(out["replaced"])
        self.assertNotIn("SECRET", str(out))

    def test_archive_and_text_rows(self):
        snapshot = {
            "synced_at": "time",
            "last_attempt": "limited",
            "limited": True,
            "stored_rows": 42,
            "account": "SECRET",
        }
        out = minimize(
            "archive_status",
            {},
            {"status": "ready", "sections": {"labs": snapshot, "UNKNOWN": snapshot}},
        )
        self.assertEqual(
            out["sections"],
            {"labs": {"synced_at": "time", "last_attempt": "limited", "limited": True}},
        )
        out = minimize(
            "read_record",
            {},
            {
                "rows": ["SECRET | 01/02/2025 | 050-0000000 | name@example.test | ד״ר בדוי"],
                "profile": "SECRET",
                "snapshot": snapshot,
                "next_offset": 3,
                "last_seen_at": ["ts"],
            },
        )
        self.assertEqual(out["next_offset"], 3)
        self.assertEqual(out["last_seen_at"], ["ts"])
        for exclude in ("SECRET", "050-", "example.test"):
            self.assertNotIn(exclude, str(out))
        self.assertIn("01/02/2025", str(out))
        self.assertIn("ד״ר בדוי", str(out))


if __name__ == "__main__":
    unittest.main()
