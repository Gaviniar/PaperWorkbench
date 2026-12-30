"""Pure content-addressed incremental translation engine with glossary consistency & integrity checks."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from functools import lru_cache

from app.services import deepl
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import httpx

from app.config import TranslationSettings
from app.db import WorkbenchDB
from app.models.schemas import DocumentBlockView
from app.services.latex_parser import ParsedBlock, restore_placeholders
from app.services.settings_store import SettingsStore

_batch_client: ContextVar[Optional[httpx.AsyncClient]] = ContextVar("batch_client", default=None)


@lru_cache(maxsize=4096)
def _term_pattern(term: str):
    pattern = re.escape(term)
    if re.fullmatch(r"[A-Za-z0-9\- ]+", term):
        pattern = rf"(?<![A-Za-z0-9]){pattern}(?![A-Za-z0-9])"
    return re.compile(pattern, re.I)



@dataclass(frozen=True)
class TranslationBatchConfig:
    """Immutable per-batch translation endpoint & trust snapshot preventing mid-batch setting drift."""

    provider: str
    base_url: str
    api_key: Optional[str]
    model: str
    target_lang: str
    effective_model_id: str
    timeout_seconds: float
    workspace_trusted: bool


def _is_loopback_host(base_url: str) -> bool:
    host = (urlparse((base_url or "").strip()).hostname or "").strip().lower()
    return host in ("127.0.0.1", "localhost", "::1")


def assert_translation_endpoint_allowed(cfg: TranslationBatchConfig) -> None:
    """Secondary pre-request trust assertion: untrusted workspaces may ONLY contact loopback Ollama."""
    if cfg.workspace_trusted:
        return
    if cfg.provider == "ollama" and _is_loopback_host(cfg.base_url):
        return
    raise PermissionError(
        "当前工程尚未确认信任，已阻止向云端发送论文文本；请先在顶部信任该工程。"
    )

_TARGET_LANG_NAMES = {
    "zh": "Simplified Chinese",
    "en": "Academic English",
    "ja": "Japanese",
}


def build_system_translation_prompt(target_lang: str = "zh") -> str:
    lang_label = _TARGET_LANG_NAMES.get(target_lang, "Simplified Chinese")
    return f"""You are a precise scientific paper translator (to {lang_label}) for engineering and computer science LaTeX manuscripts.

Rules:
1. Preserve EVERY placeholder token like [M1], [C1], [R1], [K1] verbatim with ASCII square brackets and exact numbers. NEVER translate, drop, renumber, or add placeholders.
2. Strictly follow all provided glossary mappings without substituting synonyms.
3. Use natural, objective, concise academic engineering prose (avoid awkward literal translation and avoid colloquialisms).
4. If a previous paragraph context is provided, use it ONLY to maintain consistent terminology, pronoun reference, and tone. Translate ONLY the target text.
5. Return ONLY a valid JSON object with schema:
   {{"translation": "<{lang_label} translation of target>", "new_terms": [{{"source": "<English technical term>", "target": "<{lang_label} translation>"}}]}}
   Include at most 4 genuinely domain-specific new terms in new_terms (empty list if none)."""


SYSTEM_TRANSLATION_PROMPT = build_system_translation_prompt("zh")


def match_glossary_terms(text: str, glossary: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Find glossary entries occurring in skeleton_text using word-boundary matching."""
    if not text or not glossary:
        return []
    matched: List[Dict[str, Any]] = []
    for item in glossary:
        term = str(item.get("source_term", "")).strip()
        if not term:
            continue
        if _term_pattern(term).search(text):
            matched.append(item)
    matched.sort(key=lambda x: str(x["source_term"]).lower())
    return matched


