"""Ask the machine's chosen coding agent exactly one question, with no tools.

Both the planner and the Omarchy manual want the same narrow thing: one prompt
in, one reply out, no session, no terminal - and no hands. The prompt the
agent is given contains text that came from somewhere untrusted: the titles
of open windows (a web page sets its own), the elements on a page, lines out
of the journal. A model can be talked into things by text it is shown, and a
coding agent with its tools available would then be talked into *doing* them
- reading a file, running a command, fetching a URL - inside the agent, before
anything here gets to vet the reply. So every agent below is invoked in a
form that withholds its tools, and the reply is the only thing it can produce.

Each agent spells that differently, and the flag that launches an agent to
work interactively is rarely the flag that answers one question and exits.
Both live in the table below:

  argv      how to ask one question, tool-free, and have the process exit
  envelope  whether the reply arrives as text, or wrapped in JSON
  access    what the flags leave the agent able to do, in one phrase
  verified  whether that was confirmed by asking it to use a tool and
            watching it fail, on a logged-in install of that CLI

"Read-only" is not enough. A sandbox that still lets the agent read files
lets injected text pull a private file into the model's context, and the
model's reply is spoken aloud and written to a cache. So an agent is in the
table only when its CLI has a documented way to leave it with *no* tools,
reads included. codex's read-only sandbox, cursor-agent's plan mode and
grok's plan mode all keep file reads; grok's --tools "" is not documented
as "none"; crush has no such flag at all; copilot, with every tool it
lists excluded and url access denied, still fetched a web page when asked
to; gemini's deny-all policy rule, though documented to match every tool,
could not be checked on this machine; and opencode honours a catch-all deny
at the wire, but merges per-agent permission rules from the user's own
config over it, so a rule they already have can hand a tool back. None of
those is an engine here. claude is the one whose invocation ignores every
settings file and names its tool set outright.
An agent joins the table when its tool-free form has been checked, by
asking it to use a tool, or better, by reading the request it sends.
They still work for "ask the agent to ..." - a deliberate handoff through
`omarchy agent prompt`, started only on a sentence the user spoke - and
`claude` answers instead when it is installed, with a note saying so.

Every agent also runs from an empty runtime directory rather than $HOME, so
none of them picks up a CLAUDE.md, AGENTS.md or project config that happens
to be lying around.

Only the envelope is unwrapped here. Finding the JSON object the caller asked
the model for is the caller's job, because it already has to do that anyway:
agents add banners, and models add prose around JSON no matter how firmly they
are told not to.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import time

from omarchy_voice_rundir import private_dir, run_dir

HERE = pathlib.Path(__file__).resolve().parent

def _agy_bin():
    return shutil.which("agy") or str(
        pathlib.Path.home() / ".local/share/mise/installs/antigravity-cli/latest/agy"
    )


_DEEP_REASONING_RE = re.compile(
    r"\b(think\s+hard|deeply|debug|traceback|stack\s*trace|refactor|architecture|explain\s+in\s+detail|analyze|compare|design)\b",
    re.I,
) if "re" in globals() else None


def select_agy_model(prompt):
    import re
    fast = os.environ.get("TETO_AGY_MODEL", "gemini-4-hydrogen-low")
    deep = os.environ.get("TETO_AGY_DEEP_MODEL", "gemini-4-hydrogen-high")
    text = str(prompt or "").strip()
    if len(text) > 1600:
        return deep
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    tail = lines[-1] if lines else text
    if re.search(r"\b(think\s+hard|deeply|debug|traceback|stack\s*trace|refactor|architecture|explain\s+in\s+detail|analyze|compare|design)\b", tail, re.I):
        return deep
    return fast


ADAPTERS = {
    # --tools "" removes every built-in tool; --restricted removes the ones
    # that run code or fetch and ignores the user's settings files as well;
    # --strict-mcp-config with no --mcp-config removes every MCP server;
    # --setting-sources "" ignores the settings files that could add any of
    # it back; --permission-mode manual refuses anything that would still
    # ask. Asked to run `id` with Bash and to read a file with Read, it
    # answered "NO TOOLS" to both.
    "claude": {
        "argv": lambda p, m: ["claude", "-p", p, "--output-format", "json",
                              "--max-turns", "1", "--restricted", "--tools", "",
                              "--strict-mcp-config", "--setting-sources", "",
                              "--permission-mode", "manual",
                              "--no-session-persistence",
                              "--disable-slash-commands"]
                             + (["--model", m] if m else []),
        # The flags the invocation depends on. If the installed CLI does not
        # list every one of them, it is not asked at all - never asked in a
        # looser form.
        "required_flags": ("--restricted", "--tools", "--strict-mcp-config",
                           "--setting-sources", "--permission-mode"),
        "envelope": "json",
        "access": "no tools",
        "verified": True,
    },
    "agy": {
        "argv": lambda p, m: [
            _agy_bin(),
            "--print", p,
            "--model", m or select_agy_model(p),
            "--disable-slash-commands",
            "--output-format", "text",
            "--sandbox",
        ],
        "required_flags": ("--print", "--disable-slash-commands", "--output-format"),
        "envelope": "text",
        "access": "sandboxed print",
        "verified": True,
    },
}

# Agents Omarchy can launch but which cannot answer here, and why.
UNSUPPORTED = {
    "pi": "has no one-shot mode",
    "omp": "has no one-shot mode",
    "openclaw": "has no one-shot mode",
    "hermes": "has no one-shot mode",
    "muse": "has no one-shot mode",
    "crush": "has no way to be asked without its tools",
    "opencode": "merges per-agent tool permissions from the user's own config over any catch-all rule",
    "gemini": "has a deny-all policy file, but it could not be checked here",
    "copilot": "still reaches the network with every tool excluded and url denied",
    "codex": "keeps file reads and a shell even in its read-only sandbox",
    "cursor-agent": "keeps file reads in plan mode, and has no tool-free mode",
    "grok": "keeps file reads in plan mode, and --tools \"\" is not documented as none",
}

# Flags that would hand an agent its tools back. Nothing in ADAPTERS may
# contain one; tests/test_agent.py checks.
PERMISSIVE = {
    "--allow-all", "--allow-all-tools", "--allow-all-paths", "--allow-all-urls",
    "--yolo", "--full-auto", "--force", "--always-approve", "--auto",
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox", "--approve-for-me",
    "--approve-mcps", "--autopilot", "bypassPermissions", "danger-full-access",
}


def workdir():
    """An empty directory of our own for the agent to run in, inside the
    private runtime directory (see omarchy_voice_rundir)."""
    return private_dir(run_dir() / "agent")


def configured():
    """The agent Omarchy is set to use, or "" when the user has not picked one."""
    try:
        out = subprocess.run(["omarchy-default-agent"], capture_output=True,
                             text=True, timeout=10)
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _configured_brain():
    try:
        return (TETO_CONF / "brain").read_text().strip()
    except OSError:
        return ""


def resolve():
    """Which agent will answer, and why it is not the configured one if it is not.

    Returns (agent, note). `agent` is None when nothing here can answer, in
    which case `note` is what to tell the user.
    """
    override = os.environ.get("OMARCHY_VOICE_AGENT", "").strip()
    brain = _configured_brain()
    chosen = override or (brain if brain in ADAPTERS else "") or configured()

    if chosen and chosen in ADAPTERS:
        bin_path = ADAPTERS[chosen]["argv"]("", None)[0]
        if shutil.which(bin_path) or pathlib.Path(bin_path).is_file():
            return chosen, ""

    # Fall back rather than fail: an agent that cannot answer one question can
    # still be the user's agent for everything else, and the manual working is
    # worth more than being pedantic about which model wrote the sentence.
    for fallback in ("claude", "agy"):
        bin_path = ADAPTERS[fallback]["argv"]("", None)[0]
        if shutil.which(bin_path) or pathlib.Path(bin_path).is_file():
            if not chosen:
                return fallback, ""
            if chosen in UNSUPPORTED:
                return fallback, f"{chosen} {UNSUPPORTED[chosen]}; answered with {fallback}"
            if chosen not in ADAPTERS:
                return fallback, f"{chosen} is not known here; answered with {fallback}"
            return fallback, f"{chosen} is not installed; answered with {fallback}"

    if chosen in UNSUPPORTED:
        return None, f"{chosen} {UNSUPPORTED[chosen]}, and claude is not installed"
    if chosen and chosen not in ADAPTERS:
        return None, f"{chosen} is not one of the agents this can ask"
    if not chosen:
        return None, "no coding agent is set: omarchy default agent <name>"
    return None, f"{chosen} is not installed"


_flags_ok = {}


def supports_required_flags(agent):
    """True if the installed CLI's own --help lists every flag the tool-free
    invocation relies on. Checked once per process."""
    if agent not in _flags_ok:
        needed = ADAPTERS[agent].get("required_flags", ())
        bin_path = ADAPTERS[agent]["argv"]("", None)[0]
        try:
            out = subprocess.run([bin_path, "--help"], capture_output=True, text=True,
                                 timeout=20, stdin=subprocess.DEVNULL)
            text = (out.stdout or "") + (out.stderr or "")
        except (OSError, subprocess.TimeoutExpired):
            text = ""
        _flags_ok[agent] = all(flag in text for flag in needed)
    return _flags_ok[agent]


TETO_DATA = pathlib.Path.home() / ".local/share/teto"
TETO_CONF = pathlib.Path.home() / ".config/teto"

# When the cloud agent says it is out of credits or quota, every later question
# would wait for the same refusal. Remember it for a while and go local instead.
CLOUD_COOLDOWN_S = 1800
_QUOTA_RE = re.compile(r"RESOURCE_EXHAUSTED|credits? balance is too low|\b429\b|quota", re.I)


def _cooldown_file():
    return TETO_DATA / "cloud_cooldown"


def cloud_cooling_down(now=None):
    try:
        until = float(_cooldown_file().read_text().strip())
    except (OSError, ValueError):
        return False
    return (time.time() if now is None else now) < until


def note_cloud_failure(detail, now=None):
    """Start the cooldown when the failure is a quota or credits refusal. Returns True if it did."""
    if not _QUOTA_RE.search(str(detail or "")):
        return False
    try:
        _cooldown_file().parent.mkdir(parents=True, exist_ok=True)
        _cooldown_file().write_text(str((time.time() if now is None else now) + CLOUD_COOLDOWN_S))
    except OSError:
        return False
    return True


def _live_context_line(max_age_s=120):
    try:
        import time
        p = TETO_DATA / "live_context.json"
        if not p.is_file():
            return ""
        data = json.loads(p.read_text())
        if not isinstance(data, dict):
            return ""
        if time.time() - float(data.get("ts") or 0) > max_age_s:
            return ""
        return str(data.get("summary") or "").strip()
    except Exception:
        return ""


_TETO_PREFIX_RE = re.compile(r"^(?:Teto:\s*)+", re.I)
REPLY_WINDOW_S = 120


def _recent_chat_block(max_turns=8, max_age_s=2700, now=None):
    """The user's recent messages, each with Teto's reply to it.

    Her unprompted screen and webcam comments are left out: they crowd out the
    actual conversation and teach the model to narrate. A reply is the last line
    she said within two minutes of the message, so an "On it!" filler gives way
    to the real answer, and a message logged twice is counted once.
    """
    try:
        p = TETO_DATA / "chat.jsonl"
        if not p.is_file():
            return ""
        cutoff = (time.time() if now is None else now) - max_age_s
        pairs = []
        for raw_ln in p.read_text(encoding="utf-8", errors="ignore").splitlines()[-120:]:
            raw_ln = raw_ln.strip()
            if not raw_ln:
                continue
            try:
                obj = json.loads(raw_ln)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            at = float(obj.get("at") or 0)
            if at < cutoff:
                continue
            txt = _TETO_PREFIX_RE.sub("", " ".join(str(obj.get("text") or "").split())).strip()[:180]
            if not txt:
                continue
            if obj.get("role") == "user":
                if pairs and pairs[-1][0] == txt and not pairs[-1][1]:
                    continue
                pairs.append([txt, "", at])
            elif pairs and at - pairs[-1][2] <= REPLY_WINDOW_S:
                pairs[-1][1] = txt
        lines = []
        for user_txt, reply, _at in pairs[-max(1, max_turns // 2):]:
            lines.append(f"User: {user_txt}")
            if reply:
                lines.append(f"Teto: {reply}")
        if not lines:
            return ""
        return "Recent conversation:\n" + "\n".join(lines) + "\n\n"
    except Exception:
        return ""


def _memory_block(query=""):
    """What Teto remembers about the user + semantic RAG recall + live context + recent turns."""
    bits = []
    live_line = _live_context_line()
    if live_line:
        bits.append(f"Live desktop state: {live_line}.")
    try:
        mood = (TETO_DATA / "mood").read_text().strip()
        if mood:
            bits.append(f"Teto's own mood is {mood}. Let it only shade her tone; never mention the mood or these notes in a reply.")
    except Exception:
        pass
    try:
        mem = json.loads((TETO_DATA / "memory.json").read_text())
    except Exception:
        mem = {}
    if mem.get("name"):
        bits.append(f"The user's name is {mem['name']}.")
    core_facts = [str(f) for f in (mem.get("facts") or [])[-6:]]
    bits.extend(core_facts)
    try:
        eps = json.loads((TETO_DATA / "episodes.json").read_text())
        if isinstance(eps, list) and eps:
            ep_texts = [
                f"({e.get('date') or 'earlier'}) {str(e.get('summary') or '').strip()}"
                for e in eps[-2:]
                if isinstance(e, dict) and e.get("summary")
            ]
            if ep_texts:
                bits.append("Past episodes (may be out of date): " + " | ".join(ep_texts) + ".")
    except Exception:
        pass
    try:
        goals = json.loads((TETO_DATA / "goals.json").read_text())
        if isinstance(goals, list) and goals:
            open_g = [str(g.get("text") or "").strip() for g in goals if isinstance(g, dict) and g.get("status", "open") == "open"][-3:]
            if open_g:
                bits.append("User's active goals: " + "; ".join(open_g) + ".")
    except Exception:
        pass
    if query:
        try:
            import teto_rag
            q_line = [ln.strip() for ln in str(query).splitlines() if ln.strip()][-1]
            recalled = [r for r in teto_rag.recall_context(q_line, top_k=4) if r not in core_facts]
            if recalled:
                bits.append("Relevant recalled memories: " + " | ".join(recalled) + ".")
        except Exception:
            pass
    try:
        st = json.loads((TETO_CONF / "style.json").read_text())
        if isinstance(st, dict):
            s_bits = []
            if st.get("verbosity") == "concise":
                s_bits.append("keep replies extra short (1 sentence)")
            elif st.get("verbosity") == "detailed":
                s_bits.append("give thorough explanations")
            if st.get("tone") in ("casual", "calm"):
                s_bits.append(f"use a {st['tone']} tone")
            if st.get("italian_mix") == "light":
                s_bits.append("sprinkle in a light Italian phrase naturally")
            if s_bits:
                bits.append("Style preferences: " + ", ".join(s_bits) + ".")
    except Exception:
        pass
    try:
        lang_cfg = json.loads((TETO_CONF / "language_mode.json").read_text())
        if isinstance(lang_cfg, dict) and lang_cfg.get("enabled"):
            t_lang = str(lang_cfg.get("target_lang") or "italian").capitalize()
            n_lang = str(lang_cfg.get("native_lang") or "english").capitalize()
            level = str(lang_cfg.get("level") or "beginner")
            bits.append(
                f"Bilingual practice mode is active: reply in {t_lang} ({level} level), "
                f"and put the {n_lang} translation on the second line in parentheses like (translation)."
            )
    except Exception:
        pass
    header = ("Context and memory (use naturally, only when relevant): " + " ".join(bits) + "\n\n") if bits else ""
    return header + _recent_chat_block()


def _bump_stats(prompt_chars, reply_chars):
    path = TETO_DATA / "stats.json"
    try:
        stats = json.loads(path.read_text())
    except Exception:
        stats = {"since": int(__import__("time").time())}
    stats["ai_calls"] = int(stats.get("ai_calls", 0)) + 1
    stats["ai_chars"] = int(stats.get("ai_chars", 0)) + prompt_chars + reply_chars
    try:
        TETO_DATA.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stats))
    except OSError:
        pass


def _ask_ollama(prompt, timeout):
    """Opt-in local brain (voice command: "use the local brain"). Returns text or None."""
    import sys
    import urllib.request
    try:
        model = os.environ.get("TETO_OLLAMA_MODEL", "").strip()
        if not model:
            with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=2) as r:
                models = json.loads(r.read()).get("models") or []
            if not models:
                return None
            available = [m["name"] for m in models if m.get("name")]
            try:
                chosen = (TETO_CONF / "ollama_model").read_text().strip()
            except OSError:
                chosen = ""
            skip_keys = ("vl", "llava", "moondream", "minicpm-v", "vision", "bakllava", "embed", "nomic", "mxbai", "bge")
            if chosen in available:
                model = chosen
            else:
                model = next(
                    (m for m in available if not any(k in m.lower() for k in skip_keys)),
                    available[0],
                )
        local_prompt = prompt
        payload = {"model": model, "prompt": local_prompt, "stream": False,
                   "keep_alive": "15m",
                   "options": {"temperature": 0.6, "num_ctx": 4096}}
        if "JSON" in prompt:
            payload["prompt"] = (
                prompt
                + '\nRemember: for normal chat or greetings, return {"kind":"answer","say":"<short reply>","emotion":"happy"}.'
            )
            payload["format"] = "json"
        body = json.dumps(payload).encode()
        req = urllib.request.Request("http://127.0.0.1:11434/api/generate", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read()).get("response", "").strip() or None
    except Exception as exc:
        print(f"omarchy-voice: ollama fallback ({exc})", file=sys.stderr, flush=True)
        return None


def _extract_error_detail(proc):
    """Extract a concise error message from stderr or JSON/text stdout."""
    err_lines = (proc.stderr or "").strip().splitlines()
    if err_lines:
        return err_lines[-1][:120]
    raw_out = (proc.stdout or "").strip()
    if raw_out:
        try:
            parsed = json.loads(raw_out)
            if isinstance(parsed, dict):
                for key in ("error", "result", "message"):
                    val = parsed.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip().splitlines()[-1][:120]
        except (json.JSONDecodeError, TypeError):
            pass
        out_lines = raw_out.splitlines()
        if out_lines:
            return out_lines[-1][:120]
    return "no output"


def ask(prompt, model=None, timeout=60, *, query=None):
    """Put one question to the agent. Returns (reply_text, error).

    `prompt` is the static instruction block and `query` is the user's request.
    Memory goes between them: the static prefix stays identical for Ollama's
    prefill cache, and the question stays the last thing the model reads.
    Without `query`, memory is appended after the prompt.
    """
    memory = _memory_block(query if query is not None else prompt)
    if query is not None:
        parts = [str(prompt).rstrip()]
        if memory:
            parts.append(memory.rstrip())
        parts.append(str(query).strip())
        prompt = "\n\n".join(part for part in parts if part)
    elif memory:
        prompt = f"{str(prompt).rstrip()}\n\n{memory.rstrip()}"

    brain = _configured_brain()
    tried_ollama = False
    if brain == "ollama":
        tried_ollama = True
        local = _ask_ollama(prompt, timeout)
        if local:
            _bump_stats(0, 0)  # local brain costs no cloud tokens
            return local, None
        # fall through to the cloud agent if the local one is unavailable

    def _fallback_or_error(err_msg):
        if not tried_ollama:
            local = _ask_ollama(prompt, timeout)
            if local:
                import sys
                print(f"omarchy-voice: {err_msg}; fell back to local ollama", file=sys.stderr, flush=True)
                _bump_stats(0, 0)
                return local, None
        return None, err_msg

    if cloud_cooling_down():
        return _fallback_or_error("cloud agent is out of credits; using the local brain")

    agent, note = resolve()
    if agent is None:
        return _fallback_or_error(note)
    if not supports_required_flags(agent):
        return _fallback_or_error(
            f"{agent} is installed but does not offer the flags needed to ask it without tools; not asking"
        )

    cwd = workdir()
    argv = ADAPTERS[agent]["argv"](prompt, model if agent in ("claude", "agy") else None)
    assert not any(a in PERMISSIVE for a in argv), "a permissive flag reached an agent"
    try:
        # stdin closed, never inherited. Several of these read stdin when it is
        # open and append it to the prompt, so an inherited terminal would have
        # them sitting there waiting for input that is never coming while the
        # user waits for an answer.
        proc = subprocess.run(argv, capture_output=True, text=True, cwd=cwd,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return _fallback_or_error(f"{agent} took too long")
    except OSError:
        return _fallback_or_error(f"{agent} could not be run")
    if proc.returncode != 0:
        note_cloud_failure(f"{proc.stderr}\n{proc.stdout}")
        return _fallback_or_error(f"{agent} failed: {_extract_error_detail(proc)}")

    out = proc.stdout
    if ADAPTERS[agent]["envelope"] == "json":
        try:
            out = json.loads(out).get("result", "")
        except (json.JSONDecodeError, AttributeError):
            return _fallback_or_error(f"could not read {agent}'s reply")
    _bump_stats(len(prompt), len(out or ""))
    return out, None
