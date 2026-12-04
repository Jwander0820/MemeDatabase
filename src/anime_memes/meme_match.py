"""私人 MCP 用的模糊搜尋與回覆建議；只依賴標準庫與共用搜尋正規化，不得加入公開映像。

模糊搜尋：容忍錯字、漏字、多字與簡繁差異（例如「烈海往」「復活吧」），以字元序列比對計分。
回覆建議：輸入要回覆的訊息，依三種線索挑候選梗圖，回傳理由讓呼叫端（通常是 LLM）挑選：
    1. 訊息或 reply_intent 命中 taxonomy 標籤的名稱／別名／關鍵字 → 有該標籤的梗圖
    2. 訊息與台詞／名稱／別名共用少見的字詞（bigram 以 IDF 加權，常見字詞幾乎不加分）
    3. reply_intent 的每個詞模糊比對名稱、角色、作品、台詞與別名
OCR 不參與比對，與一般搜尋一致。
"""
from __future__ import annotations

from contextlib import closing
from difflib import SequenceMatcher
import hashlib
import json
import math
from pathlib import Path
from threading import Lock

from . import settings
from .public_data import open_readonly
from .search import ALIASES_SQL, TAGS_SQL, WEIGHTS, normalize, normalized_fields

MAX_QUERY_LENGTH = 256
MAX_MESSAGE_LENGTH = 2000
MAX_CONTEXT_LENGTH = 4000
MIN_SIMILARITY = 0.6
# 回覆建議不採用的 taxonomy 類別：畫面表現與保底標籤無法從對話內容推得。
_SKIP_CATEGORIES = {"visual", "legacy"}
TAXONOMY_PATH = settings.ROOT / "config" / "tags.taxonomy.json"


def similarity(query: str, text: str) -> float:
    """已正規化的查詢對單一欄位值的模糊相似度（0–1）；完整包含為 1。

    以查詢有多少字依序出現在欄位中（覆蓋率）為主，命中的字越集中分數越高，
    避免長台詞裡零散的常見字湊出高分；只取最好的一段命中區。單字查詢只接受完整包含。
    """
    if not query or not text:
        return 0.0
    if query in text:
        return 1.0
    if len(query) < 2 or not set(query) & set(text):
        return 0.0
    blocks = [b for b in SequenceMatcher(None, query, text, autojunk=False).get_matching_blocks() if b.size]
    best = 0.0
    for i in range(len(blocks)):  # 取最好的一段連續命中區，離太遠的零散字寧可不算
        matched = 0
        for j in range(i, len(blocks)):
            matched += blocks[j].size
            if matched < 2:
                continue
            span = blocks[j].b + blocks[j].size - blocks[i].b
            best = max(best, matched / len(query) * (0.4 + 0.6 * matched / span))
    return best


def _field_factor(name: str) -> float:
    """欄位加成 0.7–1.0：名稱、標籤、別名比台詞更像在描述這張圖。"""
    low, high = min(WEIGHTS.values()), max(WEIGHTS.values())
    return 0.7 + 0.3 * (WEIGHTS[name] - low) / (high - low)


def _bigrams(text: str) -> set[str]:
    return {text[i:i + 2] for i in range(len(text) - 1)}


class Entry:
    __slots__ = ("key", "fields", "tags", "bigrams")

    def __init__(self, key, fields, tags):
        self.key, self.fields, self.tags = key, fields, tags
        # 回覆比對只看會出現在對話裡的文字欄位，不看作品名與角色名。
        self.bigrams = set().union(*(_bigrams(t) for n, t in fields if n in {"title", "quote", "alias"}))


