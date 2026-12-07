#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信公众号内容归档工具 —— 无需第三方服务、无需登录、无需 Docker，只用 Python 标准库。

用法：
    python3 wechat_sync.py <链接或含链接的txt> [更多链接...] [选项]

输入链接支持三种形式：
    1) 合集链接  https://mp.weixin.qq.com/mp/appmsgalbum?__biz=XXX&action=getalbum&album_id=YYY
       -> 匿名翻页拉取合集内全部文章的「标题 + 链接 + 日期」
    2) 单篇文章  https://mp.weixin.qq.com/s/XXXX   或   /s?__biz=..&mid=..&idx=..&sn=..
       -> 抓取标题、作者、发布日期、正文
    3) 含任意微信链接的文本文件（一行一个）

选项：
    --out DIR        输出根目录（默认 ./archive）
    --fulltext       同时把正文落成 Markdown
    --images         正文图片本地化（配合 --fulltext）
    --delay SEC      请求间隔，默认 1.5 秒
    --limit N        本次最多抓 N 篇正文，0 = 不限
    --csv            额外产出 标题清单.csv
    --json           进度走 stderr，最终结果以 JSON 打到 stdout
    --quiet          不打印进度

产出：
    <out>/<公众号名>/标题清单.md
    <out>/<公众号名>/标题清单.csv                 (--csv)
    <out>/<公众号名>/文章/YYYY-MM-DD 标题.md       (--fulltext)
    <out>/<公众号名>/images/*                     (--images)
    <out>/_state.json                             增量状态，别删

退出码：0 正常；1 没找到链接；2 全部请求失败。
"""

import argparse
import csv
import glob
import hashlib
import html as _html
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
CN_TZ = timezone(timedelta(hours=8))

QUIET = False


def log(msg=""):
    """进度一律走 stderr，好让 stdout 留给 --json 的结构化结果。"""
    if not QUIET:
        print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- http

def fetch(url, retries=3):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
            return raw.decode("utf-8", errors="ignore")
        except Exception as e:          # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"抓取失败: {url} ({last})")


def unesc(s):
    """标题里常混着 \\x26#39; 这种双重转义，反复解码到稳定为止。"""
    s = s or ""
    for _ in range(4):
        prev = s
        s = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), s)
        s = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), s)
        s = _html.unescape(s)
        if s == prev:
            break
    return s.strip()


def ts2date(ts):
    try:
        return datetime.fromtimestamp(int(ts), CN_TZ).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return ""


# ---------------------------------------------------------------- 合集
# 合集页把数据塞在 `window.cgiData = {...}` 里，是 JS 对象字面量而非 JSON
# （键无引号、含 `'0' * 1` 之类的表达式），所以要做括号配对 + 轻度归一化。

def _balanced(text, start, open_ch="[", close_ch="]"):
    """从 text[start] 处的 open_ch 开始，返回配对闭合后的子串。"""
    depth = 0
    for k in range(start, len(text)):
        if text[k] == open_ch:
            depth += 1
        elif text[k] == close_ch:
            depth -= 1
            if depth == 0:
                return text[start:k + 1]
    return ""


def _slice_after(page, key, open_ch, close_ch):
    m = re.search(re.escape(key) + r"\s*:\s*" + re.escape(open_ch), page)
    return _balanced(page, m.end() - 1, open_ch, close_ch) if m else None


def _js_normalize(blob):
    """把微信的 JS 对象字面量补成合法 JSON。"""
    b = re.sub(r"/\*.*?\*/", "", blob, flags=re.S)
    b = re.sub(r"'((?:[^'\\]|\\.)*)'", lambda m: json.dumps(m.group(1)), b)
    b = re.sub(r"([{,]\s*)([A-Za-z_$][\w$]*)\s*:", r'\1"\2":', b)
    b = re.sub(r'("(?:[^"\\]|\\.)*")\s*\*\s*1\b', r"\1", b)
    b = re.sub(r'("(?:[^"\\]|\\.)*")\s*===?\s*("(?:[^"\\]|\\.)*")',
               lambda m: "true" if json.loads(m.group(1)) == json.loads(m.group(2)) else "false", b)
    b = re.sub(r"\bundefined\b", "null", b)
    return re.sub(r",(\s*[}\]])", r"\1", b)


def _as_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _scalar(text, key, default=None):
    m = re.search(re.escape(key) +
                  r"\s*:\s*('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|-?\d+(?:\.\d+)?|true|false)", text)
    if not m:
        return default
    try:
        return json.loads(_js_normalize(m.group(1)))
    except json.JSONDecodeError:
        return default


