"""本機發布選擇與一致快照匯出；圖片處理僅在本模組執行。"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import logging
import time
import os
import re
from pathlib import Path
import shutil
import sqlite3
import tempfile
import uuid

from PIL import Image, UnidentifiedImageError

from . import settings
from .db import connect
from .public_data import SCHEMA, SCHEMA_VERSION, open_readonly
from .releases import digest, validate, version_name
from .search import NORMALIZATION_VERSION
from .paths import resolve_local
from .r2 import R2Config, R2Error, store_from_env
from .renditions import PRESETS, UNSUPPORTED_SUFFIXES, ensure_web_rendition, is_video, render_webp
from .urls import original_url
from .publication_cache import CACHE_FORMAT, PILLOW_VERSION, PublicationCache, fingerprint

ROOT = settings.ROOT
_DEFAULT_STORE = object()  # 代表「由環境變數建立 R2 儲存」
log = logging.getLogger(__name__)
log.setLevel(logging.INFO)
log.propagate = False
if not log.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    log.addHandler(handler)


SELECTION_FIELDS = {"publish_selected", "public_original_url"}


def prepare_selection(conn, key, data):
    """驗證公開設定並回傳待寫入的內容；不寫入資料庫，讓呼叫端與其他欄位放在同一個交易。"""
    if not isinstance(data, dict) or set(data) - SELECTION_FIELDS or not data:
        raise ValueError("僅接受 publish_selected 與 public_original_url")
    if "publish_selected" in data and not isinstance(data["publish_selected"], bool):
        raise ValueError("publish_selected 必須為布林值")
    url = original_url(data["public_original_url"]) if "public_original_url" in data else None
    row = conn.execute("""SELECT e.attachment_id, e.public_id, a.file_name, a.local_path FROM meme_entries e
        LEFT JOIN attachments a ON a.id=e.attachment_id WHERE e.key=?""", (key,)).fetchone()
    if row is None:
        raise KeyError(key)
    if data.get("publish_selected") is True and is_video(row[2], row[3]):
        raise ValueError("影片不提供公開")
    plan = {"attachment_id": row[0]}
    if "publish_selected" in data:
        plan["publish_selected"] = data["publish_selected"]
    if "public_original_url" in data:
        plan["public_original_url"] = url
    return plan


def apply_selection(conn, key, plan):
    """寫入 prepare_selection 的結果；不自行提交，由呼叫端的交易負責。"""
    if "publish_selected" in plan:
        conn.execute("UPDATE meme_entries SET publish_selected=?,public_id=COALESCE(public_id,?) WHERE key=?",
                     (int(plan["publish_selected"]), uuid.uuid4().hex, key))
    if "public_original_url" in plan:
        conn.execute("UPDATE attachments SET public_original_url=? WHERE id=?",
                     (plan["public_original_url"], plan["attachment_id"]))


def update_selection(conn, key, data):
    plan = prepare_selection(conn, key, data)
    with conn:
        apply_selection(conn, key, plan)
    return selection(conn, key)


BULK_FILTER_KEYS = {"q", "field", "tag", "status", "favorite", "missing_image", "no_tags", "published", "pending_suggestions"}
MAX_BULK_KEYS = 5000


def bulk_update_selection(conn, *, selected, keys=None, filters=None, dry_run=False):
    """批次設定 publish_selected；發布的項目一律確保有 public_id。"""
    from .queries import query_entries
    if not isinstance(selected, bool):
        raise ValueError("publish_selected 必須為布林值")
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run 必須為布林值")
    if (keys is None) == (filters is None):
        raise ValueError("必須且只能指定 keys 或 filter 其中之一")
    if keys is not None:
        if not isinstance(keys, (list, tuple)) or not keys:
            raise ValueError("keys 必須為非空陣列")
        if any(not isinstance(k, str) or not k for k in keys):
            raise ValueError("keys 的每個項目必須為非空字串")
        keys = list(dict.fromkeys(keys))
        if len(keys) > MAX_BULK_KEYS:
            raise ValueError(f"一次最多處理 {MAX_BULK_KEYS} 筆，請分批或縮小範圍")
        existing = {r[0] for r in conn.execute(
            f"SELECT key FROM meme_entries WHERE key IN ({','.join('?' * len(keys))})", keys)}
        found = [k for k in keys if k in existing]
        missing = [k for k in keys if k not in existing]
    else:
        if not isinstance(filters, dict):
            raise ValueError("filter 必須為物件")
        unknown = set(filters) - BULK_FILTER_KEYS
        if unknown:
            raise ValueError(f"不支援的篩選欄位：{', '.join(sorted(map(str, unknown)))}")
        if any(v is not None and not isinstance(v, (str, bool)) for v in filters.values()):
            raise ValueError("篩選值必須為字串、布林值或 null")
        args = {k: v for k, v in filters.items() if v is not None}
        _, total = query_entries(conn, args, 1, 1)
        if total > MAX_BULK_KEYS:
            raise ValueError(f"符合 {total} 筆，超過單次上限 {MAX_BULK_KEYS}，請縮小篩選條件")
        rows, _ = query_entries(conn, args, 1, max(total, 1))
        found = list(dict.fromkeys(r["key"] for r in rows))
        missing = []
    current = {}
    for i in range(0, len(found), 500):
        chunk = found[i:i + 500]
        current.update(conn.execute(
            f"SELECT key,publish_selected FROM meme_entries WHERE key IN ({','.join('?' * len(chunk))})", chunk))
    # 影片不公開：批次「設為公開」時自動略過，避免整批匯出因為影片而失敗。
    skipped_videos = []
    if selected and found:
        videos = set()
        for i in range(0, len(found), 500):
            chunk = found[i:i + 500]
            videos.update(r[0] for r in conn.execute(
                f"""SELECT e.key, a.file_name, a.local_path FROM meme_entries e JOIN attachments a ON a.id=e.attachment_id
                    WHERE e.key IN ({','.join('?' * len(chunk))})""", chunk) if is_video(r[1], r[2]))
        skipped_videos = [k for k in found if k in videos]
        found = [k for k in found if k not in videos]
    changed = sum(1 for k in found if bool(current.get(k)) != selected)
    if not dry_run and found:
        with conn:
            conn.executemany(
                "UPDATE meme_entries SET publish_selected=?, public_id=COALESCE(public_id, ?) WHERE key=?",
                [(int(selected), uuid.uuid4().hex, k) for k in found])
    return {"publish_selected": selected, "matched": len(found), "changed": changed,
            "missing": missing, "dry_run": dry_run, "sample": found[:20], "skipped_videos": skipped_videos}


def selection(conn, key):
    row = conn.execute("""SELECT e.publish_selected,e.public_id,a.public_original_url,a.r2_url
        FROM meme_entries e JOIN attachments a ON a.id=e.attachment_id WHERE e.key=?""", (key,)).fetchone()
    if row is None:
        raise KeyError(key)
    return {"publish_selected": bool(row[0]), "public_id": row[1], "public_original_url": row[2], "r2_url": row[3]}


@contextmanager
def snapshot(db_path):
    with tempfile.TemporaryDirectory(prefix="anime-publish-") as tmp:
        path = Path(tmp) / "source.sqlite3"
        with closing(open_readonly(Path(db_path))) as src, closing(sqlite3.connect(path)) as dst:
            src.backup(dst)
        with closing(open_readonly(path)) as conn:
            yield conn


def selected_rows(conn):
    return conn.execute("""SELECT e.*,a.thumbnail_path,a.public_original_url,
        a.local_path,a.file_name,a.r2_url FROM meme_entries e
        JOIN attachments a ON a.id=e.attachment_id WHERE e.publish_selected=1 ORDER BY e.key""").fetchall()


def thumbnail_path(row):
    path = resolve_local(row["thumbnail_path"], "THUMBNAIL")
    if path is None:
        raise ValueError("縮圖路徑無效")
    return path


def local_original(row):
    """回傳可用的本地原圖路徑；不存在、路徑無效或為 GIF／影片時回傳 None。"""
    for value in (row["file_name"], row["local_path"]):
        if Path(value or "").suffix.lower() in UNSUPPORTED_SUFFIXES:
            return None
    path = resolve_local(row["local_path"], "ATTACHMENT")
    if path is None or not Path(path).is_file():
        return None
    return Path(path)


def _decodable(path):
    try:
        with Image.open(path) as image:
            image.load()
        return True
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


def _thumbnail_source(row, cache=None, original=None):
    """公開縮圖來源：優先本地原圖，其次既有縮圖；皆不可用時回傳 None。"""
    original = original or local_original(row)
    decode = (lambda path: cache.decodable(path, _decodable)) if cache else _decodable
    if original is not None and decode(original):
        return original
    if row["thumbnail_path"]:
        try:
            path = thumbnail_path(row)
        except ValueError:
            return None
        if path.is_file() and decode(path):
            return path
    return None


def _media_paths(row, cache=None):
    """回傳 (本地原圖, 公開縮圖來源)。

    一次匯出會檢查兩次再產縮圖；同一次執行內以 cache 記住結果，不重複存取檔案系統。
    鍵包含路徑欄位本身，兩次快照之間路徑若被改動就會重新判斷。
    """
    key = (row["local_path"], row["file_name"], row["thumbnail_path"])
    if cache is not None and key in cache.sources:
        return cache.sources[key]
    original = local_original(row)
    result = original, _thumbnail_source(row, cache, original)
    if cache is not None:
        cache.sources[key] = result
    return result


def check(conn, *, r2_enabled=False, cache=None):
    report = {"valid": True, "count": 0, "items": [], "errors": [],
              "warnings": ["請人工確認圖片內容及公開文字；自動檢查不保證內容合規。"]}
    if r2_enabled:
        report["warnings"].append("匯出時會為尚無外部原圖的項目產生 720P 大圖，並將缺少的檔案上傳至 R2。")
    for row in selected_rows(conn):
        errors, warnings = [], []
        if is_video(row["file_name"], row["local_path"]):
            errors.append("影片不提供公開，請取消勾選")
        if row["status"] != "ready":
            errors.append("尚非 ready")
        if not row["public_id"]:
            errors.append("缺少公開 ID，請重新設定公開選擇")
        visible = [row[name] or "" for name in ("display_title", "speaker", "anime_title", "quote_text")]
        visible.extend(r[0] for r in conn.execute("SELECT tag_name FROM entry_tags WHERE entry_key=?", (row["key"],)))
        visible.extend(r[0] for r in conn.execute("SELECT alias_text FROM entry_search_aliases WHERE entry_key=?", (row["key"],)))
        if any(re.search(r"(?i)(?:file://|[a-z]:[\\/]|(?:^|\s)/(?:Users|home|data|mnt|app)/)", value) for value in visible):
            errors.append("公開搜尋文字疑似包含本地路徑，請人工檢查並修正")
        try:
            original_url(row["public_original_url"] or row["r2_url"])
        except ValueError as exc:
            errors.append(str(exc))
        original, source = _media_paths(row, cache)
        if not row["public_original_url"] and not row["r2_url"]:
            if not r2_enabled or original is None:
                warnings.append("僅發布縮圖，無外部原圖")
        if source is None:
            errors.append("縮圖不存在或無法解碼")
        report["items"].append({"key": row["key"], "errors": errors, "warnings": warnings})
        report["valid"] = report["valid"] and not errors
        report["count"] += 1
    if not report["count"]:
        report["warnings"].append("發布集合為空，啟用後公開站將沒有圖片。")
    return report


def check_database(db_path, *, force=False):
    started = time.perf_counter()
    operation_id = uuid.uuid4().hex[:12]
    log.info('publication_check_started id=%s full=%s', operation_id, force)
    try:
        r2_enabled = R2Config.from_env() is not None
        config_error = None
    except ValueError as exc:
        r2_enabled, config_error = False, str(exc)
    with closing(PublicationCache(db_path, force=force)) as cache:
        with snapshot(db_path) as conn:
            report = check(conn, r2_enabled=r2_enabled, cache=cache)
        report['media_validation'] = dict(cache.stats)
    if config_error:
        report["errors"].append(config_error)
        report["valid"] = False
    report['duration_seconds'] = round(time.perf_counter()-started, 3)
    log.info('publication_check_finished id=%s count=%s valid=%s seconds=%s media=%s',
             operation_id, report['count'], report['valid'], report['duration_seconds'], cache.stats)
    return report


def prepare_public_media(db_path, store, *, web_dir=None, cache=None):
    """為發布選取且無手動原圖網址的項目產生 720P 並上傳 R2；可重複執行。"""
    web_dir = web_dir or settings.web_dir()
    summary = {"uploaded": 0, "reused": 0, "skipped": 0, "errors": [], "warnings": []}
    with closing(connect(db_path)) as conn:
        rows = conn.execute("""SELECT e.key,a.id,a.r2_key,a.r2_url,a.local_path,a.web_path,a.web_sha256 FROM meme_entries e
            JOIN attachments a ON a.id=e.attachment_id
            WHERE e.publish_selected=1 AND COALESCE(a.public_original_url,'')='' ORDER BY e.key""").fetchall()
        for row in rows:
            key = row["key"]
            try:
                force = hit = False
                original = resolve_local(row['local_path'], 'ATTACHMENT') if row['local_path'] else None
                signature = None
                if cache and original and cache.exists(original):
                    # 720P 綁定附件自己的 web_path，所以仍以原圖路徑為鍵；簽章只看內容。
                    before, content = cache.observe(original)
                    signature = [CACHE_FORMAT, PILLOW_VERSION, content, vars(PRESETS['web'])]
                    hit = cache.get('web', original, signature) is not None
                    force = not hit
                if hit and row['web_sha256'] and row['r2_url'] and row['r2_key'] == store.key_for(row['web_sha256']):
                    # 原圖沒變且 R2 已有同一份 720P：只確認本機 720P 還在，不重讀、不重算雜湊。
                    web = resolve_local(row['web_path'], 'WEB') if row['web_path'] else None
                    if web is not None and os.path.isfile(web):
                        summary["reused"] += 1
                        continue
                path, sha = ensure_web_rendition(conn, row["id"], web_dir=web_dir, force=force)
                if digest(path) != sha:
                    path, sha = ensure_web_rendition(conn, row['id'], web_dir=web_dir, force=True)
                if signature and not hit:
                    if fingerprint(original) != before:
                        raise ValueError('圖片在轉檔期間變動，請重試')
                    cache.put('web', original, signature, True)
                object_key = store.key_for(sha)
                if row["r2_key"] == object_key and row["r2_url"]:
                    conn.commit()
                    summary["reused"] += 1
                    continue
                data = Path(path).read_bytes()
                store.upload_if_missing(object_key, data)
                conn.execute("UPDATE attachments SET r2_key=?, r2_url=? WHERE id=?",
                             (object_key, store.public_url(object_key), row["id"]))
                conn.commit()
                summary["uploaded"] += 1
            except (ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
                conn.rollback()
                summary["skipped"] += 1
                summary["warnings"].append({"key": key, "warning": str(exc) or "無法產生 720P 大圖"})
            except (R2Error, OSError) as exc:
                conn.rollback()
                summary["errors"].append({"key": key, "error": str(exc) or type(exc).__name__})
    return summary


@contextmanager
def export_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    path = root / ".export.lock"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise ValueError("已有匯出執行中；若前次異常退出，確認無匯出程序後才移除 .export.lock") from exc
    try:
        os.close(fd)
        yield
    finally:
        path.unlink(missing_ok=True)


def purge_releases(db_path, root, *, store=_DEFAULT_STORE, keep_recent=0, dry_run=False):
    """徹底撤回：刪除未保留的舊版本、只被它們用到的縮圖，以及不再需要的 R2 大圖。

    保留目前啟用版本，加上最近 keep_recent 個可通過驗證的版本。R2 只刪本程式上傳且有記錄
    （attachments.r2_key）、位於設定前綴底下，而且沒有被保留版本引用、也沒有仍勾選公開的項目使用的物件；
    絕不列出或刪除 bucket 裡的其他檔案。dry_run 只回報計畫，不做任何變更。
    """
    from .releases import current_version
    root = Path(root).resolve()
    if not isinstance(keep_recent, int) or isinstance(keep_recent, bool) or not 0 <= keep_recent <= 20:
        raise ValueError("keep_recent 必須是 0 到 20 的整數")
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run 必須為布林值")
    if store is _DEFAULT_STORE:
        store = store_from_env()
    with export_lock(root):
        active = current_version(root)
        versions_dir = root / "versions"
        candidates = sorted(
            (p for p in versions_dir.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")),
            key=lambda p: p.stat().st_mtime_ns, reverse=True) if versions_dir.exists() else []
        kept, manifests = [active], {active: validate(root, active)}
        for folder in candidates:
            if len(kept) > keep_recent or folder.name == active:
                continue
            try:
                manifests[folder.name] = validate(root, folder.name)
                kept.append(folder.name)
            except (ValueError, OSError):
                continue  # 無法驗證（例如舊結構版本）的版本不保留
        removed_versions = [p.name for p in candidates if p.name not in kept]

        used_media = set().union(*(m["media"] for m in manifests.values()))
        media_dir = root / "media"
        removed_media = sorted(p.name for p in media_dir.glob("*.webp")
                               if not p.is_symlink() and p.name not in used_media) if media_dir.exists() else []

        kept_urls = set()
        for version in kept:
            with closing(open_readonly(versions_dir / version / "public.sqlite3")) as conn:
                kept_urls.update(r[0] for r in conn.execute("SELECT original_url FROM entries WHERE original_url IS NOT NULL"))

        r2_plan, r2_skipped = [], []
        with closing(connect(db_path)) as conn:
            rows = conn.execute("""SELECT a.id, a.r2_key, a.r2_url,
                    EXISTS(SELECT 1 FROM meme_entries e WHERE e.attachment_id=a.id AND e.publish_selected=1) AS selected
                FROM attachments a WHERE a.r2_key IS NOT NULL AND a.r2_key != ''""").fetchall()
            # 內容相同的圖會共用同一個物件鍵；只要有任一附件仍需要，就不刪。
            needed_keys = {r["r2_key"] for r in rows if r["selected"] or r["r2_url"] in kept_urls}
            for r in rows:
                if r["selected"] or r["r2_url"] in kept_urls or r["r2_key"] in needed_keys:
                    continue
                if store is None or not store.owns(r["r2_key"]):
                    r2_skipped.append(r["r2_url"])
                    continue
                r2_plan.append({"attachment_id": r["id"], "key": r["r2_key"], "url": r["r2_url"]})

            result = {"active": active, "kept_versions": kept, "removed_versions": removed_versions,
                      "removed_media": len(removed_media), "r2_deleted": [p["url"] for p in r2_plan],
                      "r2_skipped": r2_skipped, "errors": [], "dry_run": dry_run}
            if dry_run:
                return result

            for name in removed_versions:
                try:
                    shutil.rmtree(versions_dir / name)
                except OSError as exc:
                    result["errors"].append(f"版本 {name} 刪除失敗：{type(exc).__name__}")
            for name in removed_media:
                try:
                    (media_dir / name).unlink()
                except OSError as exc:
                    result["errors"].append(f"縮圖 {name} 刪除失敗：{type(exc).__name__}")
            deleted = []
            for item in r2_plan:
                try:
                    store.delete(item["key"])
                except (R2Error, ValueError) as exc:
                    result["errors"].append(f"R2 {item['key']} 刪除失敗：{exc}")
                    continue
                deleted.append(item)
                conn.execute("UPDATE attachments SET r2_key=NULL, r2_url=NULL WHERE id=? AND r2_key=?",
                             (item["attachment_id"], item["key"]))
                conn.commit()
            result["r2_deleted"] = sorted({item["url"] for item in deleted})
            return result


def prune_local_releases(root, *, keep_previous=settings.LOCAL_RELEASES_KEEP_PREVIOUS, verified=None):
    """本機發布目錄只留目前啟用版本＋其他最新 keep_previous 版，連同不再引用的縮圖與舊版檢查報告。

    只清本機目錄，不碰 R2、VPS 或 CDN；尚無啟用版本或保留版本驗證失敗時不刪任何東西。
    回傳被刪除的版本，清理失敗只記警告，不影響已完成的匯出。
    """
    from .releases import ReleaseMissing, prune
    root = Path(root).resolve()
    try:
        removed = prune(root, keep_recent=keep_previous, count_active=False, verified=verified)
    except ReleaseMissing:
        return []
    except (ValueError, OSError) as exc:
        log.warning('local_release_prune_failed error=%s', type(exc).__name__)
        return []
    for name in removed:
        (root / "reports" / (name + ".json")).unlink(missing_ok=True)
    if removed:
        log.info('local_release_prune removed=%s', len(removed))
    return removed


def export_release(db_path, root, *, store=_DEFAULT_STORE, keep_previous=None):
    """匯出新版本；keep_previous 為整數時，匯出成功後順便清理本機舊版本（見 prune_local_releases）。"""
    started = time.perf_counter()
    root = Path(root).resolve()
    if store is _DEFAULT_STORE:
        store = store_from_env()  # R2 設定不完整時拋出 ValueError，與其他輸入錯誤一致
    # 這次匯出已驗證過的縮圖雜湊；各版本共用同一批縮圖，清理舊版時不必再逐一重算。
    verified = {}
    with export_lock(root), closing(PublicationCache(db_path)) as cache:
        media_summary = None
        if store is not None:
            # 先離線檢查；未通過就不產圖、不上傳，避免尚未確認可公開的圖片先出現在公開 bucket。
            with snapshot(db_path) as source:
                precheck = check(source, r2_enabled=True, cache=cache)
            if precheck["valid"]:
                media_summary = prepare_public_media(db_path, store, cache=cache)
        with snapshot(db_path) as source:
            result = _export_snapshot(source, root, store is not None, media_summary, cache=cache, verified=verified)
        log.info('publication_export_finished exported=%s seconds=%.3f media=%s',
                 result['exported'], time.perf_counter()-started, cache.stats)
        if result["exported"] and keep_previous is not None:
            result["pruned_versions"] = prune_local_releases(root, keep_previous=keep_previous, verified=verified)
        return result


def _export_snapshot(source, root, r2_enabled, media_summary, cache=None, verified=None):
    report = check(source, r2_enabled=r2_enabled, cache=cache)
    upload_failed = bool(media_summary and media_summary["errors"])
    if upload_failed:
        by_key = {item["key"]: item for item in report["items"]}
        for failure in media_summary["errors"]:
            message = "R2 上傳失敗：" + failure["error"]
            if failure["key"] in by_key:
                by_key[failure["key"]]["errors"].append(message)
            else:
                report["errors"].append(failure["key"] + "：" + message)
        report["valid"] = False
    version = version_name(datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + uuid.uuid4().hex[:12])
    report['media_validation'] = dict(cache.stats)
    reports = root / "reports"
    reports.mkdir(exist_ok=True)
    (reports / (version + ".json")).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if not report["valid"]:
        return {"exported": False, "report": report, "report_id": version}
    versions, media = root / "versions", root / "media"
    versions.mkdir(exist_ok=True)
    media.mkdir(exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=versions))
    final = versions / version
    media_hashes = {}
    try:
        with closing(sqlite3.connect(staging / "public.sqlite3")) as target:
            target.executescript(SCHEMA)
            target.execute("INSERT INTO metadata VALUES(?,?,?)", (SCHEMA_VERSION, NORMALIZATION_VERSION, version))
            for row in selected_rows(source):
                # 快取只重用已通過檔案變動檢查、且成品雜湊正確的衍生圖。
                hash_value, thumb_width, thumb_height = cache.thumbnail(
                    _media_paths(row, cache)[1], media, render_webp, PRESETS['thumb'])
                filename = hash_value + ".webp"
                media_hashes[filename] = hash_value
                tags = sorted({r[0] for r in source.execute("SELECT tag_name FROM entry_tags WHERE entry_key=?", (row["key"],))})
                aliases = [r[0] for r in source.execute("SELECT alias_text FROM entry_search_aliases WHERE entry_key=? ORDER BY alias_normalized", (row["key"],))]
                excluded = settings.home_random_excluded_tags()
                tag_ids = {r[0] for r in source.execute("SELECT tag_id FROM entry_tags WHERE entry_key=? AND tag_id IS NOT NULL", (row["key"],))}
                home_random = 0 if tag_ids & set(excluded) else 1
                target.execute("INSERT INTO entries VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (row["public_id"], row["display_title"], row["speaker"], row["anime_title"], row["quote_text"],
                                json.dumps(tags, ensure_ascii=False), json.dumps(aliases, ensure_ascii=False),
                                "/media/" + filename, row["public_original_url"] or row["r2_url"], row["updated_at"],
                                thumb_width, thumb_height, row["created_at"], home_random))
                target.executemany("INSERT INTO entry_tags VALUES(?,?)", [(row["public_id"], tag) for tag in tags])
            target.commit()
        manifest = {"schema_version": SCHEMA_VERSION, "normalization_version": NORMALIZATION_VERSION,
                    "version": version, "count": report["count"], "database_sha256": digest(staging / "public.sqlite3"), "media": media_hashes}
        (staging / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        os.replace(staging, final)
        validate(root, version, verified=verified)
        report['media_validation'] = dict(cache.stats)
        (reports / (version + '.json')).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        return {"exported": True, "version": version, "report": report, "media": media_summary}
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        if final.exists():
            shutil.rmtree(final)
        raise
