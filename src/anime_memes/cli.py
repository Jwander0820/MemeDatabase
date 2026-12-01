from __future__ import annotations

import argparse
import json
import sys
from contextlib import closing
from pathlib import Path

from . import discord_sync, settings
from .convert import convert_file
from .db import connect, init_db
from .env import load_dotenv
from .exporter import default_before, export_and_convert, incremental_after
from .ingest import ingest_fixed_export, ocr_review_entries
from .images import build_thumbnails, download_all_attachments
from .renditions import build_web_renditions
from .notion import export_notion_csv
from .review import export_review_csv, import_review_corrections
from .tagging import export_tagging_jobs, import_tagging_results
from .tags import import_llm_suggestions, import_manual_tags
from .web import run_web_app


DEFAULT_DB = settings.DEFAULT_DB


def main(argv: list[str] | None = None) -> None:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except Exception as exc:
        message = str(exc)
        for secret in (getattr(args, "token", None), settings.discord_bot_token()):
            if secret:
                message = message.replace(secret, "[REDACTED]")
        print(f"Error: {message}", file=sys.stderr)
        raise SystemExit(1) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="anime-memes", description="Local anime meme database pipeline")
    parser.add_argument("--db", default=settings.db_path())
    sub = parser.add_subparsers(required=True)

    init = sub.add_parser("init-db", help="Create or migrate the SQLite database")
    init.set_defaults(func=cmd_init_db)

    web_import = sub.add_parser("import-web-memes", help="預檢核准的網路梗圖，使用 --apply 寫入")
    web_import.add_argument("approved_jsonl", type=Path)
    web_import.add_argument("--apply", action="store_true")
    web_import.add_argument("--attachment-dir", type=Path, default=settings.attachment_dir())
    web_import.add_argument("--thumbnail-dir", type=Path, default=settings.thumbnail_dir())
    web_import.add_argument("--local-root", type=Path)
    web_import.set_defaults(func=cmd_import_web_memes)

    convert = sub.add_parser("convert", help="Prune raw DiscordChatExporter JSON")
    convert.add_argument("input_json")
    convert.add_argument("output_json", nargs="?")
    convert.set_defaults(func=cmd_convert)

    ingest = sub.add_parser("ingest", help="Import a fixed Discord export into SQLite")
    ingest.add_argument("fixed_json")
    ingest.add_argument("--channel-id", default=(settings.discord_channel_id() or ""))
    ingest.add_argument("--raw-path")
    ingest.add_argument("--attachment-dir", default=settings.attachment_dir())
    ingest.add_argument("--tag-rules", default=settings.tag_rules())
    ingest.add_argument("--download-attachments", action="store_true")
    ingest.add_argument("--ocr", action="store_true")
    ingest.add_argument("--ocr-engine", default="paddle", choices=["paddle", "easyocr", "none"])
    ingest.add_argument("--ocr-device", default="auto", choices=["auto", "cpu", "gpu"])
    ingest.add_argument("--ocr-scope", default="all", choices=["all", "review"])
    ingest.add_argument("--ocr-confidence-threshold", type=float, default=0.7)
    ingest.set_defaults(func=cmd_ingest)

    ocr_review = sub.add_parser("ocr-review", help="Run OCR for low-confidence or review entries")
    ocr_review.add_argument("--attachment-dir", default=settings.attachment_dir())
    ocr_review.add_argument("--engine", default="paddle", choices=["paddle", "easyocr", "none"])
    ocr_review.add_argument("--device", default="auto", choices=["auto", "cpu", "gpu"])
    ocr_review.add_argument("--confidence-threshold", type=float, default=0.7)
    ocr_review.add_argument("--limit", type=int)
    ocr_review.add_argument("--download-missing", action="store_true")
    ocr_review.add_argument("--retry-failed-downloads", action="store_true")
    ocr_review.add_argument("--order", choices=["confidence", "newest", "oldest"], default="confidence")
    ocr_review.set_defaults(func=cmd_ocr_review)

    export = sub.add_parser("export-discord", help="Run DiscordChatExporter and convert to fixed JSON")
    export.add_argument("--after")
    export.add_argument("--before", default=default_before())
    export.add_argument("--incremental", action="store_true")
    export.add_argument("--raw-dir", default=settings.DEFAULT_RAW_EXPORTS)
    export.add_argument("--fixed-dir", default=settings.DEFAULT_FIXED_EXPORTS)
    export.add_argument("--channel-id", default=settings.discord_channel_id())
    export.add_argument("--token", default=settings.discord_bot_token())
    export.add_argument("--exe", default=settings.discord_chat_exporter_exe())
    export.set_defaults(func=cmd_export_discord)

    sync = sub.add_parser("sync-discord", help="Back up, incrementally export, ingest, and report special cases")
    sync.add_argument("--after")
    sync.add_argument("--before", default=default_before())
    sync.add_argument("--raw-dir", default=settings.DEFAULT_RAW_EXPORTS)
    sync.add_argument("--fixed-dir", default=settings.DEFAULT_FIXED_EXPORTS)
    sync.add_argument("--backup-dir", default=settings.DEFAULT_BACKUPS)
    sync.add_argument("--channel-id", default=settings.discord_channel_id())
    sync.add_argument("--token", default=settings.discord_bot_token())
    sync.add_argument("--exe", default=settings.discord_chat_exporter_exe())
    sync.add_argument("--skip-attachments", action="store_true")
    sync.add_argument("--skip-thumbnails", action="store_true")
    sync.set_defaults(func=cmd_sync_discord)

    sync_status = sub.add_parser("sync-status", help="Show the durable Discord incremental cursor")
    sync_status.add_argument("--channel-id", default=settings.discord_channel_id())
    sync_status.set_defaults(func=cmd_sync_status)

    notion = sub.add_parser("export-notion", help="Export Notion-ready CSV")
    notion.add_argument("--output")
    notion.set_defaults(func=cmd_export_notion)

    review = sub.add_parser("export-review", help="Export needs-review entries to an editable CSV")
    review.add_argument("--output")
    review.set_defaults(func=cmd_export_review)

    corrections = sub.add_parser("import-review-corrections", help="Import edited review CSV corrections")
    corrections.add_argument("csv_path")
    corrections.add_argument("--mark-ready", action="store_true")
    corrections.set_defaults(func=cmd_import_review_corrections)

    list_tags = sub.add_parser("list-tags", help="列出 taxonomy 標籤與館藏中使用中的標籤（唯讀）")
    list_tags.add_argument("--format", choices=["markdown", "json"], default="markdown")
    list_tags.add_argument("--min-count", type=int, default=1, help="分類外標籤至少被幾則使用才列出（預設 1）")
    list_tags.set_defaults(func=cmd_list_tags)

    manual = sub.add_parser("import-manual-tags", help="Import manual_tags.csv")
    manual.add_argument("csv_path")
    manual.set_defaults(func=cmd_import_manual_tags)

    llm = sub.add_parser("import-llm-tags", help="Deprecated: import legacy suggestions; prefer import-tagging-results")
    llm.add_argument("jsonl_path")
    llm.set_defaults(func=cmd_import_llm_tags)

    tagging_export = sub.add_parser("export-tagging-jobs", help="Export image-tagging jobs for an Agent")
    tagging_export.add_argument("--actor", required=True, help="Agent name, for example codex or antigravity")
    tagging_export.add_argument("--model")
    tagging_export.add_argument("--status", default="ready", choices=["ready", "needs_review", "ignored", "all"])
    tagging_export.add_argument("--limit", type=int, default=50)
    tagging_export.add_argument("--output", required=True)
    tagging_export.add_argument("--taxonomy", default=settings.DEFAULT_TAG_RULES)
    tagging_scope = tagging_export.add_mutually_exclusive_group()
    tagging_scope.add_argument("--untagged", dest="untagged", action="store_true", default=True)
    tagging_scope.add_argument("--include-tagged", dest="untagged", action="store_false")
    tagging_export.set_defaults(func=cmd_export_tagging_jobs)

    tagging_import = sub.add_parser("import-tagging-results", help="Validate and import Agent tag suggestions")
    tagging_import.add_argument("results_path")
    tagging_import.add_argument("--taxonomy", default=settings.DEFAULT_TAG_RULES)
    tagging_import.set_defaults(func=cmd_import_tagging_results)

    download = sub.add_parser("download-attachments", help="Download original Discord attachments")
    download.add_argument("--attachment-dir", default=settings.attachment_dir())
    download.add_argument("--all", action="store_true", help="Download every attachment in the database")
    download.add_argument("--force", action="store_true", help="Redownload files even if they already exist")
    download.add_argument("--retry-failed", action="store_true", help="Retry rows previously marked as failed")
    download.add_argument("--limit", type=int)
    download.set_defaults(func=cmd_download_attachments)

    thumbs = sub.add_parser("build-thumbnails", help="Build local thumbnails for downloaded images")
    thumbs.add_argument("--thumbnail-dir", default=settings.thumbnail_dir())
    thumbs.add_argument("--missing", action="store_true", help="Only build missing thumbnails")
    thumbs.add_argument("--force", action="store_true")
    thumbs.add_argument("--limit", type=int)
    thumbs.set_defaults(func=cmd_build_thumbnails)

    media = sub.add_parser("build-media", help="Build 480P thumbnails and 720P web renditions (WebP)")
    media.add_argument("--kind", choices=["thumb", "web", "all"], default="all")
    media.add_argument("--thumbnail-dir", default=settings.thumbnail_dir())
    media.add_argument("--web-dir", default=settings.web_dir())
    media.add_argument("--all-entries", action="store_true", help="Web renditions for all attachments, not only publish-selected")
    media.add_argument("--missing", action="store_true", help="Only build missing renditions")
    media.add_argument("--force", action="store_true")
    media.add_argument("--limit", type=int)
    media.set_defaults(func=cmd_build_media)

    web = sub.add_parser("web", help="Run the local browser/editor UI")
    web.add_argument("--host", default=settings.web_host())
    web.add_argument("--port", type=int, default=settings.web_port())
    web.add_argument("--attachment-dir", default=settings.attachment_dir())
    web.add_argument("--thumbnail-dir", default=settings.thumbnail_dir())
    web.set_defaults(func=cmd_web)

    publication = sub.add_parser("publication", help="Manage local publication selection and export")
    actions = publication.add_subparsers(dest="publication_action", required=True)
    check_public = actions.add_parser('check', help='檢查公開選取項目')
    check_public.add_argument('--full', action='store_true', help='強制逐張解碼，不沿用驗證結果')
    choose = actions.add_parser("select")
    choose.add_argument("key")
    choose.add_argument("--selected", choices=["yes", "no"])
    choose.add_argument("--original-url")
    purge = actions.add_parser(
        "purge",
        help="Remove old releases, unused thumbnails and unneeded R2 images",
        description=(
            "徹底撤回：刪除未保留的舊版本、只被它們使用的縮圖，以及不再需要的 R2 大圖。"
            "只保留目前啟用版本（可用 --keep-recent 多留幾個）。R2 只刪本程式上傳且在設定前綴底下的物件。"
            "刪除後 Cloudflare 邊緣快取可能仍保留副本，請依輸出的網址清除快取。建議先加 --dry-run 預覽。"
        ),
    )
    purge.add_argument("--root", default=settings.release_root())
    purge.add_argument("--keep-recent", type=int, default=0, help="除了啟用版本外，再保留最近幾個版本（預設 0）")
    purge.add_argument("--dry-run", action="store_true", help="只預覽，不刪除")
    bulk = actions.add_parser(
        "bulk",
        help="Bulk publish/unpublish entries",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "批次設定發布選取。目標二擇一：--keys/--keys-file 指定 key，或用篩選條件。\n"
            "未指定 key 也未指定任何篩選時，等同篩選 {status: <--status>}，\n"
            "因此 `publication bulk --selected yes` 代表「所有 ready 項目」。\n"
            "發布需要 public ID，請務必透過此指令或 API，不要直接改資料庫。\n"
            "建議先加 --dry-run 預覽。"
        ),
    )
    bulk.add_argument("--selected", choices=["yes", "no"], required=True, help="yes=發布 no=取消發布")
    bulk.add_argument("--keys", nargs="+", metavar="KEY", help="指定 entry key（可多個）")
    bulk.add_argument("--keys-file", metavar="PATH", help="每行一個 key；空行與 # 開頭的行會略過")
    bulk.add_argument("--status", choices=["ready", "needs_review", "ignored", "all"], default="ready",
                      help="篩選狀態（預設 ready）")
    bulk.add_argument("--tag", help="篩選標籤")
    bulk.add_argument("--q", help="篩選搜尋字串")
    bulk.add_argument("--favorite", action="store_true", help="只含收藏")
    bulk.add_argument("--no-tags", action="store_true", help="只含沒有標籤者")
    bulk.add_argument("--published", choices=["yes", "no"], help="依目前是否已選取發布篩選")
    bulk.add_argument("--dry-run", action="store_true", help="只預覽，不寫入")
    export_public = actions.add_parser("export")
    export_public.add_argument("--root", default=settings.release_root())
    publication.set_defaults(func=cmd_publication)
    return parser


