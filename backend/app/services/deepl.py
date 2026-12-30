"""DeepL v2 text transport. Only send skeletons, never the original LaTeX."""
from __future__ import annotations

import json
import re
from html import escape, unescape
from urllib.parse import urlsplit

import httpx

LANG = {"zh": "ZH-HANS", "en": "EN-US", "ja": "JA"}
HOSTS = ("api-free.deepl.com", "api.deepl.com")


def endpoint(base: str) -> str:
    url = urlsplit(base.strip())
    if (url.scheme != "https" or url.hostname not in HOSTS or url.port not in (None, 443)
            or url.username is not None or url.query or url.fragment
            or url.path.rstrip("/") not in ("", "/v2", "/v2/translate")):
        raise ValueError("请选择 DeepL Free 或 Pro 官方 HTTPS 地址。")
    return f"https://{url.hostname}/v2/translate"


def protect(text, terms):
    """Wrap placeholders and glossary substitutions in non-translatable, numbered XML."""
    values = {}
    alternatives = [r"\[[MCRK]\d+\]"]
    for term in sorted(terms, key=lambda t: -len(t["source_term"])):
        if term.get("candidate"):
            continue
        src = term["source_term"]
        values[src.casefold()] = term["target_term"]
        token = re.escape(src)
        if re.fullmatch(r"[A-Za-z0-9\- ]+", src):
            token = rf"(?<![A-Za-z0-9]){token}(?![A-Za-z0-9])"
        alternatives.append(token)
    parts, original, pos = [], [], 0
    for match in re.finditer("|".join(alternatives), text, re.I):
        parts.append(escape(text[pos:match.start()]))
        item = match.group()
        if not re.fullmatch(r"\[[MCRK]\d+\]", item):
            item = values.get(item.casefold(), item)
        parts.append(f"<keep>{len(original)}</keep>")
        original.append(item)
        pos = match.end()
    parts.append(escape(text[pos:]))
    return "<p>" + "".join(parts) + "</p>", original


def unpack(xml, original):
    if not isinstance(xml, str) or not xml.strip().startswith("<p>") or not xml.strip().endswith("</p>"):
        raise ValueError("DeepL 返回的 XML 格式异常。")
    chunks = re.split(r"<keep>([0-9]+)</keep>", xml.strip()[3:-4])
    if (any("<" in t for t in chunks[::2]) or
            sorted(map(int, chunks[1::2])) != list(range(len(original)))):
        raise ValueError("DeepL 返回的公式、引用或术语标记不完整。")
    result = "".join(original[int(t)] if i % 2 else unescape(t) for i, t in enumerate(chunks)).strip()
    if not result:
        raise ValueError("DeepL 返回空译文。")
    return result


def encode(texts, lang):
    payload = {"text": texts, "target_lang": LANG[lang], "tag_handling": "xml",
               "ignore_tags": ["keep"], "non_splitting_tags": ["keep"]}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()


async def translate(client: httpx.AsyncClient, cfg, items):
    if not cfg.api_key:
        raise ValueError("未设置 DeepL API Key。")
    body = encode([xml for xml, _ in items], cfg.target_lang)
    if len(body) > 128 * 1024 or len(items) > 50:
        raise ValueError("超出 DeepL 请求大小限制，请拆分长段落。")
    headers = {"Authorization": f"DeepL-Auth-Key {cfg.api_key}", "Content-Type": "application/json"}
    response = await client.post(endpoint(cfg.base_url), content=body, headers=headers)
    if not response.is_success:
        reason = {403: "请检查 API Key 和 Free / Pro 选择", 429: "请求过于频繁，请稍后重试",
                  456: "翻译额度不足"}.get(response.status_code, "请检查服务配置或稍后重试")
        raise ValueError(f"DeepL HTTP {response.status_code} · {reason}")
    rows = response.json().get("translations")
    if not isinstance(rows, list) or len(rows) != len(items):
        raise ValueError("DeepL 返回的段落数量异常。")
    return [unpack(row["text"], original) for row, (_, original) in zip(rows, items)]
