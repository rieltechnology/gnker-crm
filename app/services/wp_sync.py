"""WordPress sync for product assets (产品资料与认证库 Phase 2).

Pushes CRM structured specs + current datasheet/certificate download
links into the product's gnker.com page. Hand-written page copy is
never overwritten: the CRM owns only the section between the
``gnker-crm:specs`` HTML-comment markers in ``post_content`` and
replaces exactly that span (appending it at the end when absent).

Flow per publish: upload current datasheet/cert files to the WP
media library (idempotent per asset version — the stored
wp_media_id is reused), fetch the page (context=edit), splice the
managed block, POST the page back, then fetch the public URL once
to warm the cache.

Cache purge: WP REST has no core cache-purge endpoint and no
installed plugin exposes one that we can rely on, so none is
invented here. It is also not needed for correctness: a REST page
update goes through wp_update_post(), which fires the edit_post /
save_post hooks that WP Super Cache listens to in order to clear
that page's cached files. The warm fetch afterwards regenerates
the cached page so the next visitor does not pay the render cost.

Credentials: site URL + username are plain app_settings; the
Application Password is stored Fernet-encrypted (crypto.py, the
mail-credential mechanism), shown masked, and never logged. Only
the English page (wp_page_id) is synced; translations keep their
own content until a later phase.
"""

import difflib
import html
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlparse

import httpx
from sqlalchemy.orm import Session

from app.models import Product
from app.models.product import SPEC_FIELDS
from app.models.product_asset import (
    CERT_TYPE_LABELS,
    ProductAsset,
    ProductAssetType,
)
from app.models.wp_sync import (
    ACTION_PUBLISH,
    STATUS_FAILED,
    STATUS_SUCCESS,
    WpSyncLog,
)
from app.services import app_settings
from app.services.crypto import decrypt_str, encrypt_str
from app.services.product_assets import current_assets, read_asset_bytes

DEFAULT_SITE_URL = "https://www.gnker.com"
BLOCK_START = "<!-- gnker-crm:specs:start -->"
BLOCK_END = "<!-- gnker-crm:specs:end -->"
_TIMEOUT = httpx.Timeout(30.0, connect=10.0)

# English labels for the public page, keyed by SPEC_FIELDS attribute.
SPEC_LABELS_EN = {
    "screen_size": "Display size",
    "resolution": "Resolution",
    "cpu_options": "Processor options",
    "memory_options": "Memory options",
    "storage_options": "Storage options",
    "os_options": "Operating system options",
    "io_ports": "I/O ports",
    "wireless_range": "Wireless control range",
    "laser_range": "Laser pointer range",
    "controls": "Controls",
    "power_battery": "Power",
    "connectivity": "Connectivity",
    "warranty": "Warranty",
    "certifications": "Certifications",
    "moq": "MOQ",
    "sample_lead_time": "Sample lead time",
    "production_lead_time": "Production lead time",
    "carton_size": "Carton size",
    "gross_weight": "Gross weight",
}


class WpSyncError(Exception):
    """Operational sync failure with a user-safe message."""


@dataclass
class WpConfig:
    site_url: str
    username: str
    app_password: str  # decrypted, in memory only

    @property
    def configured(self) -> bool:
        return bool(self.site_url and self.username and self.app_password)


def normalize_site_url(raw: str) -> str:
    """Validate + normalize a site URL, or raise WpSyncError."""
    url = (raw or "").strip().rstrip("/")
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise WpSyncError("站点 URL 必须是 http(s):// 开头的完整地址")
    if parsed.username or parsed.password:
        raise WpSyncError("站点 URL 里不要带用户名密码")
    # Keep only scheme + host (+ optional subdirectory path).
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def get_config(db: Session) -> WpConfig:
    site_url = app_settings.get_setting(db, "wp_site_url").strip()
    username = app_settings.get_setting(db, "wp_username").strip()
    encrypted = app_settings.get_setting(db, "wp_app_password").strip()
    password = decrypt_str(encrypted) if encrypted else ""
    return WpConfig(
        site_url=site_url or DEFAULT_SITE_URL,
        username=username,
        app_password=password,
    )


