"""Semantic long-term memory (RAG) over memory.json, chat.jsonl, and Obsidian vaults using Ollama embeddings."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import pathlib
import re
import urllib.request
from collections import Counter

TETO_DATA = pathlib.Path.home() / ".local/share/teto"
MEMORY_FILE = TETO_DATA / "memory.json"
CHAT_LOG_FILE = TETO_DATA / "chat.jsonl"
VECTORS_FILE = TETO_DATA / "memory_vectors.json"
OBSIDIAN_CACHE_FILE = TETO_DATA / "obsidian_chunks.json"
OBSIDIAN_CONFIG = pathlib.Path.home() / ".config/obsidian/obsidian.json"
OLLAMA_URL = "http://127.0.0.1:11434/api/embed"
EMBED_MODEL = "nomic-embed-text"
MAX_CACHE_ENTRIES = 1500
_SKIP_DIRS = {".obsidian", ".trash", "node_modules", ".git"}


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.strip().lower().encode("utf-8")).hexdigest()[:16]


def discover_obsidian_vaults() -> list[pathlib.Path]:
    """Return deduplicated existing Obsidian vault directories."""
    candidates: list[pathlib.Path] = []
    env_vaults = os.environ.get("TETO_OBSIDIAN_VAULTS", "").strip()
    if env_vaults:
        for raw in env_vaults.split(":"):
            p = raw.strip()
            if p:
                candidates.append(pathlib.Path(p).expanduser())
    else:
        try:
            if OBSIDIAN_CONFIG.is_file():
                cfg = json.loads(OBSIDIAN_CONFIG.read_text(encoding="utf-8"))
                vaults = cfg.get("vaults") if isinstance(cfg, dict) else None
                if isinstance(vaults, dict):
                    for entry in vaults.values():
                        if isinstance(entry, dict) and entry.get("path"):
                            candidates.append(pathlib.Path(entry["path"]).expanduser())
        except Exception:
            pass
        candidates.append(pathlib.Path.home() / "Documents" / "Obsidian Vault")

    out: list[pathlib.Path] = []
    seen: set[pathlib.Path] = set()
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except Exception:
            continue
        if resolved.is_dir() and resolved not in seen:
            seen.add(resolved)
            out.append(resolved)
    return out


def _chunk_markdown(path: pathlib.Path, vault: pathlib.Path) -> list[str]:
    """Split a markdown note into compact 40-360 char chunks prefixed with note/heading."""
    try:
        if path.stat().st_size > 128 * 1024:
            return []
        text = path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return []

    # Strip YAML frontmatter
    if text.startswith("---\n"):
        end_fm = text.find("\n---\n", 4)
        if end_fm != -1:
            text = text[end_fm + 5:]

    rel = path.relative_to(vault).with_suffix("").as_posix()
    heading = ""
    raw_sections: list[tuple[str, str]] = []
    cur_lines: list[str] = []

    for line in text.splitlines():
        m = re.match(r"^(#{1,3})\s+(.+)$", line.strip())
        if m:
            if cur_lines:
                raw_sections.append((heading, "\n".join(cur_lines)))
                cur_lines = []
            heading = m.group(2).strip()[:60]
        else:
            cur_lines.append(line)
    if cur_lines:
        raw_sections.append((heading, "\n".join(cur_lines)))

    chunks: list[str] = []
    for sec_head, sec_body in raw_sections:
        prefix = f"[Obsidian: {rel} § {sec_head}] " if sec_head else f"[Obsidian: {rel}] "
        paras = re.split(r"\n\s*\n", sec_body.strip())
        buf = ""
        for para in paras:
            clean = re.sub(r"\s+", " ", para).strip()
            if not clean:
                continue
            if len(buf) + len(clean) + 1 <= 320:
                buf = f"{buf} {clean}".strip()
            else:
                if len(buf) >= 40:
                    chunks.append((prefix + buf)[:400])
                buf = clean[:320]
        if len(buf) >= 40:
            chunks.append((prefix + buf)[:400])
        elif not chunks and sec_head and len(sec_body.strip()) >= 15:
            clean = re.sub(r"\s+", " ", sec_body).strip()
            chunks.append((prefix + clean)[:400])
    return chunks


def _load_obsidian_cache() -> dict[str, dict]:
    try:
        if OBSIDIAN_CACHE_FILE.is_file():
            data = json.loads(OBSIDIAN_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_obsidian_cache(cache: dict[str, dict]) -> None:
    try:
        TETO_DATA.mkdir(parents=True, exist_ok=True)
        OBSIDIAN_CACHE_FILE.write_text(json.dumps(cache), encoding="utf-8")
    except Exception:
        pass


def _collect_obsidian_items(max_chunks: int = 500) -> list[tuple[str, str]]:
    """Index Obsidian markdown notes incrementally using mtime cache."""
    vaults = discover_obsidian_vaults()
    if not vaults:
        return []

    cache = _load_obsidian_cache()
    dirty = False
    live_files: list[tuple[float, pathlib.Path, pathlib.Path]] = []
    live_keys: set[str] = set()

    for vault in vaults:
        for root, dirs, files in os.walk(vault):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
            root_path = pathlib.Path(root)
            for fname in files:
                if not fname.lower().endswith(".md"):
                    continue
                fpath = root_path / fname
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                abs_key = str(fpath)
                live_keys.add(abs_key)
                live_files.append((st.st_mtime, fpath, vault))

    for stale_key in [k for k in cache.keys() if k not in live_keys]:
        del cache[stale_key]
        dirty = True

    live_files.sort(key=lambda x: x[0], reverse=True)
    items: list[tuple[str, str]] = []
    for mtime, fpath, vault in live_files:
        abs_key = str(fpath)
        entry = cache.get(abs_key)
        if not isinstance(entry, dict) or abs(float(entry.get("mtime", -1)) - mtime) > 1e-6:
            chunks = _chunk_markdown(fpath, vault)
            cache[abs_key] = {"mtime": mtime, "chunks": chunks}
            dirty = True
        else:
            chunks = entry.get("chunks") or []
        for ch in chunks:
            items.append(("obsidian", ch))
            if len(items) >= max_chunks:
                break
        if len(items) >= max_chunks:
            break

    if dirty:
        _save_obsidian_cache(cache)
    return items


def _collect_items() -> list[tuple[str, str]]:
    """Collect deduplicated (kind, text) items from memory.json, chat.jsonl, and Obsidian vaults."""
    items: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(kind: str, text: str) -> None:
        clean = re.sub(r"\s+", " ", str(text or "")).strip()
        if len(clean) < 10:
            return
        h = _text_hash(clean)
        if h not in seen:
            seen.add(h)
            items.append((kind, clean[:400]))

    try:
        if MEMORY_FILE.is_file():
            mem = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
            if isinstance(mem, dict):
                for fact in mem.get("facts") or []:
                    _add("fact", str(fact))
                for topic in mem.get("recent_topics") or []:
                    if isinstance(topic, dict) and topic.get("topic"):
                        _add("topic", f"{topic.get('date', '')}: {topic['topic']}".strip(": "))
    except Exception:
        pass

    try:
        if CHAT_LOG_FILE.is_file():
            lines = CHAT_LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()[-200:]
            for raw in lines:
                try:
                    row = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                role = str(row.get("role") or "assistant").strip()
                txt = str(row.get("text") or "").strip()
                if len(txt.split()) < 4:
                    continue
                _add("chat", f"{role}: {txt}")
    except Exception:
        pass

    for kind, chunk in _collect_obsidian_items():
        _add(kind, chunk)

    return items


def _load_cache() -> dict[str, dict]:
    try:
        if VECTORS_FILE.is_file():
            data = json.loads(VECTORS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_cache(cache: dict[str, dict]) -> None:
    try:
        TETO_DATA.mkdir(parents=True, exist_ok=True)
        if len(cache) > MAX_CACHE_ENTRIES:
            keys = list(cache.keys())[-MAX_CACHE_ENTRIES:]
            cache = {k: cache[k] for k in keys}
        VECTORS_FILE.write_text(json.dumps(cache), encoding="utf-8")
    except Exception:
        pass


def _embed_texts(texts: list[str], timeout: float = 2.5) -> list[list[float]] | None:
    if not texts:
        return []
    try:
        payload = json.dumps({"model": EMBED_MODEL, "input": texts, "keep_alive": "5m"}).encode()
        req = urllib.request.Request(OLLAMA_URL, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        embs = data.get("embeddings")
        if isinstance(embs, list) and len(embs) == len(texts):
            return embs
    except Exception:
        pass
    return None


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na > 0.0 and nb > 0.0 else 0.0


def _token_sim(query: str, text: str) -> float:
    q_tok = Counter(re.findall(r"[a-z0-9]{2,}", query.lower()))
    t_tok = Counter(re.findall(r"[a-z0-9]{2,}", text.lower()))
    if not q_tok or not t_tok:
        return 0.0
    inter = sum(q_tok[k] * t_tok[k] for k in q_tok if k in t_tok)
    nq = math.sqrt(sum(v * v for v in q_tok.values()))
    nt = math.sqrt(sum(v * v for v in t_tok.values()))
    return inter / (nq * nt) if nq > 0.0 and nt > 0.0 else 0.0


def sync_index(max_new: int = 256) -> int:
    """Embed up to max_new uncached items into memory_vectors.json. Returns count added."""
    items = _collect_items()
    if not items:
        return 0
    cache = _load_cache()
    live_hashes = {_text_hash(text) for _k, text in items}
    if len(cache) > MAX_CACHE_ENTRIES:
        cache = {k: v for k, v in cache.items() if k in live_hashes}
    missing = [(kind, text, _text_hash(text)) for kind, text in items if _text_hash(text) not in cache]
    if not missing:
        return 0
    missing = missing[:max_new]
    added = 0
    for start in range(0, len(missing), 32):
        batch = missing[start:start + 32]
        embs = _embed_texts([t for _k, t, _h in batch], timeout=4.0)
        if embs is None:
            break
        for (kind, text, h), vec in zip(batch, embs):
            cache[h] = {"kind": kind, "text": text, "vec": vec}
            added += 1
    if added:
        _save_cache(cache)
    return added


def recall(query: str, top_k: int = 4, min_sim: float = 0.38, only_kind: str | None = None) -> list[str]:
    """Return up to top_k semantically relevant memory/chat/Obsidian snippets for query."""
    q = re.sub(r"\s+", " ", str(query or "")).strip()
    if len(q) < 3:
        return []
    items = _collect_items()
    if only_kind:
        items = [(k, t) for k, t in items if k == only_kind]
    if not items:
        return []
    cache = _load_cache()
    missing = [(kind, text, _text_hash(text)) for kind, text in items if _text_hash(text) not in cache]
    if missing:
        batch = missing[:24]
        embs = _embed_texts([t for _k, t, _h in batch], timeout=2.5)
        if embs is not None:
            for (kind, text, h), vec in zip(batch, embs):
                cache[h] = {"kind": kind, "text": text, "vec": vec}
            _save_cache(cache)

    q_embs = _embed_texts([q[:400]], timeout=2.5)
    scored: list[tuple[float, str]] = []
    if q_embs and q_embs[0]:
        q_vec = q_embs[0]
        for _kind, text in items:
            entry = cache.get(_text_hash(text))
            if entry and isinstance(entry.get("vec"), list):
                sim = _cosine(q_vec, entry["vec"])
                if sim >= min_sim:
                    scored.append((sim, text))
            else:
                sim = _token_sim(q, text) * 0.85
                if sim >= 0.22:
                    scored.append((sim, text))
    else:
        for _kind, text in items:
            sim = _token_sim(q, text)
            if sim >= 0.20:
                scored.append((sim, text))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [text for _sim, text in scored[:top_k]]


_SNIPPET_PREFIX_RE = re.compile(r"^(?:user|assistant):\s*|^\d{4}-\d{2}-\d{2}:\s*", re.I)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", re.sub(r"\s+", " ", str(text or "").lower())).strip()


def recall_context(query: str, top_k: int = 4, min_sim: float = 0.6, min_chars: int = 20) -> list[str]:
    """Snippets worth putting in a prompt: clearly related, not fragments, not the question echoed back.

    nomic-embed scores almost everything above 0.4, so the bare recall() default lets noise in.
    """
    q = _norm(query)
    kept: list[str] = []
    for text in recall(query, top_k=top_k + 4, min_sim=min_sim):
        body = _SNIPPET_PREFIX_RE.sub("", str(text)).strip()
        nb = _norm(body)
        if len(body) < min_chars or (q and (nb == q or (nb in q) or (q in nb and len(nb) < len(q) + 25))):
            continue
        kept.append(text)
        if len(kept) >= top_k:
            break
    return kept


def append_daily_note(note_text: str, heading: str = "## Voice Notes") -> dict:
    """Append a timestamped bullet to today's Obsidian daily note and refresh the index."""
    clean = re.sub(r"\s+", " ", str(note_text or "")).strip()
    if not clean:
        return {"ok": False, "error": "empty note"}
    vaults = discover_obsidian_vaults()
    if not vaults:
        return {"ok": False, "error": "no obsidian vault found"}

    vault = vaults[0]
    folder_name = "Daily Notes"
    daily_cfg = vault / ".obsidian" / "daily-notes.json"
    try:
        if daily_cfg.is_file():
            cfg = json.loads(daily_cfg.read_text(encoding="utf-8"))
            if isinstance(cfg, dict) and cfg.get("folder"):
                folder_name = str(cfg["folder"]).strip().strip("/") or "Daily Notes"
    except Exception:
        pass

    note_dir = vault / folder_name
    note_dir.mkdir(parents=True, exist_ok=True)
    today_str = dt.date.today().isoformat()
    note_path = note_dir / f"{today_str}.md"
    line = f"- {dt.datetime.now().strftime('%H:%M')} {clean}"

    if not note_path.is_file():
        content = f"# {today_str}\n\n{heading}\n{line}\n"
        note_path.write_text(content, encoding="utf-8")
    else:
        existing = note_path.read_text(encoding="utf-8", errors="ignore")
        lines = existing.splitlines()
        head_idx = next((i for i, ln in enumerate(lines) if ln.strip() == heading), -1)
        if head_idx == -1:
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            extra = f"\n{heading}\n{line}\n" if existing.strip() else f"{heading}\n{line}\n"
            note_path.write_text(existing + sep + extra, encoding="utf-8")
        else:
            insert_at = len(lines)
            for j in range(head_idx + 1, len(lines)):
                if re.match(r"^#{1,3}\s+", lines[j].strip()):
                    insert_at = j
                    break
            while insert_at > head_idx + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines.insert(insert_at, line)
            note_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    _collect_obsidian_items()
    return {"ok": True, "path": str(note_path), "vault": vault.name, "line": line}


def obsidian_status() -> dict:
    """Return discovered vaults, indexed notes/chunks count, and vector cache count."""
    vaults = discover_obsidian_vaults()
    _collect_obsidian_items()
    obs_cache = _load_obsidian_cache()
    vec_cache = _load_cache()
    total_chunks = sum(len(v.get("chunks") or []) for v in obs_cache.values() if isinstance(v, dict))
    return {
        "vaults": [str(v) for v in vaults],
        "notes_indexed": len(obs_cache),
        "chunks": total_chunks,
        "vectors": len(vec_cache),
    }
