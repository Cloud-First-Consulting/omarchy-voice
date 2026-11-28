"""Which program turns a recording into text.

The dispatcher used to call `voxtype transcribe` and keep the last line.
That stays the default: an absent key, a config that will not parse, and a
value that is not one of the three names below all mean voxtype, so a file
written before this choice existed behaves exactly as it did.

`transcriber` in `~/.config/omarchy/voice-wake.json` (or
`$XDG_CONFIG_HOME/omarchy/voice-wake.json`) may be:

  voxtype        always voxtype
  superwhisper   always superwhisper
  auto           voxtype if that command is on PATH, otherwise superwhisper

A named engine is never replaced by the other one. `auto` is the only
mode that falls back, and it prefers voxtype so a machine that has both
does not change engine.

superwhisper is `superwhisper transcribe FILE` with no `--insert`, then a
wait. On superwhisper-bin 1.3.1 that command returns at once with
`{"ok":true,"session_id":N}` and exit 0. The words are not in that stdout.
`superwhisper read` then prints one JSON object for the latest dictation:
`session_id` (int), `text`, `raw`, `prepared`, `delivery`, `warning`.
`superwhisper status` prints `ready`, `phase` (`idle`, `recording`, …),
its own `session_id`, and `last` set to that same object. A worker that is
still loading answers exit 1 and `{"error":"Not ready: warming"}`.

This waits until `read.session_id` or `last.session_id` is that N, and
until `phase` is `idle` when status reports one, then returns `text`
(or `raw` when `text` is blank). The status envelope's `session_id` is
not the dictation: it can already be N while `last` is still the previous
one. Nested `text` and `id` fields (acoustic vocabulary, silence removal)
are not the dictation either.

`--insert` is what asks this CLI to paste. Without it, a file transcription
comes back `delivery: "none"` and does not paste. `inserted_text` is filled
in even then, so it is not evidence of a paste. `autoPasteEnabled` is the
dictation setting (false copies to the clipboard only). This module does
not change it, and does not pass `--insert`.

The model superwhisper uses is superwhisper's own setting. This module
does not select one and does not pass any other flag. voxtype keeps the
historical reading — the last line, even when that line is empty.
"""

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import wave

ENGINES = ("voxtype", "superwhisper")
DEFAULT = "voxtype"
CHOICES = ENGINES + ("auto",)

# superwhisper-bin 1.3.1: the result follows the acknowledgement by about a
# second. 15s is long enough for a cold model and short of the dispatcher's
# own 90s cap. Warming is a brief retry, then a notification, not a 15s wait.
SUPERWHISPER_TIMEOUT = 15.0
SUPERWHISPER_POLL = 0.15
SUPERWHISPER_WARM_TRIES = 6
SUPERWHISPER_WARM_PAUSE = 0.4
# The engine rejects anything else after accepting the file. The listener and
# push-to-talk already record this shape; a file handed in directly may not.
SUPERWHISPER_RATE = 16000
SUPERWHISPER_MIN_SECONDS = 0.1
EXPLAINED = 3


