"""Which engine transcribes, and how superwhisper's session is read.

Run: python3 -m unittest discover -s tests

voxtype stays the default, including when the key is absent or unrecognised,
so an existing config does not change engine. superwhisper is opt-in.
`transcribe FILE` returns `{"ok":true,"session_id":N}` and the words arrive
later on `read` / `status`. That JSON is not the command. `--insert` is never
passed: it is the flag that pastes into the focused window.
"""

import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
import wave

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "lib"))
import omarchy_voice_transcribe as transcribe  # noqa: E402

SCRIPT = ROOT / "lib" / "omarchy_voice_transcribe.py"
WAV = "/tmp/omarchy-voice/command.wav"


class Selection(unittest.TestCase):
    def test_absent_empty_and_unknown_stay_on_voxtype(self):
        for value in (None, "", "   ", "whisper.cpp", "super-whisper", 1, True, ["superwhisper"]):
            with self.subTest(value=value):
                self.assertEqual(transcribe.normalised(value), "voxtype")
                self.assertEqual(transcribe.resolve(value, ["superwhisper"]), "voxtype")

    def test_names_are_case_insensitive(self):
        self.assertEqual(transcribe.normalised("  SuperWhisper "), "superwhisper")
        self.assertEqual(transcribe.normalised("AUTO"), "auto")
        self.assertEqual(transcribe.normalised("Voxtype"), "voxtype")

    def test_a_named_engine_is_not_swapped_when_the_other_is_installed(self):
        self.assertEqual(transcribe.resolve("superwhisper", ["voxtype"]), "superwhisper")
        self.assertEqual(transcribe.resolve("voxtype", ["superwhisper"]), "voxtype")

    def test_auto_prefers_voxtype_then_superwhisper(self):
        both = ["voxtype", "superwhisper"]
        self.assertEqual(transcribe.resolve("auto", both), "voxtype")
        self.assertEqual(transcribe.resolve("auto", ["superwhisper"]), "superwhisper")
        self.assertEqual(transcribe.resolve("auto", ["voxtype"]), "voxtype")
        # Neither installed: the historical failure, not a new engine.
        self.assertEqual(transcribe.resolve("auto", []), "voxtype")

    def test_missing_dependency_follows_the_selection(self):
        self.assertEqual(transcribe.missing_engines("voxtype", []), ["voxtype"])
        self.assertEqual(transcribe.missing_engines("voxtype", ["superwhisper"]), ["voxtype"])
        self.assertEqual(transcribe.missing_engines("voxtype", ["voxtype"]), [])
        self.assertEqual(transcribe.missing_engines("superwhisper", ["voxtype"]), ["superwhisper"])
        self.assertEqual(transcribe.missing_engines("superwhisper", ["superwhisper"]), [])
        self.assertEqual(transcribe.missing_engines("auto", ["voxtype"]), [])
        self.assertEqual(transcribe.missing_engines("auto", ["superwhisper"]), [])
        self.assertEqual(transcribe.missing_engines("auto", []), ["voxtype or superwhisper"])
        self.assertEqual(transcribe.missing_engines(None, []), ["voxtype"])
        self.assertEqual(transcribe.missing_engines("nope", ["superwhisper"]), ["voxtype"])


class Argv(unittest.TestCase):
    def test_voxtype_argv_is_the_historical_command(self):
        self.assertEqual(
            transcribe.argv_for("voxtype", WAV),
            ["voxtype", "transcribe", WAV],
        )

    def test_superwhisper_prints_the_transcript_and_does_not_insert(self):
        argv = transcribe.argv_for("superwhisper", WAV)
        self.assertEqual(argv, ["superwhisper", "transcribe", WAV])
        self.assertNotIn("--insert", argv)
        self.assertIsInstance(argv, list)

    def test_a_path_with_spaces_is_one_argument(self):
        path = "/tmp/omarchy voice/command.wav"
        self.assertEqual(
            transcribe.argv_for("superwhisper", path),
            ["superwhisper", "transcribe", path],
        )


