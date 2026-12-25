"""Korean stem normalization, bilingual concept expansion, dense vectors, and snippet highlighting."""
from __future__ import annotations

from array import array
import hashlib
import json
import math
import re
import struct
import urllib.request
from typing import Any

LOCAL_EMBED_DIM = 256

_HANGUL_WORD_RE = re.compile(r"^[가-힣]+$")
_RAW_TOKEN_RE = re.compile(r"[가-힣]{2,}|[A-Za-z0-9_./:-]{2,}")
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")

_KO_SUFFIXES = (
    "으로부터",
    "로부터",
    "에서는",
    "에서도",
    "에게는",
    "에게서",
    "이라는",
    "이라고",
    "이라서",
    "이므로",
    "이지만",
    "입니다",
    "습니다",
    "하였다",
    "했다가",
    "하면서",
    "하도록",
    "하기에",
    "에서는",
    "만으로",
    "까지도",
    "부터는",
    "처럼은",
    "보다는",
    "에서",
    "에게",
    "으로",
    "부터",
    "까지",
    "처럼",
    "보다",
    "마다",
    "조차",
    "마저",
    "밖에",
    "이나",
    "거나",
    "이라",
    "라고",
    "이랑",
    "하고",
    "하며",
    "해서",
    "하여",
    "하는",
    "했던",
    "되는",
    "된",
    "하기",
    "에도",
    "에는",
    "만의",
    "만은",
    "은",
    "는",
    "이",
    "가",
    "을",
    "를",
    "의",
    "에",
    "로",
    "와",
    "과",
    "도",
    "만",
)

# Bidirectional technical concept groups bridging Korean and English phrasing
_CONCEPT_CLUSTERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("c_compaction", ("compaction", "compact", "compact_boundary", "컴팩션", "압축", "요약본", "토큰증발", "컨텍스트압축")),
    ("c_handoff", ("handoff", "handover", "continuity", "resume", "이어받기", "이어가기", "인수인계", "핸드오프", "핸드오버", "연속성")),
    ("c_constraint", ("constraint", "rule", "safeguard", "invariant", "guardrail", "제약", "제약조건", "규칙", "원칙", "금지")),
    ("c_decision", ("decision", "supersede", "superseded", "architecture", "결정", "설계결정", "확정", "대체", "폐기")),
    ("c_ratelimit", ("ratelimit", "rate_limit", "quota", "limit", "429", "한도", "쿼터", "사용량", "제한")),
    ("c_error", ("error", "exception", "traceback", "failed", "failure", "bug", "오류", "에러", "예외", "실패", "버그", "결함")),
    ("c_thinking", ("thinking", "reasoning", "thought", "planner", "추론", "생각", "사고", "내부추론")),
    ("c_artifact", ("artifact", "plan", "markdown", "document", "spec", "아티팩트", "산출물", "문서", "플랜", "계획", "명세")),
    ("c_search", ("search", "fts5", "trigram", "bm25", "semantic", "embedding", "vector", "검색", "조회", "임베딩", "벡터", "의미검색")),
    ("c_mcp", ("mcp", "jsonrpc", "stdio", "tool", "resource", "도구", "리소스", "프로토콜")),
    ("c_auth", ("auth", "token", "secret", "origin", "cors", "401", "403", "인증", "보안", "토큰", "차단", "권한")),
    ("c_ui", ("design", "theme", "oklch", "dark", "light", "sidebar", "layout", "css", "디자인", "테마", "화면", "레이아웃", "사이드바", "글꼴", "타이포")),
    ("c_git", ("git", "branch", "commit", "diff", "snapshot", "backup", "브랜치", "커밋", "스냅샷", "백업")),
    ("c_build", ("build", "pyinstaller", "exe", "bundle", "compile", "빌드", "실행파일", "패키징", "컴파일")),
)

_TERM_TO_CONCEPT: dict[str, str] = {}
_CONCEPT_SYNONYMS: dict[str, tuple[str, ...]] = {}
for _cid, _words in _CONCEPT_CLUSTERS:
    _CONCEPT_SYNONYMS[_cid] = _words
    for _w in _words:
        _TERM_TO_CONCEPT[_w.lower()] = _cid


