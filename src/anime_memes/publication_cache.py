"""私人發布的可丟棄快取；不寫入管理庫或公開快照。"""
from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat as stat_mode
import time

from PIL import __version__ as PILLOW_VERSION

log = logging.getLogger(__name__)


# 快取簽章格式；改動簽章結構時遞增，讓舊紀錄自然失效。
CACHE_FORMAT = 2

# 是否沿用上次算好的原圖雜湊（指紋完全相同才沿用）。
# Windows 上 Python 3.12 的 st_ctime 是建立時間，覆寫檔案後再把 mtime 改回去就無從察覺，
# 所以只在 st_ctime 代表「最後變更時間」的平台（容器內的 Linux）啟用；Windows 每次都重算。
PERSIST_DIGESTS = os.name != 'nt'
# 檔案最後變更距今不到這個時間就不保存雜湊，避免算完雜湊後同一個時間刻度內又被改寫而漏判。
SETTLE_NS = 2_000_000_000


def _valid_content(value, size):
    return (isinstance(value, list) and len(value) == 2 and value[0] == size
            and isinstance(value[1], str) and len(value[1]) == 64
            and all(c in '0123456789abcdef' for c in value[1]))


def fingerprint(path):
    """檔案指紋：偵測讀取／轉檔期間檔案是否被改動，以及判斷能否沿用上次的原圖雜湊。

    st_dev、st_ino、st_ctime_ns 與絕對路徑會隨容器重建、掛載或主機/容器切換而改變，
    原圖內容卻沒變，因此不可當成解碼、縮圖、720P 的快取簽章；那些一律用內容簽章。
    指紋只用來決定「要不要重算雜湊」，變了頂多多讀一次檔，不會因此重轉圖片。
    只呼叫一次 stat：Docker Desktop 掛載 Windows 資料夾時每次檔案系統呼叫約 1 毫秒，
    resolve() 會沿路徑逐層 lstat，所以改用不碰檔案系統的 abspath。
    """
    path = os.path.abspath(path)
    stat = os.stat(path)
    return [path, stat.st_dev, stat.st_ino, stat.st_size,
            stat.st_mtime_ns, stat.st_ctime_ns]