class TranscriptText(unittest.TestCase):
    def test_voxtype_keeps_the_last_line_only(self):
        # tail -1, then strip. A trailing blank line is the last line, so the
        # earlier text is dropped — that is what the bash pipeline already did.
        self.assertEqual(transcribe.transcript_text("voxtype", "banner\n  workspace two  \n"), "workspace two")
        self.assertEqual(transcribe.transcript_text("voxtype", "workspace two\n\n"), "")
        self.assertEqual(transcribe.transcript_text("voxtype", ""), "")
        self.assertEqual(transcribe.transcript_text("voxtype", "open\r the browser\r\n"), "open the browser")
        self.assertEqual(transcribe.transcript_text("voxtype", "open  the  browser\n"), "open  the  browser")

    def test_superwhisper_json_is_not_a_voxtype_line(self):
        # transcribe's own stdout is an acknowledgement. The last-line reading
        # would dispatch it, which is the bug the session wait exists to close.
        ack = '{"ok":true,"session_id":5}\n'
        self.assertEqual(transcribe.transcript_text("superwhisper", ack), ack.strip())


def write_wav(path, rate=16000, seconds=0.2, channels=1):
    frames = int(rate * seconds)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x00\x00" * frames * channels)


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def scripted(responses):
    calls = []
    queue = list(responses)

    def run(argv):
        calls.append(list(argv))
        if not queue:
            return 0, "{}\n"
        item = queue.pop(0)
        if isinstance(item, str):
            return 0, item
        return item

    return run, calls


def _json(obj):
    return 0, json.dumps(obj) + "\n"


def _read(session, text, raw=None, **extra):
    """A `read` object in the shape 1.3.1 prints. Nested text is a decoy."""
    body = {
        "session_id": session,
        "text": text,
        "raw": text.lower() if raw is None else raw,
        "prepared": text,
        "delivery": "none",
        "warning": None,
        "inserted_text": "SHOULD NOT BE THE COMMAND",
        "acoustic_vocabulary": {"id": 99, "text": "NOT THE COMMAND"},
    }
    body.update(extra)
    return body


def _status(session, last, phase="idle", envelope_session=None):
    """A `status` envelope. `session_id` here is not the dictation."""
    return {
        "ready": phase == "idle",
        "phase": phase,
        "session_id": session if envelope_session is None else envelope_session,
        "last": last,
    }


def session_exchange(text="Volume down.", session=5, stale="lock the screen", delay=True):
    """An async accept, optionally one stale poll, then this session's words.

    The stale status already carries the new session id on the envelope.
    `last` is still the previous dictation. That is the trap.
    """
    old = _read(session - 1, stale, raw=stale)
    steps = [_json({"ok": True, "session_id": session})]
    if delay:
        steps.extend([
            _json(old),
            _json(_status(session - 1, old, envelope_session=session)),
        ])
    steps.append(_json(_read(session, text)))
    return steps