def cmd_publication(args):
    from .publishing import update_selection, check_database, export_release
    if args.publication_action == "select":
        data = {}
        if args.selected is not None:
            data["publish_selected"] = args.selected == "yes"
        if args.original_url is not None:
            data["public_original_url"] = args.original_url
        with closing(connect(args.db)) as conn:
            init_db(conn)
            result = update_selection(conn, args.key, data)
    elif args.publication_action == "bulk":
        from .publishing import bulk_update_selection
        keys = None
        filters = None
        if args.keys or args.keys_file:
            keys = list(args.keys or [])
            if args.keys_file:
                for line in Path(args.keys_file).read_text(encoding="utf-8-sig").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        keys.append(line)
            if args.tag or args.q or args.favorite or args.no_tags or args.published:
                raise SystemExit("--keys/--keys-file 不能與篩選選項同時使用")
        else:
            filters = {"status": args.status}
            if args.tag:
                filters["tag"] = args.tag
            if args.q:
                filters["q"] = args.q
            if args.favorite:
                filters["favorite"] = "1"
            if args.no_tags:
                filters["no_tags"] = "1"
            if args.published:
                filters["published"] = "1" if args.published == "yes" else "0"
        with closing(connect(args.db)) as conn:
            init_db(conn)
            try:
                result = bulk_update_selection(conn, selected=args.selected == "yes", keys=keys,
                                               filters=filters, dry_run=args.dry_run)
            except ValueError as exc:
                raise SystemExit(f"錯誤：{exc}")
    elif args.publication_action == "check":
        result = check_database(args.db, force=args.full)
    elif args.publication_action == "purge":
        from .publishing import purge_releases
        result = purge_releases(args.db, args.root, keep_recent=args.keep_recent, dry_run=args.dry_run)
    else:
        result = export_release(args.db, args.root, keep_previous=settings.LOCAL_RELEASES_KEEP_PREVIOUS)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("valid") is False or result.get("exported") is False:
        raise SystemExit(2)


