"""
Social Media ToolBox Web Backend
- Douyin: single link parse (H5 page, no login) + user bulk download (video+image, needs Cookie)
- Weibo: user bulk download (text+image+video, needs Cookie)
"""
import json
import os
import re
import time
import hashlib
import urllib.request
import urllib.parse
import threading
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

# Download history database
HISTORY_DB = Path(__file__).parent / "downloads" / "download_history.db"

from fastapi import FastAPI, HTTPException, Query, UploadFile, File, Form
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

app = FastAPI(title="抖音工具箱")

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
DOWNLOADS_DIR = BASE_DIR / "downloads"
DOWNLOADS_DIR.mkdir(exist_ok=True)

# ===================== 下载历史数据库 =====================
def _init_history_db():
    with sqlite3.connect(str(HISTORY_DB)) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS download_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL,
            content_id TEXT NOT NULL,
            desc TEXT,
            url TEXT,
            author TEXT DEFAULT '',
            downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(platform, content_id)
        )""")
        # 迁移：旧表没有 author 列，自动加上
        try:
            conn.execute("ALTER TABLE download_history ADD COLUMN author TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass  # 列已存在
        conn.execute("CREATE INDEX IF NOT EXISTS idx_platform ON download_history(platform)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_content ON download_history(platform, content_id)")

_init_history_db()

def record_download(platform: str, content_id: str, desc: str = "", url: str = "", author: str = ""):
    """记录一次下载"""
    try:
        with sqlite3.connect(str(HISTORY_DB)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO download_history (platform, content_id, desc, url, author, downloaded_at) VALUES (?,?,?,?,?,datetime('now','localtime'))",
                (platform, str(content_id), desc, url, author))
    except Exception as e:
        print(f"record_download failed: {e}")

def get_downloaded_ids(platform: str) -> set:
    """获取某平台已下载的 content_id 集合"""
    try:
        with sqlite3.connect(str(HISTORY_DB)) as conn:
            rows = conn.execute("SELECT content_id FROM download_history WHERE platform=?", (platform,)).fetchall()
            return {r[0] for r in rows}
    except Exception:
        return set()

def mark_posts_downloaded(posts: list, platform: str) -> list:
    """给帖子列表打上 downloaded 标记"""
    ids = get_downloaded_ids(platform)
    for p in posts:
        pid = str(p.get("id", p.get("aweme_id", "")))
        p["downloaded"] = pid in ids
    return posts

# ===================== Cookie 管理 =====================
_cookie_store: Optional[str] = None

# 尝试从环境变量或 cookie.txt 初始化
COOKIE_FILE = BASE_DIR / "cookie.txt"
if COOKIE_FILE.exists():
    _cookie_store = COOKIE_FILE.read_text(encoding="utf-8").strip()
elif os.environ.get("DY_COOKIE"):
    _cookie_store = os.environ["DY_COOKIE"]

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
UA_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"
)

# ===================== 模型 =====================
class CookieSet(BaseModel):
    cookie: str

class ParseRequest(BaseModel):
    url: str

class UserPostsRequest(BaseModel):
    url: str

class DownloadRequest(BaseModel):
    url: str
    desc: str = ""
    aweme_id: str = ""
    media_type: str = "video"  # "video" | "image" | "auto"
    platform: str = ""  # "douyin" | "weibo" | "instagram"
    author: str = ""  # 用户名，用于分层目录

class BatchStartRequest(BaseModel):
    sec_uid: str = ""
    url: str = ""

class QueueSubmitRequest(BaseModel):
    items: list = []  # [{url, desc, aweme_id, platform, media_type}, ...]

# ===================== 下载目录 =====================
def _download_dir(platform: str, author: str = "") -> Path:
    d = DOWNLOADS_DIR / platform / sanitize_filename(author) if author else DOWNLOADS_DIR / platform
    d.mkdir(parents=True, exist_ok=True)
    return d

# ===================== 进度追踪 =====================
_batch_tasks: dict = {}  # task_id -> {total, completed, failed, items:[...], status}

# ===================== 静态文件 =====================
@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


# ===================== Cookie API =====================
@app.get("/api/cookie")
async def get_cookie_status():
    return {"has_cookie": bool(_cookie_store), "preview": (_cookie_store or "")[:30] + "..." if _cookie_store else ""}

@app.post("/api/cookie")
async def set_cookie(data: CookieSet):
    global _cookie_store
    cookie = data.cookie.strip()
    if not cookie:
        _cookie_store = None
        return {"ok": True, "has_cookie": False}
    # 基本校验：不能是纯 ASCII 占位符
    if cookie in ("请粘贴抖音Cookie到这里", "PLACE_YOUR_DOUYIN_COOKIE_HERE"):
        raise HTTPException(400, "请粘贴真实 Cookie，不是占位符")
    if not re.search(r'[=;]', cookie):
        raise HTTPException(400, "Cookie 格式不正确，应为 key=value; key2=value2 形式")
    _cookie_store = cookie
    # 同时写入 cookie.txt 以便下次启动自动加载
    COOKIE_FILE.write_text(cookie, encoding="utf-8")
    return {"ok": True, "has_cookie": True, "preview": cookie[:30] + "..."}


# ===================== 下载历史 API =====================
class HistoryMark(BaseModel):
    platform: str
    content_id: str = ""
    desc: str = ""
    url: str = ""

@app.get("/api/history")
async def get_history(platform: str = ""):
    ids = get_downloaded_ids(platform) if platform else set()
    return {"platform": platform, "count": len(ids), "ids": list(ids)}

@app.get("/api/history/full")
async def get_full_history():
    groups = {}  # platform -> author -> items
    try:
        with sqlite3.connect(str(HISTORY_DB)) as conn:
            rows = conn.execute("SELECT platform, content_id, desc, url, author, downloaded_at FROM download_history ORDER BY downloaded_at DESC LIMIT 500").fetchall()
            for row in rows:
                platform, cid, desc, url, author, dt = row
                author = author or "未知"
                if platform not in groups: groups[platform] = {}
                if author not in groups[platform]: groups[platform][author] = []
                groups[platform][author].append({"content_id": cid, "desc": desc or cid, "url": url, "downloaded_at": dt})
    except Exception as e: print(f"get_full_history: {e}")
    return {"groups": groups, "total": sum(len(v2) for v in groups.values() for v2 in v.values())}

@app.post("/api/history")
async def mark_downloaded(data: HistoryMark):
    record_download(data.platform, data.content_id, data.desc, data.url)
    return {"ok": True}


# ===================== 收藏夹数据库 =====================
def _init_favorites_db():
    with sqlite3.connect(str(HISTORY_DB)) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS favorites (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL,
            content_id TEXT NOT NULL,
            desc TEXT DEFAULT '',
            url TEXT DEFAULT '',
            author TEXT DEFAULT '',
            cover_url TEXT DEFAULT '',
            media_type TEXT DEFAULT '',
            stats_json TEXT DEFAULT '{}',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(platform, content_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS favorite_tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            color TEXT DEFAULT '#ff3b5c'
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS favorite_item_tags (
            item_id INTEGER NOT NULL,
            tag_id INTEGER NOT NULL,
            PRIMARY KEY (item_id, tag_id),
            FOREIGN KEY (item_id) REFERENCES favorites(id) ON DELETE CASCADE,
            FOREIGN KEY (tag_id) REFERENCES favorite_tags(id) ON DELETE CASCADE
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fav_platform ON favorites(platform)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fav_content ON favorites(platform, content_id)")

_init_favorites_db()


# ===================== 收藏夹 API =====================
class FavoriteAdd(BaseModel):
    platform: str
    content_id: str = ""
    desc: str = ""
    url: str = ""
    author: str = ""
    cover_url: str = ""
    media_type: str = ""
    stats_json: str = "{}"
    tags: list = []  # list of tag names

class TagCreate(BaseModel):
    name: str
    color: str = "#ff3b5c"

class TagUpdate(BaseModel):
    name: str = ""
    color: str = ""


@app.get("/api/favorites")
async def get_favorites(tag: str = "", platform: str = ""):
    """获取收藏列表，可按标签和平台筛选"""
    try:
        with sqlite3.connect(str(HISTORY_DB)) as conn:
            conn.row_factory = sqlite3.Row
            if tag:
                rows = conn.execute("""
                    SELECT DISTINCT f.* FROM favorites f
                    JOIN favorite_item_tags fit ON f.id = fit.item_id
                    JOIN favorite_tags t ON fit.tag_id = t.id
                    WHERE t.name = ? """ + ("AND f.platform = ?" if platform else "") +
                    " ORDER BY f.created_at DESC LIMIT 500", (tag,) + ((platform,) if platform else ())).fetchall()
            else:
                rows = conn.execute("SELECT * FROM favorites" + (" WHERE platform = ?" if platform else "") + " ORDER BY created_at DESC LIMIT 500",
                                    (platform,) if platform else ()).fetchall()
            items = []
            for r in rows:
                rdict = dict(r)
                rdict["tags"] = [t["name"] for t in conn.execute(
                    "SELECT ft.name, ft.color FROM favorite_tags ft JOIN favorite_item_tags fit ON ft.id=fit.tag_id WHERE fit.item_id=?",
                    (rdict["id"],)).fetchall()]
                items.append(rdict)
            return {"items": items, "total": len(items)}
    except Exception as e:
        print(f"get_favorites: {e}")
        return {"items": [], "total": 0}


@app.post("/api/favorites")
async def add_favorite(data: FavoriteAdd):
    """添加收藏，支持附带标签"""
    try:
        with sqlite3.connect(str(HISTORY_DB)) as conn:
            conn.execute("DELETE FROM favorites WHERE platform=? AND content_id=?", (data.platform, data.content_id))
            cursor = conn.execute("""INSERT INTO favorites (platform, content_id, desc, url, author, cover_url, media_type, stats_json)
                VALUES (?,?,?,?,?,?,?,?)""",
                (data.platform, data.content_id, data.desc, data.url, data.author, data.cover_url, data.media_type, data.stats_json))
            item_id = cursor.lastrowid
            # Add tags
            for tag_name in (data.tags or []):
                tag_name = tag_name.strip()
                if not tag_name: continue
                # Get or create tag
                conn.execute("INSERT OR IGNORE INTO favorite_tags (name) VALUES (?)", (tag_name,))
                tag_row = conn.execute("SELECT id FROM favorite_tags WHERE name=?", (tag_name,)).fetchone()
                if tag_row:
                    conn.execute("INSERT OR IGNORE INTO favorite_item_tags (item_id, tag_id) VALUES (?,?)", (item_id, tag_row[0]))
            conn.commit()
        return {"ok": True, "id": item_id}
    except Exception as e:
        print(f"add_favorite: {e}")
        raise HTTPException(500, str(e))


@app.delete("/api/favorites")
async def remove_favorite(platform: str, content_id: str):
    """取消收藏"""
    try:
        with sqlite3.connect(str(HISTORY_DB)) as conn:
            conn.execute("DELETE FROM favorites WHERE platform=? AND content_id=?", (platform, content_id))
            conn.commit()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(500, str(e))


@app.post("/api/favorites/check")
async def check_favorites(data: FavoriteAdd):
    """批量检查帖子是否已收藏"""
    try:
        with sqlite3.connect(str(HISTORY_DB)) as conn:
            rows = conn.execute("SELECT content_id FROM favorites WHERE platform=?", (data.platform,)).fetchall()
        ids = {r[0] for r in rows}
        # For single check, just return if the specific content_id is favorited
        return {"ids": list(ids), "is_fav": data.content_id in ids}
    except Exception:
        return {"ids": [], "is_fav": False}


@app.get("/api/favorites/tags")
async def get_tags():
    try:
        with sqlite3.connect(str(HISTORY_DB)) as conn:
            rows = conn.execute("SELECT id, name, color FROM favorite_tags ORDER BY name").fetchall()
        return {"tags": [{"id": r[0], "name": r[1], "color": r[2]} for r in rows]}
    except Exception:
        return {"tags": []}


@app.post("/api/favorites/tags")
async def create_tag(data: TagCreate):
    try:
        with sqlite3.connect(str(HISTORY_DB)) as conn:
            cursor = conn.execute("INSERT INTO favorite_tags (name, color) VALUES (?,?)", (data.name, data.color))
            conn.commit()
        return {"ok": True, "id": cursor.lastrowid}
    except sqlite3.IntegrityError:
        raise HTTPException(400, "标签名已存在")
    except Exception as e:
        raise HTTPException(500, str(e))


@app.put("/api/favorites/tags/{tag_id}")
async def update_tag(tag_id: int, data: TagUpdate):
    try:
        with sqlite3.connect(str(HISTORY_DB)) as conn:
            if data.name:
                conn.execute("UPDATE favorite_tags SET name=?, color=? WHERE id=?", (data.name, data.color, tag_id))
            else:
                conn.execute("UPDATE favorite_tags SET color=? WHERE id=?", (data.color, tag_id))
            conn.commit()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(500, str(e))


@app.delete("/api/favorites/tags/{tag_id}")
async def delete_tag(tag_id: int):
    try:
        with sqlite3.connect(str(HISTORY_DB)) as conn:
            conn.execute("DELETE FROM favorite_tags WHERE id=?", (tag_id,))
            conn.commit()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(500, str(e))


# ===================== 单条解析 API =====================
@app.post("/api/parse")
async def parse_link(data: ParseRequest):
    """解析单条抖音链接，返回元数据与媒体直链"""
    url = data.url.strip()
    aweme_id = extract_aweme_id(url)
    if not aweme_id:
        raise HTTPException(400, "无法从链接中提取作品 ID，请检查链接格式")

    # 方法1: H5 分享页（无需 Cookie）
    result = parse_via_h5(aweme_id)
    return result


def extract_aweme_id(url: str) -> Optional[str]:
    """从各种抖音链接中提取 aweme_id / note_id"""
    # 短链接：跟随重定向到最终 URL
    if "v.douyin.com" in url or ("http" in url and len(url) < 80 and not any(k in url for k in ["/note/", "/video/", "/user/"])):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            resp = urllib.request.urlopen(req, timeout=10)
            final_url = resp.geturl()
            # 从重定向 URL 提取 ID
            for pat in [r'/note/(\d+)', r'/video/(\d+)', r'/(\d{15,20})']:
                m = re.search(pat, final_url)
                if m: return m.group(1)
        except Exception as e:
            print(f"短链重定向失败: {e}")
    # douyin.com/note/123456...
    m = re.search(r'/note/(\d+)', url)
    if m: return m.group(1)
    # douyin.com/video/123456...
    m = re.search(r'/video/(\d+)', url)
    if m: return m.group(1)
    # 纯数字
    m = re.search(r'(\d{15,20})', url)
    if m: return m.group(1)
    return None


def parse_via_h5(aweme_id: str) -> dict:
    """通过 H5 分享页解析（无需 Cookie）"""
    url = f"https://m.douyin.com/share/note/{aweme_id}"
    req = urllib.request.Request(url, headers={
        "User-Agent": UA_MOBILE,
        "Referer": "https://m.douyin.com/",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
    except Exception as e:
        # 尝试视频链接
        url = f"https://m.douyin.com/share/video/{aweme_id}"
        req = urllib.request.Request(url, headers={
            "User-Agent": UA_MOBILE,
            "Referer": "https://m.douyin.com/",
        })
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                html = resp.read().decode("utf-8", errors="ignore")
        except Exception as e2:
            raise HTTPException(500, f"H5 页抓取失败: {e2}")

    # 提取 _ROUTER_DATA
    m = re.search(r'window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>', html, re.DOTALL)
    if not m:
        # 尝试 RENDER_DATA
        m = re.search(r'<script[^>]*id="RENDER_DATA"[^>]*>(.*?)</script>', html, re.DOTALL)
    if not m:
        raise HTTPException(500, "无法从 H5 页提取内联数据")

    raw = m.group(1)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(500, "内联 JSON 解析失败")

    # 递归收集 url_list
    image_urls = []
    video_urls = []
    cover_urls = []

    def collect(obj, parent_key=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "url_list" and isinstance(v, list):
                    for u in v:
                        u_fixed = fix_url(u)
                        # 正文图：严格匹配 aweme_images
                        if "aweme_images" in u_fixed:
                            image_urls.append(u_fixed)
                        # 视频
                        elif "play_addr" in parent_key or "bit_rate" in parent_key:
                            video_urls.append(u_fixed)
                        # 封面（og:cover 或在 cover/origin_cover 上下文中）
                        elif "cover" in parent_key.lower():
                            cover_urls.append(u_fixed)
                        # 其他 url_list（含 tos 图片但非封面非头像）
                        elif "tos-cn-" in u_fixed and "avatar" not in u_fixed.lower() and not any(x in u_fixed for x in ("cover","origin_cover")):
                            image_urls.append(u_fixed)
                collect(v, k)
        elif isinstance(obj, list):
            for item in obj:
                collect(item, parent_key)

    collect(data)

    # 去重
    image_urls = list(dict.fromkeys(image_urls))
    video_urls = list(dict.fromkeys(video_urls))
    cover_urls = list(dict.fromkeys(cover_urls))

    # 提取元数据
    stats = find_in_tree(data, "statistics") or {}
    author_node = find_in_tree(data, "author") or {}
    desc = find_value(data, "desc") or ""
    create_time = find_value(data, "create_time") or 0
    hashtags = []

    def find_hashtags(obj):
        if isinstance(obj, dict):
            if "hashtag_name" in obj:
                hashtags.append(obj["hashtag_name"])
            for v in obj.values():
                find_hashtags(v)
        elif isinstance(obj, list):
            for item in obj:
                find_hashtags(item)

    find_hashtags(data)

    # 封面图
    og_cover = None
    og_m = re.search(r'<meta[^>]*property="og:image"[^>]*content="([^"]+)"', html)
    if og_m:
        og_cover = og_m.group(1)
    if og_cover and og_cover not in cover_urls:
        cover_urls.insert(0, og_cover)

    return {
        "aweme_id": aweme_id,
        "desc": desc,
        "author": {
            "nickname": author_node.get("nickname", ""),
            "unique_id": author_node.get("unique_id", ""),
            "uid": author_node.get("uid", ""),
        },
        "statistics": {
            "digg_count": stats.get("digg_count", 0),
            "comment_count": stats.get("comment_count", 0),
            "share_count": stats.get("share_count", 0),
            "collect_count": stats.get("collect_count", 0),
        },
        "create_time": create_time,
        "hashtags": list(dict.fromkeys(hashtags)),
        "media": {
            "body_images": image_urls,
            "videos": video_urls,
            "covers": cover_urls,
        },
        "total_media": len(image_urls) + len(video_urls),
    }


def fix_url(u: str) -> str:
    if u.startswith("//"):
        return "https:" + u
    return u


def find_in_tree(obj, key: str):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = find_in_tree(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for item in obj:
            r = find_in_tree(item, key)
            if r is not None:
                return r
    return None


def find_value(obj, key: str):
    result = find_in_tree(obj, key)
    return result


# ===================== 用户主页 API =====================
@app.post("/api/user-posts")
async def get_user_posts(data: UserPostsRequest):
    """获取用户作品列表（第一页作为预览）"""
    if not _cookie_store:
        raise HTTPException(400, "请先设置 Cookie")

    sec_uid = extract_sec_uid(data.url.strip())
    if not sec_uid:
        raise HTTPException(400, "无法从链接提取 sec_uid")

    posts, _, _ = fetch_user_posts_page(sec_uid, max_cursor="0", count=18)
    return {
        "sec_uid": sec_uid,
        "count": len(posts),
        "posts": posts,
    }


@app.post("/api/user-posts/all")
async def get_all_user_posts(data: UserPostsRequest):
    """分页拉取用户全部作品列表"""
    if not _cookie_store:
        raise HTTPException(400, "请先设置 Cookie")

    sec_uid = extract_sec_uid(data.url.strip())
    if not sec_uid:
        raise HTTPException(400, "无法从链接提取 sec_uid")

    all_posts = []
    max_cursor = "0"
    while True:
        posts, has_more, next_cursor = fetch_user_posts_page(sec_uid, max_cursor=max_cursor, count=35)
        if not posts:
            break
        all_posts.extend(posts)
        if not has_more:
            break
        max_cursor = next_cursor
        time.sleep(0.3)

    return {
        "sec_uid": sec_uid,
        "total": len(all_posts),
        "posts": mark_posts_downloaded(all_posts, "douyin"),
    }

def extract_sec_uid(url: str) -> Optional[str]:
    """从用户主页链接提取 sec_uid"""
    # douyin.com/user/MS4wLjAB...
    m = re.search(r'/user/(MS4w[A-Za-z0-9_\-]+)', url)
    if m:
        return m.group(1)
    # 如果本身就是 sec_uid
    if url.startswith("MS4w"):
        return url
    return None


def fetch_user_posts_page(sec_uid: str, max_cursor: str = "0", count: int = 18) -> tuple:
    """拉取一页用户作品，返回 (posts_list, has_more, next_max_cursor)"""
    params = urllib.parse.urlencode({
        "sec_user_id": sec_uid,
        "count": str(count),
        "max_cursor": max_cursor,
        "aid": "6383",
        "version_code": "170400",
        "device_platform": "webapp",
        "cookie_enabled": "true",
        "publish_video_strategy_type": "2",
    })
    url = f"https://www.douyin.com/aweme/v1/web/aweme/post/?{params}"
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Referer": "https://www.douyin.com/",
        "Cookie": _cookie_store,
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"fetch_user_posts_page 失败: {e}")
        return [], False, max_cursor

    aweme_list = data.get("aweme_list", [])
    posts = []
    for a in aweme_list:
        post = extract_post_info(a)
        posts.append(post)

    has_more = data.get("has_more", 0)
    next_cursor = str(data.get("max_cursor", 0)) if data.get("max_cursor") else max_cursor
    return posts, has_more == 1, next_cursor


def extract_post_info(aweme: dict) -> dict:
    """从 aweme 对象提取摘要信息"""
    desc = (aweme.get("desc") or "").strip()
    aweme_id = aweme.get("aweme_id", "")
    author = aweme.get("author", {})
    stats = aweme.get("statistics", {})
    create_time = aweme.get("create_time", 0)

    # 判断媒体类型
    images = aweme.get("images")
    video = aweme.get("video")
    media_type = "image" if images else "video"

    # 确定下载 URL
    download_urls = []
    if images:
        for img in images:
            ul = img.get("url_list", [])
            if ul:
                # 优先取无水印 URL（通常 url_list[1] 或最后一个是无水印）
                url = ul[-1] if len(ul) > 1 else ul[0]
                download_urls.append(url)
    elif video:
        play_addr = video.get("play_addr", {})
        ul = play_addr.get("url_list", [])
        if ul:
            download_urls.append(ul[0])

    # Live Photo（抖音 live 动态图，存为视频）
    ipi = aweme.get("image_post_info")
    if ipi:
        has_live = False
        for img in (ipi.get("images", ipi if isinstance(ipi, list) else []) or []):
            if isinstance(img, dict):
                # Live photo 可能带有 video 字段
                live_video = img.get("video", {}).get("play_addr", {})
                live_ul = live_video.get("url_list", [])
                if live_ul:
                    download_urls.append(live_ul[0])
                    has_live = True
                elif not download_urls:
                    # 普通图片（只在没有其他图片时追加）
                    ul = img.get("url_list", [])
                    if ul: download_urls.append(ul[-1] if len(ul) > 1 else ul[0])
        if has_live:
            if media_type == "text": media_type = "video"
            elif media_type == "image" and download_urls: media_type = "mixed"
        elif not download_urls and has_live:
            media_type = "video"

    # 封面
    cover = None
    if video:
        cv = video.get("cover", {}) or video.get("origin_cover", {})
        cl = cv.get("url_list", [])
        if cl:
            cover = cl[0]
    if not cover and images:
        cover = download_urls[0] if download_urls else None

    return {
        "aweme_id": aweme_id,
        "desc": desc,
        "author_nickname": author.get("nickname", ""),
        "create_time": create_time,
        "media_type": media_type,
        "media_count": len(download_urls),
        "download_urls": download_urls,
        "cover_url": cover,
        "statistics": {
            "digg_count": stats.get("digg_count", 0),
            "comment_count": stats.get("comment_count", 0),
            "share_count": stats.get("share_count", 0),
        },
    }


# ===================== 下载 API =====================
@app.post("/api/download")
async def download_single(data: DownloadRequest):
    """下载单个媒体文件"""
    if not _cookie_store:
        raise HTTPException(400, "请先设置 Cookie")

    url = data.url.strip()
    if not url:
        raise HTTPException(400, "下载 URL 为空")

    desc = data.desc or data.aweme_id or "download"
    filename = sanitize_filename(desc)
    ext = ".mp4" if data.media_type == "video" else ".jpg"
    platform = data.platform or "douyin"
    filepath = _download_dir(platform, data.author) / (filename + ext)

    # 避免重复下载
    if filepath.exists():
        record_download(platform, data.aweme_id, data.desc, data.url, data.author)
        return {
            "ok": True,
            "filename": filepath.name,
            "path": str(filepath.relative_to(DOWNLOADS_DIR)),
            "size": filepath.stat().st_size,
            "cached": True,
        }

    success = download_file(url, filepath)
    if success and filepath.exists():
        record_download(platform, data.aweme_id, data.desc, data.url, data.author)
        return {
            "ok": True,
            "filename": filepath.name,
            "path": str(filepath.relative_to(DOWNLOADS_DIR)),
            "size": filepath.stat().st_size,
        }
    else:
        raise HTTPException(500, "下载失败")


def download_file(url: str, filepath: Path) -> bool:
    """下载文件到指定路径，带重试"""
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Referer": "https://www.douyin.com/",
                "Cookie": _cookie_store or "",
            })
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
            if len(data) > 100:  # 至少 100 字节才认为有效
                filepath.write_bytes(data)
                return True
        except Exception as e:
            if attempt == 3:
                print(f"下载失败 {url[:60]}...: {e}")
            time.sleep(1)
    return False


def sanitize_filename(s: str) -> str:
    """清理文件名"""
    s = re.sub(r'[<>:"/\\|?*]', '_', s)
    s = re.sub(r'\s+', '_', s)
    return s[:80]


# ===================== 下载队列 API =====================
_queue_tasks: dict = {}

@app.post("/api/queue/submit")
async def queue_submit(data: QueueSubmitRequest):
    """提交下载队列"""
    items = data.items
    if not items: raise HTTPException(400, "无下载项")
    task_id = hashlib.md5(f"{time.time()}{len(items)}".encode()).hexdigest()[:12]
    _queue_tasks[task_id] = {"status": "running", "total": len(items), "done": 0, "fail": 0}
    threading.Thread(target=_queue_worker, args=(task_id, items), daemon=True).start()
    return {"task_id": task_id}

@app.get("/api/queue/status/{task_id}")
async def queue_status(task_id: str):
    t = _queue_tasks.get(task_id)
    if not t: raise HTTPException(404, "任务不存在")
    return {"task_id": task_id, "status": t["status"], "total": t["total"], "done": t["done"], "fail": t["fail"]}

def _queue_worker(task_id: str, items: list):
    """队列工作线程"""
    for i, item in enumerate(items):
        try:
            url = item.get("url", "")
            desc = item.get("desc", "") or ""
            aweme_id = item.get("aweme_id", "") or ""
            platform = item.get("platform", "")
            media_type = item.get("media_type", "video")
            author = item.get("author", "") or ""
            suffix = item.get("suffix", "")
            if re.search(r'\.mp4|video|stream', url, re.IGNORECASE) and media_type != "video":
                media_type = "video"
            ext = ".mp4" if media_type == "video" else ".jpg"
            filename = sanitize_filename(desc or aweme_id) + suffix + ext
            filepath = _download_dir(platform, author) / filename
            # 下载
            if platform == "weibo":
                success = download_generic(url, filepath, WB_REFERER)
            elif platform == "instagram":
                success = download_generic(url, filepath, IG_REFERER)
            elif platform == "bilibili":
                success = download_generic(url, filepath, "https://www.bilibili.com/")
            else:
                success = download_file(url, filepath)
            if success and filepath.exists():
                item["result"] = "success"
                item["filepath"] = str(filepath)
                _queue_tasks[task_id]["done"] += 1
                try:
                    with sqlite3.connect(str(HISTORY_DB)) as conn:
                        conn.execute("INSERT OR IGNORE INTO downloads (platform, author, desc, url, filepath, created_at) VALUES (?,?,?,?,?,?)",
                                     (platform, author, desc or aweme_id, url, str(filepath), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
                        conn.commit()
                except: pass
            else:
                item["result"] = "failed"
                _queue_tasks[task_id]["fail"] += 1
        except Exception:
            item["result"] = "failed"
            _queue_tasks[task_id]["fail"] += 1
    _queue_tasks[task_id]["status"] = "done"


# ===================== 批量下载 API =====================
@app.post("/api/batch-download/start")
async def start_batch(data: BatchStartRequest):
    """启动批量下载任务"""
    if not _cookie_store:
        raise HTTPException(400, "请先设置 Cookie")

    sec_uid = extract_sec_uid(data.url.strip()) if data.url else data.sec_uid
    if not sec_uid:
        raise HTTPException(400, "无法提取 sec_uid")

    task_id = hashlib.md5(f"{sec_uid}{time.time()}".encode()).hexdigest()[:12]

    _batch_tasks[task_id] = {
        "status": "preparing",
        "total": 0,
        "completed": 0,
        "failed": 0,
        "items": [],
    }

    # 后台线程执行
    thread = threading.Thread(target=_batch_download_worker, args=(task_id, sec_uid), daemon=True)
    thread.start()

    return {"task_id": task_id, "status": "preparing"}


@app.get("/api/batch-download/status/{task_id}")
async def get_batch_status(task_id: str):
    """查询批量下载进度"""
    task = _batch_tasks.get(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    return task


def _batch_download_worker(task_id: str, sec_uid: str):
    """后台批量下载工作线程"""
    task = _batch_tasks[task_id]
    try:
        # 1. 拉取全量列表
        task["status"] = "fetching"
        all_posts = []
        max_cursor = "0"
        for page in range(30):  # 安全上限 30 页
            try:
                posts, has_more, next_cursor = fetch_user_posts_page(sec_uid, max_cursor=max_cursor, count=35)
            except Exception:
                break
            if not posts:
                break
            all_posts.extend(posts)
            if not has_more:
                break
            max_cursor = next_cursor
            time.sleep(0.2)

        # 2. 展开所有下载项
        items = []
        for post in all_posts:
            for idx, url in enumerate(post["download_urls"]):
                desc = post["desc"] or post["aweme_id"]
                suffix = f"_{idx+1}" if len(post["download_urls"]) > 1 else ""
                name = sanitize_filename(desc) + suffix
                ext = ".jpg" if post["media_type"] == "image" else ".mp4"
                items.append({
                    "filename": name + ext,
                    "url": url,
                    "aweme_id": post["aweme_id"],
                    "desc": post["desc"],
                    "status": "pending",
                })

        task["total"] = len(items)
        task["items"] = items
        task["status"] = "downloading"

        # 3. 下载（串行，避免激怒 CDN）
        for i, item in enumerate(items):
            filepath = DOWNLOADS_DIR / item["filename"]
            if filepath.exists():
                item["status"] = "cached"
                item["size"] = filepath.stat().st_size
                task["completed"] += 1
            else:
                ok = download_file(item["url"], filepath)
                if ok and filepath.exists():
                    item["status"] = "done"
                    item["size"] = filepath.stat().st_size
                    task["completed"] += 1
                else:
                    item["status"] = "failed"
                    task["failed"] += 1
            time.sleep(0.15)  # 限速

        task["status"] = "done"
    except Exception as e:
        task["status"] = "error"
        task["error"] = str(e)


# ===================== 微博 API =====================
_wb_cookie_store: Optional[str] = None
WB_COOKIE_FILE = BASE_DIR / "wb_cookie.txt"
if WB_COOKIE_FILE.exists():
    _wb_cookie_store = WB_COOKIE_FILE.read_text(encoding="utf-8").strip()

WB_REFERER = "https://weibo.com/"


@app.get("/api/wb/cookie")
async def wb_get_cookie_status():
    return {"has_cookie": bool(_wb_cookie_store), "preview": (_wb_cookie_store or "")[:30] + "..." if _wb_cookie_store else ""}


@app.post("/api/wb/cookie")
async def wb_set_cookie(data: CookieSet):
    global _wb_cookie_store
    cookie = data.cookie.strip()
    if not cookie:
        _wb_cookie_store = None
        return {"ok": True, "has_cookie": False}
    if not re.search(r'[=;]', cookie):
        raise HTTPException(400, "Cookie 格式不正确，应为 key=value; key2=value2 形式")
    _wb_cookie_store = cookie
    WB_COOKIE_FILE.write_text(cookie, encoding="utf-8")
    return {"ok": True, "has_cookie": True, "preview": cookie[:30] + "..."}


@app.post("/api/wb/user-posts")
async def wb_get_user_posts(data: UserPostsRequest):
    """获取微博用户帖子列表（第一页预览）"""
    if not _wb_cookie_store:
        raise HTTPException(400, "请先设置微博 Cookie（SUB cookie）")
    uid = extract_wb_uid(data.url.strip())
    if not uid:
        raise HTTPException(400, "无法从链接提取用户 UID，请使用 weibo.com/u/{uid} 格式")
    posts, _, _ = fetch_wb_posts_page(uid, page=1)
    return {"uid": uid, "count": len(posts), "posts": posts}


@app.post("/api/wb/user-posts/all")
async def wb_get_all_user_posts(data: UserPostsRequest):
    """分页拉取微博用户全部帖子"""
    if not _wb_cookie_store:
        raise HTTPException(400, "请先设置微博 Cookie（SUB cookie）")
    uid = extract_wb_uid(data.url.strip())
    if not uid:
        raise HTTPException(400, "无法从链接提取用户 UID")
    all_posts = []
    page = 1
    while page <= 50:
        posts, has_more, _ = fetch_wb_posts_page(uid, page=page)
        if not posts:
            break
        all_posts.extend(posts)
        if not has_more:
            break
        page += 1
        time.sleep(0.3)
    return {"uid": uid, "total": len(all_posts), "posts": mark_posts_downloaded(all_posts, "weibo")}


def extract_wb_uid(url: str) -> Optional[str]:
    m = re.search(r'/u/(\d+)', url)
    if m:
        return m.group(1)
    m = re.search(r'weibo\.com/(\d{7,12})', url)
    if m:
        return m.group(1)
    if re.match(r'^\d{7,12}$', url.strip()):
        return url.strip()
    return None


def fetch_wb_posts_page(uid: str, page: int = 1) -> tuple:
    """拉取一页微博帖子，返回 (posts, has_more, since_id)"""
    url = f"https://weibo.com/ajax/statuses/mymblog?uid={uid}&page={page}&feature=0"
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": f"https://weibo.com/u/{uid}",
        "X-Requested-With": "XMLHttpRequest",
        "Cookie": _wb_cookie_store,
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"fetch_wb_posts_page 失败: {e}")
        return [], False, "0"

    if data.get("ok") != 1:
        return [], False, "0"

    posts_list = data.get("data", {}).get("list", [])
    since_id = data.get("data", {}).get("since_id", "0")
    posts = []
    for p in posts_list:
        post = extract_wb_post(p, uid)
        if post:
            posts.append(post)

    has_more = len(posts_list) > 0 and str(since_id) != "0"
    return posts, has_more, str(since_id)


def _fix_wb_url(u: str) -> str:
    """修复微博 URL：补 https、升级 http→https"""
    if not u:
        return u
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http://"):
        return "https://" + u[7:]
    return u


def extract_wb_post(p: dict, target_uid: str = "") -> dict:
    """从微博 post 对象提取信息，过滤转发/非本人微博（只保留原创）"""
    # 转发微博有 retweeted_status（含有效 id），跳过
    rt = p.get("retweeted_status")
    if rt and isinstance(rt, dict) and (rt.get("id") or rt.get("mid")):
        return None

    user = p.get("user") or {}
    # 作者 UID 必须匹配目标用户
    if target_uid:
        post_uid = str(user.get("id") or user.get("idstr") or "")
        if post_uid and post_uid != str(target_uid):
            return None

    text = (p.get("text_raw") or p.get("text") or "").strip()
    mid = p.get("mid") or p.get("id") or ""

    author_name = user.get("screen_name", "")

    created = p.get("created_at", "")
    attitudes = p.get("attitudes_count", 0)
    comments = p.get("comments_count", 0)
    reposts = p.get("reposts_count", 0)

    # 图片
    pic_ids = p.get("pic_ids", []) or []
    pic_infos = p.get("pic_infos", {}) or {}

    download_urls = []
    media_type = "text"
    has_dynamic = False  # 标记是否有动态图的 MP4

    if pic_infos:
        media_type = "image"
        for pid in pic_ids:
            info = pic_infos.get(pid, {})
            largest = info.get("largest") or info.get("large") or info.get("original") or {}
            img_url = largest.get("url", "")
            if img_url:
                download_urls.append(_fix_wb_url(img_url))
            # 动态图：每个 pic_info 里可能有 video 字段（MP4格式）
            dyn_video = info.get("video", "")
            if dyn_video and not dyn_video.startswith("http"):
                # 可能是相对路径或空字符串
                pass
            elif dyn_video and dyn_video.startswith("http"):
                download_urls.append(_fix_wb_url(dyn_video))
                has_dynamic = True

    # 动态图类型检测
    if has_dynamic and media_type == "image":
        media_type = "mixed"

    # Live Photo（微博实况图，存为视频）
    live_photo = p.get("live_photo", []) or []
    for lp in live_photo:
        video_url = lp.get("video", lp.get("url", ""))
        if video_url:
            download_urls.append(_fix_wb_url(video_url))
            if media_type == "text": media_type = "video"
            elif media_type == "image": media_type = "mixed"  # 图片 + 实况视频

    # 视频
    page_info = p.get("page_info") or {}
    if page_info and page_info.get("object_type") == "video":
        media_type = "video" if not download_urls else "mixed"
        media_info = page_info.get("media_info") or {}
        # 选最高清
        for key in ("mp4_1080p_mp4", "mp4_720p_mp4", "mp4_hd_mp4", "stream_url", "mp4_sd_mp4"):
            vid_url = media_info.get(key, "")
            if vid_url:
                download_urls.append(_fix_wb_url(vid_url))
                break
        if not download_urls:
            urls = page_info.get("urls", {})
            for k in ("mp4_1080p_mp4", "mp4_720p_mp4", "mp4_hd_mp4"):
                if k in urls:
                    download_urls.append(_fix_wb_url(urls[k]))
                    break

    # 封面
    cover = None
    # 图片帖：用第一张图
    if download_urls and media_type == "image":
        cover = download_urls[0]
    # 图片帖补充：从 pic_infos 取第一张
    if not cover and pic_infos:
        for pid in (p.get("pic_ids") or []):
            info = pic_infos.get(pid, {})
            u = (info.get("largest") or info.get("large") or {}).get("url", "")
            if u:
                cover = _fix_wb_url(u)
                break
    # 视频帖：从 page_info.page_pic 取封面
    if not cover and page_info:
        pp = page_info.get("page_pic", "") or ""
        if isinstance(pp, str) and pp:
            cover = _fix_wb_url(pp)
        elif isinstance(pp, dict):
            u = pp.get("url", "")
            if u:
                cover = _fix_wb_url(u)
    return {
        "id": str(mid),
        "desc": text,
        "author_nickname": author_name,
        "create_time": created,
        "media_type": media_type,
        "media_count": len(download_urls),
        "download_urls": download_urls,
        "cover_url": cover,
        "statistics": {
            "digg_count": attitudes,
            "comment_count": comments,
            "share_count": reposts,
        },
    }


@app.post("/api/wb/download")
async def wb_download_single(data: DownloadRequest):
    """下载微博单个媒体文件"""
    if not _wb_cookie_store:
        raise HTTPException(400, "请先设置微博 Cookie")
    url = data.url.strip()
    if not url:
        raise HTTPException(400, "下载 URL 为空")
    desc = data.desc or data.aweme_id or "download"
    filename = sanitize_filename(desc)
    ext = ".mp4" if data.media_type == "video" else ".jpg"
    platform = data.platform or "weibo"
    filepath = _download_dir(platform, data.author) / (filename + ext)
    if filepath.exists():
        record_download(platform, data.aweme_id, data.desc, data.url, data.author)
        return {"ok": True, "filename": filepath.name, "path": str(filepath.relative_to(DOWNLOADS_DIR)), "size": filepath.stat().st_size, "cached": True}
    success = download_generic(url, filepath, WB_REFERER)
    if success and filepath.exists():
        record_download(platform, data.aweme_id, data.desc, data.url, data.author)
        return {"ok": True, "filename": filepath.name, "path": str(filepath.relative_to(DOWNLOADS_DIR)), "size": filepath.stat().st_size}
    raise HTTPException(500, "下载失败")


def download_generic(url: str, filepath: Path, referer: str = "") -> bool:
    """通用文件下载，带重试"""
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Referer": referer or "https://weibo.com/",
            })
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
            if len(data) > 100:
                filepath.write_bytes(data)
                return True
        except Exception as e:
            if attempt == 3:
                print(f"download_generic 失败 {url[:60]}...: {e}")
            time.sleep(1)
    return False


@app.get("/api/wb/proxy-image")
async def wb_proxy_image(url: str):
    """代理微博图片，绕过 CDN Referer 拦截"""
    import io as _io
    if not url or not url.startswith(("http://", "https://")):
        raise HTTPException(400, "Invalid URL")
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Referer": "https://weibo.com/",
            "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Cache-Control": "no-cache",
        })
        ctx = None
        try:
            import ssl
            ctx = ssl.create_default_context()
        except: pass
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            data = resp.read()
            # 如果返回了 gzip 数据，解压
            if resp.headers.get("Content-Encoding") == "gzip":
                import gzip
                data = gzip.decompress(data)
            content_type = resp.headers.get("Content-Type", "image/jpeg")
        return StreamingResponse(
            _io.BytesIO(data),
            media_type=content_type,
            headers={"Cache-Control": "public, max-age=86400"}
        )
    except Exception as e:
        print(f"[proxy-image] {url[:80]}... error: {e}")
        raise HTTPException(502, f"代理请求失败: {e}")


# ===================== Instagram API =====================
_ig_cookie_store: Optional[str] = None
IG_COOKIE_FILE = BASE_DIR / "ig_cookie.txt"
if IG_COOKIE_FILE.exists():
    _ig_cookie_store = IG_COOKIE_FILE.read_text(encoding="utf-8").strip()

IG_APP_ID = "936619743392459"
IG_REFERER = "https://www.instagram.com/"


@app.get("/api/ig/cookie")
async def ig_get_cookie_status():
    return {"has_cookie": bool(_ig_cookie_store), "preview": (_ig_cookie_store or "")[:30] + "..." if _ig_cookie_store else ""}


@app.post("/api/ig/cookie")
async def ig_set_cookie(data: CookieSet):
    global _ig_cookie_store
    cookie = data.cookie.strip()
    if not cookie:
        _ig_cookie_store = None
        return {"ok": True, "has_cookie": False}
    if not re.search(r'[=;]', cookie):
        raise HTTPException(400, "Cookie 格式不正确")
    _ig_cookie_store = cookie
    IG_COOKIE_FILE.write_text(cookie, encoding="utf-8")
    return {"ok": True, "has_cookie": True, "preview": cookie[:30] + "..."}


def _ig_csrf() -> str:
    if not _ig_cookie_store: return ""
    m = re.search(r'csrftoken=([^;]+)', _ig_cookie_store)
    return m.group(1) if m else ""


def _ig_headers() -> dict:
    return {"User-Agent": UA, "Cookie": _ig_cookie_store or "", "X-CSRFToken": _ig_csrf(),
            "X-IG-App-ID": IG_APP_ID, "Accept": "*/*", "Referer": IG_REFERER}


@app.post("/api/ig/user-posts")
async def ig_get_user_posts(data: UserPostsRequest):
    if not _ig_cookie_store:
        raise HTTPException(400, "请先设置 Instagram Cookie")
    raw = extract_ig_user_id(data.url.strip())
    posts, _, _ = fetch_ig_posts(raw, max_id="")
    return {"user_id": raw, "count": len(posts), "posts": posts}


@app.post("/api/ig/user-posts/all")
async def ig_get_all_user_posts(data: UserPostsRequest):
    if not _ig_cookie_store:
        raise HTTPException(400, "请先设置 Instagram Cookie")
    raw = extract_ig_user_id(data.url.strip())
    # 先尝试解析用户名到数字ID
    uid = raw
    if not raw.isdigit():
        uid = resolve_ig_user_id(raw)
    
    all_posts = []
    # 优先用数字ID
    if uid.isdigit():
        max_id = ""
        for _ in range(50):
            posts, more, nid = fetch_ig_posts(uid, max_id=max_id)
            if not posts: break
            all_posts.extend(posts)
            if not more: break
            max_id = nid
            time.sleep(0.3)
    
    # 如果数字ID没拉取到，或用用户名本身
    if not all_posts and raw != uid:
        max_id = ""
        for _ in range(50):
            posts, more, nid = fetch_ig_posts(raw, max_id=max_id)
            if not posts: break
            all_posts.extend(posts)
            if not more: break
            max_id = nid
            time.sleep(0.3)
    
    return {"user_id": raw, "total": len(all_posts), "posts": mark_posts_downloaded(all_posts, "instagram")}


def extract_ig_user_id(url: str) -> Optional[str]:
    m = re.search(r'instagram\.com/([a-zA-Z0-9_.]+)/?', url)
    if m and m.group(1) not in ("p", "reel", "stories", "explore"):
        return m.group(1).rstrip("/")
    return url.strip()


def resolve_ig_user_id(username_or_id: str) -> str:
    """用户名转数字 ID，带重试防限流"""
    if username_or_id.isdigit(): return username_or_id
    # 先从 Cookie 里的 ds_user_id 判断是否是本人（避免额外请求）
    if _ig_cookie_store:
        m = re.search(r'ds_user_id=(\d+)', _ig_cookie_store)
        self_id = m.group(1) if m else ""
    else:
        self_id = ""
    # 尝试多个域名：i.instagram.com 优先（更友好）
    domains = ["i.instagram.com", "www.instagram.com"]
    for domain in domains:
        for attempt in range(3):
            try:
                url = f"https://{domain}/api/v1/users/web_profile_info/?username={username_or_id}"
                hdrs = _ig_headers()
                hdrs["Accept-Encoding"] = "gzip, deflate, br"
                req = urllib.request.Request(url, headers=hdrs)
                with urllib.request.urlopen(req, timeout=15) as resp:
                    raw = resp.read()
                    # Handle gzip
                    try:
                        import gzip
                        raw = gzip.decompress(raw)
                    except: pass
                    data = json.loads(raw.decode())
                uid = data.get("data", {}).get("user", {}).get("id", "")
                if uid:
                    return uid
            except Exception as e:
                msg = str(e)
                if "429" in msg or "429" in str(type(e)):
                    time.sleep(2 * (attempt + 1))
                elif attempt < 2:
                    time.sleep(1)
    return username_or_id  # 兜底


def fetch_ig_posts(user_id: str, max_id: str = "") -> tuple:
    """拉取 Instagram 用户帖子。优先用数字 ID；用户名先转 ID"""
    params = {"count": "12"}
    if max_id: params["max_id"] = max_id
    
    # Build URL — always prefer numeric ID
    if user_id.isdigit():
        base = f"https://i.instagram.com/api/v1/feed/user/{user_id}/"
    else:
        base = f"https://www.instagram.com/api/v1/feed/user/{user_id}/username/"
    url = base + "?" + urllib.parse.urlencode(params)
    
    hdrs = _ig_headers()
    hdrs["Accept-Encoding"] = "gzip, deflate, br"
    req = urllib.request.Request(url, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            try:
                import gzip
                raw = gzip.decompress(raw)
            except: pass
            data = json.loads(raw.decode())
    except Exception as e:
        print(f"fetch_ig_posts failed for {user_id}: {e}")
        # Fallback: if username path fails, try resolving to numeric ID
        if not user_id.isdigit():
            uid = resolve_ig_user_id(user_id)
            if uid.isdigit() and uid != user_id:
                return fetch_ig_posts(uid, max_id)
        return [], False, ""
    
    items = data.get("items", [])
    # If items is not a list, API might have returned different structure
    if not isinstance(items, list):
        # Try username path fallback
        if not user_id.isdigit():
            uid = resolve_ig_user_id(user_id)
            if uid.isdigit() and uid != user_id:
                return fetch_ig_posts(uid, max_id)
        return [], False, ""
    
    posts = [extract_ig_post(p) for p in items]
    return posts, data.get("more_available", False), str(data.get("next_max_id", ""))


def extract_ig_post(p: dict) -> dict:
    cap = p.get("caption"); caption = ""
    if isinstance(cap, dict): caption = (cap.get("text") or "").strip()
    pid = str(p.get("pk", ""))
    mt = p.get("media_type", 1)
    dl = []
    tl = "image"
    if mt == 8:
        for cm in p.get("carousel_media", []):
            iv = cm.get("image_versions2", {}).get("candidates", [])
            if iv: dl.append(iv[0].get("url", ""))
            vv = cm.get("video_versions", [])
            if vv: dl.append(vv[0].get("url", ""))
    elif mt == 2:
        tl = "video"
        vv = p.get("video_versions", [])
        if vv: dl.append(vv[0].get("url", ""))
        iv = p.get("image_versions2", {}).get("candidates", [])
        if iv and not dl: dl.append(iv[0].get("url", ""))
    else:
        iv = p.get("image_versions2", {}).get("candidates", [])
        if iv: dl.append(iv[0].get("url", ""))
    cover = ""
    iv = p.get("image_versions2", {}).get("candidates", [])
    if iv: cover = iv[0].get("url", "")
    return {"id": pid, "desc": caption, "author_nickname": "", "create_time": p.get("taken_at", 0),
            "media_type": tl, "media_count": len(dl), "download_urls": dl, "cover_url": cover,
            "statistics": {"digg_count": p.get("like_count",0), "comment_count": p.get("comment_count",0), "share_count": 0}}


@app.post("/api/ig/download")
async def ig_download_single(data: DownloadRequest):
    if not _ig_cookie_store: raise HTTPException(400, "请先设置 Instagram Cookie")
    url = data.url.strip()
    if not url: raise HTTPException(400, "URL 为空")
    filename = sanitize_filename(data.desc or data.aweme_id or "download")
    ext = ".mp4" if data.media_type == "video" else ".jpg"
    platform = data.platform or "instagram"
    filepath = _download_dir(platform, data.author) / (filename + ext)
    if filepath.exists():
        record_download(platform, data.aweme_id, data.desc, data.url, data.author)
        return {"ok": True, "filename": filepath.name, "path": str(filepath.relative_to(DOWNLOADS_DIR)), "size": filepath.stat().st_size, "cached": True}
    if download_generic(url, filepath, IG_REFERER) and filepath.exists():
        record_download(platform, data.aweme_id, data.desc, data.url, data.author)
        return {"ok": True, "filename": filepath.name, "path": str(filepath.relative_to(DOWNLOADS_DIR)), "size": filepath.stat().st_size}
    raise HTTPException(500, "下载失败")


# ===================== B站 (Bilibili) =====================
BL_COOKIE_FILE = BASE_DIR / "bili_cookie.txt"
_bl_cookie_store: Optional[str] = None
if BL_COOKIE_FILE.exists():
    _bl_cookie_store = BL_COOKIE_FILE.read_text(encoding="utf-8").strip()


def _bl_headers() -> dict:
    h = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}
    if _bl_cookie_store: h["Cookie"] = _bl_cookie_store
    return h


@app.get("/api/bl/cookie")
async def bl_get_cookie():
    return {"has_cookie": bool(_bl_cookie_store)}

@app.post("/api/bl/cookie")
async def bl_set_cookie(data: CookieSet):
    global _bl_cookie_store
    cookie = data.cookie.strip()
    BL_COOKIE_FILE.write_text(cookie, encoding="utf-8")
    _bl_cookie_store = cookie
    return {"ok": True}


def _fetch_bl_user_videos(mid: str, page: int = 1, count: int = 30) -> tuple:
    """拉取 B站用户视频列表 — API 直接请求"""
    # 尝试不带 WBI 的原生 API（需延时避开限流）
    time.sleep(2)
    api_url = f"https://api.bilibili.com/x/space/wbi/arc/search?mid={mid}&ps={count}&pn={page}&order=pubdate&platform=web&web_location=333.1387"
    hdrs = _bl_headers()
    hdrs["Referer"] = f"https://space.bilibili.com/{mid}/video"
    req = urllib.request.Request(api_url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode())
    code = data.get("code", 0)
    msg = data.get("message", "")
    if code != 0:
        raise ValueError(f"B站 API {code}: {msg}")
    vlist = data.get("data", {}).get("list", {}).get("vlist", [])
    has_more = len(vlist) >= count
    posts = []
    for v in vlist:
        posts.append({
            "id": str(v.get("bvid", v.get("aid", ""))),
            "desc": v.get("title", ""),
            "author_nickname": v.get("author", ""),
            "create_time": v.get("created", 0),
            "media_type": "video", "media_count": 1,
            "download_urls": [v.get("pic", "")],
            "cover_url": v.get("pic", ""),
            "statistics": {"digg_count": 0, "comment_count": v.get("comment", 0),
                           "share_count": 0, "play_count": v.get("play", 0)},
        })
    return posts, has_more


@app.post("/api/bl/user-posts/all")
async def bl_fetch_all(data: UserPostsRequest):
    url = data.url.strip()
    print(f"[bili] fetch URL: {url}")
    m = re.search(r'space\.bilibili\.com/(\d+)', url)
    mid = m.group(1) if m else url.strip()
    print(f"[bili] extracted mid: {mid}")
    if not mid.isdigit():
        raise HTTPException(400, "无法提取 B站 UID")
    if not _bl_cookie_store:
        raise HTTPException(400, "请先设置 B站 Cookie")
    all_posts = []
    page = 1
    max_pages = 6
    while len(all_posts) < max_pages * 30:
        try:
            posts, has_more = _fetch_bl_user_videos(mid, page, 30)
            all_posts.extend(posts)
            if not has_more: break
            page += 1
            time.sleep(2)  # 防限流
        except Exception as e:
            print(f"[bili] fetch page {page} error: {e}")
            break
    return {"posts": all_posts, "total": len(all_posts)}


def _get_bl_live_stream_url(room_id: str) -> str:
    """获取 B站直播流地址"""
    url = f"https://api.live.bilibili.com/room/v1/Room/playUrl?cid={room_id}&platform=web&qn=10000"
    req = urllib.request.Request(url, headers=_bl_headers())
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode())
    if data.get("code") != 0:
        raise ValueError(f"B站直播 API 错误: {data.get('message','')}")
    durls = data.get("data", {}).get("durl", [])
    if durls:
        return durls[0].get("url", "")
    raise ValueError("无法获取 B站 直播流地址")


def _extract_bl_live_room_id(url: str) -> str:
    # URL 解码后的纯数字匹配
    m = re.search(r'live\.bilibili\.com[/:](\d+)', url)
    if m: return m.group(1)
    # 直接的数字段（可能是 room_id）
    if url.strip().isdigit(): return url.strip()
    # 最后尝试提取任意 5+ 位数字
    m = re.search(r'(\d{5,})', url)
    if m: return m.group(1)
    return ""


# ===================== 直播录制 =====================
import subprocess, shutil

LIVE_DIR = BASE_DIR / "downloads" / "live"
LIVE_DIR.mkdir(parents=True, exist_ok=True)
_ffmpeg_path = shutil.which("ffmpeg") or "ffmpeg"
_recordings: dict = {}

def _extract_live_room_id(url: str) -> str:
    """从抖音直播链接提取 room_id"""
    import re as _re
    # 链接中的 room_id 参数（长数字）
    m = _re.search(r'room_id=(\d{10,})', url)
    if m: return m.group(1)
    # 路径中的数字（可能是短号）
    m = _re.search(r'live\.douyin\.com/(\d+)', url)
    if m: return m.group(1)
    if url.strip().isdigit(): return url.strip()
    return ""

def _get_live_stream_url(room_id: str) -> str:
    """通过抖音 API 获取直播流地址"""
    if not _cookie_store:
        raise ValueError("抖音 Cookie 未设置")
    url = f"https://live.douyin.com/webcast/room/web/enter/?aid=6383&web_rid={room_id}&live_id=1"
    headers = {
        "User-Agent": UA, "Cookie": _cookie_store,
        "Referer": f"https://live.douyin.com/{room_id}",
        "Accept": "application/json, text/plain, */*",
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = resp.read().decode("utf-8")
        if not body or not body.strip():
            raise ValueError(f"API 返回空响应 (room_id={room_id})")
        data = json.loads(body)
    # 调试：打印完整 data（限制长度）
    import pprint
    raw_dump = pprint.pformat(data, compact=True, depth=6)
    print(f"[live] FULL API response:\n{raw_dump[:3000]}")
    sc = data.get("status_code")
    if sc and sc != 0:
        raise ValueError(f"直播间未开播或已结束 (code={sc}, msg={data.get('status_msg','')})")
    # 遍历 data 内查找真正的房间对象
    inner = data.get("data", {})
    # 优先：data.data[0] 是实际的房间对象
    if isinstance(inner, dict) and "data" in inner and isinstance(inner["data"], list) and inner["data"]:
        room = inner["data"][0]
        print(f"[live] found data.data[0], keys: {list(room.keys())[:15]}")
        # 直接在 room 里找 stream_url
        stream = room.get("stream_url", {})
        if not stream or not isinstance(stream, dict):
            stream = room.get("web_stream_url", {})
        if isinstance(stream, dict) and stream:
            print(f"[live] room stream_url keys: {list(stream.keys())[:10]}")
            return _pick_stream(stream)
    # 兜底：data.room
    if isinstance(inner, dict) and "room" in inner:
        stream = inner["room"].get("stream_url", {}) if isinstance(inner["room"], dict) else {}
        if stream: return _pick_stream(stream)
    raise ValueError(f"未找到流地址，data keys: {list(inner.keys())[:10] if isinstance(inner,dict) else type(inner)}")

def _pick_stream(stream: dict) -> str:
    """从 stream_url 对象中选出最清晰的流（递归查找 http URL）"""
    def _find_url(obj, depth=0):
        if depth > 4: return None
        if isinstance(obj, str) and obj.startswith("http"):
            return obj
        if isinstance(obj, dict):
            # 按画质优先排序
            items = list(obj.items())
            def rank(item):
                ku = str(item[0]).upper()
                if "ORIGIN" in ku or "UHD" in ku: return 0
                if "FULL_HD" in ku or "1080" in ku: return 1
                if "HD" in ku or "720" in ku: return 2
                return 5
            items.sort(key=rank)
            for k, v in items:
                result = _find_url(v, depth + 1)
                if result: return result
        return None
    # 直接打印完整流对象便于调试
    import pprint
    print(f"[live] stream_url raw:\n{pprint.pformat(stream, depth=4)[:2000]}")
    url = _find_url(stream)
    if url: return url
    raise ValueError(f"流对象无可用 URL: {list(stream.keys())[:8]}")


@app.post("/api/live/start")
async def live_start(url: str = Query("")):
    # 判断平台
    if not url: raise HTTPException(400, "请输入直播链接")
    # URL 安全解码（浏览器可能传编码后的）
    url = urllib.parse.unquote(url)
    print(f"[live] decoded URL: {url}")
    # 平台分发
    is_bl = "bilibili.com" in url or "b23.tv" in url
    if is_bl:
        room_id = _extract_bl_live_room_id(url)
        print(f"[live] B站 room_id: {room_id}")
        if not room_id: raise HTTPException(400, "无法从 B站链接提取房间号")
        platform = "bilibili"
        try: stream_url = _get_bl_live_stream_url(room_id)
        except Exception as e: raise HTTPException(500, f"B站: {e}")
    else:
        room_id = _extract_live_room_id(url)
        if not room_id: raise HTTPException(400, "无法从链接提取房间号")
        platform = "douyin"
        try: stream_url = _get_live_stream_url(room_id)
        except Exception as e: raise HTTPException(500, f"抖音: {e}")

    for rid, rec in _recordings.items():
        if rec.get("room_id") == room_id and rec.get("status") == "recording":
            raise HTTPException(400, f"房间 {room_id} 正在录制中")
    rec_id = hashlib.md5(f"{room_id}{time.time()}".encode()).hexdigest()[:10]
    start_ts = time.strftime("%Y%m%d_%H%M%S")
    filename = f"live_{start_ts}_{room_id}.mp4"
    filepath = LIVE_DIR / filename
    try:
        # B站直播需要传 Referer + UA 头，否则 CDN 返回 403
        ffmpeg_cmd = [_ffmpeg_path, "-user_agent", UA, "-headers", f"Referer: https://live.bilibili.com/", "-i", stream_url, "-c", "copy", "-f", "mp4",
             "-movflags", "frag_keyframe+empty_moov", "-y", str(filepath)]
        proc = subprocess.Popen(
            ffmpeg_cmd,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise HTTPException(500, "ffmpeg 未安装或不在 PATH 中，请先安装 ffmpeg")
    _recordings[rec_id] = {
        "room_id": room_id, "status": "recording", "proc": proc, "platform": platform,
        "start_time": start_ts, "filepath": str(filepath), "filename": filename,
        "segment": 1, "last_check": time.time(),
    }
    # 启动守护线程，每 30 秒检查 ffmpeg 是否存活，挂了自动续录
    threading.Thread(target=_watch_recording, args=(rec_id, room_id, str(filepath)), daemon=True).start()
    return {"ok": True, "rec_id": rec_id, "room_id": room_id, "filename": filename}


def _watch_recording(rec_id: str, room_id: str, base_path: str):
    """后台守护：检测 ffmpeg 意外退出后自动续录"""
    seg = 1
    while True:
        time.sleep(30)
        rec = _recordings.get(rec_id)
        if not rec or rec.get("status") != "recording":
            break
        proc = rec.get("proc")
        if proc and proc.poll() is None:
            rec["last_check"] = time.time()
            continue  # 仍在录制
        # ffmpeg 已退出 — 尝试重新获取流地址并续录
        platform = rec.get("platform", "douyin")
        try:
            if platform == "bilibili":
                new_url = _get_bl_live_stream_url(room_id)
            else:
                new_url = _get_live_stream_url(room_id)
        except Exception:
            continue  # 可能直播已结束，再等一轮
        seg += 1
        suffix = f"_{seg}" if seg > 1 else ""
        base = str(Path(base_path).with_suffix(""))
        seg_path = base + suffix + ".mp4"
        try:
            new_proc = subprocess.Popen(
                [_ffmpeg_path, "-user_agent", UA, "-headers", "Referer: https://live.bilibili.com/",
                 "-i", new_url, "-c", "copy", "-f", "mp4",
                 "-movflags", "frag_keyframe+empty_moov", "-y", seg_path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            rec["proc"] = new_proc
            rec["segment"] = seg
            rec["last_check"] = time.time()
            print(f"[live] 自动续录 room={room_id} segment={seg}")
        except Exception as e:
            print(f"[live] 续录失败 room={room_id}: {e}")
            break


@app.post("/api/live/stop")
async def live_stop(rec_id: str = Query("")):
    rec = _recordings.get(rec_id)
    if not rec: raise HTTPException(404, "录制任务不存在")
    proc = rec.get("proc")
    if proc and proc.poll() is None:
        # 优雅关闭：先发 SIGINT（让 ffmpeg 写出 moov），等 5 秒，不行再强杀
        import signal
        try:
            proc.send_signal(signal.SIGINT)
        except Exception:
            proc.terminate()
        try: proc.wait(timeout=5)
        except: proc.kill()
    rec["status"] = "stopped"
    return {"ok": True}


@app.get("/api/live/status")
async def live_status():
    items = []
    for rid, rec in _recordings.items():
        proc = rec.get("proc")
        running = proc and proc.poll() is None
        fpath = str(rec.get("filepath", ""))
        size = os.path.getsize(fpath) if fpath and os.path.exists(fpath) else 0
        items.append({
            "rec_id": rid, "room_id": rec["room_id"],
            "status": "recording" if running else rec.get("status", "stopped"),
            "start_time": rec["start_time"], "filename": rec["filename"],
            "segment": rec.get("segment", 1),
            "size": size,
        })
    return {"recordings": items}


# ===================== 挂载静态文件（必须最后注册） =====================
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