def _split_items(arr):
    """把 `[ {...}, {...} ]` 拆成若干 `{...}` 子串。"""
    items, k = [], 1
    while k < len(arr) - 1:
        if arr[k] == "{":
            sub = _balanced(arr, k, "{", "}")
            if not sub:
                break
            items.append(sub)
            k += len(sub)
        else:
            k += 1
    return items


def parse_album_page(page):
    """从合集页 HTML 取出 {文章列表 / 公众号名 / 合集名 / 是否还有下一页}。"""
    arr = _slice_after(page, "articleList", "[", "]")
    if arr is None:
        return None
    arts = []
    for raw in _split_items(arr):
        try:
            it = json.loads(_js_normalize(raw))
        except json.JSONDecodeError:
            it = {}
        if not isinstance(it, dict):
            it = {}
        if not it:
            it = {k: _scalar(raw, k, "") for k in ("title", "url", "create_time", "msgid", "itemidx")}
        arts.append({
            "title": unesc(it.get("title")),
            "url": unesc(it.get("url")),
            "date": ts2date(it.get("create_time")),
            "msgid": str(it.get("msgid") or ""),
            "idx": str(it.get("itemidx") or ""),
        })
    return {
        "articles": arts,
        "nick": _scalar(page, "nick_name", "") or "",
        "album_title": _scalar(page, "msg_title", "") or "",
        # article_count 在页面里可能是 `'12' * 1` 这类表达式，归一出的是字符串
        "article_count": _as_int(_scalar(page, "article_count", 0)),
        "continue_flag": str(_scalar(page, "continue_flag", "0")),
        "ret": str(_scalar(page, "ret", "1")),
    }


def parse_album_url(url):
    biz = re.search(r"[?&]__biz=([^&#]+)", url)
    album = re.search(r"[?&]album_id=([0-9]+)", url)
    if not album:
        return None
    return (biz.group(1) if biz else ""), album.group(1)


def list_album(biz, album_id, delay=1.5):
    """翻页拉取合集全部文章，返回 (公众号名, 合集名, 接口标注篇数, [文章dict])。

    分页参数是 begin_msgid + begin_itemidx（不是 from_*，也不是 offset/page，
    那几个传了等于没传，会一直返回第一页）。
    """
    base = ("https://mp.weixin.qq.com/mp/appmsgalbum"
            f"?__biz={biz}&action=getalbum&album_id={album_id}&count=20")
    seen, out, nick, title, expect = set(), [], "", "", 0
    page_no, cursor = 0, ""
    while page_no < 200:
        page_no += 1
        info = parse_album_page(fetch(base + cursor))
        if page_no == 1 and (not info or info["ret"] != "0"):
            info = parse_album_page(fetch(base + "&scene=173"))
        if not info or info["ret"] != "0":
            log(f"    合集解析失败（第 {page_no} 页）")
            break
        nick = nick or info["nick"]
        title = title or info["album_title"]
        expect = expect or info["article_count"]
        fresh = 0
        for a in info["articles"]:
            key = a["msgid"] + a["idx"]
            if key in seen:
                continue
            seen.add(key)
            fresh += 1
            out.append(a)
        log(f"    第 {page_no} 页 +{fresh} 篇（累计 {len(out)}/{expect or '?'}）")
        if info["continue_flag"] != "1" or fresh == 0 or not info["articles"]:
            break
        last = info["articles"][-1]
        cursor = f"&begin_msgid={last['msgid']}&begin_itemidx={last['idx']}"
        time.sleep(delay)
    log(f"  合集「{title}」抓到 {len(out)} 篇（接口标注 {expect} 篇）")
    return nick, title, expect, out


# ---------------------------------------------------------------- 单篇

