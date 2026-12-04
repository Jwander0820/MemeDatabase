"""私人選用唯讀 MCP，獨立程序；不得加入公開映像。"""
from __future__ import annotations

from contextlib import closing
import hmac
import json
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import quote, urlsplit

from . import settings
from .paths import resolve_local
from .public_data import open_readonly
from .queries import query_entries, fetch_entry
from . import meme_match


def host_path(value, kind, host_root=None):
    """媒體檔在「主機」上的完整路徑，讓本機呼叫端直接取檔；檔案不存在時回傳 None。

    資料庫存的是 data/<分類>/<檔名> 這類可攜路徑。MCP 跑在容器內時，容器看到的 /data 是主機
    MEMES_MCP_HOST_DATA_ROOT 掛進來的，所以只取檔名接到主機資料根目錄下；未設定時（直接在主機執行）
    回傳本機解析出的絕對路徑。
    """
    local = resolve_local(value, kind)
    if local is None or not local.is_file():
        return None
    if not host_root:
        return str(local.resolve())
    folder = {"ATTACHMENT": "attachments", "THUMBNAIL": "thumbnails"}[kind]
    flavor = PureWindowsPath if (PureWindowsPath(host_root).drive or "\\" in host_root) else PurePosixPath
    return str(flavor(host_root) / folder / local.name)


def private_item(row, media_base, host_root=None):
    def text(value):
        return value[:4096] if isinstance(value, str) else value
    return {"id": row["key"], "display_title": text(row["display_title"]), "speaker": text(row["speaker"]),
            "anime_title": text(row["anime_title"]), "quote_text": text(row["quote_text"]),
            "tags": [t[:200] for t in sorted(set((row["tags"] or "").split(",")) - {""})[:30]],
            "search_aliases": [a[:200] for a in json.loads(row["search_aliases_json"])[:50]],
            "thumbnail_url": media_base + "/media/thumbnails/" + quote(row["attachment_id"], safe=""),
            "original_url": media_base + "/media/attachments/" + quote(row["attachment_id"], safe=""),
            "original_path": host_path(row["local_path"], "ATTACHMENT", host_root),
            "thumbnail_path": host_path(row["thumbnail_path"], "THUMBNAIL", host_root)}


class AdminProbe:
    """本機管理端（提供 /media 圖片網址）是否在線；結果快取一段時間，避免每筆結果都連線。

    MCP 在容器內時，媒體網址的 127.0.0.1 指的是主機，容器連不到，所以另用 check_url
    （例如 private_net 上的 http://private-nginx:8080/health/live）檢查。任何低於 500 的 HTTP 回應都算在線：
    管理端可能因 Host 白名單回 403，但服務本身是活的；502／503 或連不上則算離線。
    """

    def __init__(self, check_url, ttl=30.0, timeout=1.0):
        self.check_url, self.ttl, self.timeout = check_url, ttl, timeout
        self._checked, self._online = -ttl, False

    def __call__(self) -> bool:
        now = time.monotonic()
        if now - self._checked >= self.ttl:
            self._online, self._checked = self._probe(), now
        return self._online

    def _probe(self) -> bool:
        try:
            with urllib.request.urlopen(self.check_url, timeout=self.timeout) as response:
                return response.status < 500
        except urllib.error.HTTPError as exc:
            return exc.code < 500
        except (OSError, ValueError):
            return False


