"""編輯面板一次儲存：PATCH /api/entries/<key> 同時寫入梗圖欄位與公開設定，失敗時兩邊都不寫入。"""
from contextlib import closing
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.anime_memes.db import connect, init_db
from src.anime_memes.r2 import R2_ENV_VARS
from src.anime_memes.web import create_app


class EntryPublicationSaveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.enterContext(patch.dict(os.environ, {name: "" for name in R2_ENV_VARS}))
        self.db = root / "admin.sqlite3"
        video = root / "clip.mp4"
        video.write_bytes(b"not really a video")
        with closing(connect(self.db)) as conn:
            init_db(conn)
            for n, file_name, local_path in (("0", "a.png", None), ("v", "clip.mp4", str(video))):
                conn.execute("INSERT INTO discord_messages(id,timestamp,content) VALUES(?,'2026-11-24','x')", (n,))
                conn.execute("INSERT INTO attachments(id,message_id,file_name,local_path,r2_url) VALUES(?,?,?,?,?)",
                             (n, n, file_name, local_path, "https://r2.example.com/0.webp" if n == "0" else None))
                conn.execute("""INSERT INTO meme_entries(key,attachment_id,source_message_id,quote_text,
                    pairing_method,confidence,status) VALUES(?,?,?,'原台詞','test',1,'ready')""", (f"meme_{n}", n, n))
            conn.commit()
        self.client = create_app(db_path=self.db).test_client()

    def request(self, method, url, **kwargs):
        response = getattr(self.client, method)(url, **kwargs)
        self.addCleanup(response.close)
        return response

    def entry(self, key="meme_0"):
        response = self.request("get", f"/api/entries/{key}")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def test_詳情附上公開設定(self):
        item = self.entry()
        self.assertEqual(item["publish_selected"], 0)
        self.assertIsNone(item["public_original_url"])
        self.assertEqual(item["r2_url"], "https://r2.example.com/0.webp")

    def test_一次儲存欄位與公開設定(self):
        response = self.request("patch", "/api/entries/meme_0", json={
            "quote_text": "新台詞", "publish_selected": True,
            "public_original_url": "https://img.example.com/a.png"})
        self.assertEqual(response.status_code, 200)
        saved = response.get_json()
        self.assertEqual((saved["quote_text"], saved["publish_selected"]), ("新台詞", 1))
        self.assertEqual(saved["public_original_url"], "https://img.example.com/a.png")
        item = self.entry()
        self.assertEqual((item["quote_text"], item["publish_selected"]), ("新台詞", 1))
        self.assertTrue(item["public_id"])
        self.assertEqual(item["public_original_url"], "https://img.example.com/a.png")

    def test_只改公開設定也可以儲存並清空原圖網址(self):
        self.request("patch", "/api/entries/meme_0", json={"public_original_url": "https://img.example.com/a.png"})
        response = self.request("patch", "/api/entries/meme_0", json={"publish_selected": True, "public_original_url": None})
        self.assertEqual(response.status_code, 200)
        item = self.entry()
        self.assertEqual((item["publish_selected"], item["public_original_url"], item["quote_text"]), (1, None, "原台詞"))

    def test_公開設定不合法時欄位也不寫入(self):
        for key, body in (("meme_0", {"quote_text": "新台詞", "public_original_url": "http://img.example.com/a.png"}),
                          ("meme_v", {"quote_text": "新台詞", "publish_selected": True}),
                          ("meme_0", {"quote_text": "新台詞", "publish_selected": "yes"})):
            with self.subTest(body=body):
                response = self.request("patch", f"/api/entries/{key}", json=body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()["error"]["code"], "invalid_request")
                item = self.entry(key)
                self.assertEqual((item["quote_text"], item["publish_selected"]), ("原台詞", 0))

    def test_欄位不合法時公開設定也不寫入(self):
        response = self.request("patch", "/api/entries/meme_0", json={"tags": 123, "publish_selected": True})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.entry()["publish_selected"], 0)

    def test_不存在的條目回_404(self):
        response = self.request("patch", "/api/entries/nope", json={"publish_selected": True})
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