class MemeIndex:
    """ready 梗圖的正規化索引；資料庫檔案（含 WAL）變動時重建，供 MCP 多次呼叫共用。"""

    def __init__(self, db, taxonomy_path=TAXONOMY_PATH):
        self.db, self.taxonomy_path = Path(db), Path(taxonomy_path)
        self._lock, self._key, self._entries, self._idf = Lock(), None, [], {}
        self._cues = None

    def _stamp(self):
        stamp = []
        for path in (self.db, self.db.with_name(self.db.name + "-wal")):
            try:
                s = path.stat()
                stamp.append((s.st_mtime_ns, s.st_size))
            except FileNotFoundError:
                stamp.append(None)
        return tuple(stamp)

    def entries(self):
        stamp = self._stamp()
        with self._lock:
            if stamp != self._key:
                self._entries, self._idf = self._build()
                self._key = stamp
            return self._entries, self._idf

    def _build(self):
        entries = []
        with closing(open_readonly(self.db)) as conn:
            rows = conn.execute(f"""SELECT e.key,e.display_title,e.speaker,e.anime_title,e.quote_text,
                {TAGS_SQL} AS tags,{ALIASES_SQL} AS aliases
                FROM meme_entries e WHERE e.status='ready' ORDER BY e.key""").fetchall()
        for row in rows:
            fields = tuple((n, t) for n, t in normalized_fields(*row[1:]) if t)
            entries.append(Entry(row[0], fields, frozenset(json.loads(row["tags"] or "[]"))))
        df: dict[str, int] = {}
        for entry in entries:
            for bigram in entry.bigrams:
                df[bigram] = df.get(bigram, 0) + 1
        total = len(entries)
        idf = {b: math.log((total + 1) / (n + 1)) for b, n in df.items()}
        return entries, idf

    def cues(self):
        """taxonomy 標籤 → [(正規化線索, 原文)]；檔案不存在時回覆建議只靠文字比對。"""
        if self._cues is None:
            cues = {}
            try:
                taxonomy = json.loads(self.taxonomy_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                taxonomy = {"tags": []}
            for tag in taxonomy.get("tags", []):
                if not tag.get("enabled") or tag.get("category") in _SKIP_CATEGORIES:
                    continue
                words = [tag["label"], *tag.get("aliases", []), *tag.get("text_keywords", [])]
                pairs = {(normalize(w), w) for w in words if isinstance(w, str) and normalize(w)}
                cues[tag["label"]] = (tag.get("category"), sorted(pairs, key=lambda p: -len(p[0])))
            self._cues = cues
        return self._cues


def check_text(name, value, limit, required=True):
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{name} 必須是文字")
    if len(value) > limit:
        raise ValueError(f"{name} 不可超過 {limit} 字")
    return value


def check_limit(limit):
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 20:
        raise ValueError("limit 必須介於 1–20")


def fuzzy_rank(entries, query: str, min_similarity: float = MIN_SIMILARITY):
    """回傳 [(score, entry, matches)]：每個空白分隔的詞都要在某欄位達到門檻。"""
    terms = list(dict.fromkeys(t for t in (normalize(w) for w in query.split()) if t))
    if not terms:
        raise ValueError("請輸入有效搜尋文字")
    if len(terms) > 16:
        raise ValueError("搜尋詞不可超過 16 個")
    whole = "".join(terms)
    ranked = []
    for entry in entries:
        total, matches = 0.0, []
        for term in terms:
            best = max(((similarity(term, text) * _field_factor(name), similarity(term, text), name)
                        for name, text in entry.fields), default=(0.0, 0.0, None))
            if best[1] < min_similarity:
                break
            total += best[0]
            matches.append({"term": term, "field": best[2], "similarity": round(best[1], 2)})
        else:
            if len(terms) > 1:  # 多詞在同一欄位連在一起出現時加分
                total += max((similarity(whole, t) for _, t in entry.fields), default=0.0) * 0.5
            ranked.append((total / len(terms), entry, matches))
    ranked.sort(key=lambda r: (-r[0], r[1].key))
    return ranked


def suggest_rank(index: MemeIndex, message: str, context: str = "", reply_intent: str = ""):
    """回傳 (ranked, inferred)：ranked 為 [(score, entry, reasons)]，inferred 為推得的標籤。"""
    entries, idf = index.entries()
    msg, ctx = normalize(message), normalize(context)
    intents = list(dict.fromkeys(t for t in (normalize(w) for w in reply_intent.split()) if t))[:16]
    if not msg and not intents:
        raise ValueError("請提供要回覆的訊息或 reply_intent")

    # 1. 標籤線索：reply_intent 最可信（呼叫端已判斷想怎麼回），其次是訊息本身，再來是前文。
    inferred: dict[str, dict] = {}
    for label, (category, pairs) in index.cues().items():
        # 有 reply_intent 時，訊息裡的反應／意圖線索只代表對方的情緒，不一定是你想回的反應，降低權重。
        message_weight = 0.5 if intents and category in {"reaction", "intent"} else 1.0
        sources = [("reply_intent", t, 3.0) for t in intents] + [("message", msg, message_weight), ("context", ctx, 0.4)]
        for source, text, weight in sources:
            # reply_intent 的詞也可以是線索的一部分（如「嘲」不算，「嘲諷」「吐槽」才算）。
            hit = next((raw for cue, raw in pairs if text and (
                cue in text or (source == "reply_intent" and len(text) >= 2 and text in cue))), None)
            if hit:
                inferred[label] = {"tag": label, "category": category, "source": source, "cue": hit, "weight": weight}
                break

    # 2. 文字相近：訊息與台詞共用的少見 bigram；前文權重較低。
    msg_bigrams, ctx_bigrams = _bigrams(msg), _bigrams(ctx) - _bigrams(msg)
    seed = hashlib.sha256((message + "\0" + reply_intent).encode()).hexdigest()
    ranked = []
    for entry in entries:
        score, reasons = 0.0, []
        tag_hits = [inferred[t] for t in entry.tags if t in inferred]
        if tag_hits:
            score += 10 * sum(h["weight"] for h in tag_hits)
            reasons += [f"標籤「{h['tag']}」（{_SOURCE[h['source']]}含「{h['cue']}」）" for h in tag_hits]
        overlap = sum(idf.get(b, 0) for b in msg_bigrams & entry.bigrams)
        overlap += 0.4 * sum(idf.get(b, 0) for b in ctx_bigrams & entry.bigrams)
        if overlap >= 4:
            score += overlap
            phrase = _shared_phrase(msg or ctx, entry)
            reasons.append(f"台詞與訊息相近（共用「{phrase}」）" if phrase else "台詞與訊息用詞相近")
        # 3. reply_intent 的詞也直接比對梗圖自己的標籤（含 taxonomy 以外的自由標籤），
        #    再模糊比對文字欄位；第 1 步已計分的標籤不重複算。
        for tag in sorted(entry.tags - inferred.keys()):
            norm_tag = normalize(tag)
            term = next((t for t in intents if t == norm_tag or (len(t) >= 2 and t in norm_tag)), None)
            if term:
                score += 30
                reasons.append(f"標籤「{tag}」符合回覆意圖「{term}」")
        for term in intents:
            best = max(((similarity(term, t) * _field_factor(n), n) for n, t in entry.fields if n != "tag"),
                       default=(0.0, None))
            if best[0] >= MIN_SIMILARITY:
                score += 15 * best[0]
                reasons.append(f"{_FIELD_LABEL[best[1]]}符合回覆意圖「{term}」")
        if score > 0:
            # 同分（只靠同一標籤命中）時依訊息決定的固定亂序，換訊息就換一批。
            tie = hashlib.sha256((seed + entry.key).encode()).hexdigest()
            ranked.append((round(score, 2), tie, entry, reasons))
    ranked.sort(key=lambda r: (-r[0], r[1]))
    return [(s, e, r) for s, _, e, r in ranked], list(inferred.values())


_SOURCE = {"reply_intent": "回覆意圖", "message": "訊息", "context": "前文"}
_FIELD_LABEL = {"title": "名稱", "speaker": "角色", "work": "作品", "quote": "台詞", "alias": "別名", "tag": "標籤"}


def _shared_phrase(text: str, entry: Entry) -> str:
    best = ""
    for name, value in entry.fields:
        if name not in {"title", "quote", "alias"}:
            continue
        m = SequenceMatcher(None, text, value, autojunk=False).find_longest_match(0, len(text), 0, len(value))
        if m.size > len(best):
            best = text[m.a:m.a + m.size]
    return best if len(best) >= 2 else ""


def intent_catalog(index: MemeIndex) -> list[str]:
    """可用作 reply_intent 的反應／意圖標籤名稱。"""
    return [label for label, (category, _) in index.cues().items() if category in {"reaction", "intent"}]


__all__ = ["MemeIndex", "similarity", "fuzzy_rank", "suggest_rank", "intent_catalog",
           "check_text", "check_limit", "MAX_QUERY_LENGTH", "MAX_MESSAGE_LENGTH", "MAX_CONTEXT_LENGTH", "MIN_SIMILARITY"]
