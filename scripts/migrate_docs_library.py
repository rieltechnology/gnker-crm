"""One-way migration of the old crm-hooks document library into gnker-crm.

Reads the old library (read-only — never moves or deletes the source)
and writes files + rows into this app. Run on the server from the
deployed checkout, inside the app container (so DATABASE_URL and
/app/uploads are already set):

    cd /opt/gnker-crm
    docker compose run --rm \\
        -v /opt/crm-hooks/docs:/opt/crm-hooks/docs:ro \\
        -v /opt/gnker-crm:/work \\
        app python scripts/migrate_docs_library.py \\
            --src /opt/crm-hooks/docs \\
            --inventory /work/docs-migration-inventory.tsv \\
            --uploads /app/uploads \\
            --mapping-out /work/docs-id-mapping.json \\
            --dry-run
    # check the dry-run report, then run the same command without
    # --dry-run.

    --dry-run       verify everything (index cross-check, file existence,
                    SHA-256 / size / dimensions vs the inventory) and
                    print what would happen; write nothing.
    --mapping-out   path of the {legacy_id: new_id} mapping JSON (104
                    rows). Lives on the server, never in the repo.

What moves (104 of the old 105 files — see the dedup note below):
    index.json rows -> documents table (category products, original
                      uploaded_at kept, legacy_id = old millisecond id,
                      sha256 + dimensions computed from the file)
    products/*.webp -> uploads/products/<same stored name> (copied,
                      never moved; the old directory stays untouched
                      until the plan's verification passes)

Dedup (user decision 2026-11-28): the old library has one
byte-identical pair — 20261125085953_k500-black-cutout.webp and
20261125085953_k500-page-hero.webp (same SHA-256 639717d2b1b5...,
69,230 bytes). Only the black-cutout copy migrates; the page-hero
copy (legacy_id 1795597193095) is dropped. The inventory TSV keeps
all 105 rows (it is the source record); this script drops the one
row itself and refuses to run if the pair is not exactly as expected.

Idempotent: re-runs skip rows already present (by legacy_id or
sha256) and files already on disk with a matching SHA-256, so running
it twice inserts nothing twice. Any mismatch (missing file, wrong
SHA-256 / size / dimensions, index vs inventory disagreement) stops
the run immediately — nothing is half-migrated.
"""

import argparse
import csv
import hashlib
import io
import json
import sys
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from PIL import Image  # noqa: E402

# The byte-identical duplicate pair in the old library. Only the
# black-cutout copy migrates; the page-hero copy is dropped.
KEEP_STORED = "20261125085953_k500-black-cutout.webp"
DROP_STORED = "20261125085953_k500-page-hero.webp"
DROP_LEGACY_ID = "1795597193095"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _image_size(path: Path) -> tuple[int | None, int | None]:
    """Pixel size of an image file, or (None, None)."""
    try:
        with Image.open(path) as img:
            return int(img.size[0]), int(img.size[1])
    except Exception:
        return None, None


def _read_inventory(path: Path) -> list[dict]:
    """The survey TSV: 105 rows + header (stored_name, original,
    size_bytes, dimensions, webp_kind, sha256, note, legacy_id,
    uploadedAt)."""
    with path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh, delimiter="\t"))
    for row in rows:
        row["size_bytes"] = int(row["size_bytes"])
    return rows


def _read_index(src_dir: Path) -> list[dict]:
    with (src_dir / "index.json").open(encoding="utf-8") as fh:
        return json.load(fh)["files"]


def _parse_dimensions(value: str) -> tuple[int, int]:
    width, _, height = value.partition("x")
    return int(width), int(height)