def strip_korean_suffix(word: str) -> str:
    if len(word) <= 2 or not _HANGUL_WORD_RE.match(word):
        return word
    for suf in _KO_SUFFIXES:
        if word.endswith(suf) and (len(word) - len(suf)) >= 2:
            return word[: -len(suf)]
    return word


def split_code_identifier(token: str) -> list[str]:
    parts: list[str] = []
    for seg in re.split(r"[_./:\\-]+", token):
        if not seg:
            continue
        for sub in _CAMEL_SPLIT_RE.split(seg):
            low = sub.lower()
            if len(low) >= 2:
                parts.append(low)
    return parts


def analyze_text_terms(text: str, max_chars: int = 24000) -> tuple[list[str], list[str]]:
    """Return (normalized_lexical_terms, concept_ids) for indexing or query analysis."""
    sample = (text or "")[:max_chars]
    terms: list[str] = []
    concepts: list[str] = []
    seen_concepts: set[str] = set()

    for m in _RAW_TOKEN_RE.finditer(sample):
        raw = m.group(0)
        low = raw.lower()
        if _HANGUL_WORD_RE.match(raw):
            stem = strip_korean_suffix(raw)
            terms.append(stem)
            if stem != raw:
                terms.append(raw)
            cid = _TERM_TO_CONCEPT.get(stem) or _TERM_TO_CONCEPT.get(raw)
            if cid and cid not in seen_concepts:
                seen_concepts.add(cid)
                concepts.append(cid)
        else:
            terms.append(low)
            subs = split_code_identifier(raw)
            for s in subs:
                if s != low:
                    terms.append(s)
                cid = _TERM_TO_CONCEPT.get(s)
                if cid and cid not in seen_concepts:
                    seen_concepts.add(cid)
                    concepts.append(cid)
            cid_full = _TERM_TO_CONCEPT.get(low)
            if cid_full and cid_full not in seen_concepts:
                seen_concepts.add(cid_full)
                concepts.append(cid_full)

    return terms, concepts


def build_index_terms_blob(text: str, extra_files: list[str] | None = None) -> str:
    combined = text
    if extra_files:
        combined = f"{text}\n" + " ".join(extra_files)
    terms, concepts = analyze_text_terms(combined)
    # Deduplicate while preserving frequency signal up to 4 occurrences per term
    counts: dict[str, int] = {}
    out: list[str] = []
    for t in terms + concepts:
        c = counts.get(t, 0)
        if c < 4:
            counts[t] = c + 1
            out.append(t)
    return " ".join(out)


