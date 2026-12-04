import importlib.util
import unittest

import test_publication as fixtures


@unittest.skipUnless(importlib.util.find_spec("mcp"), "選用 MCP SDK 未安裝")
class PrivateMCPTest(unittest.TestCase):
    setUp = fixtures.PublicationTest.setUp

    def test_private_tools_and_access_control(self):
        from src.anime_memes.private_mcp import create_mcp_app
        from starlette.testclient import TestClient
        token = "x" * 40
        app = create_mcp_app(self.db, token, "http://127.0.0.1:8765", ["testserver"], ["http://testserver"])
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
        with TestClient(app) as client:
            self.assertEqual(client.post("/mcp").status_code, 401)
            self.assertEqual(client.post("/mcp", headers={**headers, "Origin": "http://evil"}).status_code, 403)
            self.assertEqual(client.post("/mcp", headers={**headers, "Host": "evil"}).status_code, 403)
            def rpc(method, params=None):
                response = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()
            rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
            tools = rpc("tools/list")["result"]["tools"]
            self.assertEqual({t["name"] for t in tools},
                             {"search_memes", "fuzzy_search_memes", "suggest_reply_memes", "get_meme"})
            result = rpc("tools/call", {"name": "search_memes", "arguments": {"query": "復活", "limit": 1}})
            self.assertNotIn("PRIVATE_NOTE", str(result))
            self.assertNotIn("PRIVATE_MESSAGE", str(result))
            self.assertIn("復！活！", str(result))
            result = rpc("tools/call", {"name": "get_meme", "arguments": {"id": "meme_0"}})
            self.assertNotIn("isError': True", str(result))
            result = rpc("tools/call", {"name": "fuzzy_search_memes", "arguments": {"query": "烈海往"}})
            self.assertIn("復！活！", str(result))
            self.assertNotIn("PRIVATE_NOTE", str(result))
            result = rpc("tools/call", {"name": "suggest_reply_memes", "arguments": {"message": "他又回來了", "reply_intent": "復活"}})
            self.assertIn("復！活！", str(result))
            self.assertNotIn("PRIVATE_NOTE", str(result))
            result = rpc("tools/call", {"name": "delete_meme", "arguments": {"id": "meme_0"}})
            self.assertTrue(result["result"]["isError"])

    def test_token_required(self):
        from src.anime_memes.private_mcp import create_mcp_app
        with self.assertRaises(ValueError):
            create_mcp_app(self.db, "short")


class MemeMatchTest(unittest.TestCase):
    setUp = fixtures.PublicationTest.setUp

    def service(self):
        import json
        from pathlib import Path
        from src.anime_memes.private_mcp import PrivateSearch
        taxonomy = Path(self.tmp.name) / "taxonomy.json"
        taxonomy.write_text(json.dumps({"tags": [
            {"label": "安慰", "category": "intent", "aliases": [], "text_keywords": ["沒事", "別擔心"], "enabled": True},
            {"label": "加班", "category": "situation", "aliases": [], "text_keywords": ["加班", "上班"], "enabled": True},
            {"label": "改字版", "category": "visual", "aliases": ["P圖"], "text_keywords": [], "enabled": True},
            {"label": "停用", "category": "reaction", "aliases": [], "text_keywords": ["復活"], "enabled": False},
        ]}, ensure_ascii=False), encoding="utf-8")
        return PrivateSearch(self.db, "http://127.0.0.1:8765", taxonomy)

    def add_entry(self, key, quote, speaker, work, tags=()):
        n = key
        self.conn.execute("INSERT INTO discord_messages(id,timestamp,content) VALUES(?, '2026-11-24','')", (n,))
        self.conn.execute("INSERT INTO attachments(id,message_id) VALUES(?,?)", (n, n))
        self.conn.execute("""INSERT INTO meme_entries(key,attachment_id,source_message_id,quote_text,speaker,anime_title,
            pairing_method,confidence,status) VALUES(?,?,?,?,?,?,'test',1,'ready')""", (key, n, n, quote, speaker, work))
        self.conn.commit()
        if tags:
            from src.anime_memes.management import update_tags
            update_tags(self.conn, key, {"tags": list(tags)})

    def test_similarity(self):
        from src.anime_memes.meme_match import similarity
        self.assertEqual(similarity("復活", "復活吧"), 1.0)
        self.assertGreaterEqual(similarity("烈海往", "烈海王"), 0.6)
        self.assertEqual(similarity("復", "復活"[1:]), 0.0)
        self.assertLess(similarity("我要", "我" + "很長的一句台詞" * 3 + "要"), 0.6)

    def test_fuzzy_search_tolerates_typos_and_hides_private_fields(self):
        service = self.service()
        result = service.fuzzy_search("烈海往 復活吧", 5)
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["items"][0]["speaker"], "烈海王")
        self.assertEqual({m["term"] for m in result["items"][0]["matches"]}, {"烈海往", "復活吧"})
        self.assertNotIn("PRIVATE_NOTE", str(result))
        self.assertEqual(service.fuzzy_search("完全無關", 5)["total"], 0)
        for bad in [("", 5), ("復活", 0), ("復活", 21), ("x" * 257, 5)]:
            with self.assertRaises(ValueError):
                service.fuzzy_search(*bad)

    def test_index_follows_edits_and_status(self):
        service = self.service()
        self.assertEqual(service.fuzzy_search("加班", 5)["total"], 0)
        self.add_entry("meme_work", "我不要加班", "社畜", "職場物語", ["加班"])
        self.assertEqual(service.fuzzy_search("我不要加斑", 5)["items"][0]["id"], "meme_work")
        self.conn.execute("UPDATE meme_entries SET status='needs_review' WHERE key='meme_work'")
        self.conn.commit()
        self.assertEqual(service.fuzzy_search("加班", 5)["total"], 0)

    def test_suggest_replies(self):
        self.add_entry("meme_work", "又要加班了嗎", "社畜", "職場物語", ["加班"])
        self.add_entry("meme_comfort", "沒關係的", "前輩", "職場物語", ["安慰", "寬容"])
        self.add_entry("meme_edit", "P圖", "路人", "某作品", ["改字版"])
        service = self.service()
        result = service.suggest_replies("明天又要加班", limit=5)
        self.assertEqual(result["items"][0]["id"], "meme_work")
        self.assertIn("加班", str(result["items"][0]["reasons"]))
        self.assertEqual([t["tag"] for t in result["inferred_tags"]], ["加班"])
        self.assertEqual(result["available_intents"], ["安慰"])  # 只列反應／意圖類，停用與畫面類不列
        result = service.suggest_replies("明天又要加班", reply_intent="安慰", limit=5)
        self.assertEqual(result["items"][0]["id"], "meme_comfort")
        self.assertNotIn("available_intents", result)
        # 自由標籤（不在 taxonomy）也能用 reply_intent 指定；畫面類標籤不從訊息推得。
        self.assertEqual(service.suggest_replies("好", reply_intent="寬容")["items"][0]["id"], "meme_comfort")
        self.assertEqual(service.suggest_replies("幫我P圖")["inferred_tags"], [])
        self.assertEqual(service.suggest_replies("今天天氣如何")["total"], 0)
        with self.assertRaises(ValueError):
            service.suggest_replies("   ")
        with self.assertRaises(ValueError):
            service.suggest_replies("x" * 2001)