def _cross_check(inventory: list[dict], index: list[dict]) -> list[str]:
    """Inventory TSV vs old index.json, by stored name.

    The index has no SHA-256 or dimensions, so those are checked
    against the files themselves later; here we compare everything
    the index does carry. Returns a list of mismatch descriptions
    (empty = agreement).
    """
    by_name = {row["name"]: row for row in index}
    errors: list[str] = []
    if len(inventory) != len(index):
        errors.append(
            f"行数不一致：清单 {len(inventory)} 行，index.json {len(index)} 条"
        )
    for row in inventory:
        old = by_name.get(row["stored_name"])
        if old is None:
            errors.append(f"{row['stored_name']}：index.json 里没有")
            continue
        if old["original"] != row["original"]:
            errors.append(
                f"{row['stored_name']}：原名不一致 "
                f"(index {old['original']!r} vs 清单 {row['original']!r})"
            )
        if int(old["size"]) != row["size_bytes"]:
            errors.append(
                f"{row['stored_name']}：大小不一致 "
                f"(index {old['size']} vs 清单 {row['size_bytes']})"
            )
        if old["id"] != row["legacy_id"]:
            errors.append(
                f"{row['stored_name']}：旧 id 不一致 "
                f"(index {old['id']} vs 清单 {row['legacy_id']})"
            )
        if old["category"] != "products":
            errors.append(
                f"{row['stored_name']}：分类不是 products ({old['category']})"
            )
        if old["note"] != row["note"]:
            errors.append(
                f"{row['stored_name']}：备注不一致 "
                f"(index {old['note']!r} vs 清单 {row['note']!r})"
            )
        if old["uploadedAt"] != row["uploadedAt"]:
            errors.append(
                f"{row['stored_name']}：上传时间不一致 "
                f"(index {old['uploadedAt']} vs 清单 {row['uploadedAt']})"
            )
    return errors


def _plan(inventory: list[dict]) -> tuple[list[dict], list[str]]:
    """Drop the duplicate page-hero row; refuse when the duplicate
    pair is not exactly as the survey recorded it."""
    errors: list[str] = []
    dropped = [r for r in inventory if r["stored_name"] == DROP_STORED]
    if len(dropped) != 1:
        errors.append(f"去重行 {DROP_STORED} 应恰好 1 行，实有 {len(dropped)} 行")
        return [], errors
    drop = dropped[0]
    if drop["legacy_id"] != DROP_LEGACY_ID:
        errors.append(
            f"去重行的旧 id 不对：{drop['legacy_id']}（应为 {DROP_LEGACY_ID}）"
        )
    kept = [r for r in inventory if r["stored_name"] == KEEP_STORED]
    if len(kept) != 1:
        errors.append(f"保留行 {KEEP_STORED} 应恰好 1 行，实有 {len(kept)} 行")
    elif kept[0]["sha256"] != drop["sha256"]:
        errors.append("去重对的 SHA-256 不一致，不再是重复文件")
    if len({r["sha256"] for r in inventory}) != len(inventory) - 1:
        errors.append("清单里除去重对外还有重复 SHA-256，请先核对")
    plan = [r for r in inventory if r["stored_name"] != DROP_STORED]
    return plan, errors


def _verify_files(src_dir: Path, plan: list[dict]) -> list[str]:
    """Every planned file exists and matches the inventory (size,
    SHA-256, dimensions). Returns mismatch descriptions."""
    errors: list[str] = []
    for row in plan:
        path = src_dir / "products" / row["stored_name"]
        if not path.is_file():
            errors.append(f"{row['stored_name']}：源文件不存在")
            continue
        size = path.stat().st_size
        if size != row["size_bytes"]:
            errors.append(
                f"{row['stored_name']}：大小 {size} ≠ 清单 {row['size_bytes']}"
            )
        sha = _sha256_file(path)
        if sha != row["sha256"]:
            errors.append(f"{row['stored_name']}：SHA-256 与清单不一致")
        width, height = _image_size(path)
        want_w, want_h = _parse_dimensions(row["dimensions"])
        if (width, height) != (want_w, want_h):
            errors.append(
                f"{row['stored_name']}：尺寸 {(width, height)} ≠ "
                f"清单 {(want_w, want_h)}"
            )
    return errors


def _check_schema(session) -> list[str]:
    """The documents table must already have the library columns
    (alembic 717014edd7a1). Refuse clearly when the migration has not
    been applied yet instead of failing mid-insert."""
    from sqlalchemy import inspect

    columns = {c["name"] for c in inspect(session.bind).get_columns("documents")}
    missing = {"legacy_id", "sha256", "width", "height"} - columns
    if missing:
        return [
            "documents 表缺少列："
            + ", ".join(sorted(missing))
            + " —— 请先跑 alembic upgrade head"
        ]
    return []