class PublicationCache:
    def __init__(self, db_path, *, force=False):
        self.path = Path(db_path).parent / '.publication-cache.sqlite3'
        self.force = force
        self.rows = {}
        self.pending = {}
        # 以下只在這次執行內有效（每次檢查／匯出各自建立一個實例），避免同一張圖重複存取檔案系統。
        self.observed = {}  # 絕對路徑 -> (首次指紋, 內容簽章)
        self.sources = {}   # publishing 用：媒體欄位 -> (本地原圖, 公開縮圖來源)
        self.stats = {'decoded': 0, 'validation_reused': 0, 'thumbnails_rendered': 0,
                      'thumbnails_reused': 0, 'hashed': 0, 'hash_reused': 0}
        try:
            if self.path.is_file():
                with closing(sqlite3.connect(self.path, timeout=2)) as conn:
                    self.rows = {(kind, path): json.loads(value) for kind, path, value in
                                 conn.execute('SELECT kind,path,value FROM media_cache')}
        except (sqlite3.Error, ValueError):
            log.warning('publication_cache_read_failed')

    def _lookup(self, kind, key, signature):
        value = self.rows.get((kind, key))
        if isinstance(value, dict) and value.get('signature') == signature:
            return value.get('result')
        return None

    def _store(self, kind, key, signature, result):
        value = {'signature': signature, 'result': result}
        self.rows[(kind, key)] = self.pending[(kind, key)] = value

    def get(self, kind, path, signature):
        """以來源路徑為鍵；用於結果綁定特定附件的項目（例如 720P）。"""
        return self._lookup(kind, os.path.abspath(path), signature)

    def put(self, kind, path, signature, result):
        self._store(kind, os.path.abspath(path), signature, result)

    def exists(self, path):
        """這次執行已讀過的檔案直接視為存在，其餘才 stat。"""
        return os.path.abspath(path) in self.observed or os.path.isfile(path)

    def observe(self, path):
        """回傳 (首次指紋, 內容簽章)；同一路徑在這次執行內只讀一次。

        指紋只拿來比對本次處理期間檔案有沒有變；內容簽章 [大小, SHA-256] 才可寫入快取，
        所以重建容器、重新掛載或換路徑都不會讓快取失效，內容被替換則一定失效。
        之後的呼叫沿用首次結果：只是重用快取時不讀檔，不需要再 stat；
        真的解碼或轉檔後，呼叫端仍會重新取指紋比對，檔案在中途被換掉就中止，不會寫入錯誤的快取。

        跨次執行時，指紋（路徑、裝置、檔案編號、大小、mtime、ctime）與上次完全相同，
        代表檔案從上次算雜湊後沒被寫過，直接沿用上次的雜湊，不必再讀整個檔案；
        任何一項不同（含只動到中繼資料）就重讀重算，之後是否重轉仍以內容雜湊判斷。
        完整檢查（force）一律重算。
        """
        key = os.path.abspath(path)
        seen = self.observed.get(key)
        if seen is None:
            current = fingerprint(key)
            signature = [CACHE_FORMAT, current]
            content = None
            if PERSIST_DIGESTS and not self.force:
                content = self._lookup('digest', key, signature)
            if _valid_content(content, current[3]):
                self.stats['hash_reused'] += 1
            else:
                with open(key, 'rb') as stream:
                    sha = hashlib.file_digest(stream, 'sha256').hexdigest()
                if fingerprint(key) != current:
                    raise ValueError('圖片在讀取期間變動，請重試')
                content = [current[3], sha]
                self.stats['hashed'] += 1
                if PERSIST_DIGESTS and time.time_ns() - max(current[4], current[5]) >= SETTLE_NS:
                    self._store('digest', key, signature, content)
            seen = self.observed[key] = (current, content)
        return seen

    def decodable(self, path, decode):
        before, content = self.observe(path)
        # 解碼結果只取決於內容，以內容為鍵，主機與容器路徑不同也能共用。
        key, signature = 'sha256:' + content[1], [CACHE_FORMAT, PILLOW_VERSION, content]
        if not self.force and self._lookup('decode', key, signature) is True:
            self.stats['validation_reused'] += 1
            return True
        result = decode(path)
        self.stats['decoded'] += 1
        if fingerprint(path) != before:
            raise ValueError('圖片在檢查期間變動，請重試')
        if result:
            self._store('decode', key, signature, True)
        return result

    def thumbnail(self, path, directory, render, preset):
        before, content = self.observe(path)
        key, signature = 'sha256:' + content[1], [CACHE_FORMAT, PILLOW_VERSION, content, vars(preset)]
        result = self._lookup('thumb', key, signature)
        if isinstance(result, list) and len(result) == 3:
            sha, width, height = result
            if isinstance(sha, str) and len(sha) == 64 and all(c in '0123456789abcdef' for c in sha):
                target = directory / (sha + '.webp')
                try:
                    info = os.stat(target)
                except FileNotFoundError:
                    info = None
                # 只確認成品存在；內容雜湊由匯出最後的 releases.validate 逐一驗證，損壞仍會讓匯出失敗。
                if info is not None and stat_mode.S_ISREG(info.st_mode):
                    if info.st_mode & 0o044 != 0o044:
                        target.chmod(0o644)
                    self.stats['thumbnails_reused'] += 1
                    return sha, width, height
        data, width, height = render(path, 'thumb')
        if fingerprint(path) != before:
            raise ValueError('圖片在轉檔期間變動，請重試')
        sha = hashlib.sha256(data).hexdigest()
        target = directory / (sha + '.webp')
        if target.exists():
            if hashlib.sha256(target.read_bytes()).hexdigest() != sha:
                raise ValueError('既有媒體內容與雜湊不一致')
            if target.stat().st_mode & 0o044 != 0o044:
                target.chmod(0o644)
        else:
            from .renditions import write_atomic
            # 公開 Nginx (UID 101) 與產圖程序 (UID 10001) 不同；成品需可跨帳號讀取。
            write_atomic(target, data, mode=0o644)
        self._store('thumb', key, signature, [sha, width, height])
        self.stats['thumbnails_rendered'] += 1
        return sha, width, height

    def close(self):
        if not self.pending:
            return
        try:
            with closing(sqlite3.connect(self.path, timeout=2)) as conn:
                conn.execute('CREATE TABLE IF NOT EXISTS media_cache(kind TEXT,path TEXT,value TEXT,PRIMARY KEY(kind,path))')
                conn.executemany('INSERT OR REPLACE INTO media_cache VALUES(?,?,?)',
                                 [(kind, path, json.dumps(value)) for (kind, path), value in self.pending.items()])
                conn.commit()
        except (sqlite3.Error, OSError):
            log.warning('publication_cache_write_failed')