class Run(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wav = str(pathlib.Path(self.tmp.name) / "command.wav")
        write_wav(self.wav)
        self.clock = Clock()

    def tearDown(self):
        self.tmp.cleanup()

    def _file(self, *args, **kwargs):
        kwargs.setdefault("sleep", self.clock.sleep)
        kwargs.setdefault("now", self.clock.now)
        return transcribe.transcribe_file(*args, **kwargs)

    def test_named_engine_waits_for_its_session(self):
        run, calls = scripted(session_exchange())
        text = self._file("superwhisper", self.wav, ["voxtype", "superwhisper"], run)
        self.assertEqual(text, "Volume down.")
        submitted = next(argv for argv in calls if argv[1] == "transcribe")
        self.assertEqual(submitted, ["superwhisper", "transcribe", self.wav])
        self.assertNotIn("--insert", [arg for argv in calls for arg in argv])
        self.assertIn(["superwhisper", "read"], calls)
        self.assertIn(["superwhisper", "status"], calls)

    def test_auto_with_only_superwhisper_runs_superwhisper(self):
        run, calls = scripted(session_exchange("open the browser"))
        text = self._file("auto", self.wav, ["superwhisper"], run)
        self.assertTrue(all(argv[0] == "superwhisper" for argv in calls))
        self.assertNotIn("--insert", [arg for argv in calls for arg in argv])
        self.assertEqual(text, "open the browser")

    def test_auto_with_both_stays_on_voxtype(self):
        def run(argv):
            self.assertEqual(argv[0], "voxtype")
            return "open the browser\n"

        self.assertEqual(
            transcribe.transcribe_file("auto", WAV, ["voxtype", "superwhisper"], run),
            "open the browser",
        )

    def test_default_config_runs_voxtype(self):
        def run(argv):
            self.assertEqual(argv, ["voxtype", "transcribe", WAV])
            return "workspace two\n"

        self.assertEqual(transcribe.transcribe_file(None, WAV, ["voxtype", "superwhisper"], run), "workspace two")

    def test_missing_engine_is_not_executed(self):
        def run(argv):
            raise AssertionError(f"ran {argv}")

        with self.assertRaises(FileNotFoundError):
            transcribe.transcribe_file("superwhisper", WAV, ["voxtype"], run)

    def test_a_flag_shaped_path_is_refused(self):
        def run(argv):
            raise AssertionError(f"ran {argv}")

        for path in ("--insert", "-i", ""):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    transcribe.transcribe_file("superwhisper", path, ["superwhisper"], run)

    def test_engine_stdout_is_kept_when_it_exits_non_zero(self):
        # The old pipeline did not look at voxtype's status, only at its last line.
        def run(argv):
            return "still heard\n"

        self.assertEqual(
            transcribe.transcribe_file("voxtype", WAV, ["voxtype"], run),
            "still heard",
        )


class Superwhisper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.wav = self.root / "command.wav"
        write_wav(self.wav)
        self.clock = Clock()

    def tearDown(self):
        self.tmp.cleanup()

    def _file(self, run, wav=None, **kwargs):
        kwargs.setdefault("sleep", self.clock.sleep)
        kwargs.setdefault("now", self.clock.now)
        return transcribe.transcribe_file(
            "superwhisper", str(wav or self.wav), ["superwhisper"], run, **kwargs)

    def test_acknowledgement_json_is_not_the_command(self):
        run, _calls = scripted(session_exchange("Volume down.", session=5))
        self.assertEqual(self._file(run), "Volume down.")

    def test_same_words_as_the_previous_session_still_count(self):
        # The stale `last` says "Volume down." and so does this session.
        # Matching the id is what keeps the new one, and what rejects the old.
        run, _calls = scripted(session_exchange("Volume down.", session=5, stale="Volume down."))
        self.assertEqual(self._file(run), "Volume down.")

    def test_a_different_sessions_text_is_not_taken(self):
        steps = [
            _json({"ok": True, "session_id": 5}),
            _json(_read(9, "open the browser")),
            _json(_status(9, _read(9, "open the browser"), envelope_session=5)),
            _json(_read(5, "Volume down.")),
        ]
        run, _calls = scripted(steps)
        self.assertEqual(self._file(run), "Volume down.")

    def test_status_last_text_and_session_id(self):
        # `read` has not caught up. `status.last` has, and it is the same
        # object `read` prints. The envelope session id is not what matches.
        last = _read(5, "Volume down.", raw="volume down")
        steps = [
            _json({"ok": True, "session_id": 5}),
            _json(_read(4, "lock the screen")),
            _json(_status(4, _read(4, "lock the screen"), envelope_session=5)),
            _json({}),
            _json(_status(5, last)),
        ]
        run, _calls = scripted(steps)
        self.assertEqual(self._file(run), "Volume down.")

    def test_raw_is_used_when_text_is_empty(self):
        steps = [
            _json({"ok": True, "session_id": 5}),
            _json(_read(5, "  ", raw="volume down")),
        ]
        run, _calls = scripted(steps)
        self.assertEqual(self._file(run), "volume down")

    def test_a_busy_phase_is_not_a_finished_dictation(self):
        # session_id already matches, and `text` is a partial. phase is not
        # idle, so this is not the command. The idle status is.
        partial = _read(5, "Vol", raw="vol")
        steps = [
            _json({"ok": True, "session_id": 5}),
            _json(partial),
            _json(_status(5, partial, phase="recording")),
            _json(_read(5, "Volume down.", raw="volume down")),
            _json(_status(5, _read(5, "Volume down.", raw="volume down"))),
        ]
        run, _calls = scripted(steps)
        self.assertEqual(self._file(run), "Volume down.")

    def test_nested_text_and_inserted_text_are_not_the_command(self):
        # The real read object carries the transcript in several places.
        # `text` is the one. `inserted_text` is set even when delivery is none.
        run, _calls = scripted(session_exchange("Volume down.", delay=False))
        self.assertEqual(self._file(run), "Volume down.")

    def test_warming_is_retried_then_explained(self):
        steps = [(1, '{"error":"Not ready: warming"}\n')] * transcribe.SUPERWHISPER_WARM_TRIES
        run, calls = scripted(steps)
        with self.assertRaises(transcribe.Explained) as caught:
            self._file(run)
        self.assertEqual(caught.exception.title, "Superwhisper not ready")
        self.assertIn("warming", caught.exception.body.lower())
        submitted = [argv for argv in calls if len(argv) > 1 and argv[1] == "transcribe"]
        self.assertEqual(len(submitted), transcribe.SUPERWHISPER_WARM_TRIES)

    def test_warming_then_a_session(self):
        steps = [
            (1, '{"error":"Not ready: warming"}\n'),
            _json({"ok": True, "session_id": 8}),
            _json(_read(8, "Volume down.")),
        ]
        run, calls = scripted(steps)
        self.assertEqual(self._file(run), "Volume down.")
        submitted = [argv for argv in calls if len(argv) > 1 and argv[1] == "transcribe"]
        self.assertEqual(len(submitted), 2)

    def test_timeout_does_not_return_the_stale_text(self):
        stale = _read(4, "lock the screen", raw="lock the screen")
        steps = [
            _json({"ok": True, "session_id": 5}),
            _json(stale),
            _json(_status(4, stale, envelope_session=5)),
        ]
        run, _calls = scripted(steps)
        with self.assertRaises(transcribe.Explained) as caught:
            self._file(run, timeout=0.3)
        self.assertEqual(caught.exception.title, "Superwhisper timed out")
        self.assertNotIn("lock the screen", caught.exception.body)
        self.assertLess(self.clock.t, transcribe.SUPERWHISPER_TIMEOUT)

    def test_real_131_read_and_status_samples(self):
        # The package's own output, not a reduced stand-in. `last` is the
        # same object `read` prints, including nested text that is not it.
        read = json.loads((HERE / "fixtures" / "superwhisper-read.json").read_text())
        status = json.loads((HERE / "fixtures" / "superwhisper-status.json").read_text())
        self.assertEqual(read["delivery"], "none")
        self.assertIsNone(read["warning"])
        self.assertEqual(status["phase"], "idle")
        self.assertEqual(status["last"]["text"], read["text"])
        steps = [
            _json({"ok": True, "session_id": read["session_id"]}),
            _json(read),
            _json(status),
        ]
        run, _calls = scripted(steps)
        self.assertEqual(self._file(run), "Volume down.")

    def test_real_sample_is_stale_for_a_later_session(self):
        read = json.loads((HERE / "fixtures" / "superwhisper-read.json").read_text())
        status = json.loads((HERE / "fixtures" / "superwhisper-status.json").read_text())
        status["session_id"] = read["session_id"] + 1  # envelope moved on; last has not
        steps = [
            _json({"ok": True, "session_id": read["session_id"] + 1}),
            _json(read),
            _json(status),
        ]
        run, _calls = scripted(steps)
        with self.assertRaises(transcribe.Explained) as caught:
            self._file(run, timeout=0.3)
        self.assertEqual(caught.exception.title, "Superwhisper timed out")
        self.assertNotIn("Volume", caught.exception.body)

    def test_audio_error_for_this_session_is_not_dispatched(self):
        steps = [
            _json({"ok": True, "session_id": 5}),
            _json(_read(
                5, "",
                raw="",
                error="audio must be mono 16kHz, at least 0.1 seconds",
            )),
        ]
        run, _calls = scripted(steps)
        with self.assertRaises(transcribe.Explained) as caught:
            self._file(run)
        self.assertIn("16kHz", caught.exception.body)
        self.assertNotIn("session_id", caught.exception.body)

    def test_a_recording_under_a_tenth_of_a_second_is_not_sent(self):
        short = self.root / "short.wav"
        write_wav(short, seconds=0.05)

        def run(argv):
            raise AssertionError(argv)

        with self.assertRaises(transcribe.Explained) as caught:
            self._file(run, wav=short)
        self.assertIn("tenth", caught.exception.body)

    def test_other_rates_are_resampled_before_transcribe(self):
        wide = self.root / "wide.wav"
        write_wav(wide, rate=48000, seconds=0.2, channels=2)
        converted = []

        def convert(src, dest):
            self.assertEqual(src, str(wide))
            write_wav(dest, rate=16000, seconds=0.2)
            converted.append(dest)
            return True

        run, calls = scripted(session_exchange(delay=False))
        text = self._file(run, wav=wide, convert=convert)
        self.assertEqual(text, "Volume down.")
        self.assertEqual(len(converted), 1)
        submitted = next(argv for argv in calls if argv[1] == "transcribe")
        self.assertEqual(submitted[2], converted[0])
        self.assertNotEqual(submitted[2], str(wide))
        self.assertFalse(pathlib.Path(converted[0]).exists())


def _scripted_superwhisper(directory, record):
    """A superwhisper that acknowledges, then answers on a later `read`.

    The read and status that follow `transcribe` are still the previous
    session. The transcript for session 5 is the read after that, which is
    how 1.3.1 behaves: the acknowledgement is not the words.
    """
    counter = directory / "calls"
    path = directory / "superwhisper"
    path.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        f"log = pathlib.Path({str(record)!r})\n"
        "log.write_text((log.read_text() if log.exists() else '') + '\\n'.join(sys.argv) + '\\n')\n"
        f"counter = pathlib.Path({str(counter)!r})\n"
        "n = int(counter.read_text()) + 1 if counter.exists() else 1\n"
        "counter.write_text(str(n))\n"
        "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "if '--insert' in sys.argv:\n"
        "    sys.stdout.write('pasted\\n')\n"
        "    raise SystemExit(0)\n"
        "if cmd == 'transcribe':\n"
        "    sys.stdout.write('{\"ok\":true,\"session_id\":5}\\n')\n"
        "elif cmd == 'read' and n >= 4:\n"
        "    sys.stdout.write('{\"session_id\":5,\"text\":\"Volume down.\"}\\n')\n"
        "elif cmd == 'read':\n"
        "    sys.stdout.write('{\"session_id\":4,\"text\":\"lock the screen\"}\\n')\n"
        "else:\n"
        "    sys.stdout.write('{\"last\":{\"text\":\"lock the screen\",\"raw\":\"lock the screen\"}}\\n')\n"
        "raise SystemExit(0)\n"
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _fake_engine(directory, name, stdout, record, stderr="", code=0):
    """A stand-in binary. It records the argv it was given, then prints.

    The interpreter is an absolute path so the test can put only this
    directory on PATH and not inherit a real voxtype or superwhisper.
    """
    path = directory / name
    path.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        f"pathlib.Path({str(record)!r}).write_text('\\n'.join(sys.argv))\n"
        f"sys.stdout.write({stdout!r})\n"
        f"sys.stderr.write({stderr!r})\n"
        f"raise SystemExit({code})\n"
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


class CommandLine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.recorded = self.root / "argv.txt"
        self.config = self.root / "voice-wake.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args, config):
        self.config.write_text(config)
        env = dict(os.environ, PATH=str(self.bin))
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--config", str(self.config), *args],
            env=env, capture_output=True, text=True,
        )

    def test_superwhisper_waits_for_the_session_and_does_not_insert(self):
        speech = self.root / "speech.wav"
        write_wav(speech)
        _scripted_superwhisper(self.bin, self.recorded)
        _fake_engine(self.bin, "voxtype", stdout="FROM VOXTYPE\n", record=self.recorded)
        out = self._run("transcribe", str(speech), config='{"transcriber": "superwhisper"}\n')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout, "Volume down.\n")
        self.assertNotIn("session_id", out.stdout)
        self.assertNotIn("FROM VOXTYPE", out.stdout)
        self.assertNotIn("lock the screen", out.stdout)
        recorded = self.recorded.read_text()
        self.assertIn("transcribe", recorded)
        self.assertNotIn("--insert", recorded)
        self.assertIn("read", recorded)
        self.assertIn("status", recorded)

    def test_default_config_invokes_voxtype_unchanged(self):
        _fake_engine(self.bin, "voxtype", stdout="banner\n  workspace two  \n", record=self.recorded)
        _fake_engine(self.bin, "superwhisper", stdout="FROM SUPERWHISPER\n", record=self.recorded)
        out = self._run("transcribe", str(self.root / "speech.wav"), config="{}\n")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout, "workspace two\n")
        argv = self.recorded.read_text().splitlines()
        self.assertEqual(argv[1:], ["transcribe", str(self.root / "speech.wav")])

    def test_voxtype_trailing_blank_line_stays_empty(self):
        _fake_engine(self.bin, "voxtype", stdout="workspace two\n\n", record=self.recorded)
        out = self._run("transcribe", WAV, config='{"transcriber": "voxtype"}\n')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout, "")

    def test_auto_uses_superwhisper_only_when_voxtype_is_absent(self):
        speech = self.root / "speech.wav"
        write_wav(speech)
        _scripted_superwhisper(self.bin, self.recorded)
        out = self._run("transcribe", str(speech), config='{"transcriber": "auto"}\n')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout, "Volume down.\n")
        self.assertNotIn("--insert", self.recorded.read_text())

    def test_configured_and_missing_follow_the_file(self):
        out = self._run("--configured", config='{"transcriber": "Superwhisper"}\n')
        self.assertEqual(out.stdout, "superwhisper\n")
        missing = self._run("--missing", "voxtype", config='{"transcriber": "auto"}\n')
        self.assertEqual(missing.stdout, "")
        neither = self._run("--missing", config='{"transcriber": "auto"}\n')
        self.assertEqual(neither.stdout, "voxtype or superwhisper\n")
        absent = subprocess.run(
            [sys.executable, str(SCRIPT), "--config", str(self.root / "missing.json"), "--configured"],
            capture_output=True, text=True,
        )
        self.assertEqual(absent.stdout, "voxtype\n")
        broken = self._run("--configured", config="{")
        self.assertEqual(broken.returncode, 0, broken.stderr)
        self.assertEqual(broken.stdout, "voxtype\n")

    def test_flag_shaped_path_does_not_run_the_engine(self):
        _fake_engine(self.bin, "superwhisper", stdout="should not run\n", record=self.recorded)
        out = self._run("transcribe", "--insert", config='{"transcriber": "superwhisper"}\n')
        self.assertNotEqual(out.returncode, 0)
        self.assertFalse(self.recorded.exists())
        self.assertNotIn("--insert", out.stdout)


class Wiring(unittest.TestCase):
    def test_dispatcher_asks_the_module_instead_of_voxtype_directly(self):
        text = (ROOT / "bin" / "omarchy-voice-command").read_text()
        self.assertIn("omarchy_voice_transcribe.py", text)
        self.assertNotIn("voxtype transcribe", text)
        # Exit 3 is "already explained" (warming, timeout, bad audio). An empty
        # stdout on that path must not also be announced as silence.
        self.assertIn("rc -eq 3", text)

    def test_dependency_checks_ask_which_engine_is_selected(self):
        for rel in ("bin/omarchy-voice-wake-check", "install.sh"):
            text = (ROOT / rel).read_text()
            with self.subTest(rel=rel):
                self.assertIn("omarchy_voice_transcribe.py", text)
                self.assertIn("--missing", text)


if __name__ == "__main__":
    unittest.main()
