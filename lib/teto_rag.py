"""Semantic long-term memory (RAG) over memory.json and chat.jsonl using Ollama embeddings."""

from __future__ import annotations

import hashlib
import json
import math
import pathlib
import re
import urllib.request
from collections import Counter

TETO_DATA = pathlib.Path.home() / ".local/share/teto"
MEMORY_FILE = TETO_DATA / "memory.json"
CHAT_LOG_FILE = TETO_DATA / "chat.jsonl"
VECTORS_FILE = TETO_DATA / "memory_vectors.json"
OLLAMA_URL = "http://127.0.0.1:11434/api/embed"
EMBED_MODEL = "nomic-embed-text"
MAX_CACHE_ENTRIES = 400


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.strip().lower().encode("utf-8")).hexdigest()[:16]


def _collect_items() -> list[tuple[str, str]]:
    """Collect deduplicated (kind, text) items from memory.json and chat.jsonl."""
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


def sync_index() -> int:
    """Embed any uncached items into memory_vectors.json. Returns count of newly embedded items."""
    items = _collect_items()
    if not items:
        return 0
    cache = _load_cache()
    missing = [(kind, text, _text_hash(text)) for kind, text in items if _text_hash(text) not in cache]
    if not missing:
        return 0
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


def recall(query: str, top_k: int = 4, min_sim: float = 0.38) -> list[str]:
    """Return up to top_k semantically relevant memory/chat snippets for query."""
    q = re.sub(r"\s+", " ", str(query or "")).strip()
    if len(q) < 3:
        return []
    items = _collect_items()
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
        for _kind, text in items:
            sim = _token_sim(q, text)
            if sim >= 0.20:
                scored.append((sim, text))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [text for _sim, text in scored[:top_k]]