class PrivateSearch:
    def __init__(self, db, media_base, taxonomy_path=meme_match.TAXONOMY_PATH, host_root=None, admin_online=None):
        self.db, self.media_base = Path(db), media_base.rstrip("/")
        self.host_root = settings.mcp_host_data_root() if host_root is None else host_root
        self.index = meme_match.MemeIndex(self.db, taxonomy_path)
        self.admin_online = admin_online or AdminProbe(settings.mcp_admin_check_url() or self.media_base + "/health/live")

    def _item(self, row, online):
        """管理端在線時以可點的單張瀏覽頁為主（顯示圖片、台詞與標籤，可複製或下載）；
        離線時網址點了也打不開，改給主機上的原圖路徑。"""
        item = private_item(row, self.media_base, self.host_root)
        if online:
            item["link"] = self.media_base + "/browse#/m/" + quote(row["key"], safe="")
        else:
            item["original_url"] = item["thumbnail_url"] = None
            item["link"] = item["original_path"]
        return item

    def _items(self, ranked, online):
        """依排序取完整資料；索引建好後才被刪除或改狀態的項目略過。"""
        items = []
        with closing(open_readonly(self.db)) as conn:
            for score, key, extra in ranked:
                row = fetch_entry(conn, key)
                if row is not None and row["status"] == "ready":
                    items.append({**self._item(row, online), "score": round(score, 2), **extra})
        return items

    def fuzzy_search(self, query: str, limit: int = 5):
        meme_match.check_limit(limit)
        meme_match.check_text("query", query, meme_match.MAX_QUERY_LENGTH)
        entries, _ = self.index.entries()
        ranked = meme_match.fuzzy_rank(entries, query)
        online = self.admin_online()
        return {"items": self._items([(s, e.key, {"matches": m}) for s, e, m in ranked[:limit]], online),
                "total": len(ranked), "admin_online": online}

    def suggest_replies(self, message: str, context: str | None = None, reply_intent: str | None = None, limit: int = 8):
        meme_match.check_limit(limit)
        message = meme_match.check_text("message", message, meme_match.MAX_MESSAGE_LENGTH)
        context = meme_match.check_text("context", context, meme_match.MAX_CONTEXT_LENGTH, required=False)
        reply_intent = meme_match.check_text("reply_intent", reply_intent, meme_match.MAX_QUERY_LENGTH, required=False)
        ranked, inferred = meme_match.suggest_rank(self.index, message, context, reply_intent)
        online = self.admin_online()
        result = {"items": self._items([(s, e.key, {"reasons": r}) for s, e, r in ranked[:limit]], online),
                  "total": len(ranked), "admin_online": online,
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
            online = self.admin_online()
            return {"items": [self._item(r, online) for r in rows], "total": total, "admin_online": online}

    def get(self, entry_id: str):
        with closing(open_readonly(self.db)) as conn:
            row = fetch_entry(conn, entry_id)
            if row is None or row["status"] != "ready":
                raise ValueError("找不到項目")
            online = self.admin_online()
            return {**self._item(row, online), "admin_online": online}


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
        """依台詞、角色、作品或別名搜尋私人 ready 梗圖，回傳少量資料、圖片網址與主機路徑。

        query 以空白分隔多詞（AND）；支援 "片語"、-排除詞，以及欄位限定
        名稱:／角色:／作品:／台詞:／標籤:／別名:，例如 朋友 -作品:"某作品"。
        field 可選 work／speaker／quote／title／tag／alias，讓沒寫前綴的詞只比對該欄位。
        呈現給使用者時，每張圖以 markdown 連結 [台詞](link) 列出：admin_online 為 true 時 link 是
        本機管理端的單張瀏覽頁（可看圖、複製、下載）；為 false 時管理端沒在跑、網址欄位為 null，link 改為主機上的原圖路徑，
        請直接給路徑（用行內程式碼），不要另外找公開站或 CDN 的網址。
        """
        return service.search(query, limit, field)

    @server.tool()
    def fuzzy_search_memes(query: str, limit: int = 5) -> dict:
        """模糊搜尋私人 ready 梗圖：容忍錯字、漏字、多字與簡繁差異，例如「烈海往」「復活吧」。

        適合記不清台詞、角色或作品確切寫法時使用；search_memes 找不到或結果太少時改用這個。
        query 以空白分隔多詞，每個詞都要在某欄位（名稱、角色、作品、台詞、標籤、別名）達到
        相似度門檻；單字詞只接受完整包含。不支援 search_memes 的引號、排除與欄位前綴語法。
        每筆附 score 與 matches（各詞命中的欄位與 0–1 相似度）。
        呈現給使用者時，每張圖以 markdown 連結 [台詞](link) 列出：admin_online 為 true 時 link 是
        本機管理端的單張瀏覽頁（可看圖、複製、下載）；為 false 時管理端沒在跑、網址欄位為 null，link 改為主機上的原圖路徑，
        請直接給路徑（用行內程式碼），不要另外找公開站或 CDN 的網址。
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
        呈現給使用者時，每張圖以 markdown 連結 [台詞](link) 列出：admin_online 為 true 時 link 是
        本機管理端的單張瀏覽頁（可看圖、複製、下載）；為 false 時管理端沒在跑、網址欄位為 null，link 改為主機上的原圖路徑，
        請直接給路徑（用行內程式碼），不要另外找公開站或 CDN 的網址。
        """
        return service.suggest_replies(message, context, reply_intent, limit)

    @server.tool()
    def get_meme(id: str) -> dict:
        """依搜尋結果 ID 取得一筆私人 ready 梗圖。

        呈現給使用者時，每張圖以 markdown 連結 [台詞](link) 列出：admin_online 為 true 時 link 是
        本機管理端的單張瀏覽頁（可看圖、複製、下載）；為 false 時管理端沒在跑、網址欄位為 null，link 改為主機上的原圖路徑，
        請直接給路徑（用行內程式碼），不要另外找公開站或 CDN 的網址。
        """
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