def masked_password(db: Session) -> str:
    """Masked display of the stored Application Password (last 4)."""
    config = get_config(db)
    return app_settings.mask_key(config.app_password)


def save_config(
    db: Session, site_url: str, username: str, app_password: str
) -> WpConfig:
    """Save connection settings. An empty password keeps the stored
    one (the mask is never written back as a value)."""
    normalized = normalize_site_url(site_url) or DEFAULT_SITE_URL
    app_settings.set_setting(db, "wp_site_url", normalized)
    app_settings.set_setting(db, "wp_username", (username or "").strip())
    password = (app_password or "").strip()
    if password:
        app_settings.set_setting(
            db, "wp_app_password", encrypt_str(password)
        )
    return get_config(db)


def make_client(
    config: WpConfig, transport: httpx.BaseTransport | None = None
) -> httpx.Client:
    if not config.configured:
        raise WpSyncError(
            "WordPress 连接未配置完整：请在「WordPress 同步设置」里填站点、"
            "用户名和 Application Password"
        )
    # Application Passwords are displayed in space-separated groups;
    # WP ignores the spaces, so strip all whitespace for Basic auth.
    password = re.sub(r"\s+", "", config.app_password)
    return httpx.Client(
        base_url=config.site_url,
        auth=(config.username, password),
        timeout=_TIMEOUT,
        transport=transport,
        follow_redirects=True,
        headers={"User-Agent": "gnker-crm wp-sync"},
    )


def _wp_error(resp: httpx.Response, what: str) -> WpSyncError:
    """User-safe error from a WP REST response (never echoes secrets)."""
    code = ""
    message = ""
    try:
        data = resp.json()
        if isinstance(data, dict):
            code = str(data.get("code") or "")
            message = str(data.get("message") or "")
    except ValueError:
        pass
    # WP messages can contain HTML; strip tags for the log/UI.
    message = re.sub(r"<[^>]+>", "", message).strip()
    detail = f"{what}失败（HTTP {resp.status_code}"
    if code:
        detail += f"，{code}"
    detail += "）"
    if message:
        detail += f"：{message[:300]}"
    return WpSyncError(detail)


def _request(client: httpx.Client, method: str, url: str, what: str,
             **kwargs) -> httpx.Response:
    try:
        resp = client.request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        raise WpSyncError(f"{what}失败：无法连接 WordPress（{exc.__class__.__name__}）") from exc
    if resp.status_code >= 400:
        raise _wp_error(resp, what)
    return resp


def test_connection(
    db: Session, transport: httpx.BaseTransport | None = None
) -> dict:
    """GET /wp-json/wp/v2/users/me with the stored credentials.

    Returns {ok, detail, user_id, name, roles}; never raises for
    operational failures and never includes the password.
    """
    config = get_config(db)
    if not config.configured:
        return {
            "ok": False,
            "detail": "未配置完整：站点、用户名、Application Password 都要填",
            "user_id": None, "name": "", "roles": [],
        }
    try:
        with make_client(config, transport) as client:
            resp = _request(
                client, "GET", "/wp-json/wp/v2/users/me", "连接测试",
                params={"context": "edit"},
            )
            data = resp.json()
    except WpSyncError as exc:
        return {
            "ok": False, "detail": str(exc),
            "user_id": None, "name": "", "roles": [],
        }
    except ValueError:
        return {
            "ok": False, "detail": "连接测试失败：WordPress 返回了非 JSON 内容",
            "user_id": None, "name": "", "roles": [],
        }
    roles = data.get("roles") or []
    return {
        "ok": True,
        "detail": f"连接成功：{config.site_url}，用户 "
                  f"{data.get('name') or data.get('slug') or ''}"
                  f"（{', '.join(roles) or '无角色信息'}）",
        "user_id": data.get("id"),
        "name": data.get("name") or "",
        "roles": roles,
    }


# --------------------------------------------------------------------
# Managed block rendering / splicing
# --------------------------------------------------------------------