class HostPathTest(unittest.TestCase):
    setUp = fixtures.PublicationTest.setUp

    def test_items_include_host_paths(self):
        from src.anime_memes.private_mcp import PrivateSearch
        thumb = str((self.root / "thumb.png").resolve())
        item = PrivateSearch(self.db, "http://127.0.0.1:8765", host_root="").get("meme_0")
        self.assertEqual(item["thumbnail_path"], thumb)
        self.assertIsNone(item["original_path"])  # 原圖不存在就不給路徑
        # 容器內執行：只取檔名接到主機資料根目錄，Windows 路徑維持反斜線。
        item = PrivateSearch(self.db, "http://127.0.0.1:8765", host_root=r"D:\Memes\data").get("meme_0")
        self.assertEqual(item["thumbnail_path"], r"D:\Memes\data\thumbnails\thumb.png")
        item = PrivateSearch(self.db, "http://127.0.0.1:8765", host_root="/srv/memes/data").fuzzy_search("烈海往", 1)["items"][0]
        self.assertEqual(item["thumbnail_path"], "/srv/memes/data/thumbnails/thumb.png")

    def test_link_prefers_admin_url_and_falls_back_to_path(self):
        from src.anime_memes.private_mcp import PrivateSearch
        thumb = str((self.root / "thumb.png").resolve())
        self.conn.execute("UPDATE attachments SET local_path=thumbnail_path")
        self.conn.commit()
        online = PrivateSearch(self.db, "http://127.0.0.1:8765", host_root="", admin_online=lambda: True)
        item = online.get("meme_0")
        self.assertTrue(item["admin_online"])
        self.assertEqual(item["link"], "http://127.0.0.1:8765/browse#/m/meme_0")
        self.assertEqual(item["original_url"], "http://127.0.0.1:8765/media/attachments/0")
        offline = PrivateSearch(self.db, "http://127.0.0.1:8765", host_root="", admin_online=lambda: False)
        result = offline.fuzzy_search("烈海往", 1)
        self.assertFalse(result["admin_online"])
        self.assertIsNone(result["items"][0]["original_url"])
        self.assertEqual(result["items"][0]["link"], thumb)

    def test_admin_probe(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from src.anime_memes.private_mcp import AdminProbe
        status = {"code": 403}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status["code"])
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/health/live"
        self.assertTrue(AdminProbe(url)())  # 403（Host 白名單）也代表服務活著
        status["code"] = 502
        self.assertFalse(AdminProbe(url)())
        cached = AdminProbe(url, ttl=60)
        status["code"] = 200
        self.assertTrue(cached())
        status["code"] = 502
        self.assertTrue(cached())  # 快取期間不重查
        self.assertFalse(AdminProbe("http://127.0.0.1:9/health/live", timeout=0.2)())