def run(args) -> dict:
    """Execute the migration. Returns a summary dict; raises
    RuntimeError (with a plain message) on any integrity failure."""
    from app.database import SessionLocal
    from app.models.document import Document, DocumentCategory

    src_dir = Path(args.src)
    inventory = _read_inventory(Path(args.inventory))
    index = _read_index(src_dir)
    errors = _cross_check(inventory, index)
    plan, plan_errors = _plan(inventory)
    errors.extend(plan_errors)
    if errors:
        raise RuntimeError("清单 / 索引核对失败：\n" + "\n".join(errors))
    errors = _verify_files(src_dir, plan)
    if errors:
        raise RuntimeError("源文件校验失败：\n" + "\n".join(errors))

    uploads_root = Path(args.uploads)
    dest_dir = uploads_root / "products"
    summary = {
        "planned": len(plan),
        "copied": 0,
        "files_skipped": 0,
        "inserted": 0,
        "rows_skipped": 0,
        "total_bytes": sum(r["size_bytes"] for r in plan),
        "distinct_sha256": len({r["sha256"] for r in plan}),
    }
    mapping: dict[str, int] = {}
    if args.dry_run:
        print(
            f"[dry-run] 清单 {len(inventory)} 行，去重后 {len(plan)} 行，"
            f"总字节 {summary['total_bytes']}，不同 SHA-256 "
            f"{summary['distinct_sha256']} 个；只校验，不写盘、不写库。"
        )
        return summary

    dest_dir.mkdir(parents=True, exist_ok=True)
    session = SessionLocal()
    try:
        schema_errors = _check_schema(session)
        if schema_errors:
            raise RuntimeError("\n".join(schema_errors))
        existing_by_legacy = {
            d.legacy_id: d
            for d in session.query(Document)
            .filter(Document.legacy_id.isnot(None))
            .all()
        }
        existing_by_sha = {
            d.sha256: d
            for d in session.query(Document)
            .filter(Document.sha256.isnot(None))
            .all()
        }
        for row in plan:
            src = src_dir / "products" / row["stored_name"]
            dest = dest_dir / row["stored_name"]
            if dest.is_file() and _sha256_file(dest) == row["sha256"]:
                summary["files_skipped"] += 1
            else:
                dest.write_bytes(src.read_bytes())
                summary["copied"] += 1
            doc = existing_by_legacy.get(row["legacy_id"]) or existing_by_sha.get(
                row["sha256"]
            )
            if doc is not None:
                summary["rows_skipped"] += 1
                mapping[row["legacy_id"]] = doc.id
                continue
            width, height = _parse_dimensions(row["dimensions"])
            doc = Document(
                category=DocumentCategory.PRODUCTS,
                name=row["original"],
                filename=row["stored_name"],
                path=f"products/{row['stored_name']}",
                note=row["note"],
                size_bytes=row["size_bytes"],
                uploaded_at=datetime.fromisoformat(row["uploadedAt"]),
                legacy_id=row["legacy_id"],
                sha256=row["sha256"],
                width=width,
                height=height,
            )
            session.add(doc)
            session.flush()
            mapping[row["legacy_id"]] = doc.id
            summary["inserted"] += 1
        session.commit()
    finally:
        session.close()
    out_path = Path(args.mapping_out)
    out_path.write_text(
        json.dumps(mapping, indent=2, sort_keys=True), encoding="utf-8"
    )
    print(
        f"迁移完成：计划 {summary['planned']} 行，复制 {summary['copied']} 个文件"
        f"（{summary['files_skipped']} 个已存在且 SHA-256 一致，跳过），"
        f"插入 {summary['inserted']} 行（{summary['rows_skipped']} 行已存在，跳过），"
        f"总字节 {summary['total_bytes']}，不同 SHA-256 "
        f"{summary['distinct_sha256']} 个；映射表写到 {out_path}。"
    )
    return summary


def main(argv=None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--src", default="/opt/crm-hooks/docs", help="旧文档库目录（只读）"
    )
    parser.add_argument(
        "--inventory",
        default="docs-migration-inventory.tsv",
        help="调查清单 TSV（105 行）",
    )
    parser.add_argument(
        "--uploads",
        default=None,
        help="新上传根目录（默认取 UPLOADS_DIR 环境变量）",
    )
    parser.add_argument(
        "--mapping-out",
        default="docs-id-mapping.json",
        help="旧 id -> 新 id 映射表输出路径",
    )
    parser.add_argument("--dry-run", action="store_true", help="只校验，不写")
    args = parser.parse_args(argv)
    if args.uploads is None:
        import os

        args.uploads = os.environ.get("UPLOADS_DIR", "/app/uploads")
    try:
        return run(args)
    except RuntimeError as exc:
        print(f"迁移中止：{exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