def compute_content_cache_key(
    skeleton_hash: str,
    matched_terms: Sequence[Dict[str, Any]],
    model_id: str,
) -> str:
    """Pure content-addressed key: independent of block_id and file path."""
    gloss_pairs = sorted(
        (str(t["source_term"]).strip().lower(), str(t["target_term"]).strip())
        for t in matched_terms if not t.get('candidate')
    )
    gloss_fp = hashlib.sha256(
        json.dumps(gloss_pairs, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    raw = f"{skeleton_hash}\x00{gloss_fp}\x00{model_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _parse_json_translation_reply(content: str) -> Tuple[str, List[Dict[str, str]]]:
    cleaned = content.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict) and isinstance(obj.get("translation"), str):
            terms = obj.get("new_terms", [])
            valid_terms: List[Dict[str, str]] = []
            if isinstance(terms, list):
                for t in terms[:6]:
                    if isinstance(t, dict) and t.get("source") and t.get("target"):
                        valid_terms.append(
                            {"source": str(t["source"]).strip(), "target": str(t["target"]).strip()}
                        )
            return obj["translation"].strip(), valid_terms
    except json.JSONDecodeError:
        pass
    # Fallback: extract JSON substring if model wrapped prose around JSON
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and isinstance(obj.get("translation"), str):
                return obj["translation"].strip(), []
        except json.JSONDecodeError:
            pass
    return cleaned, []


class IncrementalTranslator:
    """Coordinates content-addressed SQLite cache, glossary matching, and DeepSeek/Ollama HTTP calls."""

    def __init__(
        self,
        db: WorkbenchDB,
        settings: TranslationSettings,
        settings_store: Optional[SettingsStore] = None,
    ) -> None:
        self.db = db
        self._fallback_settings = settings
        self._store = settings_store
        self._limit = max(1, min(8, (settings_store.settings.translation if settings_store else settings).concurrency))
        self._sem = asyncio.Semaphore(self._limit)

    @property
    def active_model(self) -> str:
        return self._store.settings.translation.model if self._store else self._fallback_settings.model

    @property
    def target_lang(self) -> str:
        return self._store.settings.general.translation_target_language if self._store else "zh"

    @property
    def effective_model_id(self) -> str:
        # Include target language in cache model fingerprint when non-zh so switching language never collides
        t = self._store.settings.translation if self._store else self._fallback_settings
        m = self.active_model
        if t.provider == "deepl":
            m = "deepl:v2:xml"
        elif t.provider != "deepseek":
            m = f"{t.provider}:{m}"
        return m if self.target_lang == "zh" else f"{m}:{self.target_lang}"

    def _resolve_endpoint(self) -> Tuple[str, Optional[str], str, float]:
        if self._store:
            t = self._store.settings.translation
            base = t.base_url
            if t.provider == "deepseek" and not base:
                base = "https://api.deepseek.com"
            elif t.provider == "ollama" and not base:
                base = "http://localhost:11434/v1"
            return base, self._store.resolve_translation_api_key(), t.model, t.timeout_seconds
        return (
            self._fallback_settings.base_url,
            self._fallback_settings.resolve_api_key(),
            self._fallback_settings.model,
            self._fallback_settings.timeout_seconds,
        )

    def is_configured(self) -> bool:
        _, api_key, _, _ = self._resolve_endpoint()
        return bool(api_key)

    def freeze_batch_config(self, *, workspace_trusted: bool = True) -> TranslationBatchConfig:
        """Capture an immutable endpoint/model/language/trust snapshot for a full translation batch."""
        base_url, api_key, model, timeout_seconds = self._resolve_endpoint()
        provider = (
            self._store.settings.translation.provider
            if self._store
            else self._fallback_settings.provider
        )
        if self._store:
            limit = max(1, min(8, self._store.settings.translation.concurrency))
            if limit != self._limit:
                self._limit = limit
                self._sem = asyncio.Semaphore(limit)
        t_lang = self.target_lang
        eff_model_id = self.effective_model_id
        cfg = TranslationBatchConfig(
            provider=provider,
            base_url=base_url,
            api_key=api_key,
            model=model,
            target_lang=t_lang,
            effective_model_id=eff_model_id,
            timeout_seconds=timeout_seconds,
            workspace_trusted=workspace_trusted,
        )
        assert_translation_endpoint_allowed(cfg)
        return cfg

    def build_block_views(
        self, blocks: Sequence[ParsedBlock], synctex: Optional[Any] = None
    ) -> List[DocumentBlockView]:
        """Hydrate parsed blocks against pure content-addressed SQLite cache in one bulk query."""
        glossary = [t for t in self.db.list_glossary() if not t["candidate"]]
        model_id = self.effective_model_id

        key_map: Dict[str, str] = {}
        lookup_keys: List[str] = []
        for blk in blocks:
            if blk.translatable and blk.skeleton_text:
                matched = match_glossary_terms(blk.skeleton_text, glossary)
                ck = compute_content_cache_key(blk.skeleton_hash, matched, model_id)
                key_map[blk.block_id] = ck
                lookup_keys.append(ck)

        cached_rows = self.db.get_translations_bulk(lookup_keys)
        misses = [b.skeleton_hash for b in blocks if b.block_id in key_map and key_map[b.block_id] not in cached_rows]
        previous = self.db.previous_translations(misses, model_id)
        views: List[DocumentBlockView] = []

        for blk in blocks:
            pdf_page, pdf_top = (
                synctex.block_anchor(blk.file, blk.start_line, blk.end_line)
                if synctex is not None
                else (0, 0.0)
            )
            src_segs = (
                restore_placeholders(blk.skeleton_text, blk.placeholders).segments
                if blk.skeleton_text
                else []
            )
            if not blk.translatable or not blk.skeleton_text:
                views.append(
                    DocumentBlockView(
                        block_id=blk.block_id,
                        file=blk.file,
                        kind=blk.kind,
                        start_line=blk.start_line,
                        end_line=blk.end_line,
                        raw_tex=blk.raw_tex,
                        skeleton_text=blk.skeleton_text,
                        skeleton_hash=blk.skeleton_hash,
                        cache_key="",
                        translatable=False,
                        label=blk.label,
                        level=blk.level,
                        env_name=blk.env_name,
                        env_title=blk.env_title,
                        math_content=blk.math_content,
                        caption_raw=blk.caption_raw,
                        code_content=blk.code_content,
                        source_segments=src_segs,
                        translation_status="skipped",
                        pdf_page=pdf_page,
                        pdf_top=pdf_top,
                    )
                )
                continue

            ck = key_map[blk.block_id]
            row = cached_rows.get(ck) or previous.get(blk.skeleton_hash)
            if row:
                restore = restore_placeholders(row["translated_skeleton"], blk.placeholders)
                warnings: List[str] = []
                if restore.missing:
                    warnings.append(f"缺失占位符: {', '.join(restore.missing)}")
                if restore.unexpected:
                    warnings.append(f"异常占位符: {', '.join(restore.unexpected)}")
                if restore.duplicated:
                    warnings.append(f"重复占位符: {', '.join(restore.duplicated)}")
                views.append(
                    DocumentBlockView(
                        block_id=blk.block_id,
                        file=blk.file,
                        kind=blk.kind,
                        start_line=blk.start_line,
                        end_line=blk.end_line,
                        raw_tex=blk.raw_tex,
                        skeleton_text=blk.skeleton_text,
                        skeleton_hash=blk.skeleton_hash,
                        cache_key=ck,
                        translatable=True,
                        label=blk.label,
                        level=blk.level,
                        env_name=blk.env_name,
                        env_title=blk.env_title,
                        math_content=blk.math_content,
                        caption_raw=blk.caption_raw,
                        code_content=blk.code_content,
                        source_segments=src_segs,
                        translated_text=restore.restored_text,
                        translated_segments=restore.segments,
                        translation_status="stale" if row["cache_key"] != ck else ("cached" if restore.integrity_ok else "warning"),
                        integrity_ok=restore.integrity_ok,
                        integrity_warnings=warnings,
                        pdf_page=pdf_page,
                        pdf_top=pdf_top,
                    )
                )
            else:
                views.append(
                    DocumentBlockView(
                        block_id=blk.block_id,
                        file=blk.file,
                        kind=blk.kind,
                        start_line=blk.start_line,
                        end_line=blk.end_line,
                        raw_tex=blk.raw_tex,
                        skeleton_text=blk.skeleton_text,
                        skeleton_hash=blk.skeleton_hash,
                        cache_key=ck,
                        translatable=True,
                        label=blk.label,
                        level=blk.level,
                        env_name=blk.env_name,
                        env_title=blk.env_title,
                        math_content=blk.math_content,
                        caption_raw=blk.caption_raw,
                        code_content=blk.code_content,
                        source_segments=src_segs,
                        translation_status="pending",
                        pdf_page=pdf_page,
                        pdf_top=pdf_top,
                    )
                )
        return views

    async def _call_llm(
        self,
        user_prompt: str,
        *,
        system_prompt: Optional[str] = None,
        endpoint: Optional[Tuple[str, Optional[str], str, float]] = None,
        batch_config: Optional[TranslationBatchConfig] = None,
    ) -> str:
        if batch_config is not None:
            assert_translation_endpoint_allowed(batch_config)
            base_url = batch_config.base_url
            api_key = batch_config.api_key
            model = batch_config.model
            timeout_seconds = batch_config.timeout_seconds
            eff_system_prompt = system_prompt or build_system_translation_prompt(batch_config.target_lang)
        else:
            base_url, api_key, model, timeout_seconds = endpoint or self._resolve_endpoint()
            eff_system_prompt = system_prompt or build_system_translation_prompt(self.target_lang)
        if not api_key:
            env_name = self._store.settings.translation.api_key_env if self._store else self._fallback_settings.api_key_env
            raise RuntimeError(f"Translation API key not set (configure in Settings or env {env_name})")
        url = base_url.rstrip("/") + "/v1/chat/completions"
        if base_url.rstrip("/").endswith("/v1"):
            url = base_url.rstrip("/") + "/chat/completions"

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": eff_system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        is_local = _is_loopback_host(base_url)
        client = _batch_client.get()
        if client is None:
            async with httpx.AsyncClient(timeout=timeout_seconds, trust_env=not is_local) as tmp:
                resp = await tmp.post(url, headers=headers, json=payload)
        else:
            resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        try:
            content = data["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise ValueError("Translation content must be text")
            return content
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError("Invalid translation response") from exc

    async def test_connection(self) -> Dict[str, Any]:
        base_url, api_key, model, _ = self._resolve_endpoint()
        if not api_key:
            return {"ok": False, "message": "未配置 API Key（请填写 Key 或配置环境变量）"}
        try:
            cfg = self.freeze_batch_config()
            if cfg.provider == "deepl":
                async with httpx.AsyncClient(timeout=cfg.timeout_seconds) as client:
                    reply, = await deepl.translate(client, cfg, [deepl.protect("Hello world.", [])])
                return {"ok": True, "model": "DeepL", "base_url": base_url, "sample": reply}
            reply = await self._call_llm('Target (test) to translate:\nHello world.')
            return {"ok": True, "model": model, "base_url": base_url, "sample": reply[:120]}
        except Exception as exc:
            return {"ok": False, "model": model, "base_url": base_url, "message": str(exc)[:260]}

    def _build_user_prompt(
        self,
        block: ParsedBlock,
        matched_terms: Sequence[Dict[str, Any]],
        prev_context: Optional[Tuple[str, str]],
        repair_note: Optional[str] = None,
    ) -> str:
        parts: List[str] = []
        if matched_terms:
            required = [t for t in matched_terms if not t.get("candidate")]
            hints = [t for t in matched_terms if t.get("candidate")][:20]
            matched_terms = required + hints
            gloss_lines = [f"- {t['source_term']} -> {t['target_term']}" for t in matched_terms]
            parts.append("Locked/Recommended Glossary (MUST follow):\n" + "\n".join(gloss_lines))
        if prev_context and prev_context[0] and prev_context[1]:
            parts.append(
                "Previous Paragraph (READ-ONLY context for terminology & coreference, DO NOT translate):\n"
                f"EN: {prev_context[0][:500]}\nZH: {prev_context[1][:500]}"
            )
        if block.placeholders:
            parts.append("Required Placeholders (keep exact): " + ", ".join(block.placeholders.keys()))
        if repair_note:
            parts.append(f"CORRECTION REQUIRED: {repair_note}")
        parts.append(f"Target ({block.kind}) to translate:\n{block.skeleton_text}")
        return "\n\n".join(parts)

    async def translate_block(
        self,
        block: ParsedBlock,
        *,
        prev_context: Optional[Tuple[str, str]] = None,
        force: bool = False,
        batch_config: Optional[TranslationBatchConfig] = None,
        should_continue: Optional[Callable[[], bool]] = None,
    ) -> DocumentBlockView:
        """Translate a single block with frozen language/model/endpoint snapshot, glossary constraint, and retry."""
        # Freeze target language, effective model_id, endpoint & system prompt for the entire async call
        cfg = batch_config or self.freeze_batch_config(workspace_trusted=True)
        assert_translation_endpoint_allowed(cfg)
        frozen_target_lang = cfg.target_lang
        frozen_model_id = cfg.effective_model_id
        frozen_endpoint = (cfg.base_url, cfg.api_key, cfg.model, cfg.timeout_seconds)
        frozen_system_prompt = build_system_translation_prompt(frozen_target_lang)

        glossary = self.db.list_glossary()
        matched_terms = match_glossary_terms(block.skeleton_text, glossary)
        cache_key = compute_content_cache_key(block.skeleton_hash, matched_terms, frozen_model_id)

        if not force:
            cached = self.db.get_translation(cache_key)
            if cached:
                restore = restore_placeholders(cached["translated_skeleton"], block.placeholders)
                return self._make_view(block, cache_key, restore)

        if cfg.provider == "deepl":
            async with httpx.AsyncClient(timeout=cfg.timeout_seconds) as client:
                text, = await deepl.translate(client, cfg, [deepl.protect(block.skeleton_text, matched_terms)])
            return self._store_deepl(block, text, matched_terms, cfg)

        async def _invoke_llm(p_text: str) -> str:
            if should_continue is not None and not should_continue():
                raise PermissionError("工程或信任状态已变化，已停止翻译。")
            assert_translation_endpoint_allowed(cfg)
            return await self._call_llm(
                p_text, system_prompt=frozen_system_prompt, endpoint=frozen_endpoint, batch_config=cfg,
            )

        async with self._sem:
            prompt = self._build_user_prompt(block, matched_terms, prev_context)
            raw_reply = await _invoke_llm(prompt)
            translated_skeleton, new_terms = _parse_json_translation_reply(raw_reply)
            restore = restore_placeholders(translated_skeleton, block.placeholders)

            # One automatic repair attempt if placeholders were dropped or corrupted
            if not restore.integrity_ok and block.placeholders:
                repair_parts: List[str] = []
                if restore.missing:
                    repair_parts.append(f"Missing placeholders: {', '.join(restore.missing)}")
                if restore.unexpected:
                    repair_parts.append(f"Unexpected placeholders: {', '.join(restore.unexpected)}")
                if restore.duplicated:
                    repair_parts.append(f"Duplicated placeholders: {', '.join(restore.duplicated)}")
                repair_prompt = self._build_user_prompt(
                    block,
                    matched_terms,
                    prev_context,
                    repair_note="; ".join(repair_parts) + ". Preserve every exact placeholder token.",
                )
                raw_reply2 = await _invoke_llm(repair_prompt)
                translated_skeleton2, new_terms2 = _parse_json_translation_reply(raw_reply2)
                restore2 = restore_placeholders(translated_skeleton2, block.placeholders)
                if restore2.integrity_ok or len(restore2.missing) < len(restore.missing):
                    restore = restore2
                    translated_skeleton = translated_skeleton2
                    new_terms = new_terms2 or new_terms

            # Persist newly discovered domain terms without overriding user locks
            for nt in (new_terms if restore.integrity_ok and translated_skeleton.strip() else []):
                if len(nt["source"]) >= 3 and len(nt["target"]) >= 2:
                    self.db.upsert_glossary_term(
                        nt["source"],
                        nt["target"],
                        locked=False,
                        respect_lock=True,
                    )

            # Only the exact constraints sent in the request can identify its reply.
            # Candidates are hints, never a reason to evict earlier translations.
            if not translated_skeleton.strip() or not restore.normalized_skeleton.strip():
                raise ValueError("翻译服务返回空译文。")
            if restore.integrity_ok or not self.db.get_translation(cache_key):
                self.db.put_translation(
                    cache_key=cache_key, skeleton_hash=block.skeleton_hash,
                    source_skeleton=block.skeleton_text, translated_skeleton=restore.normalized_skeleton,
                    matched_terms=[str(t["source_term"]) for t in matched_terms if not t.get("candidate")],
                    integrity_ok=restore.integrity_ok, model_id=frozen_model_id,
                )
            return self._make_view(block, cache_key, restore)

    def _store_deepl(self, block, text, terms, cfg):
        restore = restore_placeholders(text, block.placeholders)
        if not restore.integrity_ok:
            raise ValueError("DeepL 译文占位符校验失败。")
        key = compute_content_cache_key(block.skeleton_hash, terms, cfg.effective_model_id)
        self.db.put_translation(
            cache_key=key, skeleton_hash=block.skeleton_hash, source_skeleton=block.skeleton_text,
            translated_skeleton=restore.normalized_skeleton, integrity_ok=True,
            matched_terms=[t["source_term"] for t in terms], model_id=cfg.effective_model_id,
        )
        return self._make_view(block, key, restore)

    def _make_view(
        self,
        block: ParsedBlock,
        cache_key: str,
        restore: Any,
    ) -> DocumentBlockView:
        warnings: List[str] = []
        if restore.missing:
            warnings.append(f"缺失占位符: {', '.join(restore.missing)}")
        if restore.unexpected:
            warnings.append(f"异常占位符: {', '.join(restore.unexpected)}")
        if restore.duplicated:
            warnings.append(f"重复占位符: {', '.join(restore.duplicated)}")
        return DocumentBlockView(
            block_id=block.block_id,
            file=block.file,
            kind=block.kind,
            start_line=block.start_line,
            end_line=block.end_line,
            raw_tex=block.raw_tex,
            skeleton_text=block.skeleton_text,
            skeleton_hash=block.skeleton_hash,
            cache_key=cache_key,
            translatable=True,
            label=block.label,
            level=block.level,
            env_name=block.env_name,
            env_title=block.env_title,
            math_content=block.math_content,
            caption_raw=block.caption_raw,
            code_content=block.code_content,
            source_segments=restore_placeholders(block.skeleton_text, block.placeholders).segments,
            translated_text=restore.restored_text,
            translated_segments=restore.segments,
            translation_status="cached" if restore.integrity_ok else "warning",
            integrity_ok=restore.integrity_ok,
            integrity_warnings=warnings,
        )

    async def translate_blocks_sequential_context(
        self,
        all_blocks: Sequence[ParsedBlock],
        target_block_ids: Sequence[str],
        *,
        force: bool = False,
        on_block_done: Optional[Callable[[DocumentBlockView], Awaitable[None]]] = None,
        should_continue: Optional[Callable[[], bool]] = None,
        batch_config: Optional[TranslationBatchConfig] = None,
    ) -> List[DocumentBlockView]:
        """Translate requested blocks in reading order under ONE frozen batch endpoint/trust snapshot."""
        cfg = batch_config or self.freeze_batch_config(workspace_trusted=True)
        assert_translation_endpoint_allowed(cfg)
        target_set = set(target_block_ids) if target_block_ids else {b.block_id for b in all_blocks if b.translatable}
        results: List[DocumentBlockView] = []
        prev_context: Optional[Tuple[str, str]] = None

        glossary = [t for t in self.db.list_glossary() if not t["candidate"]]
        targets = [b for b in all_blocks if b.block_id in target_set and b.translatable and b.skeleton_text]
        if not targets:
            return []

        def cache_info(block):
            terms = match_glossary_terms(block.skeleton_text, glossary)
            return compute_content_cache_key(block.skeleton_hash, terms, cfg.effective_model_id), terms

        def active():
            return should_continue is None or should_continue()

        async def emit(view):
            if active():
                results.append(view)
                if on_block_done:
                    await on_block_done(view)

        def failure(block, key, exc):
            view = self._make_view(block, key, restore_placeholders(block.skeleton_text, block.placeholders))
            return view.model_copy(update=dict(translation_status="error", integrity_ok=False,
                                               translated_text=None, translated_segments=[],
                                               integrity_warnings=[str(exc)[:200]]))

        async with httpx.AsyncClient(timeout=cfg.timeout_seconds, trust_env=not _is_loopback_host(cfg.base_url)) as client:
            if cfg.provider == "deepl":
                # Deduplicate identical skeletons, preserve order and cap both text count and wire bytes.
                prepared = [(b, *cache_info(b)) for b in targets]
                hits = {} if force else self.db.get_translations_bulk([k for _, k, _ in prepared])
                todo = {}
                for b, k, terms in prepared:
                    if k not in hits and k not in todo:
                        todo[k] = deepl.protect(b.skeleton_text, terms)
                replies = {}
                for block, key, terms in prepared:
                    if not active():
                        break
                    if key in hits:
                        await emit(self._make_view(block, key, restore_placeholders(
                            hits[key]["translated_skeleton"], block.placeholders)))
                        continue
                    if key not in replies:
                        group = {}
                        size = 256
                        for k, item in todo.items():
                            cost = len(json.dumps(item[0], ensure_ascii=False).encode()) + 1
                            if group and (len(group) >= 50 or size + cost > 128 * 1024):
                                break
                            group[k] = item
                            size += cost
                        for k in group:
                            del todo[k]
                        try:
                            assert_translation_endpoint_allowed(cfg)
                            async with self._sem:
                                if not active():
                                    break
                                values = await deepl.translate(client, cfg, list(group.values()))
                            replies.update(zip(group, values))
                        except PermissionError:
                            raise
                        except Exception as exc:
                            replies.update(dict.fromkeys(group, exc))
                    try:
                        if isinstance(replies[key], Exception):
                            raise replies[key]
                        view = self._store_deepl(block, replies[key], terms, cfg)
                    except Exception as exc:
                        view = failure(block, key, exc)
                    await emit(view)
                return results

            # Keep context local. Never scan and match a whole paper to translate one visible paragraph.
            from collections import deque
            context = {}
            gap = deque(maxlen=12)
            for b in all_blocks:
                if not b.translatable or not b.skeleton_text:
                    continue
                if b.block_id in target_set:
                    if gap:
                        context[b.block_id] = [(other, cache_info(other)[0]) for other in gap]
                        gap.clear()
                    if b is targets[-1]:
                        break
                else:
                    gap.append(b)
            rows = self.db.get_translations_bulk([k for group in context.values() for _, k in group])
            token = _batch_client.set(client)
            try:
                for blk in targets:
                    if not active():
                        break
                    for other, key in reversed(context.get(blk.block_id, [])):
                        if key in rows:
                            prev_context = (other.skeleton_text, rows[key]["translated_skeleton"])
                            break
                    try:
                        view = await self.translate_block(
                            blk, prev_context=prev_context, force=force, batch_config=cfg, should_continue=active,
                        )
                        current = self.db.get_translation(view.cache_key)
                        if current:
                            prev_context = (blk.skeleton_text, current["translated_skeleton"])
                    except PermissionError:
                        raise
                    except Exception as exc:
                        view = failure(blk, cache_info(blk)[0], exc)
                    await emit(view)
            finally:
                _batch_client.reset(token)
        return results
