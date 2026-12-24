"""HTML 适配器：解析用户自己从浏览器保存的帖子页面（.mhtml、.html 或复制的 outerHTML）。

规则（修正了旧工具的 5 类缺陷）：
- 主帖按永久链接里的编号识别，不按显示名；其他作者的内容不并入，同一作者的连续回帖只在 thread=True 时并入。
- 长文正文按文档顺序遍历所有 data-block，不限标签：标题、列表项、段落、引用、媒体、嵌入帖都保留。
- 视频只产生视频块；视频或 GIF 的封面图不当作图片，也不重复。
- 行内的提及、话题、代码和链接不产生额外换行；只有 <br> 才是换行。
- 遇到不认识的块，保留文字并写入 warnings。
"""

from __future__ import annotations

import email
import email.policy
import hashlib
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from bs4 import BeautifulSoup, NavigableString, Tag

from ..model import Block, Document, Span, now_iso
from .urls import post_url

_PERMALINK = re.compile(r"^(?:https?://(?:www\.|mobile\.)?(?:x|twitter)\.com)?/([A-Za-z0-9_]{1,15})/status/(\d{5,25})/?$")
_ANY_STATUS = re.compile(r"/([A-Za-z0-9_]{1,15})/status/(\d{5,25})")
_MEDIA = re.compile(r"pbs\.twimg\.com/media/([A-Za-z0-9_-]{6,})")
_POSTER = re.compile(r"(amplify_video_thumb|ext_tw_video_thumb|tweet_video_thumb)/([A-Za-z0-9_-]+)")
_GIF_SRC = re.compile(r"video\.twimg\.com/tweet_video/([A-Za-z0-9_-]+)\.mp4")
_FORMAT = re.compile(r"[?&]format=([a-z0-9]+)|\.(jpg|jpeg|png|webp|gif)(?:[:?]|$)", re.I)
_LOCAL_STEM = re.compile(r"^[A-Za-z0-9_-]{12,20}$")
_VIDEO_BOXES = ("videoPlayer", "videoComponent")


class SavedHtmlError(Exception):
    """保存的网页无法解析；消息里写明原因和处理办法。"""


class EmptyShellError(SavedHtmlError):
    """“网页，仅 HTML”保存出来的空壳，没有正文。"""


# ---------------------------------------------------------------- 读文件

