"""Pure content-addressed incremental translation engine with glossary consistency & integrity checks."""
from __future__ import annotations

import asyncio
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
        if re.search(r"^[A-Za-z0-9\- ]+$", term):
            pat = re.compile(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", re.IGNORECASE)
        else:
            pat = re.compile(re.escape(term), re.IGNORECASE)
        if pat.search(text):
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
        for t in matched_terms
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
        self._sem = asyncio.Semaphore(max(1, settings.concurrency))

    @property
    def active_model(self) -> str:
        return self._store.settings.translation.model if self._store else self._fallback_settings.model

    @property
    def target_lang(self) -> str:
        return self._store.settings.general.translation_target_language if self._store else "zh"

    @property
    def effective_model_id(self) -> str:
        # Include target language in cache model fingerprint when non-zh so switching language never collides
        m = self.active_model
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
        t_lang = self.target_lang
        eff_model_id = model if t_lang == "zh" else f"{model}:{t_lang}"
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

    def build_block_views(self, blocks: Sequence[ParsedBlock]) -> List[DocumentBlockView]:
        """Hydrate parsed blocks against pure content-addressed SQLite cache in one bulk query."""
        glossary = self.db.list_glossary()
        model_id = self.effective_model_id

        key_map: Dict[str, Tuple[str, List[Dict[str, Any]]]] = {}
        lookup_keys: List[str] = []
        for blk in blocks:
            if blk.translatable and blk.skeleton_text:
                matched = match_glossary_terms(blk.skeleton_text, glossary)
                ck = compute_content_cache_key(blk.skeleton_hash, matched, model_id)
                key_map[blk.block_id] = (ck, matched)
                lookup_keys.append(ck)

        cached_rows = self.db.get_translations_bulk(lookup_keys)
        views: List[DocumentBlockView] = []

        for blk in blocks:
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
                    )
                )
                continue

            ck, _ = key_map[blk.block_id]
            row = cached_rows.get(ck)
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
                        translation_status="cached" if restore.integrity_ok else "warning",
                        integrity_ok=restore.integrity_ok,
                        integrity_warnings=warnings,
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
        async with httpx.AsyncClient(timeout=timeout_seconds, trust_env=not is_local) as client:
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
            gloss_lines = [f"- {t['source_term']} -> {t['target_term']}" for t in matched_terms[:20]]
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
        initial_locked_matched = {
            str(g["source_term"]).strip().lower(): str(g["target_term"]).strip()
            for g in matched_terms
            if g.get("locked")
        }
        cache_key = compute_content_cache_key(block.skeleton_hash, matched_terms, frozen_model_id)

        if not force:
            cached = self.db.get_translation(cache_key)
            if cached:
                restore = restore_placeholders(cached["translated_skeleton"], block.placeholders)
                return self._make_view(block, cache_key, restore)

        async def _invoke_llm(p_text: str) -> str:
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
                    new_terms = new_terms2 or new_terms

            # Persist newly discovered domain terms without overriding user locks
            for nt in new_terms:
                if len(nt["source"]) >= 3 and len(nt["target"]) >= 2:
                    self.db.upsert_glossary_term(
                        nt["source"],
                        nt["target"],
                        locked=False,
                        respect_lock=True,
                    )

            # Recompute matched glossary & cache key strictly under frozen_model_id,
            # while verifying user-locked glossary terms did not drift during the async LLM wait!
            post_glossary = self.db.list_glossary()
            post_matched = match_glossary_terms(block.skeleton_text, post_glossary)
            post_locked_matched = {
                str(g["source_term"]).strip().lower(): str(g["target_term"]).strip()
                for g in post_matched
                if g.get("locked")
            }
            locked_glossary_drifted = post_locked_matched != initial_locked_matched

            if locked_glossary_drifted:
                # Locked terms changed mid-flight: store stale translation ONLY under the pre-flight cache_key
                # so the new locked-term post_cache_key is NEVER polluted with stale terminology.
                self.db.put_translation(
                    cache_key=cache_key,
                    skeleton_hash=block.skeleton_hash,
                    source_skeleton=block.skeleton_text,
                    translated_skeleton=restore.normalized_skeleton,
                    matched_terms=[str(t["source_term"]) for t in matched_terms],
                    integrity_ok=restore.integrity_ok,
                    model_id=frozen_model_id,
                )
                return self._make_view(block, cache_key, restore)

            post_cache_key = compute_content_cache_key(
                block.skeleton_hash, post_matched, frozen_model_id
            )
            post_term_names = [str(t["source_term"]) for t in post_matched]

            self.db.put_translation(
                cache_key=post_cache_key,
                skeleton_hash=block.skeleton_hash,
                source_skeleton=block.skeleton_text,
                translated_skeleton=restore.normalized_skeleton,
                matched_terms=post_term_names,
                integrity_ok=restore.integrity_ok,
                model_id=frozen_model_id,
            )
            if post_cache_key != cache_key:
                self.db.put_translation(
                    cache_key=cache_key,
                    skeleton_hash=block.skeleton_hash,
                    source_skeleton=block.skeleton_text,
                    translated_skeleton=restore.normalized_skeleton,
                    matched_terms=[str(t["source_term"]) for t in matched_terms],
                    integrity_ok=restore.integrity_ok,
                    model_id=frozen_model_id,
                )
            return self._make_view(block, post_cache_key, restore)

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

        glossary = self.db.list_glossary()
        for blk in all_blocks:
            if should_continue is not None and not should_continue():
                break
            if not blk.translatable or not blk.skeleton_text:
                continue
            matched = match_glossary_terms(blk.skeleton_text, glossary)
            ck = compute_content_cache_key(blk.skeleton_hash, matched, cfg.effective_model_id)

            if blk.block_id not in target_set:
                cached = self.db.get_translation(ck)
                if cached:
                    prev_context = (blk.skeleton_text, cached["translated_skeleton"])
                continue

            try:
                view = await self.translate_block(
                    blk,
                    prev_context=prev_context,
                    force=force,
                    batch_config=cfg,
                )
                if should_continue is not None and not should_continue():
                    break
                # Refresh prev_context using normalized translated skeleton
                cached_now = self.db.get_translation(view.cache_key)
                if cached_now:
                    prev_context = (blk.skeleton_text, cached_now["translated_skeleton"])
                glossary = self.db.list_glossary()
                results.append(view)
                if on_block_done:
                    await on_block_done(view)
            except PermissionError:
                raise
            except Exception as exc:
                if should_continue is not None and not should_continue():
                    break
                err_view = DocumentBlockView(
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
                    source_segments=restore_placeholders(blk.skeleton_text, blk.placeholders).segments,
                    translation_status="error",
                    integrity_ok=False,
                    integrity_warnings=[str(exc)[:200]],
                )
                results.append(err_view)
                if on_block_done:
                    await on_block_done(err_view)
        return results
