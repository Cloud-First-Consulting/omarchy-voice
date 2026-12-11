"""Every agent is asked tool-free, and stays that way.

The flags in lib/omarchy_voice_agent.py were each chosen against the real
CLI's documentation and, where an account was available, confirmed by asking
the agent to run a command and watching it say it could not. These cases keep
a later edit from quietly handing the tools back.
"""

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))
import omarchy_voice_agent as agent  # noqa: E402

# What each adapter must say to its CLI to withhold tools.
REQUIRED = {
    "claude": [("--tools", ""), ("--restricted",), ("--strict-mcp-config",),
               ("--setting-sources", ""), ("--permission-mode", "manual"),
               ("--max-turns", "1")],
    # agy is a sandboxed one-shot print, not fully tool-free; these flags
    # must stay so it can never run interactively or outside the sandbox.
    "agy": [("--print",), ("--sandbox",), ("--disable-slash-commands",),
            ("--output-format", "text")],
}


def has(argv, seq):
    n = len(seq)
    return any(tuple(argv[i:i + n]) == seq for i in range(len(argv) - n + 1))


class ToolFree(unittest.TestCase):
    def test_every_adapter_is_covered_here(self):
        self.assertEqual(set(agent.ADAPTERS), set(REQUIRED))

    def test_required_flags_present(self):
        for name, seqs in REQUIRED.items():
            argv = agent.ADAPTERS[name]["argv"]("hello", None)
            for seq in seqs:
                with self.subTest(agent=name, flag=seq):
                    self.assertTrue(has(argv, seq), f"{name} is missing {seq}: {argv}")

    def test_no_permissive_flag_anywhere(self):
        for name, spec in agent.ADAPTERS.items():
            argv = spec["argv"]("hello", "some-model")
            with self.subTest(agent=name):
                self.assertFalse(set(argv) & agent.PERMISSIVE, f"{name}: {argv}")

    def test_prompt_is_one_argument_never_shell(self):
        prompt = 'say "hi"; $(id) `id` && rm -rf /'
        for name, spec in agent.ADAPTERS.items():
            argv = spec["argv"](prompt, None)
            with self.subTest(agent=name):
                self.assertIn(prompt, argv)
                self.assertNotIn("sh", argv[:2])

    def test_each_adapter_states_its_access(self):
        for name, spec in agent.ADAPTERS.items():
            with self.subTest(agent=name):
                self.assertTrue(spec["access"])
                self.assertIn("verified", spec)

    def test_required_flags_are_declared_and_present(self):
        for name, spec in agent.ADAPTERS.items():
            argv = spec["argv"]("hello", None)
            with self.subTest(agent=name):
                self.assertTrue(spec.get("required_flags"))
                for flag in spec["required_flags"]:
                    self.assertIn(flag, argv)

    def test_read_only_is_not_tool_free(self):
        for name in ("crush", "codex", "cursor-agent", "grok", "copilot", "gemini", "opencode"):
            with self.subTest(agent=name):
                self.assertIn(name, agent.UNSUPPORTED)
                self.assertNotIn(name, agent.ADAPTERS)


    def test_cloud_failure_extracts_json_stdout_and_falls_back_to_ollama(self):
        from unittest import mock
        import subprocess
        fake_proc = subprocess.CompletedProcess(
            args=["claude"], returncode=1,
            stdout='{"is_error": true, "result": "Not logged in"}', stderr=""
        )
        with mock.patch.object(agent, "resolve", return_value=("claude", "")), \
             mock.patch.object(agent, "cloud_cooling_down", return_value=False), \
             mock.patch.object(agent, "supports_required_flags", return_value=True), \
             mock.patch.object(agent, "_memory_block", return_value=""), \
             mock.patch.object(agent.subprocess, "run", return_value=fake_proc):
            with mock.patch.object(agent, "_ask_ollama", return_value="fallback ok"):
                reply, err = agent.ask("hello")
                self.assertEqual(reply, "fallback ok")
                self.assertIsNone(err)
            with mock.patch.object(agent, "_ask_ollama", return_value=None):
                reply, err = agent.ask("hello")
                self.assertIsNone(reply)
                self.assertIn("Not logged in", err)


    def test_resolve_honors_teto_brain_over_unsupported_default(self):
        from unittest import mock
        with mock.patch.dict("os.environ", {"OMARCHY_VOICE_AGENT": ""}), \
             mock.patch.object(agent, "_configured_brain", return_value="agy"), \
             mock.patch.object(agent, "configured", return_value="copilot"), \
             mock.patch.object(agent.shutil, "which", side_effect=lambda b: "/usr/bin/agy" if "agy" in str(b) else None):
            chosen, note = agent.resolve()
            self.assertEqual(chosen, "agy")
            self.assertEqual(note, "")

    def test_memory_block_includes_live_context_and_recent_chat(self):
        import json
        import tempfile
        import time
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            td = pathlib.Path(tmp)
            (td / "live_context.json").write_text(
                json.dumps({"ts": time.time(), "summary": "Time: 22:30 | Project: kasane teto [main]"}),
                encoding="utf-8",
            )
            (td / "chat.jsonl").write_text(
                json.dumps({"role": "user", "text": "hello teto", "at": time.time()}) + "\n"
                + json.dumps({"role": "assistant", "text": "hi there!", "at": time.time()}) + "\n",
                encoding="utf-8",
            )
            with mock.patch.object(agent, "TETO_DATA", td):
                blk = agent._memory_block("what next?")
        self.assertIn("Project: kasane teto [main]", blk)
        self.assertIn("User: hello teto", blk)
        self.assertIn("Teto: hi there!", blk)

    def test_select_agy_model_routes_fast_and_deep(self):
        self.assertEqual(agent.select_agy_model("hi teto!"), "gemini-4-hydrogen-low")
        self.assertEqual(
            agent.select_agy_model("think hard and debug this traceback"),
            "gemini-4-hydrogen-high",
        )


if __name__ == "__main__":
    unittest.main()