def cmd_import_web_memes(args):
    from .web_import import import_approved
    rows = import_approved(args)
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    if any(row["status"] == "error" for row in rows):
        raise SystemExit(2)


def cmd_init_db(args: argparse.Namespace) -> None:
    with closing(connect(args.db)) as conn:
        init_db(conn)
    print(f"Initialized database: {args.db}")


def cmd_convert(args: argparse.Namespace) -> None:
    output = convert_file(args.input_json, args.output_json)
    print(f"Converted: {output}")


def cmd_ingest(args: argparse.Namespace) -> None:
    with closing(connect(args.db)) as conn:
        summary = ingest_fixed_export(
            conn,
            args.fixed_json,
            channel_id=args.channel_id,
            raw_path=args.raw_path,
            attachment_dir=args.attachment_dir,
            tag_rules_path=args.tag_rules,
            download_attachments=args.download_attachments,
            run_ocr=args.ocr,
            ocr_engine=args.ocr_engine,
            ocr_device=args.ocr_device,
            ocr_scope=args.ocr_scope,
            ocr_confidence_threshold=args.ocr_confidence_threshold,
            discord_bot_token=settings.discord_bot_token(),
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def cmd_ocr_review(args: argparse.Namespace) -> None:
    with closing(connect(args.db)) as conn:
        summary = ocr_review_entries(
            conn,
            attachment_dir=args.attachment_dir,
            engine=args.engine,
            device=args.device,
            confidence_threshold=args.confidence_threshold,
            limit=args.limit,
            download_missing=args.download_missing,
            retry_failed_downloads=args.retry_failed_downloads,
            order=args.order,
            channel_id=settings.discord_channel_id(),
            discord_bot_token=settings.discord_bot_token(),
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def cmd_export_discord(args: argparse.Namespace) -> None:
    if not args.token:
        raise ValueError("DISCORD_BOT_TOKEN is required")
    if not args.channel_id:
        raise ValueError("DISCORD_CHANNEL_ID is required")
    if not args.exe:
        raise ValueError("DISCORD_CHAT_EXPORTER_EXE is required")
    after = args.after
    if args.incremental and not after:
        with closing(connect(args.db)) as conn:
            init_db(conn)
            after = incremental_after(conn, args.channel_id)

    raw_path, fixed_path = export_and_convert(
        exporter_exe=args.exe,
        token=args.token,
        channel_id=args.channel_id,
        raw_dir=args.raw_dir,
        fixed_dir=args.fixed_dir,
        after=after,
        before=args.before,
    )
    print(f"Raw export: {raw_path}")
    print(f"Fixed export: {fixed_path}")


def cmd_sync_discord(args: argparse.Namespace) -> None:
    if not args.token:
        raise ValueError("DISCORD_BOT_TOKEN is required")
    if not args.channel_id:
        raise ValueError("DISCORD_CHANNEL_ID is required")
    if not args.exe:
        raise ValueError("DISCORD_CHAT_EXPORTER_EXE is required")
    report = discord_sync.sync_discord(
        db_path=args.db, token=args.token, channel_id=args.channel_id, exe=args.exe,
        raw_dir=args.raw_dir, fixed_dir=args.fixed_dir, backup_dir=args.backup_dir,
        after=args.after, before=args.before,
        skip_attachments=args.skip_attachments, skip_thumbnails=args.skip_thumbnails,
        export_fn=export_and_convert, download_fn=download_all_attachments,
        thumbnails_fn=build_thumbnails, init_fn=init_db,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report["state"] == "partial":
        raise SystemExit(2)


def cmd_sync_status(args: argparse.Namespace) -> None:
    if not args.channel_id:
        raise ValueError("DISCORD_CHANNEL_ID is required")
    print(json.dumps(discord_sync.sync_status(db_path=args.db, channel_id=args.channel_id), ensure_ascii=False, indent=2))


def cmd_export_notion(args: argparse.Namespace) -> None:
    with closing(connect(args.db)) as conn:
        output = export_notion_csv(conn, args.output)
    print(f"Notion CSV: {output}")


def cmd_export_review(args: argparse.Namespace) -> None:
    with closing(connect(args.db)) as conn:
        output = export_review_csv(conn, args.output)
    print(f"Review CSV: {output}")


def cmd_import_review_corrections(args: argparse.Namespace) -> None:
    with closing(connect(args.db)) as conn:
        summary = import_review_corrections(conn, args.csv_path, mark_ready=args.mark_ready)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def cmd_list_tags(args: argparse.Namespace) -> None:
    import sqlite3
    from .tags import tag_catalog

    db = Path(args.db)
    if db.is_file():
        uri = db.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            catalog = tag_catalog(conn)
    else:  # 沒有資料庫時仍可列出 taxonomy，使用次數為 0
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE entry_tags(entry_key TEXT, tag_name TEXT)")
            catalog = tag_catalog(conn)
    catalog["tags"] = [tag for tag in catalog["tags"] if tag["in_taxonomy"] or tag["count"] >= args.min_count]
    if args.format == "json":
        print(json.dumps(catalog, ensure_ascii=False, indent=2))
        return
    labels = {category["id"]: category["label"] for category in catalog["categories"]}
    print(f"每則最多 {catalog['max_tags_per_entry']} 個標籤。括號內為別名，最後的數字為使用則數。\n")
    for category_id, label in labels.items():
        rows = [tag for tag in catalog["tags"] if tag["in_taxonomy"] and tag["category"] == category_id]
        if not rows:
            continue
        print(f"## {label}（{category_id}）")
        for tag in rows:
            alias = f"（{'、'.join(tag['aliases'])}）" if tag["aliases"] else ""
            print(f"- {tag['name']}{alias}：{tag['description']} [{tag['count']}]")
        print()
    free = [tag for tag in catalog["tags"] if not tag["in_taxonomy"]]
    if free:
        print(f"## 分類外的自由標籤（至少 {args.min_count} 則使用）")
        print("、".join(f"{tag['name']} {tag['count']}" for tag in free))


def cmd_import_manual_tags(args: argparse.Namespace) -> None:
    with closing(connect(args.db)) as conn:
        count = import_manual_tags(conn, args.csv_path)
    print(f"Imported manual tags: {count}")


def cmd_import_llm_tags(args: argparse.Namespace) -> None:
    with closing(connect(args.db)) as conn:
        init_db(conn)
        imported, errors = import_llm_suggestions(conn, args.jsonl_path)
    print(f"Imported pending local LLM suggestions: {imported}; errors: {errors}")
    if errors:
        raise SystemExit(2)


def cmd_export_tagging_jobs(args: argparse.Namespace) -> None:
    with closing(connect(args.db)) as conn:
        init_db(conn)
        summary = export_tagging_jobs(
            conn,
            args.output,
            actor_name=args.actor,
            model_name=args.model,
            limit=args.limit,
            status=args.status,
            untagged=args.untagged,
            taxonomy_path=args.taxonomy,
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def cmd_import_tagging_results(args: argparse.Namespace) -> None:
    with closing(connect(args.db)) as conn:
        init_db(conn)
        summary = import_tagging_results(conn, args.results_path, taxonomy_path=args.taxonomy)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary["errors"]:
        raise SystemExit(2)


def cmd_download_attachments(args: argparse.Namespace) -> None:
    with closing(connect(args.db)) as conn:
        summary = download_all_attachments(
            conn,
            attachment_dir=args.attachment_dir,
            channel_id=settings.discord_channel_id(),
            discord_bot_token=settings.discord_bot_token(),
            force=args.force,
            retry_failed=args.retry_failed,
            limit=args.limit,
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def cmd_build_thumbnails(args: argparse.Namespace) -> None:
    with closing(connect(args.db)) as conn:
        summary = build_thumbnails(
            conn,
            thumbnail_dir=args.thumbnail_dir,
            missing=args.missing,
            force=args.force,
            limit=args.limit,
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def cmd_build_media(args: argparse.Namespace) -> None:
    summary: dict[str, object] = {}
    with closing(connect(args.db)) as conn:
        if args.kind in {"thumb", "all"}:
            summary["thumb"] = build_thumbnails(
                conn,
                thumbnail_dir=args.thumbnail_dir,
                missing=args.missing,
                force=args.force,
                limit=args.limit,
            )
        if args.kind in {"web", "all"}:
            summary["web"] = build_web_renditions(
                conn,
                web_dir=args.web_dir,
                selected_only=not args.all_entries,
                missing=args.missing,
                force=args.force,
                limit=args.limit,
            )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def cmd_web(args: argparse.Namespace) -> None:
    run_web_app(
        db_path=args.db,
        host=args.host,
        port=args.port,
        attachment_dir=args.attachment_dir,
        thumbnail_dir=args.thumbnail_dir,
    )