def syncable_assets(db: Session, product: Product) -> tuple[list, list]:
    """(publishable, skipped_expired) current datasheet/cert assets.

    Expired certificates are kept off the public page; the caller
    surfaces them in the preview/log instead of silently linking an
    out-of-date certificate.
    """
    rows = [
        a for a in current_assets(db, [product.id])
        if a.asset_type in (
            ProductAssetType.DATASHEET, ProductAssetType.CERTIFICATE
        )
    ]
    publishable = [a for a in rows if a.expiry_status() != "expired"]
    skipped = [a for a in rows if a.expiry_status() == "expired"]
    return publishable, skipped


def _asset_link_label(asset: ProductAsset) -> str:
    if asset.asset_type == ProductAssetType.DATASHEET:
        label = "Datasheet"
    elif asset.cert_type:
        label = f"{CERT_TYPE_LABELS.get(asset.cert_type, asset.cert_type.value)} certificate"
    else:
        label = "Certificate"
    if asset.version:
        label += f" ({asset.version})"
    return label


def render_managed_block(product: Product, assets: list[ProductAsset]) -> str:
    """The CRM-owned HTML section. Only non-empty specs; download
    links use the WP media URL, or a placeholder note in preview
    when the file has not been uploaded yet."""
    lines = [BLOCK_START, '<section class="gnker-crm-specs">']
    rows = []
    for attr, _label_zh, _kind in SPEC_FIELDS:
        value = getattr(product, attr)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        text = str(value).strip()
        cell = "<br>".join(
            html.escape(part.strip())
            for part in text.splitlines() if part.strip()
        )
        rows.append(
            f"<tr><th>{html.escape(SPEC_LABELS_EN.get(attr, attr))}</th>"
            f"<td>{cell}</td></tr>"
        )
    if rows:
        lines.append("<h2>Specifications</h2>")
        lines.append('<table class="gnker-crm-specs-table">')
        lines.extend(rows)
        lines.append("</table>")
    if assets:
        lines.append("<h2>Downloads</h2>")
        lines.append('<ul class="gnker-crm-downloads">')
        for asset in assets:
            label = html.escape(_asset_link_label(asset))
            if asset.wp_media_url:
                lines.append(
                    f'<li><a href="{html.escape(asset.wp_media_url, quote=True)}">'
                    f"{label}</a></li>"
                )
            else:
                # Preview only: publish uploads first, then renders
                # the real media URL. Never published like this —
                # publish re-renders after upload.
                lines.append(f"<li>{label} (link generated on publish)</li>")
        lines.append("</ul>")
    if not rows and not assets:
        lines.append("<p>Specifications to be confirmed.</p>")
    lines.append("</section>")
    lines.append(BLOCK_END)
    return "\n".join(lines)


def extract_managed_block(content: str) -> str | None:
    start = content.find(BLOCK_START)
    end = content.find(BLOCK_END)
    if start == -1 and end == -1:
        return None
    if start == -1 or end == -1 or end < start:
        raise WpSyncError(
            "页面里 gnker-crm 受管区块标记不完整，已停止同步以免改坏页面；"
            "请先在 WordPress 里检查该页的标记"
        )
    return content[start:end + len(BLOCK_END)]


def replace_managed_block(content: str, block: str) -> str:
    """Splice `block` into post_content, preserving everything
    outside the markers byte-for-byte. Appends at the end when the
    markers are absent; collapses duplicate blocks to one."""
    existing = extract_managed_block(content)
    if existing is None:
        sep = "" if content.endswith("\n") or not content else "\n"
        return f"{content}{sep}\n{block}\n" if content else f"{block}\n"
    start = content.find(BLOCK_START)
    end = content.find(BLOCK_END) + len(BLOCK_END)
    result = content[:start] + block + content[end:]
    # Drop any further duplicate blocks so the page converges.
    while True:
        dup_start = result.find(BLOCK_START, start + len(block))
        if dup_start == -1:
            break
        dup_end = result.find(BLOCK_END, dup_start)
        if dup_end == -1:
            break
        result = result[:dup_start] + result[dup_end + len(BLOCK_END):]
    return result


