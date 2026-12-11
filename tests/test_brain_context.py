"""What reaches the model: the cloud cooldown, the recent conversation, and recalled snippets."""

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))
import omarchy_voice_agent as agent  # noqa: E402
import teto_rag  # noqa: E402

NOW = 1_800_000_000.0


class _DataDir(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data = pathlib.Path(self._tmp.name)
        patcher = mock.patch.object(agent, "TETO_DATA", self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)


class CloudCooldownTest(_DataDir):
    def test_quota_refusals_start_the_cooldown(self):
        for detail in ("error: Your AI credits balance is too low to continue.",
                       'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429)"}',
                       "You have exceeded your quota"):
            (self.data / "cloud_cooldown").unlink(missing_ok=True)
            self.assertTrue(agent.note_cloud_failure(detail, now=NOW), detail)
            self.assertTrue(agent.cloud_cooling_down(now=NOW + 60))

    def test_other_failures_do_not(self):
        self.assertFalse(agent.note_cloud_failure("network unreachable", now=NOW))
        self.assertFalse(agent.cloud_cooling_down(now=NOW))

    def test_cooldown_expires(self):
        agent.note_cloud_failure("RESOURCE_EXHAUSTED", now=NOW)
        self.assertFalse(agent.cloud_cooling_down(now=NOW + agent.CLOUD_COOLDOWN_S + 1))

    def test_ask_goes_local_without_calling_the_cloud_while_cooling_down(self):
        agent.note_cloud_failure("RESOURCE_EXHAUSTED")
        with mock.patch.object(agent, "_configured_brain", return_value="agy"), \
             mock.patch.object(agent, "_memory_block", return_value=""), \
             mock.patch.object(agent, "_ask_ollama", return_value="Canberra.") as local, \
             mock.patch.object(agent.subprocess, "run") as cloud:
            reply, err = agent.ask("capital of Australia?")
        self.assertEqual((reply, err), ("Canberra.", None))
        cloud.assert_not_called()
        local.assert_called_once()

    def test_a_quota_failure_is_remembered_by_ask(self):
        refused = mock.Mock(returncode=3, stdout="", stderr="Your AI credits balance is too low")
        with mock.patch.object(agent, "_configured_brain", return_value="agy"), \
             mock.patch.object(agent, "_memory_block", return_value=""), \
             mock.patch.object(agent, "resolve", return_value=("agy", "")), \
             mock.patch.object(agent, "supports_required_flags", return_value=True), \
             mock.patch.object(agent, "_ask_ollama", return_value="ok"), \
             mock.patch.object(agent.subprocess, "run", return_value=refused):
            agent.ask("hello")
        self.assertTrue(agent.cloud_cooling_down())


class RecentConversationTest(_DataDir):
    def _chat(self, rows):
        with (self.data / "chat.jsonl").open("w", encoding="utf-8") as fh:
            for role, text, at in rows:
                fh.write(json.dumps({"role": role, "text": text, "at": NOW + at}) + "\n")

    def test_only_messages_and_their_replies_are_kept(self):
        self._chat([
            ("assistant", "Hey Nito, your screen is like a tech show!", 0),
            ("user", "what's the capital of Australia", 10),
            ("user", "what's the capital of Australia", 20),
            ("assistant", "On it! Let me check that for you.", 21),
            ("assistant", "Teto: Teto: It's Canberra.", 30),
            ("assistant", "You've been at it a while. Stretch!", 400),
        ])
        block = agent._recent_chat_block(now=NOW + 500)
        self.assertEqual(
            block,
            "Recent conversation:\nUser: what's the capital of Australia\nTeto: It's Canberra.\n\n",
        )

    def test_only_unprompted_comments_give_no_block(self):
        self._chat([("assistant", "Hey Nito, nice screen!", 0), ("assistant", "Stretch!", 60)])
        self.assertEqual(agent._recent_chat_block(now=NOW + 100), "")

    def test_old_turns_are_dropped(self):
        self._chat([("user", "old question", 0), ("assistant", "old answer", 5)])
        self.assertEqual(agent._recent_chat_block(now=NOW + 5000), "")


class RecallContextTest(unittest.TestCase):
    def test_fragments_and_echoes_are_dropped(self):
        found = [
            "user: what is the capital of Australia",
            "user: what is the capital of Australia? one sentence",
            "2026-12-07: 18.",
            "assistant: The capital of Australia is Canberra.",
        ]
        with mock.patch.object(teto_rag, "recall", return_value=found) as recall:
            kept = teto_rag.recall_context("what is the capital of Australia")
        self.assertEqual(kept, ["assistant: The capital of Australia is Canberra."])
        self.assertEqual(recall.call_args.kwargs["min_sim"], 0.6)


if __name__ == "__main__":
    unittest.main()


class PromptPrefixTest(unittest.TestCase):
    def test_memory_follows_the_static_prompt(self):
        seen = {}

        def fake_ollama(prompt, timeout):
            seen["prompt"] = prompt
            return "ok"

        with mock.patch.object(agent, "_configured_brain", return_value="ollama"), \
             mock.patch.object(agent, "_memory_block", return_value="MEMORY BLOCK\n"), \
             mock.patch.object(agent, "_ask_ollama", fake_ollama):
            reply, err = agent.ask("STATIC INSTRUCTIONS")
        self.assertEqual((reply, err), ("ok", None))
        self.assertTrue(seen["prompt"].startswith("STATIC INSTRUCTIONS"))
        self.assertTrue(seen["prompt"].endswith("MEMORY BLOCK"))

    def test_query_follows_memory_and_stays_last(self):
        seen = {}

        def fake_ollama(prompt, timeout):
            seen["prompt"] = prompt
            return "ok"

        with mock.patch.object(agent, "_configured_brain", return_value="ollama"), \
             mock.patch.object(agent, "_memory_block", return_value="MEMORY BLOCK"), \
             mock.patch.object(agent, "_ask_ollama", fake_ollama):
            agent.ask("STATIC", query="QUESTION")
        self.assertEqual(seen["prompt"], "STATIC\n\nMEMORY BLOCK\n\nQUESTION")

    def test_query_without_memory_is_still_last(self):
        seen = {}

        def fake_ollama(prompt, timeout):
            seen["prompt"] = prompt
            return "ok"

        with mock.patch.object(agent, "_configured_brain", return_value="ollama"), \
             mock.patch.object(agent, "_memory_block", return_value=""), \
             mock.patch.object(agent, "_ask_ollama", fake_ollama):
            agent.ask("STATIC", query="QUESTION")
        self.assertEqual(seen["prompt"], "STATIC\n\nQUESTION")


class ChatLogWriteTest(_DataDir):
    def setUp(self):
        super().setUp()
        import importlib.machinery
        import importlib.util

        repo = pathlib.Path(__file__).resolve().parents[2]
        if str(repo) not in sys.path:
            sys.path.insert(0, str(repo))
        bin_dir = repo / "omarchy-voice" / "bin"
        loader = importlib.machinery.SourceFileLoader("omarchy_voice_plan_test", str(bin_dir / "omarchy-voice-plan"))
        spec = importlib.util.spec_from_loader("omarchy_voice_plan_test", loader)
        self.plan = importlib.util.module_from_spec(spec)
        loader.exec_module(self.plan)

    def test_log_user_uses_the_bridge_writer(self):
        import bridge.transcript as transcript

        with mock.patch.object(transcript, "get_transcript") as get:
            self.plan.log_user("thank you")
        get.return_value.append.assert_called_once_with("user", "thank you")

    def test_a_bridge_failure_does_not_break_the_command(self):
        import bridge.transcript as transcript

        with mock.patch.object(transcript, "get_transcript", side_effect=RuntimeError("db")):
            self.plan.log_user("hello")
