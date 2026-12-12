from contextlib import closing
import os
import shutil
import unittest
from unittest.mock import patch

from PIL import Image
import test_publication_media as fixtures
from src.anime_memes import publishing as p
from src.anime_memes.public_data import open_readonly
from src.anime_memes import publication_cache as pc
from src.anime_memes import releases as rel
from src.anime_memes.publication_cache import PublicationCache


class PublicationCacheTest(unittest.TestCase):
    setUp = fixtures.PublicationMediaTest.setUp
    add = fixtures.PublicationMediaTest.add
    public_rows = fixtures.PublicationMediaTest.public_rows

    def select(self):
        p.update_selection(self.conn, 'meme_0', {'publish_selected': True})

    def test_check_reuses_and_full_decodes(self):
        self.select()
        self.assertEqual(p.check_database(self.db)['media_validation']['decoded'], 1)
        self.assertEqual(p.check_database(self.db)['media_validation']['decoded'], 0)
        self.assertEqual(p.check_database(self.db, force=True)['media_validation']['decoded'], 1)

    def test_metadata_only_reuses_thumbnail_and_updates_snapshot(self):
        self.select()
        first = p.export_release(self.db, self.releases, store=None)
        self.conn.execute("UPDATE meme_entries SET quote_text='new caption' WHERE key='meme_0'")
        self.conn.commit()
        with patch.object(p, 'render_webp', side_effect=AssertionError('must reuse')):
            second = p.export_release(self.db, self.releases, store=None)
        self.assertEqual(second['report']['media_validation']['decoded'], 0)
        self.assertEqual(second['report']['media_validation']['thumbnails_reused'], 1)
        self.assertEqual(self.public_rows(first['version'])[0][1], self.public_rows(second['version'])[0][1])
        with closing(open_readonly(self.releases/'versions'/second['version']/'public.sqlite3')) as c:
            self.assertEqual(c.execute('SELECT quote_text FROM entries').fetchone()[0], 'new caption')

    def test_replacement_with_preserved_size_and_mtime_invalidates(self):
        self.select()
        Image.new('RGB', (80, 60), 'blue').save(self.original, format='BMP')
        first = p.export_release(self.db, self.releases, store=None)
        old = self.original.stat()
        Image.new('RGB', (80, 60), 'red').save(self.original, format='BMP')
        os.utime(self.original, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertEqual(self.original.stat().st_size, old.st_size)
        second = p.export_release(self.db, self.releases, store=None)
        self.assertEqual(second['report']['media_validation']['decoded'], 1)
        self.assertNotEqual(self.public_rows(first['version'])[0][1], self.public_rows(second['version'])[0][1])

    def test_removed_derivative_regenerates_and_corrupt_derivative_fails(self):
        self.select()
        first = p.export_release(self.db, self.releases, store=None)
        target = self.releases/'media'/self.public_rows(first['version'])[0][1].split('/')[-1]
        target.unlink()
        second = p.export_release(self.db, self.releases, store=None)
        self.assertEqual(second['report']['media_validation']['thumbnails_rendered'], 1)
        target.write_bytes(b'bad')
        with self.assertRaises(ValueError):p.export_release(self.db, self.releases, store=None)

    def test_corrupt_cache_is_disposable(self):
        self.select()
        (self.db.parent/'.publication-cache.sqlite3').write_bytes(b'bad')
        self.assertTrue(p.check_database(self.db)['valid'])

    def test_changed_source_updates_r2_and_720p(self):
        self.select()
        store = fixtures.FakeStore()
        first = p.export_release(self.db, self.releases, store=store)
        Image.new('RGB', (1920, 1080), 'red').save(self.original)
        second = p.export_release(self.db, self.releases, store=store)
        self.assertEqual(len(store.uploads), 2)
        self.assertNotEqual(self.public_rows(first['version'])[0][0], self.public_rows(second['version'])[0][0])

    def test_unchanged_source_reuses_720p_and_r2(self):
        self.select()
        store = fixtures.FakeStore()
        p.export_release(self.db, self.releases, store=store)
        with patch.object(p, 'ensure_web_rendition', wraps=p.ensure_web_rendition) as ensure:
            second = p.export_release(self.db, self.releases, store=store)
        self.assertEqual(len(store.uploads), 1)
        ensure.assert_not_called()  # 原圖沒變且 R2 已有同一份 720P，不必重建
        self.assertEqual(second['media']['reused'], 1)

    def test_validation_rules_invalidate(self):
        self.select()
        p.check_database(self.db)
        with patch('src.anime_memes.publication_cache.PILLOW_VERSION', 'changed'):
            self.assertEqual(p.check_database(self.db)['media_validation']['decoded'], 1)

    def test_changed_fields_still_block_publication(self):
        self.select()
        p.check_database(self.db)
        self.conn.execute("UPDATE meme_entries SET status='needs_review' WHERE key='meme_0'")
        self.conn.commit()
        report = p.check_database(self.db)
        self.assertFalse(report['valid'])
        self.assertEqual(report['media_validation']['decoded'], 0)

    def test_remount_metadata_change_keeps_cache(self):
        # 重建容器會改變 st_dev／st_ino／st_ctime_ns 與掛載路徑，但原圖內容沒變，不可整批重轉。
        self.select()
        store = fixtures.FakeStore()
        p.export_release(self.db, self.releases, store=store)
        real = pc.fingerprint

        def remounted(path):
            fp = real(path)
            return ['/remounted' + fp[0], fp[1] + 1, fp[2] + 1, fp[3], fp[4], fp[5] + 10**12]

        with patch.object(pc, 'fingerprint', remounted), patch.object(p, 'fingerprint', remounted),                 patch.object(p, 'ensure_web_rendition', wraps=p.ensure_web_rendition) as ensure,                 patch.object(p, 'render_webp', side_effect=AssertionError('must reuse')):
            second = p.export_release(self.db, self.releases, store=store)
        ensure.assert_not_called()  # 原圖沒變且 R2 已有同一份 720P，不必重建
        self.assertEqual(second['report']['media_validation']['decoded'], 0)
        self.assertEqual(second['report']['media_validation']['thumbnails_reused'], 1)
        self.assertEqual(second['report']['media_validation']['thumbnails_rendered'], 0)
        self.assertEqual(len(store.uploads), 1)

    def test_same_content_at_other_path_reuses_decode_and_thumbnail(self):
        # 主機與容器看到的絕對路徑不同；解碼與縮圖只取決於內容，應可共用。
        media = self.root / 'media'
        media.mkdir()
        preset = p.PRESETS['thumb']
        with closing(PublicationCache(self.db)) as cache:
            self.assertTrue(cache.decodable(self.original, p._decodable))
            first = cache.thumbnail(self.original, media, p.render_webp, preset)
        moved = self.root / 'mounted' / 'big.png'
        moved.parent.mkdir()
        shutil.copy(self.original, moved)
        with closing(PublicationCache(self.db)) as cache:
            self.assertTrue(cache.decodable(moved, lambda path: self.fail('must reuse decode')))
            again = cache.thumbnail(moved, media, lambda *a: self.fail('must reuse thumbnail'), preset)
            self.assertEqual(cache.stats['validation_reused'], 1)
            self.assertEqual(cache.stats['thumbnails_reused'], 1)
        self.assertEqual(first, again)

    def test_export_reads_each_source_once(self):
        # 一次匯出會檢查兩次再產縮圖；同一張原圖只取一次指紋（讀檔前後各一次），不再每個階段重複 stat。
        self.select()
        store = fixtures.FakeStore()
        p.export_release(self.db, self.releases, store=store)
        real, calls = pc.fingerprint, []
        def counting(path):
            calls.append(path)
            return real(path)
        with patch.object(pc, 'fingerprint', counting), patch.object(p, 'fingerprint', counting), \
                patch.object(pc, 'PERSIST_DIGESTS', False):
            second = p.export_release(self.db, self.releases, store=store)
        self.assertEqual(second['report']['media_validation']['thumbnails_reused'], 1)
        self.assertEqual(len(calls), 2)

    def test_missing_local_720p_regenerates_on_cache_hit(self):
        self.select()
        store = fixtures.FakeStore()
        p.export_release(self.db, self.releases, store=store)
        web = next(self.web.glob('*.webp'))
        web.unlink()
        with patch.object(p, 'ensure_web_rendition', wraps=p.ensure_web_rendition) as ensure:
            second = p.export_release(self.db, self.releases, store=store)
        ensure.assert_called_once()
        self.assertFalse(ensure.call_args.kwargs['force'])
        self.assertTrue(web.is_file())
        self.assertEqual(second['media']['reused'], 1)
        self.assertEqual(len(store.uploads), 1)

    def test_prune_hashes_shared_media_once(self):
        # 保留的各版本共用同一批縮圖；匯出加清理時同一張縮圖只重算一次雜湊。
        self.select()
        first = p.export_release(self.db, self.releases, store=None)
        rel.activate(self.releases, first['version'])
        p.export_release(self.db, self.releases, store=None)
        real, media = rel.digest, []
        def counting(path):
            if path.parent.name == 'media':
                media.append(path.name)
            return real(path)
        with patch.object(rel, 'digest', counting):
            third = p.export_release(self.db, self.releases, store=None, keep_previous=3)
        self.assertEqual(third['pruned_versions'], [])
        self.assertEqual(len(media), 1)
        for version in (first['version'], third['version']):
            rel.validate(self.releases, version)


class PersistedDigestTest(unittest.TestCase):
    """跨次執行沿用原圖雜湊：指紋完全相同才沿用，任何一項不同就重讀重算。"""
    setUp = fixtures.PublicationMediaTest.setUp
    add = fixtures.PublicationMediaTest.add
    public_rows = fixtures.PublicationMediaTest.public_rows
    select = PublicationCacheTest.select

    def media(self, result):
        return result['report']['media_validation']

    def export(self):
        return p.export_release(self.db, self.releases, store=None)

    def test_unchanged_fingerprint_skips_reading_source(self):
        self.select()
        with patch.object(pc, 'PERSIST_DIGESTS', True), patch.object(pc, 'SETTLE_NS', 0):
            self.assertEqual(self.media(self.export())['hashed'], 1)
            real, calls = pc.fingerprint, []
            def counting(path):
                calls.append(path)
                return real(path)
            with patch.object(pc, 'fingerprint', counting), patch.object(p, 'fingerprint', counting):
                second = self.media(self.export())
        self.assertEqual((second['hashed'], second['hash_reused']), (0, 1))
        self.assertEqual((second['decoded'], second['thumbnails_reused']), (0, 1))
        self.assertEqual(len(calls), 1)  # 沒讀檔，不需要讀完再取一次指紋

    def test_metadata_only_change_rehashes_without_rerender(self):
        # 像 11/27 那樣只有 ctime 等中繼資料變了：重算雜湊，但內容沒變，不重新解碼或轉縮圖。
        self.select()
        with patch.object(pc, 'PERSIST_DIGESTS', True), patch.object(pc, 'SETTLE_NS', 0):
            self.export()
            real = pc.fingerprint
            def touched(path):
                fp = real(path)
                return fp[:5] + [fp[5] + 1]
            with patch.object(pc, 'fingerprint', touched), patch.object(p, 'fingerprint', touched), \
                    patch.object(p, 'render_webp', side_effect=AssertionError('must reuse')):
                second = self.media(self.export())
        self.assertEqual((second['hashed'], second['hash_reused']), (1, 0))
        self.assertEqual((second['decoded'], second['thumbnails_reused']), (0, 1))

    def test_rewritten_source_is_rehashed_and_rerendered(self):
        self.select()
        with patch.object(pc, 'PERSIST_DIGESTS', True), patch.object(pc, 'SETTLE_NS', 0):
            first = self.export()
            old = self.original.stat()
            Image.new('RGB', (80, 60), 'purple').save(self.original, format='PNG')
            os.utime(self.original, ns=(old.st_atime_ns, old.st_mtime_ns + 10**9))
            second = self.export()
        self.assertEqual(self.media(second)['hashed'], 1)
        self.assertEqual(self.media(second)['decoded'], 1)
        self.assertEqual(self.media(second)['thumbnails_rendered'], 1)
        self.assertNotEqual(self.public_rows(first['version'])[0][1], self.public_rows(second['version'])[0][1])

    def test_full_check_always_rehashes(self):
        self.select()
        with patch.object(pc, 'PERSIST_DIGESTS', True), patch.object(pc, 'SETTLE_NS', 0):
            self.assertEqual(p.check_database(self.db)['media_validation']['hashed'], 1)
            self.assertEqual(p.check_database(self.db)['media_validation']['hash_reused'], 1)
            self.assertEqual(p.check_database(self.db, force=True)['media_validation']['hashed'], 1)

    def test_recently_changed_source_is_not_persisted(self):
        # 剛寫入的檔案可能在同一個時間刻度內再被改寫，先不保存雜湊，下次照樣重算。
        self.select()
        with patch.object(pc, 'PERSIST_DIGESTS', True), patch.object(pc, 'SETTLE_NS', 10**18):
            self.export()
            self.assertEqual(self.media(self.export())['hashed'], 1)

    def test_disabled_platform_always_rehashes(self):
        # Windows 的 st_ctime 是建立時間，無法察覺「覆寫後把 mtime 改回去」，所以每次都重算。
        self.select()
        with patch.object(pc, 'PERSIST_DIGESTS', False), patch.object(pc, 'SETTLE_NS', 0):
            self.export()
            self.assertEqual(self.media(self.export())['hashed'], 1)

    @unittest.skipIf(os.name == 'nt', 'Windows 的 st_ctime 是建立時間，這個平台本來就不沿用雜湊')
    def test_overwrite_with_preserved_size_and_mtime_rehashes(self):
        # 覆寫內容、大小相同、mtime 改回原值：只能靠 ctime 察覺，必須重算並重轉。
        self.select()
        Image.new('RGB', (80, 60), 'blue').save(self.original, format='BMP')
        with patch.object(pc, 'PERSIST_DIGESTS', True), patch.object(pc, 'SETTLE_NS', 0):
            first = self.export()
            old = self.original.stat()
            Image.new('RGB', (80, 60), 'red').save(self.original, format='BMP')
            os.utime(self.original, ns=(old.st_atime_ns, old.st_mtime_ns))
            self.assertEqual(self.original.stat().st_size, old.st_size)
            second = self.export()
        self.assertEqual(self.media(second)['hashed'], 1)
        self.assertEqual(self.media(second)['decoded'], 1)
        self.assertNotEqual(self.public_rows(first['version'])[0][1], self.public_rows(second['version'])[0][1])