def unified_diff(current: str | None, proposed: str) -> str:
    return "\n".join(
        difflib.unified_diff(
            (current or "").splitlines(),
            proposed.splitlines(),
            fromfile="当前官网受管区块",
            tofile="拟发布受管区块",
            lineterm="",
        )
    )


# --------------------------------------------------------------------
# WP REST operations
# --------------------------------------------------------------------

def upload_asset_media(
    db: Session, asset: ProductAsset, client: httpx.Client
) -> tuple[int, str, bool]:
    """Upload one asset version to the WP media library.

    Returns (media_id, media_url, uploaded_now). Idempotent: a
    version that already has a media id is not re-uploaded.
    """
    if asset.wp_media_id and asset.wp_media_url:
        return asset.wp_media_id, asset.wp_media_url, False
    try:
        data = read_asset_bytes(asset)
    except (FileNotFoundError, ValueError) as exc:
        raise WpSyncError(
            f"资料文件不存在，无法上传：{asset.title}（{asset.original_filename}）"
        ) from exc
    filename = asset.original_filename or f"asset-{asset.id}.pdf"
    # Header-safe filename: strip quotes/control chars.
    safe_name = re.sub(r'["\r\n]', "", filename)
    resp = _request(
        client, "POST", "/wp-json/wp/v2/media", f"上传资料「{asset.title}」",
        content=data,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "Content-Type": asset.mime or "application/octet-stream",
        },
    )
    try:
        payload = resp.json()
    except ValueError as exc:
        raise WpSyncError(f"上传资料「{asset.title}」失败：WordPress 返回非 JSON") from exc
    media_id = payload.get("id")
    media_url = payload.get("source_url") or (
        (payload.get("guid") or {}).get("rendered") or ""
    )
    if not media_id or not media_url:
        raise WpSyncError(
            f"上传资料「{asset.title}」失败：WordPress 未返回媒体 ID/URL"
        )
    asset.wp_media_id = int(media_id)
    asset.wp_media_url = str(media_url)[:1000]
    asset.wp_synced_at = datetime.utcnow()
    db.commit()
    return asset.wp_media_id, asset.wp_media_url, True


def fetch_page(client: httpx.Client, page_id: int) -> dict:
    """Page payload with raw content (context=edit needs auth)."""
    resp = _request(
        client, "GET", f"/wp-json/wp/v2/pages/{page_id}",
        f"读取官网页面 {page_id}", params={"context": "edit"},
    )
    try:
        data = resp.json()
    except ValueError as exc:
        raise WpSyncError("读取官网页面失败：WordPress 返回非 JSON") from exc
    content = data.get("content") or {}
    raw = content.get("raw")
    if raw is None:
        raw = content.get("rendered") or ""
    title = data.get("title") or {}
    return {
        "id": data.get("id") or page_id,
        "link": data.get("link") or "",
        "title": title.get("raw") or title.get("rendered") or "",
        "content": raw,
    }


def _require_bound(product: Product) -> None:
    if not product.wp_page_id:
        raise WpSyncError(
            "该产品还没绑定官网页面 ID，先在上方填好 wp_page_id 再同步"
        )


def build_preview(
    db: Session, product: Product,
    transport: httpx.BaseTransport | None = None,
) -> dict:
    """Diff preview. Reads WP, writes nothing (no media upload)."""
    _require_bound(product)
    config = get_config(db)
    publishable, skipped = syncable_assets(db, product)
    with make_client(config, transport) as client:
        page = fetch_page(client, product.wp_page_id)
    current_block = extract_managed_block(page["content"])
    proposed_block = render_managed_block(product, publishable)
    return {
        "page": page,
        "current_block": current_block or "",
        "proposed_block": proposed_block,
        "diff": unified_diff(current_block, proposed_block),
        "has_block": current_block is not None,
        "unchanged": (current_block or "") == proposed_block,
        "pending_uploads": [a for a in publishable if not a.wp_media_id],
        "skipped_expired": skipped,
        "assets": publishable,
    }