def config_path():
    """The voice config, honoring XDG_CONFIG_HOME the way the dispatcher does."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(pathlib.Path.home() / ".config")
    return pathlib.Path(base) / "omarchy" / "voice-wake.json"


def read_transcriber(path=None):
    """The raw `transcriber` value, or None when the file cannot say."""
    path = pathlib.Path(path) if path else config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("transcriber")


def normalised(value):
    """One of voxtype, superwhisper, auto. Anything else is voxtype.

    A typo must not silently select the other engine, and a non-string
    (a bool, a list) is a mistake in the file rather than a choice.
    """
    if not isinstance(value, str):
        return DEFAULT
    text = value.strip().lower()
    if text in CHOICES:
        return text
    return DEFAULT


def resolve(value, present):
    """The engine to run. `present` is the names that exist on PATH."""
    choice = normalised(value)
    have = set(present)
    if choice == "auto":
        if "voxtype" in have:
            return "voxtype"
        if "superwhisper" in have:
            return "superwhisper"
        return DEFAULT
    return choice


def missing_engines(value, present):
    """What a dependency check should still complain about.

    A named engine must be that command, even when the other one is
    installed. `auto` is satisfied by either, and only then is quiet.
    """
    choice = normalised(value)
    have = set(present)
    if choice == "auto":
        if have & set(ENGINES):
            return []
        return ["voxtype or superwhisper"]
    if choice in have:
        return []
    return [choice]


class Explained(Exception):
    """A failure the user should hear about, which is not a transcript.

    The JSON acknowledgement, a warming error, and a stale previous result
    are all strings. None of them may be dispatched as the command.
    """

    def __init__(self, title, body):
        self.title = title
        self.body = body
        super().__init__(body)


def argv_for(engine, wav):
    """The exact argv. No shell, and no flag the user did not already set
    inside the engine's own config. superwhisper must not be given
    `--insert`."""
    if engine == "superwhisper":
        return ["superwhisper", "transcribe", wav]
    return ["voxtype", "transcribe", wav]


def _newline_lines(output):
    """Lines the way `tail` sees them: split on LF, a trailing newline
    does not invent an extra line, and CR is not itself a break.

    `str.splitlines` treats CR as a line ending, which would turn a CR
    that voxtype left inside the transcript into two lines. The old
    pipeline deleted CR after taking the last line, so that is the order
    here too.
    """
    text = (output or "").replace("\r\n", "\n")
    if text.endswith("\n"):
        text = text[:-1]
    if text == "":
        return []
    return text.split("\n")


def _clean(line):
    return line.replace("\r", "").strip()


def transcript_text(engine, output):
    """The words to dispatch from a voxtype-style stdout, or "" when there were none.

    superwhisper does not put the transcript on `transcribe`'s stdout, so
    this is the voxtype reading even if `engine` says otherwise: the last
    line, including when that line is empty.
    """
    del engine  # the historical pipeline did not depend on which engine
    lines = _newline_lines(output)
    if not lines:
        return ""
    return _clean(lines[-1])


def _parse_json(output):
    """The last JSON object in stdout, or None. One line is what 1.3.1 prints."""
    for line in reversed(_newline_lines(output)):
        cleaned = line.strip()
        if not cleaned:
            continue
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None
    return None


def _session_of(data):
    """`session_id` on a transcribe acknowledgement.

    An int on 1.3.1. A bare `id` is not this field: status carries several
    of those (acoustic vocabulary, silence removal, playback) and none of
    them is the dictation.
    """
    if not isinstance(data, dict):
        return None
    value = data.get("session_id")
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, str)) and str(value).strip():
        return value
    return None


def _same_session(found, wanted):
    return found is not None and wanted is not None and str(found) == str(wanted)


def _is_status(data):
    """`status` is the envelope. `read` is the dictation itself."""
    return isinstance(data, dict) and (
        "phase" in data or "ready" in data or isinstance(data.get("last"), dict)
    )


def _dictation(data):
    """The dictation object, or None.

    `read` prints it: `session_id`, `text`, `raw`, `prepared`, `delivery`,
    `warning`. `status` puts that same object in `last`. Nested maps inside
    it also have `text` and `id`; those stay nested and are not read here.
    """
    if not isinstance(data, dict):
        return None
    if _is_status(data):
        last = data.get("last")
        return last if isinstance(last, dict) else None
    return data


def _phase(data):
    """`idle` when status says the worker is idle, "" for any other phase,
    None when this payload is not a status envelope."""
    if not isinstance(data, dict) or "phase" not in data:
        return None
    phase = data.get("phase")
    return phase if isinstance(phase, str) else ""


def _words(dictation):
    """`text`, or `raw` when text is blank. Not `prepared` or `inserted_text`."""
    for key in ("text", "raw"):
        value = dictation.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _failure(dictation):
    """An error on this dictation. `warning: null` is the successful sample."""
    error = dictation.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    warning = dictation.get("warning")
    if isinstance(warning, str) and warning.strip() and not _words(dictation):
        return warning.strip()
    return ""


def _error_of(data):
    """The `error` string on a transcribe acknowledgement, if it has one."""
    if not isinstance(data, dict):
        return ""
    value = data.get("error")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def _warming(message):
    text = (message or "").lower()
    return "warming" in text or "not ready" in text


def _decide(data, session):
    """('text', words), ('error', message), or None to keep waiting.

    The dictation's own `session_id` has to be this recording's. On status
    that is `last.session_id`. The envelope's `session_id` can already be
    the new one while `last` is still the previous dictation, and a phase
    other than `idle` means the worker has not finished — `last.text` may
    be a preview, or still the previous session.
    """
    if _phase(data) not in (None, "idle"):
        return None
    dictation = _dictation(data)
    if not isinstance(dictation, dict):
        return None
    if not _same_session(dictation.get("session_id"), session):
        return None
    failure = _failure(dictation)
    if failure:
        return ("error", failure)
    words = _words(dictation)
    if words:
        return ("text", words)
    return None


def _completed(result):
    """`run` may return stdout, or (exit code, stdout) when the code matters."""
    if isinstance(result, tuple) and len(result) >= 2 and isinstance(result[0], int):
        return result[0], result[1] or ""
    if isinstance(result, str):
        return 0, result
    return 0, ""


def _wav_info(path):
    try:
        with wave.open(path, "rb") as handle:
            return (
                handle.getnchannels(),
                handle.getframerate(),
                handle.getsampwidth(),
                handle.getnframes(),
            )
    except (wave.Error, OSError, EOFError):
        return None


def _seconds(info):
    _channels, rate, _width, frames = info
    if not rate:
        return 0.0
    return frames / float(rate)


def ffmpeg_convert(src, dest):
    """Resample to mono 16 kHz s16. False when ffmpeg is missing or refuses."""
    if shutil.which("ffmpeg") is None:
        return False
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-i", src, "-ac", "1", "-ar", str(SUPERWHISPER_RATE),
         "-sample_fmt", "s16", "-f", "wav", dest],
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0


def prepare_audio(path, convert=None):
    """(path to send, None) or (None, a short reason).

    A file that is already mono 16 kHz 16-bit PCM and long enough is sent
    unchanged. Anything else is resampled with ffmpeg. Under a tenth of a
    second is refused before superwhisper, which would accept it and then
    fail once the worker looked.
    """
    info = _wav_info(path)
    if info is not None:
        channels, rate, width, _frames = info
        if _seconds(info) < SUPERWHISPER_MIN_SECONDS:
            return None, "short"
        if channels == 1 and rate == SUPERWHISPER_RATE and width == 2:
            return path, None
    if not os.path.isfile(path):
        return None, "missing"
    convert = convert or ffmpeg_convert
    handle, dest = tempfile.mkstemp(prefix="omarchy-voice-", suffix=".wav")
    os.close(handle)
    os.chmod(dest, 0o600)
    if not convert(path, dest):
        os.unlink(dest)
        return None, "convert"
    converted = _wav_info(dest)
    if converted is None or _seconds(converted) < SUPERWHISPER_MIN_SECONDS:
        os.unlink(dest)
        return None, "short" if converted is not None else "convert"
    if converted[0] != 1 or converted[1] != SUPERWHISPER_RATE or converted[2] != 2:
        os.unlink(dest)
        return None, "convert"
    return dest, None


def _explain_audio(reason):
    if reason == "short":
        raise Explained("Nothing heard", "That recording is under a tenth of a second")
    if reason == "missing":
        raise Explained("Superwhisper", "That recording is not there")
    raise Explained("Superwhisper", "Could not convert that recording to mono 16 kHz")


def _superwhisper(wav, run, sleep, now, timeout):
    """The transcript for the session `transcribe` just opened, or Explained.

    `run(argv)` returns stdout or (exit code, stdout). Every argv is a list.
    """
    def invoke(argv):
        if any(arg == "--insert" or (isinstance(arg, str) and arg.startswith("--insert")) for arg in argv):
            raise Explained("Superwhisper", "Refusing to paste the transcript into the focused window")
        return _completed(run(argv))

    session = None
    for attempt in range(SUPERWHISPER_WARM_TRIES):
        _code, out = invoke(["superwhisper", "transcribe", wav])
        data = _parse_json(out)
        error = _error_of(data)
        if _warming(error):
            if attempt + 1 == SUPERWHISPER_WARM_TRIES:
                raise Explained("Superwhisper not ready", error or "Still warming up")
            sleep(SUPERWHISPER_WARM_PAUSE)
            continue
        if isinstance(data, dict) and data.get("ok") is True:
            session = _session_of(data)
            if session is None:
                raise Explained("Superwhisper", "It accepted the recording without a session id")
            break
        if error:
            raise Explained("Superwhisper", error)
        raise Explained("Superwhisper", "It did not accept the recording")
    if session is None:
        raise Explained("Superwhisper not ready", "Still warming up")

    deadline = now() + timeout
    while True:
        _code, read_out = invoke(["superwhisper", "read"])
        _code, status_out = invoke(["superwhisper", "status"])
        status = _parse_json(status_out)
        phase = _phase(status)
        # A phase other than idle means this session is still running. `read`
        # can already show N with a partial `text`; the finished words are
        # the ones present once status is idle again. No phase at all (status
        # missing) falls through to `read`, which is the dictation itself.
        if phase in (None, "idle"):
            payloads = [status, _parse_json(read_out)] if phase == "idle" else [_parse_json(read_out), status]
            for data in payloads:
                decision = _decide(data, session)
                if decision is None:
                    continue
                kind, value = decision
                if kind == "error":
                    raise Explained("Superwhisper", value)
                return value
        if now() >= deadline:
            raise Explained("Superwhisper timed out", "No transcript for that recording")
        sleep(SUPERWHISPER_POLL)


def transcribe_file(config_value, wav, present, run, *, sleep=None, now=None,
                    timeout=SUPERWHISPER_TIMEOUT, convert=None):
    """The transcript, or Explained when the user has already been told why.

    `run` is called with a list, never a shell string. A path that is empty
    or starts with `-` is refused before that call: it would otherwise be a
    flag (`--insert` among them) rather than a filename. voxtype is still
    one shot and the last line of its stdout. superwhisper waits for the
    session it was given.
    """
    if not isinstance(wav, str) or not wav or wav.startswith("-"):
        raise ValueError("refusing a transcription path that is empty or looks like a flag")
    engine = resolve(config_value, present)
    if engine not in set(present):
        raise FileNotFoundError(engine)
    if engine != "superwhisper":
        _code, out = _completed(run(argv_for(engine, wav)))
        return transcript_text(engine, out)
    prepared, reason = prepare_audio(wav, convert=convert)
    if reason:
        _explain_audio(reason)
    try:
        return _superwhisper(
            prepared,
            run,
            sleep or time.sleep,
            now or time.monotonic,
            timeout,
        )
    finally:
        if prepared != wav:
            try:
                os.unlink(prepared)
            except OSError:
                pass


def _run_engine(argv):
    """(exit code, stdout). stderr is discarded: a status line is not the transcript."""
    proc = subprocess.run(
        argv,
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
    )
    return proc.returncode, proc.stdout or ""


def _notify(title, body):
    """The dispatcher would otherwise say "nothing heard", which is the wrong reason."""
    try:
        subprocess.run(
            ["omarchy-notification-send", "-g", "\U000f0026", title, body, "-t", "6000"],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def _usage():
    print(
        "usage: omarchy_voice_transcribe.py [--config FILE] "
        "(--configured | --missing [present...] | transcribe WAV)",
        file=sys.stderr,
    )
    return 2


def _pop_config(argv):
    """(--config path | None, remaining). None remaining means a bad --config."""
    path = None
    rest = []
    index = 0
    while index < len(argv):
        if argv[index] == "--config":
            if index + 1 >= len(argv):
                return None, None
            path = argv[index + 1]
            index += 2
        else:
            rest.append(argv[index])
            index += 1
    return path, rest


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    path, args = _pop_config(list(argv))
    if args is None:
        return _usage()
    value = read_transcriber(path)
    if args == ["--configured"]:
        print(normalised(value))
        return 0
    if args[:1] == ["--missing"]:
        for item in missing_engines(value, args[1:]):
            print(item)
        return 0
    if len(args) == 2 and args[0] == "transcribe":
        present = [name for name in ENGINES if shutil.which(name)]
        try:
            text = transcribe_file(value, args[1], present, _run_engine)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        except FileNotFoundError as exc:
            print(f"{exc}: command not found", file=sys.stderr)
            return 0
        except Explained as exc:
            print(f"{exc.title}: {exc.body}", file=sys.stderr)
            _notify(exc.title, exc.body)
            return EXPLAINED
        if text:
            sys.stdout.write(text + "\n")
        return 0
    return _usage()


if __name__ == "__main__":
    sys.exit(main())