def load_saved_file(path: str | os.PathLike) -> tuple[str, dict]:
    p = Path(path)
    if not p.is_file():
        raise SavedHtmlError(f"找不到文件：{p}")
    data = p.read_bytes()
    meta = {"sha256": hashlib.sha256(data).hexdigest(), "kind": "html", "snapshot_url": None,
            "saved_at": datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    head = data[:4096].lower()
    if b"multipart/related" in head or (head.lstrip().startswith(b"from:") and b"mime-version" in head):
        msg = email.message_from_bytes(data, policy=email.policy.default)
        meta["kind"] = "mhtml"
        meta["snapshot_url"] = msg.get("Snapshot-Content-Location")
        if msg.get("Date"):
            try:
                when = email.utils.parsedate_to_datetime(msg["Date"])
                if when.tzinfo is None:                    # “-0000” 表示没有时区信息：按 UTC 处理
                    when = when.replace(tzinfo=timezone.utc)
                meta["saved_at"] = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except (TypeError, ValueError):
                pass
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                # Chrome 不写字符集（正文是 UTF-8 的 quoted-printable），所以自己解码，不交给 email 库猜
                raw = part.get_payload(decode=True) or b""
                return raw.decode(part.get_content_charset() or "utf-8", "replace"), meta
        raise SavedHtmlError("这个 .mhtml 文件里没有网页正文")
    text = data.decode("utf-8", "replace")
    if text.lstrip().lower().startswith("<article"):
        meta["kind"] = "outer_html"
    return text, meta


# ---------------------------------------------------------------- 小工具

def _tid(el: Tag) -> str | None:
    return el.get("data-testid") if isinstance(el, Tag) else None


def _is_quote_card(el: Tag) -> bool:
    return el.name == "div" and el.get("role") == "link" and el.find(attrs={"data-testid": "User-Name"}) is not None


def _nested_roots(root: Tag) -> list[Tag]:
    """root 里面的“另一条帖子”：嵌套的 article、simpleTweet、引用卡片。"""
    out = []
    for el in root.find_all(True):
        if el.name == "article" or _tid(el) == "simpleTweet" or _is_quote_card(el):
            out.append(el)
    return out


def _owner_check(root: Tag) -> Callable[[Tag], bool]:
    nested = {id(n) for n in _nested_roots(root)}

    def own(el: Tag) -> bool:
        cur = el
        while cur is not None and cur is not root:
            if id(cur) in nested:
                return False
            cur = cur.parent
        return True
    return own


def _outermost(els: Iterable[Tag]) -> list[Tag]:
    els = list(els)
    ids = {id(e) for e in els}
    return [e for e in els if not any(id(p) in ids for p in e.parents)]


def _style(el: Tag) -> str:
    return (el.get("style") or "").replace(" ", "").lower()


def _abs(href: str) -> str:
    if href.startswith("//"):
        return "https:" + href
    if href.startswith("/"):
        return "https://x.com" + href
    return href


def _spans(el: Tag) -> list[Span]:
    """行内内容 → 富文本。块级包装（div、span）不产生换行；只有 <br> 是换行。"""
    out: list[Span] = []

    def walk(node, bold: bool, italic: bool, link: str | None, kind: str) -> None:
        if isinstance(node, NavigableString):
            text = str(node)
            if text:
                out.append(Span(text, bold, italic, link, kind if link else "text"))
            return
        if not isinstance(node, Tag):
            return
        name = node.name
        if name == "br":
            out.append(Span("\n"))
            return
        if name == "img":
            alt = node.get("alt") or ""
            if alt and ("emoji" in (node.get("src") or "") or len(alt) <= 4):
                out.append(Span(alt, bold, italic, link, kind if link else "text"))
            return
        if name in ("script", "style", "svg", "video", "button"):
            return
        style = _style(node)
        bold = bold or name in ("b", "strong") or "font-weight:bold" in style or "font-weight:700" in style
        italic = italic or name in ("i", "em") or "font-style:italic" in style
        if name == "a" and node.get("href"):
            text = node.get_text()
            link = _abs(node["href"])
            kind = {"@": "mention", "#": "hashtag", "$": "cashtag"}.get(text.strip()[:1], "link")
        for child in node.children:
            walk(child, bold, italic, link, kind)

    walk(el, False, False, None, "text")
    merged: list[Span] = []
    for s in out:
        if merged and (merged[-1].bold, merged[-1].italic, merged[-1].link, merged[-1].kind) == \
                (s.bold, s.italic, s.link, s.kind):
            merged[-1].text += s.text
        else:
            merged.append(s)
    while merged and not merged[0].text.strip():
        merged.pop(0)
    while merged and not merged[-1].text.strip():
        merged.pop()
    if merged:
        merged[0].text = merged[0].text.lstrip()
        merged[-1].text = merged[-1].text.rstrip()
    return [s for s in merged if s.text]


# ---------------------------------------------------------------- 媒体

def orig_image_url(src: str) -> tuple[str | None, str | None, bool]:
    """图片地址 → (媒体编号, 原图地址, 是否从本地文件名恢复)。不是正文图片时返回 (None, None, False)。"""
    m = _MEDIA.search(src)
    if m:
        media_id = re.split(r"[.:]", m.group(1))[0]
        f = _FORMAT.search(src)
        fmt = (f.group(1) or f.group(2)).lower() if f else "jpg"
        return media_id, f"https://pbs.twimg.com/media/{media_id}?format={fmt}&name=orig", False
    if not re.match(r"^(?:https?:)?//", src) and not src.startswith(("data:", "blob:")):
        name = src.replace("\\", "/").rsplit("/", 1)[-1]
        stem, _, ext = name.partition(".")
        stem = re.sub(r"\(\d+\)$", "", stem)
        if _LOCAL_STEM.match(stem):
            fmt = ext.split(".")[0].lower() or "jpg"
            fmt = "jpg" if fmt in ("jpeg", "") else fmt
            return stem, f"https://pbs.twimg.com/media/{stem}?format={fmt}&name=orig", True
    return None, None, False


def _in_video_box(el: Tag, stop: Tag) -> bool:
    cur = el.parent
    while cur is not None and cur is not stop.parent:
        if _tid(cur) in _VIDEO_BOXES or (_tid(cur) == "tweetPhoto" and cur.find("video") is not None):
            return True
        cur = cur.parent
    return False


def _video_block(video: Tag | None, poster: str | None = None) -> Block:
    poster = poster or (video.get("poster") if video is not None else None) or ""
    src = ""
    if video is not None:
        src = video.get("src") or ""
        source = video.find("source")
        if not src and source is not None:
            src = source.get("src") or ""
    kind, media_id = "video", None
    m = _POSTER.search(poster)
    if m:
        media_id = re.split(r"[.]", m.group(2))[0]
        if m.group(1) == "tweet_video_thumb":
            kind = "gif"
    g = _GIF_SRC.search(src)
    if g:
        kind, media_id = "gif", media_id or g.group(1)
    url = src if re.match(r"^https://video\.twimg\.com/.+\.mp4", src) else None
    block = Block(kind, media_id=media_id, url=url, poster=poster or None)
    if url is None:
        block.note = "没有可下载地址（页面里只有浏览器内部地址），请在原帖中观看"
    return block


class _MediaCollector:
    """按出现顺序收集媒体；图片按原图地址去重，视频按编号去重，封面图永远不当图片。"""

    def __init__(self, warnings: list[str], flags: list[str]):
        self.images: set[str] = set()
        self.videos: set[str] = set()
        self.warnings, self.flags = warnings, flags

    def from_element(self, el: Tag, root: Tag) -> Block | None:
        if el.name == "video":
            block = _video_block(el)
            key = block.media_id or block.poster or str(id(el))
            if key in self.videos:
                return None
            self.videos.add(key)
            if block.media_id is None:
                self.warnings.append("有一个视频的编号无法确定（封面地址不含编号）")
            return block
        if el.name != "img":
            return None
        src = el.get("src") or ""
        if "profile_images" in src or "/emoji/" in src or not src:
            return None
        if _in_video_box(el, root):
            return None                                   # 视频封面，由 video 元素负责
        if _POSTER.search(src):                           # 页面里没有 video 元素，只剩封面：仍然是视频
            block = _video_block(None, src)
            key = block.media_id or src
            if key in self.videos:
                return None
            self.videos.add(key)
            return block
        media_id, url, restored = orig_image_url(src)
        inside_photo = any(_tid(p) == "tweetPhoto" for p in el.parents)
        if media_id is None or (restored and not inside_photo):
            return None
        if url in self.images:
            return None
        self.images.add(url)
        if restored and "media_url_restored" not in self.flags:
            self.flags.append("media_url_restored")
        return Block("image", media_id=media_id, url=url)


# ---------------------------------------------------------------- 帖子

def _permalink(root: Tag, own: Callable[[Tag], bool]) -> tuple[str | None, str | None, str | None]:
    """(账号, 编号, 发布时间)。优先取带 <time> 的永久链接。"""
    fallback = (None, None, None)
    for a in root.find_all("a", href=True):
        if not own(a):
            continue
        href = a["href"].split("?")[0]
        m = _PERMALINK.match(href)
        t = a.find("time")
        if m and t is not None:
            return m.group(1), m.group(2), t.get("datetime")
        if fallback[1] is None:
            m2 = _ANY_STATUS.search(href)
            if m2:
                fallback = (m2.group(1), m2.group(2), None)
    if fallback[1] is not None:
        t = next((t for t in root.find_all("time") if own(t)), None)
        return fallback[0], fallback[1], t.get("datetime") if t is not None else None
    return fallback


def _display_name(root: Tag, own: Callable[[Tag], bool]) -> tuple[str | None, str | None]:
    """(显示名, 账号)，来自 User-Name 区域。"""
    box = next((e for e in root.find_all(attrs={"data-testid": "User-Name"}) if own(e)), None)
    if box is None:
        return None, None
    name, handle = None, None
    for s in box.stripped_strings:
        if s.startswith("@") and handle is None:
            handle = s[1:]
        elif name is None and s not in ("·",):
            name = s
    return name, handle


def _text_paragraphs(el: Tag) -> list[Block]:
    spans = _spans(el)
    return [Block("paragraph", spans)] if spans else []


def _post_blocks(root: Tag, own: Callable[[Tag], bool], media: _MediaCollector, parse_child) -> list[Block]:
    """普通帖：正文、媒体、引用帖，保持出现顺序。"""
    blocks: list[Block] = []
    nested = _outermost(_nested_roots(root))
    nested_ids = {id(n) for n in nested}
    for el in root.find_all(True):
        if id(el) in nested_ids:
            child = parse_child(el)
            if child is not None:
                blocks.append(Block("embedded_post", child=child))
            continue
        if not own(el):
            continue
        if _tid(el) == "tweetText":
            blocks += _text_paragraphs(el)
        elif el.name in ("img", "video"):
            if any(_tid(p) == "tweetText" for p in el.parents):
                continue                                   # 正文里的表情图
            b = media.from_element(el, root)
            if b is not None:
                blocks.append(b)
    return blocks


def _parse_embedded(el: Tag) -> Document | None:
    """嵌入帖或引用帖 → 子 Document；它内部的文字和媒体都归它。"""
    if _tid(el) == "simpleTweet":
        inner = el.find("article")
        if inner is not None:
            el = inner                                     # simpleTweet 的内容在它里面的 article 里
    own = _owner_check(el)
    handle, pid, published = _permalink(el, own)
    name, shown_handle = _display_name(el, own)
    handle = handle or shown_handle
    warnings: list[str] = []
    flags: list[str] = []
    media = _MediaCollector(warnings, flags)
    blocks = _post_blocks(el, own, media, _parse_embedded)
    if not blocks and pid is None:
        return None
    truncated = el.find(attrs={"data-testid": "tweet-text-show-more-link"}) is not None
    if truncated:
        flags.append("text_truncated")
    if pid is None:
        warnings.append("引用帖没有永久链接，编号未知")
        pid = "quoted-" + hashlib.sha256(el.get_text().encode()).hexdigest()[:12]
        url = None
    else:
        url = post_url(handle, pid)
    return Document(doc_id=pid, source_type="x_post", url=url, adapter="html",
                    completeness="partial" if truncated else "full", author_name=name, author_handle=handle,
                    published_at=published, blocks=blocks, warnings=warnings, flags=flags)


_TEXT_TAGS = {"h1": "heading1", "h2": "heading2", "h3": "heading3"}


def _article_blocks(container: Tag, media: _MediaCollector, warnings: list[str]) -> list[Block]:
    """长文正文：按文档顺序遍历所有顶层 data-block，不限标签。"""
    blocks: list[Block] = []
    all_blocks = container.find_all(attrs={"data-block": "true"})
    for el in _outermost(all_blocks):
        name = el.name
        classes = " ".join(el.get("class") or [])
        if name == "section":
            nested = _outermost(_nested_roots(el))
            if nested:
                for n in nested:
                    child = _parse_embedded(n)
                    if child is not None:
                        blocks.append(Block("embedded_post", child=child))
                continue
            found = [b for b in (media.from_element(m, el) for m in el.find_all(["img", "video"])) if b is not None]
            if found:
                blocks += found
                continue
            if el.find(["pre", "code"]) is not None:
                blocks.append(Block("code", [Span(el.get_text("\n").strip())]))
                continue
            text = el.get_text(" ", strip=True)
            if text:
                blocks.append(Block("unknown", [Span(text)]))
                warnings.append(f"不认识的媒体块，已保留文字：{text[:40]}")
            elif el.find(["img", "video"]) is None:
                warnings.append("有一个空的媒体块，已跳过")
            continue
        spans = _spans(el)
        if not spans:
            continue
        if name in _TEXT_TAGS:
            kind = _TEXT_TAGS[name]
        elif name == "li":
            kind = "numbered" if el.parent is not None and el.parent.name == "ol" else "bulleted"
        elif name == "blockquote" or "blockquote" in classes:
            kind = "quote"
        elif name == "pre" or "code-block" in classes:
            kind = "code"
        elif name in ("div", "p"):
            kind = "paragraph"
        else:
            kind = "unknown"
            warnings.append(f"不认识的块 <{name}>，已保留文字：{''.join(s.text for s in spans)[:40]}")
        blocks.append(Block(kind, spans))
    return blocks


def _find_cover(view: Tag, container: Tag | None, own: Callable[[Tag], bool]) -> Block | None:
    """封面图：标题之前、正文容器之外的那张 tweetPhoto。"""
    for el in view.find_all(True):
        if _tid(el) == "twitter-article-title" or el is container:
            return None
        if el.name == "img" and own(el) and any(_tid(p) == "tweetPhoto" for p in el.parents):
            if _in_video_box(el, view):
                continue
            media_id, url, _ = orig_image_url(el.get("src") or "")
            if media_id:
                return Block("image", media_id=media_id, url=url, note="封面图")
    return None


def _parse_article_root(root: Tag) -> tuple[Document, str | None]:
    own = _owner_check(root)
    handle, pid, published = _permalink(root, own)
    name, shown_handle = _display_name(root, own)
    handle = handle or shown_handle
    warnings: list[str] = []
    flags: list[str] = []
    media = _MediaCollector(warnings, flags)
    doc = Document(doc_id=pid or "", source_type="x_post", adapter="html", completeness="full",
                   author_name=name, author_handle=handle, published_at=published, warnings=warnings, flags=flags)
    view = next((e for e in root.find_all(attrs={"data-testid": "twitterArticleReadView"}) if own(e)), None)
    if view is not None:
        doc.source_type = "x_article"
        container = next((e for e in view.find_all(attrs={"data-testid": "longformRichTextComponent"}) if own(e)),
                         None)
        title = next((e for e in view.find_all(attrs={"data-testid": "twitter-article-title"}) if own(e)), None)
        doc.title = title.get_text(" ", strip=True) if title is not None else None
        doc.cover = _find_cover(view, container, own)
        if doc.cover is not None:
            media.images.add(doc.cover.url)
        if container is None:
            warnings.append("长文没有正文容器，可能没有加载完整")
            doc.completeness = "partial"
        else:
            doc.blocks = _article_blocks(container, media, warnings)
    else:
        doc.blocks = _post_blocks(root, own, media, _parse_embedded)
        if next((e for e in root.find_all(attrs={"data-testid": "tweet-text-show-more-link"}) if own(e)), None):
            flags.append("text_truncated")
            doc.completeness = "partial"
            warnings.append("正文被折叠（显示更多），请展开后再保存网页")
    if not doc.blocks and doc.cover is None:               # 找到了帖子，却一个字、一张图都没取到：多半是页面结构变了
        doc.completeness = "partial"
        warnings.append("没有解析出任何正文或媒体：页面结构可能变了，或网页没有保存完整。请重新保存后再试；"
                        "仍然不行说明解析规则需要更新")
    return doc, pid


def parse_saved_html(html: str, *, target_id: str | None = None, thread: bool = False,
                     meta: dict | None = None) -> Document:
    soup = BeautifulSoup(html, "html.parser")
    articles = [a for a in soup.find_all("article") if _tid(a) == "tweet"] or soup.find_all("article")
    tops = _outermost(articles)
    if not tops:
        if soup.find(id="react-root") is not None or soup.find("noscript") is not None or len(html) < 4000:
            raise EmptyShellError("这个文件是“网页，仅 HTML”保存的空壳，里面没有帖子正文。"
                                  "请在 Chrome 里打开帖子，等内容加载完，另存为“网页，单个文件 (.mhtml)”后重试")
        raise SavedHtmlError("文件里找不到帖子（没有 article 元素）。请确认保存的是帖子详情页")
    parsed = [_parse_article_root(a) for a in tops]
    index = None
    if target_id:
        index = next((i for i, (_, pid) in enumerate(parsed) if pid == target_id), None)
        if index is None:
            found = "、".join(pid for _, pid in parsed if pid) or "无"
            raise SavedHtmlError(f"文件里没有编号为 {target_id} 的帖子（文件里的帖子：{found}）。"
                                 "请确认链接和保存的网页是同一条帖子")
    else:
        index = next((i for i, (_, pid) in enumerate(parsed) if pid), 0)
    doc, pid = parsed[index]
    if not pid:
        raise SavedHtmlError("无法确定帖子编号（页面里没有永久链接）。请用命令行给出帖子链接")
    doc.doc_id = pid
    doc.url = post_url(doc.author_handle, pid)
    if thread:
        for other, other_id in parsed[index + 1:]:
            if not other.author_handle or other.author_handle.lower() != (doc.author_handle or "").lower():
                break                                      # 只并入同一作者的连续回帖
            doc.blocks.append(Block("divider"))
            doc.blocks += other.blocks
            doc.warnings += other.warnings
            doc.extra.setdefault("thread_ids", []).append(other_id)
    doc.fetched_at = now_iso()
    if meta:
        doc.saved_at = meta.get("saved_at")
        doc.source_sha256 = meta.get("sha256")
        doc.extra["saved_file_kind"] = meta.get("kind")
    return doc


def parse_saved_file(path: str | os.PathLike, *, target_id: str | None = None, thread: bool = False) -> Document:
    html, meta = load_saved_file(path)
    return parse_saved_html(html, target_id=target_id, thread=thread, meta=meta)