def _log(db: Session, product: Product | None, status: str,
         detail: str, user_id: int | None) -> WpSyncLog:
    row = WpSyncLog(
        product_id=product.id if product else None,
        action=ACTION_PUBLISH,
        status=status,
        detail=detail[:4000],
        user_id=user_id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def publish_product(
    db: Session, product: Product, user_id: int | None = None,
    transport: httpx.BaseTransport | None = None,
    retry_of: int | None = None,
) -> WpSyncLog:
    """One-click publish. Always returns the log row (success or
    failed); operational failures are recorded, not raised."""
    prefix = f"重试日志 #{retry_of}：" if retry_of else ""
    try:
        _require_bound(product)
        config = get_config(db)
        publishable, skipped = syncable_assets(db, product)
        uploaded, reused = [], []
        with make_client(config, transport) as client:
            for asset in publishable:
                media_id, _url, did_upload = upload_asset_media(
                    db, asset, client
                )
                (uploaded if did_upload else reused).append(
                    f"{asset.title}=media {media_id}"
                )
            page = fetch_page(client, product.wp_page_id)
            block = render_managed_block(product, publishable)
            new_content = replace_managed_block(page["content"], block)
            if new_content == page["content"]:
                page_result = "页面受管区块无变化，未重复提交"
                link = page["link"]
            else:
                resp = _request(
                    client, "POST",
                    f"/wp-json/wp/v2/pages/{product.wp_page_id}",
                    f"更新官网页面 {product.wp_page_id}",
                    json={"content": new_content},
                )
                try:
                    link = resp.json().get("link") or page["link"]
                except ValueError:
                    link = page["link"]
                page_result = f"页面 {product.wp_page_id} 已更新"
            # Warm the public page (Super Cache clears the edited
            # page via WP's edit_post hooks on save; see module
            # docstring). A warm failure does not fail the publish.
            warm = "未预热（无页面 URL）"
            if link:
                try:
                    warm_resp = client.get(link)
                    warm = f"缓存预热 HTTP {warm_resp.status_code}"
                except httpx.HTTPError as exc:
                    warm = f"缓存预热失败（{exc.__class__.__name__}），不影响发布"
        parts = [prefix + page_result]
        if uploaded:
            parts.append("新上传资料：" + "；".join(uploaded))
        if reused:
            parts.append("复用已有媒体：" + "；".join(reused))
        if skipped:
            parts.append(
                "已过期证书未上官网："
                + "；".join(a.title for a in skipped)
            )
        parts.append(warm)
        if link:
            parts.append(link)
        return _log(db, product, STATUS_SUCCESS, "。".join(parts), user_id)
    except WpSyncError as exc:
        db.rollback()
        return _log(db, product, STATUS_FAILED, prefix + str(exc), user_id)
    except Exception as exc:  # keep the log complete, hide internals
        db.rollback()
        return _log(
            db, product, STATUS_FAILED,
            prefix + f"同步异常（{exc.__class__.__name__}），请重试或查看服务器日志",
            user_id,
        )


def retry_log(
    db: Session, log_id: int, user_id: int | None = None,
    transport: httpx.BaseTransport | None = None,
) -> WpSyncLog:
    """Re-run a failed publish. Creates a new log row."""
    row = db.get(WpSyncLog, log_id)
    if row is None:
        raise WpSyncError("同步日志不存在")
    if row.status != STATUS_FAILED:
        raise WpSyncError("只有失败的同步才能重试")
    product = db.get(Product, row.product_id) if row.product_id else None
    if product is None:
        return _log(
            db, None, STATUS_FAILED,
            f"重试日志 #{log_id}：产品已删除，无法重试", user_id,
        )
    return publish_product(
        db, product, user_id=user_id, transport=transport,
        retry_of=log_id,
    )


def logs_query(db: Session, product_id: int):
    """Sync-log query for the detail page pager (20/page)."""
    return (
        db.query(WpSyncLog)
        .filter(WpSyncLog.product_id == product_id)
        .order_by(WpSyncLog.id.desc())
    )


def recent_logs(
    db: Session, product_id: int, limit: int = 10
) -> list[WpSyncLog]:
    return logs_query(db, product_id).limit(limit).all()