def detect_paywall(page):
    """付费文章 / 付费订阅 / 付费合集：正文只下发试读部分。

    真凭实据是 `<mp-pay-preview-filter>`：它标出试读区在正文里的截断点，
    凡是带这个标签的页面，**后面的内容服务端根本没下发**，跟解析无关。
    其余字段（is_pay_subscribe / previewPercent / pay_album_info）只用于给用户补充说明。
    注意 data-offset 才是真实试读量：第 12 篇 previewPercent=67 但 offset=0，正文全空。
    """
    if not page:
        return {}
    m = re.search(r'<mp-pay-preview-filter[^>]*\bdata-offset="(\d+)"', page)
    if not m and "mp-pay-preview-filter" not in page:
        return {}
    pay = {"paywalled": True, "offset": int(m.group(1)) if m else None}
    for key, pat in (("preview_percent", r"previewPercent\s*=\s*'([^']*)'"),
                     ("album_title", r"pay_album_info:\s*\{[^}]*?title:\s*'([^']*)'"),
                     ("album_id", r"pay_album_info:\s*\{[^}]*?album_id:\s*'([^']*)'"),
                     ("price", r"payTopicPrice\s*=\s*'(\d+)'")):
        mm = re.search(pat, page, re.S)
        if mm and mm.group(1):
            pay[key] = unesc(mm.group(1))
    pay["purchased"] = bool(re.search(r"var isPaid\s*=\s*'1'", page))
    return pay


def parse_article(page):
    def g(pat):
        m = re.search(pat, page, re.S)
        return unesc(m.group(1)) if m else ""
    # 注意不要用 _scalar 取 msg_title：JS 里带 `* 1` 之类的表达式，正则吞不干净
    title = g(r'property="og:title"\s*content="(.*?)"') or \
            g(r'<h1[^>]*id="activity-name"[^>]*>(.*?)</h1>')
    author = g(r'<meta\s+property="og:article:author"\s+content="(.*?)"') or \
             g(r'id="js_name"[^>]*>(.*?)<') or \
             g(r'var nickname\s*=\s*htmlDecode\("(.*?)"\)')
    nick = g(r'var nickname\s*=\s*htmlDecode\("(.*?)"\)') or author
    ts = g(r'var ct\s*=\s*"(\d+)"') or g(r'var create_time\s*=\s*"(\d+)"')
    date = ts2date(ts) if ts.isdigit() else ""
    body = ""
    m = re.search(r'<div[^>]*id="js_content"[^>]*>(.*?)</div>\s*(?:<script|<div id="js_tags)', page, re.S)
    if m:
        body = m.group(1)
    if not body:
        m = re.search(r'<div[^>]*id="js_content"[^>]*>(.*)', page, re.S)
        if m:
            body = m.group(1)
    return {"title": title, "author": author, "nick": nick, "date": date,
            "body": body, "pay": detect_paywall(page)}


def body_to_md(body_html, images_localizer=None):
    h = body_html
    h = re.sub(r"<(script|style)\b.*?</\1>", "", h, flags=re.S | re.I)

    def img_sub(m):
        src = m.group(1)
        if not src or src.startswith("data:"):
            return ""
        if images_localizer:
            src = images_localizer(src)
        return f"\n\n![]({src})\n\n"

    # 图片必须在 <i>/<b>/<em>/<strong> 规则之前处理：
    # `<img ...>` 会被 `<i[^>]*>` 这种规则误吃掉（真实踩过的坑，见 references）。
    h = re.sub(r'<img\b[^>]*?\bdata-src="([^"]+)"[^>]*>', img_sub, h, flags=re.I)
    h = re.sub(r'<img\b[^>]*?\bsrc="([^"]+)"[^>]*>', img_sub, h, flags=re.I)
    h = re.sub(r"<img\b[^>]*>", "", h, flags=re.I)

    h = re.sub(r"<br\s*/?>", "\n", h, flags=re.I)
    h = re.sub(r"</(p|section|div|li|h[1-6]|blockquote|tr)>", "\n\n", h, flags=re.I)
    h = re.sub(r"<(h[1-6])(?=[\s>/])[^>]*>", lambda m: "\n" + "#" * int(m.group(1)[1]) + " ", h, flags=re.I)
    h = re.sub(r"<li(?=[\s>/])[^>]*>", "- ", h, flags=re.I)
    h = re.sub(r"<(strong|b)(?=[\s>/])[^>]*>", "**", h, flags=re.I)
    h = re.sub(r"</(strong|b)>", "**", h, flags=re.I)
    h = re.sub(r"<(em|i)(?=[\s>/])[^>]*>", "*", h, flags=re.I)
    h = re.sub(r"</(em|i)>", "*", h, flags=re.I)
    h = re.sub(r"<[^>]+>", "", h)
    h = _html.unescape(h)
    h = re.sub(r"[ \t\u00a0]+", " ", h)
    h = re.sub(r"\n{3,}", "\n\n", h)
    return h.strip()


# ---------------------------------------------------------------- 输出

def safe_name(s, limit=60):
    s = re.sub(r'[\\/:*?"<>|\n\r\t]', "_", (s or "").strip())
    s = re.sub(r"\s+", " ", s)
    return (s[:limit] or "untitled").strip()