def parse_search_query(raw_query: str) -> dict[str, Any]:
    """Produce primary stems, FTS5 AND/OR expressions, trigram tokens, and concept expansions."""
    cleaned = re.sub(r"[^\w\u3131-\u318E\uAC00-\uD7A3.#/_:-]+", " ", raw_query or "").strip()
    raw_parts = [p for p in cleaned.split() if p][:10]
    stems: list[str] = []
    short_cjk: list[str] = []
    trigrams: list[str] = []
    concepts: list[str] = []

    for part in raw_parts:
        if _HANGUL_WORD_RE.match(part):
            stem = strip_korean_suffix(part)
            stems.append(stem)
            if len(stem) >= 3:
                trigrams.append(stem)
            elif len(stem) == 2:
                short_cjk.append(stem)
            cid = _TERM_TO_CONCEPT.get(stem) or _TERM_TO_CONCEPT.get(part)
            if cid and cid not in concepts:
                concepts.append(cid)
        else:
            low = part.lower().strip("._-:/")
            if not low:
                continue
            stems.append(low)
            if len(low) >= 3:
                trigrams.append(low)
            for sub in split_code_identifier(low):
                cid = _TERM_TO_CONCEPT.get(sub)
                if cid and cid not in concepts:
                    concepts.append(cid)
            cid_direct = _TERM_TO_CONCEPT.get(low)
            if cid_direct and cid_direct not in concepts:
                concepts.append(cid_direct)

    # Deduplicate stems keeping order
    uniq_stems = list(dict.fromkeys(s for s in stems if s))
    fts_and = (
        " AND ".join('"' + s.replace('"', '""') + '"*' for s in uniq_stems)
        if uniq_stems
        else ""
    )
    fts_or = (
        " OR ".join('"' + s.replace('"', '""') + '"*' for s in uniq_stems)
        if len(uniq_stems) > 1
        else ""
    )
    fts_concept = ""
    if concepts:
        expanded_words: list[str] = list(concepts)
        for cid in concepts:
            expanded_words.extend(_CONCEPT_SYNONYMS.get(cid, ())[:5])
        uniq_exp = list(dict.fromkeys(expanded_words))[:16]
        fts_concept = " OR ".join('"' + w.replace('"', '""') + '"*' for w in uniq_exp)

    fts_tri = (
        " AND ".join('"' + t.replace('"', '""') + '"' for t in dict.fromkeys(trigrams))
        if trigrams
        else ""
    )

    highlight_terms: list[str] = list(uniq_stems)
    for cid in concepts:
        for syn in _CONCEPT_SYNONYMS.get(cid, ()):
            if syn not in highlight_terms:
                highlight_terms.append(syn)

    return {
        "raw_parts": raw_parts,
        "stems": uniq_stems,
        "concepts": concepts,
        "short_cjk": list(dict.fromkeys(short_cjk)),
        "fts_and": fts_and,
        "fts_or": fts_or,
        "fts_concept": fts_concept,
        "fts_trigram": fts_tri,
        "highlight_terms": highlight_terms[:14],
    }


def _feature_slot_and_sign(feature: str, dim: int = LOCAL_EMBED_DIM) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8", errors="ignore"), digest_size=8).digest()
    val = int.from_bytes(digest, "little")
    idx = val % dim
    sign = 1.0 if ((val >> 32) & 1) == 0 else -1.0
    return idx, sign


def compute_local_semantic_vector(
    text: str,
    *,
    title: str = "",
    files: list[str] | None = None,
    dim: int = LOCAL_EMBED_DIM,
) -> bytes:
    """Build an L2-normalized dense float32 semantic sketch combining stems, concepts, and CJK/code n-grams."""
    tf: dict[str, tuple[int, float]] = {}

    def bump(feat: str, weight: float) -> None:
        prev_cnt, prev_w = tf.get(feat, (0, weight))
        tf[feat] = (prev_cnt + 1, max(prev_w, weight))

    combined = f"{title}\n{title}\n{(text or '')[:16000]}"
    terms, concepts = analyze_text_terms(combined, max_chars=16000)

    for t in terms:
        bump(f"t:{t}", 2.1)
        if len(t) >= 2 and _HANGUL_WORD_RE.match(t):
            for i in range(len(t) - 1):
                bump(f"k2:{t[i:i+2]}", 1.15)
            for i in range(len(t) - 2):
                bump(f"k3:{t[i:i+3]}", 1.35)
        elif len(t) >= 3:
            for i in range(min(18, len(t) - 2)):
                bump(f"c3:{t[i:i+3]}", 0.75)

    for cid in concepts:
        bump(f"concept:{cid}", 3.0)

    for fp in files or []:
        base = fp.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if base:
            bump(f"file:{base}", 2.6)
            for sub in split_code_identifier(base):
                bump(f"t:{sub}", 1.6)

    vec = [0.0] * dim
    for feat, (cnt, w) in tf.items():
        scaled = (1.0 + math.log(cnt)) * w
        idx, sign = _feature_slot_and_sign(feat, dim)
        vec[idx] += sign * scaled

    norm_sq = sum(v * v for v in vec)
    if norm_sq > 1e-12:
        inv = 1.0 / math.sqrt(norm_sq)
        vec = [v * inv for v in vec]
    return struct.pack(f"<{dim}f", *vec)


