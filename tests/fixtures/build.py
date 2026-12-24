"""自己构造的帖子页面样例：结构模仿浏览器保存下来的页面，文字、账号、图片编号都是编的。"""

from __future__ import annotations

AVATAR = '<img alt="" src="https://pbs.twimg.com/profile_images/1000/sample_normal.jpg">'


def image(media_id: str, fmt: str = "jpg", size: str = "small") -> str:
    return (f'<div data-testid="tweetPhoto"><img alt="Image" '
            f'src="https://pbs.twimg.com/media/{media_id}?format={fmt}&amp;name={size}"></div>')


def video(media_id: str, kind: str = "amplify_video_thumb", src: str = "blob:https://x.com/local-object") -> str:
    poster = f"https://pbs.twimg.com/{kind}/{media_id}/img/poster-sample.jpg"
    return ('<div data-testid="tweetPhoto"><div data-testid="placementTracking"><div data-testid="videoPlayer">'
            f'<div data-testid="videoComponent"><img alt="" src="{poster}">'
            f'<video poster="{poster}" preload="none"><source type="video/mp4" src="{src}"></video>'
            '</div></div></div></div>')


def gif(media_id: str) -> str:
    poster = f"https://pbs.twimg.com/tweet_video_thumb/{media_id}.jpg"
    return ('<div data-testid="tweetPhoto"><div data-testid="videoPlayer"><div data-testid="videoComponent">'
            f'<video poster="{poster}" src="https://video.twimg.com/tweet_video/{media_id}.mp4"></video>'
            '</div></div></div>')


def header(name: str, handle: str) -> str:
    return (f'<div data-testid="Tweet-User-Avatar">{AVATAR}</div>'
            f'<div data-testid="User-Name"><a href="/{handle}"><span>{name}</span></a>'
            f'<a href="/{handle}"><span>@{handle}</span></a></div>')


def permalink(handle: str, post_id: str, when: str = "2026-03-01T08:00:00.000Z") -> str:
    return f'<a href="/{handle}/status/{post_id}"><time datetime="{when}">Mar 1, 2026</time></a>'


def tweet_text(inner: str) -> str:
    return f'<div data-testid="tweetText" lang="en">{inner}</div>'


def quote_card(name: str, handle: str, text: str, media: str = "", post_id: str | None = None) -> str:
    link = permalink(handle, post_id) if post_id else ""
    return (f'<div role="link" tabindex="0"><div data-testid="User-Name"><span>{name}</span><span>@{handle}</span>'
            f'</div>{link}{tweet_text(text)}{media}</div>')


def post(handle: str, post_id: str, text_inner: str, *, name: str = "Sample Author", media: str = "",
         quote: str = "", when: str = "2026-03-01T08:00:00.000Z", show_more: bool = False) -> str:
    more = '<button data-testid="tweet-text-show-more-link">Show more</button>' if show_more else ""
    return (f'<article data-testid="tweet" role="article">{header(name, handle)}'
            f'{tweet_text(text_inner)}{more}{media}{quote}'
            f'{permalink(handle, post_id, when)}'
            f'<a href="/{handle}/status/{post_id}/analytics">Views</a></article>')


def simple_tweet(handle: str, post_id: str, text: str, media: str = "", show_more: bool = False) -> str:
    return f'<div data-testid="simpleTweet">{post(handle, post_id, text, name="Quoted Person", media=media, show_more=show_more)}</div>'


def para(inner: str) -> str:
    return (f'<div class="longform-unstyled" data-block="true"><div class="public-DraftStyleDefault-block">'
            f'{inner}</div></div>')


def span(text: str, style: str = "") -> str:
    attr = f' style="{style}"' if style else ""
    return f'<span{attr}><span data-text="true">{text}</span></span>'


def inline_link(text: str, href: str) -> str:
    """长文里的提及和链接外面包着一层 div：不能因此断行。"""
    return f'<div class="css-wrap"><a href="{href}" role="link">{span(text)}</a></div>'


def h2(text: str) -> str:
    return f'<h2 class="longform-header-two" data-block="true"><div>{span(text)}</div></h2>'


def ul(*items: str) -> str:
    return "<ul>" + "".join(f'<li class="longform-unordered-list-item" data-block="true"><div>{span(i)}</div></li>'
                            for i in items) + "</ul>"


def ol(*items: str) -> str:
    return "<ol>" + "".join(f'<li class="longform-ordered-list-item" data-block="true"><div>{span(i)}</div></li>'
                            for i in items) + "</ol>"


def section(inner: str) -> str:
    return f'<section contenteditable="false" data-block="true"><div>{inner}</div></section>'


def article(handle: str, post_id: str, title: str, body: str, *, cover: str = "", name: str = "Sample Author",
            when: str = "2026-03-02T09:30:00.000Z") -> str:
    cover_html = f'<div><a href="/{handle}/article/{post_id}/media/1">{cover}</a></div>' if cover else ""
    return (f'<article data-testid="tweet" role="article">{header(name, handle)}'
            f'<div data-testid="twitterArticleReadView">{cover_html}'
            f'<div><div data-testid="twitter-article-title"><span>{title}</span></div>'
            f'<div data-testid="twitterArticleRichTextView"><div class="DraftEditor-root">'
            f'<div data-testid="longformRichTextComponent">{body}</div></div></div></div></div>'
            f'{permalink(handle, post_id, when)}</article>')


def page(*articles: str) -> str:
    return ('<!DOCTYPE html><html><head><title>sample</title></head><body><div id="react-root"><main>'
            + "".join(articles) + "</main></div></body></html>")


def shell_page() -> str:
    """“网页，仅 HTML”保存出来的空壳。"""
    return ('<!DOCTYPE html><html><head><title>X</title></head><body><div id="react-root"></div>'
            '<noscript>JavaScript is not available.</noscript><script src="main.js"></script></body></html>')


def mhtml(html: str, url: str = "https://x.com/sample_user/status/1900000000000000001") -> bytes:
    """Chrome“网页，单个文件”的最小样例（帧编号用短的）。"""
    boundary = "----MultipartBoundary--sample1----"
    body = html.encode("utf-8")
    import quopri
    qp = quopri.encodestring(body).decode("ascii")
    return (f"From: <Saved by Blink>\r\nSnapshot-Content-Location: {url}\r\nSubject: sample\r\n"
            f"Date: Mon, 2 Mar 2026 10:00:00 -0000\r\nMIME-Version: 1.0\r\n"
            f'Content-Type: multipart/related;\r\n\ttype="text/html";\r\n\tboundary="{boundary}"\r\n\r\n\r\n'
            f"--{boundary}\r\nContent-Type: text/html\r\nContent-ID: <frame-A1@mhtml.blink>\r\n"
            f"Content-Transfer-Encoding: quoted-printable\r\nContent-Location: {url}\r\n\r\n{qp}\r\n"
            f"--{boundary}--\r\n").encode("ascii")