def load_state(path):
    if os.path.exists(path):
        try:
            return json.load(open(path, encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_state(path, state):
    json.dump(state, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def write_title_list(folder, nick, articles, as_csv=False, artdir=None):
    os.makedirs(folder, exist_ok=True)
    md = os.path.join(folder, "标题清单.md")

    def local_rel(a):
        if not artdir:
            return ""
        fn = f"{a.get('date') or '0000-00-00'} {safe_name(a['title'])}.md"
        return f"文章/{fn}" if os.path.exists(os.path.join(artdir, fn)) else ""

    lines = [f"# {nick or '未知公众号'} · 标题清单", "",
             f"共 {len(articles)} 篇 ｜ 更新于 {datetime.now(CN_TZ):%Y-%m-%d %H:%M}", "",
             "| # | 标题 | 日期 |" + (" 本地 |" if artdir else "") + " 原文 |",
             "| --- | --- | --- |" + (" --- |" if artdir else "") + " --- |"]
    for i, a in enumerate(articles, 1):
        t = a["title"].replace("|", "\\|")
        rel = local_rel(a)
        mid = f" [阅读](<{rel}>) |" if rel else " |"
        lines.append(f"| {i} | {t} | {a.get('date','')} |{mid} [原文]({a['url']}) |")
    open(md, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    if as_csv:
        p = os.path.join(folder, "标题清单.csv")
        with open(p, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["序号", "标题", "日期", "本地文件", "链接"])
            for i, a in enumerate(articles, 1):
                w.writerow([i, a["title"], a.get("date", ""), local_rel(a), a["url"]])
    return md


def make_localizer(folder, delay):
    """把正文图片下载到 images/ 并返回相对路径；带一个 .count 记录下载张数。

    微信图片 URL 普遍以 `/640` 之类结尾、没有扩展名，按 basename 命名会让
    几十张图撞成同一个文件，所以文件名用 URL 哈希。
    """
    imgdir = os.path.join(folder, "images")
    os.makedirs(imgdir, exist_ok=True)

    def ext_of(src, content_type=""):
        m = re.search(r"wx_fmt=([A-Za-z0-9]+)", src)
        ext = m.group(1).lower() if m else ""
        if not ext and content_type:
            ext = content_type.split("/")[-1].split(";")[0].strip().lower()
        if not ext:
            b = os.path.basename(src.split("?")[0])
            if "." in b:
                ext = b.rsplit(".", 1)[1].lower()
        if ext in ("jpeg", "jpg", "png", "gif", "webp", "bmp", "svg"):
            return "jpg" if ext == "jpeg" else ext
        return "jpg"

    def localize(src):
        if not src.startswith("http"):
            return src
        key = hashlib.md5(src.encode("utf-8")).hexdigest()[:14]
        cached = glob.glob(os.path.join(imgdir, key + ".*"))
        if cached:
            return "images/" + os.path.basename(cached[0])
        try:
            req = urllib.request.Request(
                src, headers={"User-Agent": UA, "Referer": "https://mp.weixin.qq.com/"})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
                ct = r.headers.get("Content-Type", "")
            if not data:
                return src
            name = f"{key}.{ext_of(src, ct)}"
            open(os.path.join(imgdir, name), "wb").write(data)
            localize.count += 1
            time.sleep(delay)
            return "images/" + name
        except Exception:                    # noqa: BLE001
            return src

    localize.count = 0
    return localize


# ---------------------------------------------------------------- main

LINK_RE = re.compile(r"https?://mp\.weixin\.qq\.com/[^\s<>\"'）)】\]]+")


def url_key(url):
    """把同一篇文章的各种链接写法（/s/xxx 与 ?__biz=..&mid=..&idx=..&sn=..）归一化。"""
    mid = re.search(r"[?&]mid=(\d+)", url or "")
    idx = re.search(r"[?&]idx=(\d+)", url or "")
    sn = re.search(r"[?&]sn=([0-9a-fA-F]+)", url or "")
    if mid and idx:
        return f"{mid.group(1)}-{idx.group(1)}-{sn.group(1) if sn else ''}"
    m = re.search(r"/s/([A-Za-z0-9_\-]+)", url or "")
    return m.group(1) if m else (url or "")


def akey(a):
    return url_key(a.get("url", ""))


def collect_links(args):
    links = []
    for a in args.inputs:
        if os.path.isfile(a):
            links += LINK_RE.findall(open(a, encoding="utf-8", errors="ignore").read())
        else:
            links += LINK_RE.findall(a)
    seen, out = set(), []
    for l in links:
        l = l.rstrip(".,;")
        if l not in seen:
            seen.add(l)
            out.append(l)
    return out


def main():
    global QUIET
    ap = argparse.ArgumentParser()
    ap.add_argument("inputs", nargs="+")
    ap.add_argument("--out", default="archive")
    ap.add_argument("--fulltext", action="store_true")
    ap.add_argument("--images", action="store_true")
    ap.add_argument("--csv", action="store_true")
    ap.add_argument("--delay", type=float, default=1.5)
    ap.add_argument("--limit", type=int, default=0, help="本次最多抓几篇正文，0 表示不限")
    ap.add_argument("--titles-only", action="store_true")
    ap.add_argument("--json", action="store_true", help="结果以 JSON 打到 stdout")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    QUIET = args.quiet          # --json 只挪走 stdout，进度照样走 stderr

    links = collect_links(args)
    if not links:
        log("没找到任何微信链接")
        if args.json:
            print(json.dumps({"error": "no_links"}, ensure_ascii=False))
        return 1

    state_path = os.path.join(args.out, "_state.json")
    state = load_state(state_path)
    os.makedirs(args.out, exist_ok=True)

    collections = {}      # nick -> [articles]
    singles = []
    page_cache = {}       # url -> 已抓到的 HTML，避免正文阶段重复请求
    report = {"albums": [], "singles": {"added": 0, "unreadable": 0},
              "accounts": [], "errors": []}

    for l in links:
        if "appmsgalbum" in l or "album_id=" in l:
            p = parse_album_url(l)
            if not p:
                log(f"跳过无法识别的合集: {l[:80]}")
                report["errors"].append({"url": l, "reason": "无法识别的合集链接"})
                continue
            log(f"[合集] {l[:80]}")
            try:
                nick, title, expect, arts = list_album(p[0], p[1], delay=args.delay)
            except Exception as e:               # noqa: BLE001
                log(f"    失败: {e}")
                report["errors"].append({"url": l, "reason": str(e)})
                continue
            if arts:
                collections.setdefault(nick or "未命名合集", []).extend(arts)
                report["albums"].append({
                    "nick": nick, "album": title,
                    "listed": len(arts), "declared": expect,
                    "complete": bool(expect) and len(arts) >= expect,
                })

    accounts = state.setdefault("accounts", {})
    known_keys = {akey(a) for acc in accounts.values() for a in acc.get("articles", [])}

    for l in singles:
        if url_key(l) in known_keys:
            log(f"[文章] 已收录，跳过：{l[:70]}")
            continue
        log(f"[文章] {l[:80]}")
        try:
            page = fetch(l)
        except Exception as e:                   # noqa: BLE001
            log(f"    ✗ {e}")
            report["errors"].append({"url": l, "reason": str(e)})
            continue
        a = parse_article(page)
        if not a["title"]:
            log("    ✗ 内容不可读（可能已删除 / 需验证）")
            report["singles"]["unreadable"] += 1
            continue
        nick = a["nick"] or a["author"] or "未知公众号"
        page_cache[l] = page
        collections.setdefault(nick, []).append(
            {"title": a["title"], "url": l, "date": a["date"], "msgid": "", "idx": ""})
        report["singles"]["added"] += 1

    for nick, arts in collections.items():
        folder = os.path.join(args.out, safe_name(nick, 40))
        acc = accounts.setdefault(nick, {"articles": [], "fetched": []})
        known = {akey(a) for a in acc["articles"]}
        added = 0
        for a in arts:
            if akey(a) in known:
                continue
            known.add(akey(a))
            acc["articles"].append(a)
            added += 1
        listing = sorted(acc["articles"], key=lambda x: x.get("date") or "", reverse=True)
        artdir = os.path.join(folder, "文章") if args.fulltext else None
        md = write_title_list(folder, nick, listing, as_csv=args.csv, artdir=artdir)
        log(f"\n✓ {nick}：清单累计 {len(listing)} 篇（本次新增 {added}）-> {md}")

        acc_report = {"nick": nick, "dir": folder, "listing": len(listing),
                      "added": added, "fulltext_written": 0, "fulltext_failed": 0,
                      "images": 0, "pending": 0, "paywalled": 0}
        report["accounts"].append(acc_report)

        if args.fulltext:
            os.makedirs(artdir, exist_ok=True)
            localizer = make_localizer(folder, args.delay) if args.images else None
            done = acc["fetched"]
            all_pending = [a for a in listing if akey(a) not in done]
            todo = all_pending[:args.limit] if args.limit else all_pending
            acc_report["pending"] = len(all_pending) - len(todo)
            # 注意别用 len(listing) - len(todo) 当"已存在"：带 --limit 时会把本次跳过的算成已抓
            skip = (f"，{acc_report['pending']} 篇超出 --limit 本次跳过"
                    if acc_report["pending"] else "")
            log(f"  抓正文：{len(todo)} 篇待处理{skip}，"
                f"{len(listing) - len(all_pending)} 篇已存在")
            for i, a in enumerate(todo, 1):
                try:
                    d, page = None, page_cache.get(a["url"])
                    for attempt in range(4):
                        if page is None:
                            page = fetch(a["url"])
                        d = parse_article(page)
                        if d["title"]:
                            break
                        page = None
                        wait = 8 * (attempt + 1)
                        log(f"      空页/被限流，{wait}s 后重试：{a['title'][:24]}")
                        time.sleep(wait)
                    if not d or not d["title"]:
                        log(f"  [{i}/{len(todo)}] ✗ {a['title'][:30]}（不可读）")
                        acc_report["fulltext_failed"] += 1
                        continue
                    nimg = d["body"].count("<img")
                    body = body_to_md(d["body"], localizer)
                    pay = d.get("pay") or {}
                    fn = f"{d['date'] or '0000-00-00'} {safe_name(d['title'])}.md"
                    if pay.get("paywalled"):
                        # 报实际拿到的字数，别报 previewPercent——实测有篇 previewPercent=67
                        # 但 data-offset=0，正文一个字都没有，写"约 67%"会误导人。
                        nchars = len(body)
                        where = (f"（付费合集「{pay['album_title']}」）"
                                 if pay.get("album_title") else "")
                        if nchars < 50:
                            head = (f"- ⚠️ 付费内容：**试读量为 0，正文完全没下发**"
                                    f"{where}，需在微信内购买后阅读\n")
                        else:
                            head = (f"- ⚠️ 付费内容：本文只抓到试读部分，约 {nchars} 字"
                                    f"（不是全文）{where}，其余需在微信内购买后阅读\n")
                        banner = ("> ⚠️ 付费文章：以下仅为匿名可访问的试读内容，"
                                  "**不是全文**，越往后越可能直接断在句子/代码中间。\n\n")
                    else:
                        head, banner = "", ""
                    text = (f"# {d['title']}\n\n"
                            f"- 公众号：{nick}\n"
                            f"- 发布：{d['date']}\n"
                            f"- 原文：{a['url']}\n"
                            f"{head}\n---\n\n{banner}{body}\n")
                    open(os.path.join(artdir, fn), "w", encoding="utf-8").write(text)
                    done.append(akey(a))
                    acc_report["fulltext_written"] += 1
                    if pay.get("paywalled"):
                        acc_report["paywalled"] += 1
                        log(f"  [{i}/{len(todo)}] 🔒 {d['title'][:32]}"
                            f"（{nimg} 张图 / 仅试读，付费部分未下发）")
                    else:
                        log(f"  [{i}/{len(todo)}] ✓ {d['title'][:32]}（{nimg} 张图）")
                    time.sleep(args.delay)
                except Exception as e:       # noqa: BLE001
                    acc_report["fulltext_failed"] += 1
                    log(f"  [{i}/{len(todo)}] ✗ {a['title'][:30]} ({e})")
            if localizer:
                acc_report["images"] = localizer.count
            if acc_report["paywalled"]:
                log(f"  ⚠️ 其中 {acc_report['paywalled']} 篇为付费文章，只拿到试读部分——"
                    f"付费内容服务端就没下发，解析层无解，别当成抓全了。")
            save_state(state_path, state)

    save_state(state_path, state)

    # 重算清单里的本地跳转（--fulltext 之后新落盘的正文要能点到）
    if args.fulltext:
        for acc_report in report["accounts"]:
            nick = acc_report["nick"]
            folder = acc_report["dir"]
            write_title_list(folder, nick,
                             sorted(accounts[nick]["articles"],
                                    key=lambda x: x.get("date") or "", reverse=True),
                             as_csv=args.csv, artdir=os.path.join(folder, "文章"))

    log("完成。")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    return 2 if report["errors"] and not report["accounts"] else 0


if __name__ == "__main__":
    sys.exit(main())