def compute_neural_vector(
    text: str,
    cfg: dict[str, Any],
    timeout_sec: float = 3.5,
) -> tuple[str, int, bytes] | None:
    """Optionally call local Ollama or Gemini Embedding endpoint if configured."""
    provider = str(cfg.get("embed_provider") or "local").strip().lower()
    snippet = (text or "").strip()[:6000]
    if not snippet or provider == "local":
        return None

    try:
        if provider == "ollama":
            base = str(cfg.get("ollama_url") or "http://127.0.0.1:11434").rstrip("/")
            model = str(cfg.get("ollama_model") or "bge-m3").strip()
            req_body = json.dumps({"model": model, "prompt": snippet}).encode("utf-8")
            req = urllib.request.Request(
                f"{base}/api/embeddings",
                data=req_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            emb = data.get("embedding")
            if isinstance(emb, list) and len(emb) >= 32:
                return _pack_normalized_floats(f"ollama:{model}", emb)

        elif provider == "gemini":
            api_key = str(cfg.get("gemini_api_key") or "").strip()
            model = str(cfg.get("gemini_embed_model") or "gemini-embedding-001").strip()
            if not api_key:
                return None
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:embedContent?key={api_key}"
            payload = {
                "model": f"models/{model}",
                "content": {"parts": [{"text": snippet}]},
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            emb = (data.get("embedding") or {}).get("values")
            if isinstance(emb, list) and len(emb) >= 32:
                return _pack_normalized_floats(f"gemini:{model}", emb)
    except Exception:
        return None
    return None


def _pack_normalized_floats(model_tag: str, values: list[float]) -> tuple[str, int, bytes]:
    dim = len(values)
    floats = [float(x) for x in values]
    norm_sq = sum(x * x for x in floats)
    if norm_sq > 1e-12:
        inv = 1.0 / math.sqrt(norm_sq)
        floats = [x * inv for x in floats]
    return model_tag, dim, struct.pack(f"<{dim}f", *floats)


def cosine_rank_vectors(
    query_blob: bytes,
    dim: int,
    candidates: list[tuple[str, bytes]],
    *,
    min_score: float = 0.14,
    top_k: int = 30,
) -> list[tuple[str, float]]:
    if not query_blob or not candidates:
        return []
    q_arr = array("f")
    q_arr.frombytes(query_blob)
    if len(q_arr) != dim:
        return []

    expected_bytes = dim * 4
    scored: list[tuple[str, float]] = []
    q_list = q_arr.tolist()
    for doc_key, blob in candidates:
        if not blob or len(blob) != expected_bytes:
            continue
        c_arr = array("f")
        c_arr.frombytes(blob)
        dot = sum(a * b for a, b in zip(q_list, c_arr))
        if dot >= min_score:
            scored.append((doc_key, dot))
    scored.sort(key=lambda item: item[1], reverse=True)
    return scored[:top_k]


def build_highlighted_snippet(
    body: str,
    terms: list[str],
    *,
    window_chars: int = 260,
) -> str:
    """Extract the densest matching window and wrap matched substrings with <mark> safely."""
    clean = re.sub(r"\s+", " ", (body or "")).strip()
    if not clean:
        return ""

    valid_terms = sorted(
        {t for t in terms if len(t) >= 2 and not t.startswith("c_")},
        key=len,
        reverse=True,
    )
    start = 0
    if valid_terms:
        low = clean.lower()
        first_hits = [low.find(t.lower()) for t in valid_terms if low.find(t.lower()) != -1]
        if first_hits:
            anchor = min(first_hits)
            start = max(0, anchor - 65)

    excerpt = clean[start : start + window_chars]
    if start > 0:
        excerpt = "… " + excerpt
    if start + window_chars < len(clean):
        excerpt = excerpt + " …"

    escaped = (
        excerpt.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
    if not valid_terms:
        return escaped

    safe_alts = [
        re.escape(
            t.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )
        for t in valid_terms[:10]
    ]
    pattern = re.compile("(" + "|".join(safe_alts) + ")", re.IGNORECASE)
    return pattern.sub(r"<mark>\1</mark>", escaped)
