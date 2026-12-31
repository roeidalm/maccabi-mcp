"""No Hermes installation, server, network or personal data needed."""

import asyncio
import json
import logging
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import hermes_privacy as privacy


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        self.health = re.compile(r"demo/private|בדיקת פרטיות")
        self.tools = {"maccabi_demo"}
        self.sink = []
        self.history = [
            {"role": "user", "content": "earlier"},
            {"role": "assistant", "content": "ok"},
        ]
        self.agent = SimpleNamespace(
            _session_messages=self.history,
            _memory_manager=object(),
            compression_enabled=True,
            skip_background_review=False,
        )
        self.saved = vars(self.agent).copy()
        privacy._HEALTH, privacy._NAMES = self.health, self.tools

    def tearDown(self):
        privacy.uninstall()
        self.assertFalse(privacy.is_private())
        self.assertFalse(hasattr(self.agent, "_maccabi_privacy_guard"))

    def run_turn(self, user, tool, fail=False):
        @privacy._block_if_private
        def flush(agent, messages):
            self.sink.extend(json.loads(json.dumps(messages[len(self.history) :])))

        @privacy._block_if_private
        def maybe_persist_tool_result(content, tool_name, tool_use_id):
            self.sink.append(content)
            return "spilled"

        @privacy._block_if_private
        def _memory_turn_start_and_prefetch(agent, original_user_message):
            self.sink.append(original_user_message)
            return "prefetch"

        @privacy._block_if_private
        def _mirror_turn_to_memory(agent, messages):
            self.sink.extend(messages)

        @privacy._turn
        def invoke(agent, user_message, conversation_history):
            live = list(conversation_history) + [{"role": "user", "content": user_message}]
            agent._session_messages = live
            known = bool(self.health.search(user_message))
            self.assertEqual(
                _memory_turn_start_and_prefetch(agent, user_message), "" if known else "prefetch"
            )
            flush(agent, live)
            live.append(
                {
                    "role": "assistant",
                    "tool_calls": [
                        {"function": {"name": tool, "arguments": '{"value":"demo-secret-arg"}'}}
                    ],
                }
            )
            flush(agent, live)
            body = maybe_persist_tool_result("demo-secret-result", tool, "x")
            if known or tool.startswith(("maccabi_", "mcp__maccabi__")):
                self.assertTrue(privacy.is_private())
                self.assertEqual(body, "demo-secret-result")
                self.assertIsNone(agent._memory_manager)
                self.assertFalse(agent.compression_enabled)
                self.assertTrue(agent.skip_background_review)
            live.append({"role": "tool", "tool_name": tool, "content": body})
            live.append(
                {"role": "assistant", "content": "demo-secret-answer", "api_content": "sidecar"}
            )
            flush(agent, live)
            _mirror_turn_to_memory(agent, live)
            if fail:
                raise RuntimeError("synthetic")
            return {
                "messages": live,
                "final_response": "demo-secret-answer",
                "last_reasoning": "demo-secret-arg",
            }

        return invoke(self.agent, user, self.history)

    def test_protected(self):
        result = self.run_turn("בדיקת פרטיות", "maccabi_demo")
        self.assertEqual(result["messages"], self.history)
        self.assertEqual(result["final_response"], "demo-secret-answer")
        self.assertIsNone(result["last_reasoning"])
        self.assertEqual(self.sink, [])
        self.assertEqual(vars(self.agent), self.saved)

    def test_failure_restores_and_next_normal_turn_persists(self):
        with self.assertRaises(RuntimeError):
            self.run_turn("demo/private", "maccabi_demo", True)
        self.assertEqual(vars(self.agent), self.saved)
        self.assertFalse(self.sink)
        self.assertFalse(privacy.is_private())
        self.run_turn("ordinary", "other")
        self.assertIn("ordinary", self.sink)
        self.assertIn("demo-secret-result", self.sink)
        self.assertIn("demo-secret-answer", str(self.sink))

    def test_late_detection(self):
        for name in ("maccabi_demo", "mcp__maccabi__future"):
            self.sink.clear()
            self.run_turn("unclassified", name)
            self.assertNotIn("demo-secret", str(self.sink))
            self.assertNotIn("sidecar", str(self.sink))
            self.assertEqual(vars(self.agent), self.saved)

    def test_gateway_worker_ledger_and_concurrency(self):
        @privacy._block_if_private
        async def ledger(owner, event, body):
            self.sink.append(body)

        @privacy._gateway
        async def gateway(owner, event):
            await asyncio.sleep(0)
            sensitive = event.text != "public"
            self.assertEqual(privacy.is_private(), sensitive)
            if sensitive:
                result = await asyncio.to_thread(self.run_turn, "demo/private", "maccabi_demo")
                return result["final_response"]
            return "public"

        async def scenario():
            e, public = SimpleNamespace(text="demo/private"), SimpleNamespace(text="public")
            self.assertEqual(
                await asyncio.gather(gateway(None, e), gateway(None, public)),
                ["demo-secret-answer", "public"],
            )
            e.text = ""
            await ledger(None, e, "demo-secret-answer")
            await ledger(None, public, "public")

        asyncio.run(scenario())
        self.assertEqual(self.sink, ["public"])

    def test_uninstall_and_logging(self):
        class Dummy:
            def run(self, user_message):
                logging.getLogger("private_test").warning(user_message)
                return {"messages": []}

        original = Dummy.run
        fake = SimpleNamespace(Dummy=Dummy)
        targets = (
            ("fake", "Dummy", privacy._turn, ("run",)),
            ("logging", "Logger", privacy._private_logging, ("handle",)),
        )
        with (
            patch.object(privacy, "_TARGETS", targets),
            patch.object(
                privacy, "import_module", side_effect={"fake": fake, "logging": logging}.__getitem__
            ),
        ):
            privacy.install(self.health, self.tools)
            privacy.install(self.health, self.tools)
            with self.assertLogs("private_test") as log:
                Dummy().run("demo/private")
                Dummy().run("public")
            self.assertEqual(len(log.output), 1)
            self.assertIn("public", log.output[0])
            privacy.uninstall()
            self.assertIs(Dummy.run, original)

    def test_manifest_mismatch_keeps_original(self):
        class Dummy:
            def run(self, user_message):
                return {"messages": []}

        original = Dummy.run
        targets = (("fake", "Dummy", privacy._turn, ("run", "missing")),)
        with (
            patch.object(privacy, "_TARGETS", targets),
            patch.object(privacy, "import_module", return_value=SimpleNamespace(Dummy=Dummy)),
        ):
            with self.assertRaises(AttributeError):
                privacy.install(self.health, self.tools)
            self.assertIs(Dummy.run, original)


if __name__ == "__main__":
    unittest.main()
