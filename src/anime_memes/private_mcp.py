"""私人選用唯讀 MCP，獨立程序；不得加入公開映像。"""
from __future__ import annotations

from contextlib import closing
import hmac
import json
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import settings
from .public_data import open_readonly
from .queries import query_entries, fetch_entry
from . import meme_match


def private_item(row, media_base):
    def text(value):
        return value[:4096] if isinstance(value, str) else value
    return {"id": row["key"], "display_title": text(row["display_title"]), "speaker": text(row["speaker"]),
            "anime_title": text(row["anime_title"]), "quote_text": text(row["quote_text"]),
            "tags": [t[:200] for t in sorted(set((row["tags"] or "").split(",")) - {""})[:30]],
            "search_aliases": [a[:200] for a in json.loads(row["search_aliases_json"])[:50]],
            "thumbnail_url": media_base + "/media/thumbnails/" + quote(row["attachment_id"], safe=""),
            "original_url": media_base + "/media/attachments/" + quote(row["attachment_id"], safe="")}


class PrivateSearch:
    def __init__(self, db, media_base, taxonomy_path=meme_match.TAXONOMY_PATH):
        self.db, self.media_base = Path(db), media_base.rstrip("/")
        self.index = meme_match.MemeIndex(self.db, taxonomy_path)

    def _items(self, ranked):
        """依排序取完整資料；索引建好後才被刪除或改狀態的項目略過。"""
        items = []
        with closing(open_readonly(self.db)) as conn:
            for score, key, extra in ranked:
                row = fetch_entry(conn, key)
                if row is not None and row["status"] == "ready":
                    items.append({**private_item(row, self.media_base), "score": round(score, 2), **extra})
        return items

    def fuzzy_search(self, query: str, limit: int = 5):
        meme_match.check_limit(limit)
        meme_match.check_text("query", query, meme_match.MAX_QUERY_LENGTH)
        entries, _ = self.index.entries()
        ranked = meme_match.fuzzy_rank(entries, query)
        return {"items": self._items([(s, e.key, {"matches": m}) for s, e, m in ranked[:limit]]),
                "total": len(ranked)}

    def suggest_replies(self, message: str, context: str | None = None, reply_intent: str | None = None, limit: int = 8):
        meme_match.check_limit(limit)
        message = meme_match.check_text("message", message, meme_match.MAX_MESSAGE_LENGTH)
        context = meme_match.check_text("context", context, meme_match.MAX_CONTEXT_LENGTH, required=False)
        reply_intent = meme_match.check_text("reply_intent", reply_intent, meme_match.MAX_QUERY_LENGTH, required=False)
        ranked, inferred = meme_match.suggest_rank(self.index, message, context, reply_intent)
        result = {"items": self._items([(s, e.key, {"reasons": r}) for s, e, r in ranked[:limit]]),
                  "total": len(ranked),
                  "inferred_tags": [{k: v for k, v in t.items() if k != "weight"} for t in inferred]}
        if not reply_intent:
            result["available_intents"] = meme_match.intent_catalog(self.index)
        return result

    def search(self, query: str, limit: int = 5, field: str | None = None):
        if not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ValueError("limit 必須介於 1–20")
        with closing(open_readonly(self.db)) as conn:
            conn.execute("BEGIN")
            rows, total = query_entries(conn, {"q": query, "field": field, "status": "ready"}, 1, limit)
            return {"items": [private_item(r, self.media_base) for r in rows], "total": total}

    def get(self, entry_id: str):
        with closing(open_readonly(self.db)) as conn:
            row = fetch_entry(conn, entry_id)
            if row is None or row["status"] != "ready":
                raise ValueError("找不到項目")
            return private_item(row, self.media_base)


def create_mcp_app(db=None, token=None, media_base=None, allowed_hosts=None, allowed_origins=None):
    from mcp.server import MCPServer
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.responses import JSONResponse
    from starlette.middleware.base import BaseHTTPMiddleware

    token = token or settings.mcp_token()
    if len(token) < 32 or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError("啟用 MCP 必須設定至少 32 字元且無空白的 ASCII token")
    media_base = media_base or settings.private_url()
    parsed = urlsplit(media_base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("私人媒體網址格式錯誤")
    service = PrivateSearch(db or settings.db_path(), media_base)
    server = MCPServer("MemeDatabase Private Search")

    @server.tool()
    def search_memes(query: str, limit: int = 5, field: str | None = None) -> dict:
        """依台詞、角色、作品或別名搜尋私人 ready 梗圖，回傳少量資料與圖片網址。

        query 以空白分隔多詞（AND）；支援 "片語"、-排除詞，以及欄位限定
        名稱:／角色:／作品:／台詞:／標籤:／別名:，例如 朋友 -作品:"某作品"。
        field 可選 work／speaker／quote／title／tag／alias，讓沒寫前綴的詞只比對該欄位。
        """
        return service.search(query, limit, field)

    @server.tool()
    def fuzzy_search_memes(query: str, limit: int = 5) -> dict:
        """模糊搜尋私人 ready 梗圖：容忍錯字、漏字、多字與簡繁差異，例如「烈海往」「復活吧」。

        適合記不清台詞、角色或作品確切寫法時使用；search_memes 找不到或結果太少時改用這個。
        query 以空白分隔多詞，每個詞都要在某欄位（名稱、角色、作品、台詞、標籤、別名）達到
        相似度門檻；單字詞只接受完整包含。不支援 search_memes 的引號、排除與欄位前綴語法。
        每筆附 score 與 matches（各詞命中的欄位與 0–1 相似度）。
        """
        return service.fuzzy_search(query, limit)

    @server.tool()
    def suggest_reply_memes(message: str, context: str | None = None, reply_intent: str | None = None,
                            limit: int = 8) -> dict:
        """依對話內容建議適合拿來回覆的私人 ready 梗圖，回傳候選與理由，由你挑最合適的。

        message：要回覆的那則訊息（必填，最多 2000 字）。
        context：更早的對話（選填，權重較低，最多 4000 字）。
        reply_intent：你判斷想怎麼回，強烈建議提供。可寫反應／意圖標籤（如 吐槽、無言、贊同、
            安慰、嘲諷、震驚、拒絕），也可寫想要的台詞片段；多個用空白分隔。未提供時結果的
            available_intents 會列出可用的標籤名稱。
        比對方式：訊息或 reply_intent 命中標籤的名稱、別名或關鍵字；訊息與台詞共用少見字詞；
        reply_intent 模糊比對所有欄位。每筆附 reasons；inferred_tags 列出推得的標籤與依據。
        這是關鍵字規則而非語意理解，請依台詞內容自行判斷是否真的接得上，必要時換 reply_intent 再查。
        """
        return service.suggest_replies(message, context, reply_intent, limit)

    @server.tool()
    def get_meme(id: str) -> dict:
        """依搜尋結果 ID 取得一筆私人 ready 梗圖。"""
        return service.get(id)

    hosts = set(allowed_hosts or settings.mcp_hosts())
    origins = set(allowed_origins or settings.mcp_origins())
    app = server.streamable_http_app(stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=sorted(hosts), allowed_origins=sorted(origins)))

    async def access(request, call_next):
        if request.headers.get("host") not in hosts or ("origin" in request.headers and request.headers["origin"] not in origins):
            return JSONResponse({"error": "forbidden_origin"}, status_code=403)
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied.encode(), ("Bearer " + token).encode()):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=access)
    return app


def main():
    import uvicorn
    uvicorn.run(create_mcp_app(), host=settings.mcp_bind(), port=8766, log_level="warning")


if __name__ == "__main__":
    main()
