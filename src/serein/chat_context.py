"""Bounded proxy helpers adapted from verified gateway ad60c5a. See docs/proxy-provenance.md."""

from __future__ import annotations

import re, json, hashlib, time, logging

from copy import deepcopy

from typing import Any
from .compat.germany.raw_text import strip_kelivo_memory_context, strip_rikkahub_time_context

def count_tokens_approx(text: str) -> int:
    if not text:
        return 0
    return int(len(re.findall(r"[\u4e00-\u9fff]", text)) * 1.5
               + len(re.findall(r"[a-zA-Z]+", text)) * 1.3 + len(text) * 0.05)

logger = logging.getLogger(__name__)

EXTERNAL_CONTEXT_ATTACHMENT_RE = re.compile(
    r"<attachment\b[^>]*>[\s\S]*?</attachment>",
    re.IGNORECASE,
)

SELF_CLOSING_ATTACHMENT_RE = re.compile(
    r"<attachment\b[^>]*/>",
    re.IGNORECASE,
)

WORKSPACE_ATTACHMENT_RE = re.compile(
    r"<workspace_attachment>[\s\S]*?</workspace_attachment>",
    re.IGNORECASE,
)

WORLDBOOK_RE = re.compile(
    r"<worldbook\b[^>]*>[\s\S]*?</worldbook\s*>",
    re.IGNORECASE,
)

LEADING_PROXY_SENDER_RE = re.compile(
    r"\s*<proxy_sender\b[^>]*/>\s*",
    re.IGNORECASE,
)

LEADING_SYSTEM_PROMPT_RE = re.compile(
    r"\s*【\s*系统提示[^】]*】\s*",
)

EXTERNAL_CONTEXT_BLOCK_TITLES = {
    "当前时间",
    "当前电量",
    "当前天气",
    "当前位置",
    "当前任务",
    "当前页面",
    "当前文件",
    "当前状态",
    "当前人设",
    "当前角色设定",
    "当前项目状态",
    "当前屏幕应用",
    "应用使用时长",
    "最近通知",
    "最近上下文",
    "近期上下文",
    "相关记忆",
    "工作区",
    "工作区结构",
    "工具结果",
    "工具返回",
    "关系天气",
    "照顾备忘",
    "照顾提醒",
    "屏幕文本",
    "Persona",
    "Recent Context",
    "Relationship Weather",
    "Care Memo",
    "Care Reminder",
}

OPERIT_STABLE_CONTEXT_TITLES = {
    "角色卡",
    "角色设定",
    "固定规则",
    "长期规则",
    "记忆规则",
    "长期偏好",
    "固定偏好",
    "系统提示",
    "工具说明",
    "工具列表",
    "工具栏",
    "使用说明",
    "System Prompt",
}

OPERIT_STABLE_CONTEXT_KEYWORDS = (
    "角色卡",
    "固定规则",
    "长期规则",
    "记忆规则",
    "固定偏好",
    "长期偏好",
    "工具说明",
    "工具列表",
    "system prompt",
)

class ClientContext:
    def __init__(self, *, operit=True):
        self.operit_context_rewrite_enabled = operit
        self.gateway_cfg = {}
        self.pending_turn_injections = {}
        self.pending_tool_reasoning = {}
        self._reasoning_cache_exact_only = set()
        self.reasoning_cache_ttl_seconds = 3600.0
        self.reasoning_cache_max_sessions = 64
        self.reasoning_cache_max_entries_per_session = 32
        self.reasoning_cache_max_session_bytes = 2 * 1024 * 1024
        self.reasoning_cache_max_bytes = 16 * 1024 * 1024
        self.turn_injection_snapshot_ttl_seconds = 3600.0
        self.turn_injection_snapshot_max_per_session = 4


    @staticmethod
    def _assistant_message_has_output(assistant_message: dict[str, Any] | None) -> bool:
        if not isinstance(assistant_message, dict):
            return False
        content = assistant_message.get("content")
        if isinstance(content, str) and content.strip():
            return True
        if isinstance(content, list) and content:
            return True
        reasoning = assistant_message.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning.strip():
            return True
        details = assistant_message.get("reasoning_details")
        if isinstance(details, list) and details:
            return True
        tool_calls = assistant_message.get("tool_calls")
        return isinstance(tool_calls, list) and bool(tool_calls)

    @staticmethod
    def _reasoning_text_from_details(details: Any) -> str:
        if not isinstance(details, list):
            return ""
        return "\n".join(
            str(detail.get("text") or detail.get("summary") or "")
            for detail in details
            if isinstance(detail, dict)
            and str(detail.get("type") or "") in {"reasoning.text", "reasoning.summary"}
            and str(detail.get("text") or detail.get("summary") or "")
        )

    def _apply_explicit_anthropic_cache_control(
        self,
        payload: dict[str, Any],
        cache_control: dict[str, str],
        model: str = "",
    ) -> None:
        # Native tool results and replayed assistant blocks may carry old
        # markers. Rebuild only the explicit breakpoints on the upstream copy.
        payload.pop("cache_control", None)
        messages = payload.get("messages", [])
        if not isinstance(messages, list):
            messages = []
        self._clear_anthropic_cache_markers(payload.get("system"))
        self._clear_anthropic_cache_markers(payload.get("tools"))
        for message in messages:
            if isinstance(message, dict):
                self._clear_anthropic_cache_markers(message.get("content"))

        prefix = count_tokens_approx(self._anthropic_content_text(payload.get("system")))
        tools = payload.get("tools")
        if isinstance(tools, list):
            prefix += count_tokens_approx(
                json.dumps(tools, ensure_ascii=False, sort_keys=True, default=str)
            )
        self._attach_cache_control_to_anthropic_content(payload, "system", cache_control)
        self._attach_cache_control_to_anthropic_tools(payload, cache_control)

        # Leave two recent exchanges editable. Never base the position on
        # the size of the worldbook or timestamp in the current turn.
        end = len(messages) - 1 - 4
        # A tool loop can extend the current user turn beyond four messages.
        # Keep the user message carrying its dynamic context outside the prefix.
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, list) and any(
                isinstance(block, dict) and block.get("type") == "tool_result"
                for block in content
            ):
                continue
            end = min(end, index - 1)
            break
        progress = self._find_cache_breakpoint(messages, end)
        if progress is None:
            return

        # Keep the existing conservative prefix minimum. Stop counting as
        # soon as it is met, without estimating the volatile tail.
        minimum = self._cache_min_tokens_for_model(model)
        for index in range(progress + 1):
            if prefix >= minimum:
                break
            prefix += self._anthropic_message_token_estimate(messages[index])
        if prefix < minimum:
            return

        # Resolve both positions independently so an invalid block at a
        # stride boundary cannot move the anchor back an entire stride.
        anchor = self._find_cache_breakpoint(messages, end // 20 * 20)
        for index in {anchor, progress}:
            if index is not None:
                self._attach_cache_control_to_anthropic_content(
                    messages[index], "content", cache_control
                )

    def _clear_anthropic_cache_markers(self, blocks: Any) -> None:
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict):
                    block.pop("cache_control", None)
                    if block.get("type") == "tool_result":
                        self._clear_anthropic_cache_markers(block.get("content"))

    @staticmethod
    def _cache_min_tokens_for_model(model: str) -> int:
        return 4096

    def _find_cache_breakpoint(self, messages: list[Any], end: int) -> int | None:
        for index in range(end, -1, -1):
            message = messages[index]
            if not isinstance(message, dict) or message.get("role") not in {"user", "assistant"}:
                continue
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return index
            if isinstance(content, list) and any(self._anthropic_cache_target(b) for b in content):
                return index
        return None

    @staticmethod
    def _anthropic_cache_target(block: Any) -> bool:
        if not isinstance(block, dict):
            return False
        if block.get("type") in {"tool_use", "tool_result"}:
            return True
        return (block.get("type") == "text" and not block.get("citations")
                and isinstance(block.get("text"), str) and bool(block["text"].strip()))

    def _anthropic_message_token_estimate(self, message: dict[str, Any]) -> int:
        if not isinstance(message, dict):
            return 0
        return count_tokens_approx(
            " ".join(
                part
                for part in (
                    str(message.get("role") or ""),
                    self._anthropic_content_text(message.get("content")),
                )
                if part
            )
        )

    def _anthropic_content_text(self, content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict):
                    text = block.get("text")
                    if text is not None:
                        parts.append(str(text))
                    else:
                        parts.append(json.dumps(block, ensure_ascii=False, sort_keys=True, default=str))
            return "\n".join(parts)
        if content is None:
            return ""
        return json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)

    def _attach_cache_control_to_anthropic_tools(
        self,
        payload: dict[str, Any],
        cache_control: dict[str, str],
    ) -> bool:
        tools = payload.get("tools")
        if not isinstance(tools, list):
            return False
        for tool in reversed(tools):
            if not isinstance(tool, dict):
                continue
            tool["cache_control"] = deepcopy(cache_control)
            return True
        return False

    def _attach_cache_control_to_anthropic_content(
        self,
        container: dict[str, Any],
        field: str,
        cache_control: dict[str, str],
    ) -> bool:
        content = container.get(field)
        if isinstance(content, str):
            if not content.strip():
                return False
            container[field] = [
                {
                    "type": "text",
                    "text": content,
                    "cache_control": deepcopy(cache_control),
                }
            ]
            return True
        if not isinstance(content, list):
            return False
        for block in reversed(content):
            if not isinstance(block, dict):
                continue
            if self._anthropic_cache_target(block):
                block["cache_control"] = deepcopy(cache_control)
                return True
        return False

    def _extract_current_turn_user_query(self, messages: list[dict[str, Any]]) -> str:
        for message in reversed(messages):
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if role == "system":
                continue
            if role != "user":
                return ""
            cleaned = self._clean_user_query(message.get("content"))
            if cleaned:
                return cleaned
            continue
        return ""

    def _clean_user_query(self, content: Any) -> str:
        # Exclude complete client context envelopes without changing the message.
        return self._strip_external_context_from_user_text(
            WORLDBOOK_RE.sub("\n", self._coerce_message_text(content))
        )

    def _coerce_message_text(self, content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            chunks = []
            for item in content:
                if not isinstance(item, dict):
                    continue
                item_type = item.get("type")
                if item_type in {"text", "input_text"}:
                    text = item.get("text") or item.get("input_text") or ""
                    if text:
                        chunks.append(str(text))
            return "\n".join(chunks)
        return ""

    def _strip_external_context_from_user_text(self, text: str) -> str:
        cleaned = WORKSPACE_ATTACHMENT_RE.sub("", str(text or ""))
        cleaned = EXTERNAL_CONTEXT_ATTACHMENT_RE.sub("", cleaned)
        cleaned = SELF_CLOSING_ATTACHMENT_RE.sub("", cleaned)
        cleaned = self._strip_leading_auto_context_markers(cleaned)
        cleaned = strip_rikkahub_time_context(cleaned)
        cleaned = strip_kelivo_memory_context(cleaned)
        return self._strip_external_context_blocks(cleaned)

    def _strip_leading_auto_context_markers(self, text: str) -> str:
        text = str(text or "")
        # Advance in the original string so each marker costs only its own length.
        pos = 0
        while True:
            marker = LEADING_PROXY_SENDER_RE.match(text, pos) or LEADING_SYSTEM_PROMPT_RE.match(text, pos)
            if marker is None:
                return text[pos:]
            pos = marker.end()

    def _strip_external_context_blocks(self, text: str, protected_markers: tuple[str, ...] = ()) -> str:
        kept: list[str] = []
        skipping = False
        for line in str(text or "").splitlines():
            stripped = line.strip()
            title = ""
            if stripped.startswith("【") and "】" in stripped:
                title = stripped[1 : stripped.index("】")].strip()
            if title:
                skipping = title in EXTERNAL_CONTEXT_BLOCK_TITLES
                if skipping:
                    kept.extend(marker for marker in protected_markers if marker in line)
                    continue
            if skipping and protected_markers:
                kept.extend(marker for marker in protected_markers if marker in line)
                continue
            if not skipping:
                kept.append(line)
        return "\n".join(kept).strip()

    def _inject_context_messages(
        self,
        messages: list[dict],
        stable_context: str,
        dynamic_context: str,
        trailing_context: str = "",
    ) -> list[dict]:
        new_messages = deepcopy(messages)
        if stable_context.strip():
            stable_message = {"role": "system", "content": stable_context}
            if new_messages and isinstance(new_messages[0], dict) and new_messages[0].get("role") == "system":
                new_messages.insert(1, stable_message)
            else:
                new_messages.insert(0, stable_message)
        if dynamic_context.strip():
            current_user_index = self._current_turn_user_index(new_messages)
            if current_user_index is not None:
                new_messages[current_user_index] = self._prepend_dynamic_context_to_user_message(
                    new_messages[current_user_index],
                    dynamic_context,
                )
            else:
                dynamic_message = {"role": "system", "content": dynamic_context}
                insert_at = self._after_leading_system_index(new_messages)
                new_messages.insert(insert_at, dynamic_message)
        if trailing_context.strip():
            current_user_index = self._current_turn_user_index(new_messages)
            if current_user_index is not None:
                new_messages[current_user_index] = self._append_dynamic_context_to_user_message(
                    new_messages[current_user_index],
                    trailing_context,
                )
            else:
                trailing_message = {"role": "system", "content": trailing_context}
                insert_at = self._after_leading_system_index(new_messages)
                new_messages.insert(insert_at, trailing_message)
        return new_messages

    def _remember_turn_injection_snapshot(
        self,
        session_id: str,
        source_messages: list[dict],
        prepared_payload: dict[str, Any],
        *,
        stable_context: str,
        dynamic_context: str,
        retain_unchanged: bool = False,
    ) -> str:
        prepared_messages = prepared_payload.get("messages")
        if not isinstance(source_messages, list) or not isinstance(prepared_messages, list):
            return ""
        if prepared_messages == source_messages and not retain_unchanged:
            return ""

        now = time.monotonic()
        self._prune_turn_injection_snapshots(now)
        source_digest = self._turn_injection_messages_digest(source_messages)
        contract_digest = self._turn_injection_contract_digest(prepared_payload)
        snapshot_key = f"{source_digest}:{contract_digest}"
        session_cache = self.pending_turn_injections.setdefault(session_id, {})
        session_cache[snapshot_key] = {
            "source_message_count": len(source_messages),
            "source_digest": source_digest,
            "contract_digest": contract_digest,
            "prepared_messages": deepcopy(prepared_messages),
            "stable_context": str(stable_context or ""),
            "dynamic_context": str(dynamic_context or ""),
            "created_at": now,
            "last_used_at": now,
        }
        while len(session_cache) > self.turn_injection_snapshot_max_per_session:
            oldest_key = min(
                session_cache,
                key=lambda key: float(session_cache[key].get("last_used_at", 0.0)),
            )
            session_cache.pop(oldest_key, None)
        logger.info(
            "Gateway cached turn injection snapshot | session=%s snapshot=%s messages=%s",
            session_id,
            snapshot_key[:12],
            len(source_messages),
        )
        return snapshot_key

    def _find_turn_injection_snapshot(
        self,
        session_id: str,
        incoming_messages: list[dict],
        payload: dict[str, Any],
    ) -> tuple[str, dict[str, Any] | None]:
        now = time.monotonic()
        self._prune_turn_injection_snapshots(now)
        session_cache = self.pending_turn_injections.get(session_id)
        if not session_cache:
            return "", None

        contract_digest = self._turn_injection_contract_digest(payload)
        candidates = sorted(
            session_cache.items(),
            key=lambda item: int(item[1].get("source_message_count", 0)),
            reverse=True,
        )
        prefix_digests: dict[int, str] = {}
        for snapshot_key, snapshot in candidates:
            if snapshot.get("contract_digest") != contract_digest:
                continue
            source_message_count = int(snapshot.get("source_message_count", 0))
            if source_message_count <= 0 or len(incoming_messages) < source_message_count:
                continue
            if source_message_count not in prefix_digests:
                prefix_digests[source_message_count] = self._turn_injection_messages_digest(
                    incoming_messages[:source_message_count]
                )
            if prefix_digests[source_message_count] != snapshot.get("source_digest"):
                continue
            snapshot["last_used_at"] = now
            logger.info(
                "Gateway reused turn injection snapshot | session=%s snapshot=%s messages=%s",
                session_id,
                snapshot_key[:12],
                source_message_count,
            )
            return snapshot_key, snapshot
        return "", None

    def _update_turn_injection_snapshot_after_assistant(
        self,
        session_id: str,
        injection_debug: dict[str, Any] | None,
        assistant_message: dict[str, Any] | None,
    ) -> None:
        if not self._assistant_message_has_output(assistant_message):
            return
        if self._tool_call_signature(assistant_message):
            return
        snapshot_debug = (
            injection_debug.get("turn_injection_snapshot")
            if isinstance(injection_debug, dict)
            else None
        )
        snapshot_key = str(
            (snapshot_debug.get("snapshot_key") or "")
            if isinstance(snapshot_debug, dict)
            else ""
        ).strip()
        if not snapshot_key:
            return
        session_cache = self.pending_turn_injections.get(session_id)
        if not session_cache:
            return
        removed = session_cache.pop(snapshot_key, None)
        if not session_cache:
            self.pending_turn_injections.pop(session_id, None)
        if removed is not None:
            snapshot_debug["cleared_after_response"] = True
            logger.info(
                "Gateway cleared turn injection snapshot | session=%s snapshot=%s",
                session_id,
                snapshot_key[:12],
            )

    def _prune_turn_injection_snapshots(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else float(now)
        cutoff = current - self.turn_injection_snapshot_ttl_seconds
        for session_id, session_cache in list(self.pending_turn_injections.items()):
            for snapshot_key, snapshot in list(session_cache.items()):
                if float(snapshot.get("last_used_at", 0.0)) < cutoff:
                    session_cache.pop(snapshot_key, None)
            if not session_cache:
                self.pending_turn_injections.pop(session_id, None)

    @staticmethod
    def _turn_injection_messages_digest(messages: list[dict]) -> str:
        serialized = json.dumps(
            messages,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    def _turn_injection_contract_digest(self, payload: dict[str, Any]) -> str:
        contract = {
            key: deepcopy(payload.get(key))
            for key in (
                "model",
                "tools",
                "tool_choice",
                "parallel_tool_calls",
            )
            if key in payload
        }
        return self._turn_injection_messages_digest([contract])

    def _current_turn_user_index(self, messages: list[dict]) -> int | None:
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if role == "system":
                continue
            if role == "user":
                if self._clean_user_query(message.get("content")):
                    return index
                continue
            return None
        return None

    def _after_leading_system_index(self, messages: list[dict]) -> int:
        for index, message in enumerate(messages):
            if not isinstance(message, dict) or message.get("role") != "system":
                return index
        return len(messages)

    def _prepend_dynamic_context_to_user_message(
        self,
        message: dict[str, Any],
        dynamic_context: str,
    ) -> dict[str, Any]:
        updated = deepcopy(message)
        prefix = (
            "<serein_live_context>\n"
            f"{dynamic_context}\n"
            "</serein_live_context>\n\n"
            "Current user message:\n"
        )
        content = updated.get("content")
        if isinstance(content, str):
            updated["content"] = prefix + content
        elif isinstance(content, list):
            updated["content"] = [{"type": "text", "text": prefix}, *deepcopy(content)]
        else:
            updated["content"] = prefix
        return updated

    def _append_dynamic_context_to_user_message(
        self,
        message: dict[str, Any],
        dynamic_context: str,
    ) -> dict[str, Any]:
        updated = deepcopy(message)
        suffix = (
            "\n\n<serein_current_time>\n"
            f"{dynamic_context}\n"
            "</serein_current_time>"
        )
        content = updated.get("content")
        if isinstance(content, str):
            updated["content"] = content + suffix
        elif isinstance(content, list):
            updated["content"] = [*deepcopy(content), {"type": "text", "text": suffix.lstrip()}]
        else:
            updated["content"] = suffix.lstrip()
        return updated

    def _operit_context_rewrite_debug_base(self) -> dict[str, Any]:
        return {
            "enabled": bool(getattr(self, "operit_context_rewrite_enabled", False)),
            "applied": False,
            "skip_reason": "disabled" if not getattr(self, "operit_context_rewrite_enabled", False) else "",
            "stable_chars": 0,
            "activity_chars": 0,
            "cleaned_message_count": 0,
            "dropped_message_count": 0,
            "incoming_roles": [],
            "incoming_system_chars": 0,
            "incoming_system_count": 0,
            "incoming_operit_titles": [],
            "incoming_system_titles": [],
            "incoming_user_titles": [],
            "incoming_system_outlines": [],
            "operit_stable_titles": [],
            "operit_activity_titles": [],
        }

    def _rewrite_operit_context_for_forward(
        self,
        messages: list[dict],
    ) -> tuple[list[dict], str, str, dict[str, Any]]:
        debug = self._operit_context_rewrite_debug_base()
        if not self.operit_context_rewrite_enabled:
            return messages, "", "", debug
        debug["skip_reason"] = ""
        if not isinstance(messages, list) or not messages:
            debug["skip_reason"] = "invalid_messages"
            return messages, "", "", debug
        debug.update(self._operit_incoming_debug(messages))
        current_user_index = self._current_turn_user_index(messages)
        if self._messages_are_tool_continuation(messages, current_user_index):
            debug["skip_reason"] = "tool_protocol"
            return messages, "", "", debug
        if self._messages_contain_non_text_content(messages):
            debug["skip_reason"] = "non_text_content"
            return messages, "", "", debug
        if not any(self._message_contains_operit_context(message) for message in messages):
            debug["skip_reason"] = "no_operit_context"
            return messages, "", "", debug

        stable_parts: list[str] = []
        activity_parts: list[str] = []
        rewritten: list[dict] = []
        for index, message in enumerate(messages):
            if not isinstance(message, dict) or message.get("role") != "user":
                rewritten.append(deepcopy(message))
                continue
            content = message.get("content")
            if not isinstance(content, str):
                rewritten.append(deepcopy(message))
                continue
            cleaned, stable, activity, found = self._split_operit_context_from_user_text(content)
            if not found:
                rewritten.append(deepcopy(message))
                continue
            debug["cleaned_message_count"] += 1
            stable_parts.extend(stable)
            if current_user_index is not None and index >= current_user_index:
                activity_parts.extend(activity)
            if cleaned:
                updated = deepcopy(message)
                updated["content"] = cleaned
                rewritten.append(updated)
            else:
                debug["dropped_message_count"] += 1

        stable_context = self._format_operit_context_block(
            "Client-provided stable Operit context extracted from attachments. Treat it as private app context, not user speech.",
            stable_parts,
            max_chars=1800,
        )
        activity_context = self._format_operit_context_block(
            "Client-provided current Operit activity context extracted from attachments. Use only if it helps the current reply.",
            activity_parts,
            max_chars=1800,
        )
        if debug["cleaned_message_count"] <= 0:
            debug["skip_reason"] = "no_rewriteable_context"
            return messages, "", "", debug
        debug["applied"] = True
        debug["stable_chars"] = len(stable_context)
        debug["activity_chars"] = len(activity_context)
        debug["operit_stable_titles"] = self._operit_part_titles(stable_parts)
        debug["operit_activity_titles"] = self._operit_part_titles(activity_parts)
        return rewritten, stable_context, activity_context, debug

    def _operit_incoming_debug(self, messages: list[dict]) -> dict[str, Any]:
        roles: list[str] = []
        titles: list[str] = []
        system_titles: list[str] = []
        user_titles: list[str] = []
        system_outlines: list[dict[str, Any]] = []
        system_chars = 0
        system_count = 0
        for index, message in enumerate(messages or []):
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "")
            roles.append(role)
            text = self._coerce_message_text(message.get("content"))
            message_titles = self._operit_titles_from_text(text)
            if role == "system":
                system_count += 1
                system_chars += len(text)
                system_titles.extend(message_titles)
                system_outlines.append(self._system_debug_outline(index, text, message_titles))
            elif role == "user":
                user_titles.extend(message_titles)
            titles.extend(message_titles)
        return {
            "incoming_roles": roles[:80],
            "incoming_system_chars": system_chars,
            "incoming_system_count": system_count,
            "incoming_operit_titles": self._unique_strings(titles),
            "incoming_system_titles": self._unique_strings(system_titles),
            "incoming_user_titles": self._unique_strings(user_titles),
            "incoming_system_outlines": system_outlines[:5],
        }

    def _system_debug_outline(
        self,
        index: int,
        text: str,
        titles: list[str] | None = None,
    ) -> dict[str, Any]:
        raw = str(text or "")
        return {
            "index": index,
            "chars": len(raw),
            "sha256_12": hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12] if raw else "",
            "titles": self._unique_strings(titles or self._operit_titles_from_text(raw))[:30],
            "preview_lines": self._debug_preview_lines(raw, max_lines=12, max_chars=160),
        }

    @staticmethod
    def _debug_preview_lines(text: str, *, max_lines: int, max_chars: int) -> list[str]:
        lines: list[str] = []
        secret_re = re.compile(r"(?i)(api[_-]?key|secret|token|bearer|password|authorization|cookie)")
        for raw_line in str(text or "").splitlines():
            line = re.sub(r"\s+", " ", raw_line).strip()
            if not line:
                continue
            if secret_re.search(line):
                line = "[redacted potential secret line]"
            elif len(line) > max_chars:
                line = line[: max(0, max_chars - 3)].rstrip() + "..."
            lines.append(line)
            if len(lines) >= max_lines:
                break
        return lines

    @staticmethod
    def _unique_strings(values: list[str]) -> list[str]:
        unique: list[str] = []
        seen: set[str] = set()
        for value in values:
            cleaned = str(value or "").strip()
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            unique.append(cleaned)
        return unique

    def _operit_part_titles(self, parts: list[str]) -> list[str]:
        titles: list[str] = []
        for part in parts or []:
            part_text = str(part or "").strip()
            titles.extend(self._operit_titles_from_text(part_text))
        return self._unique_strings(titles)

    def _messages_are_tool_continuation(
        self,
        messages: list[dict],
        current_user_index: int | None,
    ) -> bool:
        if current_user_index is not None:
            return False
        for message in reversed(messages or []):
            if not isinstance(message, dict):
                continue
            if message.get("role") == "system":
                continue
            return self._message_has_tool_protocol(message)
        return False

    @staticmethod
    def _message_has_tool_protocol(message: dict[str, Any]) -> bool:
        if message.get("role") == "tool" or message.get("tool_call_id"):
            return True
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            return True
        content = message.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") in {"tool_result", "tool_use"}:
                    return True
        return False

    def _messages_contain_non_text_content(self, messages: list[dict]) -> bool:
        for message in messages or []:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, dict):
                    return True
                item_type = item.get("type")
                if item_type not in {"text", "input_text"}:
                    return True
        return False

    def _message_contains_operit_context(self, message: dict[str, Any]) -> bool:
        if not isinstance(message, dict):
            return False
        content = message.get("content")
        if isinstance(content, str):
            return self._text_contains_operit_context(content)
        if isinstance(content, list):
            return any(
                isinstance(item, dict)
                and self._text_contains_operit_context(str(item.get("text") or item.get("input_text") or ""))
                for item in content
            )
        return False

    @staticmethod
    def _text_contains_operit_context(text: str) -> bool:
        lowered = str(text or "").lower()
        return (
            "message_insert_extra_bundle" in lowered
            or "<workspace_attachment" in lowered
            or ('filename="time:' in lowered and "<attachment" in lowered)
        )

    def _operit_titles_from_text(self, text: str) -> list[str]:
        raw = str(text or "")
        titles = [
            match.group(1).strip()
            for match in re.finditer(r"【([^】\n]{1,80})】", raw)
            if match.group(1).strip()
        ]
        if "<workspace_attachment" in raw.lower():
            titles.append("工作区")
        if self._text_contains_operit_activity_marker(raw):
            titles.append("照顾备忘")
        return self._unique_strings(titles)

    @staticmethod
    def _text_contains_operit_activity_marker(text: str) -> bool:
        raw = str(text or "")
        return bool(
            re.search(r"(?m)^\s*照顾备忘[：:].*只在合适时轻轻带一句", raw)
            or re.search(r"(?m)^\s*-\s*\[reminder_id:[^\]\n]+\]", raw)
            or re.search(r"(?m)^\s*=+\s*照顾备忘\s*=+\s*$", raw)
        )

    def _split_operit_context_from_user_text(
        self,
        text: str,
    ) -> tuple[str, list[str], list[str], bool]:
        raw = str(text or "")
        found = self._text_contains_operit_context(raw) or self._has_external_context_title(raw)
        if not found:
            return raw, [], [], False

        stable_parts: list[str] = []
        activity_parts: list[str] = []
        ordinary_attachments: list[tuple[str, str]] = []

        def collect_from_attachment(match: re.Match) -> str:
            block = match.group(0)
            if not self._text_contains_operit_context(block.split(">", 1)[0]):
                marker = f"\x00serein_ordinary_attachment_{len(ordinary_attachments)}\x00"
                ordinary_attachments.append((marker, block))
                return marker
            stable, activity = self._operit_context_sections_from_text(
                self._inner_text_from_tag_block(block, "attachment"),
            )
            stable_parts.extend(stable)
            activity_parts.extend(activity)
            return ""

        def collect_from_workspace(match: re.Match) -> str:
            text_value = self._inner_text_from_tag_block(match.group(0), "workspace_attachment")
            if text_value.strip():
                activity_parts.append(f"【工作区】\n{text_value.strip()}")
            return ""

        without_workspace = WORKSPACE_ATTACHMENT_RE.sub(collect_from_workspace, raw)
        without_attachments = EXTERNAL_CONTEXT_ATTACHMENT_RE.sub(collect_from_attachment, without_workspace)
        without_attachments = SELF_CLOSING_ATTACHMENT_RE.sub(
            lambda match: "" if self._text_contains_operit_context(match.group(0)) else match.group(0),
            without_attachments,
        )
        section_text = without_attachments
        for marker, _ in ordinary_attachments:
            section_text = section_text.replace(marker, "")
        stable, activity = self._operit_context_sections_from_text(section_text)
        stable_parts.extend(stable)
        activity_parts.extend(activity)
        cleaned = self._strip_external_context_blocks(
            self._strip_leading_auto_context_markers(without_attachments),
            tuple(marker for marker, _ in ordinary_attachments),
        )
        for marker, block in ordinary_attachments:
            cleaned = cleaned.replace(marker, block)
        return cleaned, stable_parts, activity_parts, True

    @staticmethod
    def _inner_text_from_tag_block(block: str, tag_name: str) -> str:
        text = re.sub(
            rf"^\s*<{tag_name}\b[^>]*>",
            "",
            str(block or ""),
            flags=re.IGNORECASE,
        )
        text = re.sub(rf"</{tag_name}>\s*$", "", text, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", "", text)
        text = re.sub(r"[ \t]{2,}", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    @staticmethod
    def _has_external_context_title(text: str) -> bool:
        for line in str(text or "").splitlines():
            stripped = line.strip()
            if not stripped.startswith("【") or "】" not in stripped:
                continue
            title = stripped[1 : stripped.index("】")].strip()
            if title in EXTERNAL_CONTEXT_BLOCK_TITLES or title in OPERIT_STABLE_CONTEXT_TITLES:
                return True
        return False

    def _operit_context_sections_from_text(self, text: str) -> tuple[list[str], list[str]]:
        stable_parts: list[str] = []
        activity_parts: list[str] = []
        sections: list[tuple[str, list[str]]] = []
        current_title = ""
        current_lines: list[str] = []

        def flush() -> None:
            nonlocal current_title, current_lines
            body = "\n".join(line for line in current_lines).strip()
            if current_title or body:
                sections.append((current_title, current_lines[:]))
            current_title = ""
            current_lines = []

        for line in str(text or "").splitlines():
            stripped = line.strip()
            match = re.match(r"^【([^】]+)】\s*(.*)$", stripped)
            if match:
                flush()
                current_title = match.group(1).strip()
                rest = match.group(2).strip()
                current_lines = [rest] if rest else []
                continue
            current_lines.append(line)
        flush()

        for title, lines in sections:
            body = "\n".join(line for line in lines).strip()
            if not title and not body:
                continue
            if title:
                part = f"【{title}】" + (f"\n{body}" if body else "")
            else:
                part = body
            if not part.strip():
                continue
            if self._operit_section_is_stable(title, body):
                stable_parts.append(part)
            elif (
                title in EXTERNAL_CONTEXT_BLOCK_TITLES
                or title
                or self._text_contains_operit_context(body)
                or self._text_contains_operit_activity_marker(body)
            ):
                activity_parts.append(part)
        return stable_parts, activity_parts

    @staticmethod
    def _operit_section_is_stable(title: str, body: str) -> bool:
        title_text = str(title or "").strip()
        if title_text in EXTERNAL_CONTEXT_BLOCK_TITLES:
            return False
        if title_text in OPERIT_STABLE_CONTEXT_TITLES:
            return True
        haystack = f"{title_text}\n{body}".lower()
        return any(keyword.lower() in haystack for keyword in OPERIT_STABLE_CONTEXT_KEYWORDS)

    def _format_operit_context_block(
        self,
        intro: str,
        parts: list[str],
        *,
        max_chars: int,
    ) -> str:
        unique_parts: list[str] = []
        seen: set[str] = set()
        for part in parts:
            cleaned = str(part or "").strip()
            if not cleaned:
                continue
            key = re.sub(r"\s+", " ", cleaned)
            if key in seen:
                continue
            seen.add(key)
            unique_parts.append(cleaned)
        if not unique_parts:
            return ""
        return self._trim_text("\n\n".join([intro, *unique_parts]), max_chars)

    @staticmethod
    def _tool_result_refs(message: Any) -> list[tuple[dict[str, Any], str]]:
        """Return mutable references to result IDs on the prepared request only."""
        if not isinstance(message, dict):
            return []
        if message.get("role") == "tool":
            key = "tool_call_id" if message.get("tool_call_id") else "tool_use_id"
            return [(message, key)]
        if message.get("role") == "user" and isinstance(message.get("content"), list):
            return [(block, "tool_use_id") for block in message["content"]
                    if isinstance(block, dict) and block.get("type") == "tool_result"]
        return []

    def _remap_native_tool_results(
        self, messages: list[Any], message: dict[str, Any],
        client_ids: tuple[str, ...], provider_ids: tuple[str, ...],
    ) -> bool:
        """Translate an unambiguous, complete result batch to original IDs.

        Keep provider-native assistant blocks (including signed thinking) intact.
        Do not lend an original ID to another assistant call in the history, or
        guess which result belongs to a missing/duplicated/reordered call.
        """
        if (not all(client_ids) or not all(provider_ids)
                or len(set(client_ids)) != len(client_ids)
                or len(set(provider_ids)) != len(provider_ids)):
            return False
        # Rewritten IDs cannot distinguish two calls with the same name
        # and arguments in a parallel batch. Exact IDs still work.
        semantic_calls = [value.split(":", 2)[-1] for value in self._tool_call_signature(message)]
        if len(set(semantic_calls)) != len(semantic_calls):
            return False
        other_ids = {
            call_id for other in messages
            if isinstance(other, dict) and other is not message
            for call_id in self._reasoning_tool_call_ids(other)
        }
        if other_ids.intersection(client_ids) or other_ids.intersection(provider_ids):
            return False
        refs = []
        start = next(i for i, item in enumerate(messages) if item is message)
        for following in messages[start + 1:]:
            if isinstance(following, dict) and following.get("role") == "system":
                continue
            result_refs = self._tool_result_refs(following)
            if not result_refs:
                break
            refs.extend(result_refs)
        result_ids = [ref.get(key) for ref, key in refs]
        if (len(result_ids) != len(client_ids)
                or any(not isinstance(value, str) for value in result_ids)
                or set(result_ids) != set(client_ids)):
            return False
        mapping = dict(zip(client_ids, provider_ids))
        for call, provider_id in zip(message["tool_calls"], provider_ids):
            call["id"] = provider_id
        for ref, key in refs:
            ref[key] = mapping[ref[key]]
        return True

    def _drop_reasoning_session(self, session_id: str) -> None:
        self.pending_tool_reasoning.pop(session_id, None)
        self._reasoning_cache_exact_only.discard(session_id)

    def _prune_reasoning_cache(self, now: float) -> None:
        """Bound abandoned sessions and large native responses by age/count/bytes."""
        session_sizes = {}
        for session_id, cache in list(self.pending_tool_reasoning.items()):
            entries = [(signature, entry) for signature, group in cache.items() for entry in group]
            # Stable ordering for multiple responses completed at the same instant.
            entries.sort(key=lambda item: item[1]["_cached_at"])
            live = [(signature, entry) for signature, entry in entries
                    if now - entry["_cached_at"] < self.reasoning_cache_ttl_seconds
                    and entry["_cache_bytes"] <= self.reasoning_cache_max_session_bytes
                    and entry["_cache_bytes"] <= self.reasoning_cache_max_bytes]
            size = sum(entry["_cache_bytes"] for _, entry in live)
            cut = 0
            while cut < len(live) and (
                len(live) - cut > self.reasoning_cache_max_entries_per_session
                or size > self.reasoning_cache_max_session_bytes
            ):
                size -= live[cut][1]["_cache_bytes"]
                cut += 1
            live = live[cut:]
            if len(live) != len(entries):
                # If an evicted entry had the same signature AND exact IDs,
                # its surviving twin is ambiguous as well. Drop that twin,
                # rather than turning a previously ambiguous ID into a hit.
                live_objects = {id(entry) for _, entry in live}
                evicted_keys = {
                    (signature, self._reasoning_tool_call_ids(entry))
                    for signature, entry in entries if id(entry) not in live_objects
                }
                live = [(signature, entry) for signature, entry in live
                        if (signature, self._reasoning_tool_call_ids(entry)) not in evicted_keys]
                size = sum(entry["_cache_bytes"] for _, entry in live)
            if not live:
                self._drop_reasoning_session(session_id)
                continue
            if len(live) != len(entries):
                # An evicted duplicate may have shared a signature. Never treat
                # the surviving entry as a uniquely identified rewritten call.
                self._reasoning_cache_exact_only.add(session_id)
                kept = {}
                for signature, entry in live:
                    kept.setdefault(signature, []).append(entry)
                self.pending_tool_reasoning[session_id] = kept
            session_sizes[session_id] = size
        total = sum(session_sizes.values())
        # dict insertion order is refreshed on successful use/store (LRU).
        for session_id in list(self.pending_tool_reasoning):
            if (len(self.pending_tool_reasoning) <= self.reasoning_cache_max_sessions
                    and total <= self.reasoning_cache_max_bytes):
                break
            total -= session_sizes[session_id]
            self._drop_reasoning_session(session_id)

    def _restore_cached_reasoning_content(self, session_id: str, messages: Any) -> None:
        self._prune_reasoning_cache(time.monotonic())
        if not isinstance(messages, list) or not any(
            self._tool_result_refs(message) for message in messages
        ):
            return

        cache = self.pending_tool_reasoning.get(session_id)
        if not cache:
            return

        # A function/argument signature is not a call identity: a tool may be
        # called repeatedly with the same arguments during one continuation.
        incoming = []
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            signature = self._tool_call_signature(message)
            call_ids = self._reasoning_tool_call_ids(message)
            if signature and len(signature) == len(call_ids):
                incoming.append((message, signature, call_ids))
        known_ids = {
            call_id
            for entries in cache.values()
            for entry in entries
            for call_id in self._reasoning_tool_call_ids(entry)
            if call_id
        }

        restored = 0
        for message, signature, call_ids in incoming:
            candidates = cache.get(signature, [])
            exact = [entry for entry in candidates
                     if all(call_ids) and self._reasoning_tool_call_ids(entry) == call_ids]
            if exact:
                # Reused IDs or duplicated incoming messages are ambiguous too.
                if len(exact) != 1 or sum(
                    other_ids == call_ids for _, _, other_ids in incoming
                ) != 1:
                    continue
                cached_message = exact[0]
            else:
                # Some clients rewrite/drop IDs. Retain that compatibility only
                # when the semantic signature is unique on BOTH sides.
                if session_id in self._reasoning_cache_exact_only or len(candidates) != 1 or sum(
                    other_signature == signature for _, other_signature, _ in incoming
                ) != 1:
                    continue
                cached_message = candidates[0]
                cached_ids = self._reasoning_tool_call_ids(cached_message)
                if any(call_id in known_ids and call_id != cached_id
                       for call_id, cached_id in zip(call_ids, cached_ids)):
                    continue
            # An edited assistant turn is not an exact replay; do not
            # reinsert stale content or reasoning (on any provider).
            if self._coerce_message_text(message.get("content")) != cached_message["content_text"]:
                continue
            native = cached_message.get("_serein_anthropic_content")
            if native:
                if (message.get("reasoning_details")
                        and message["reasoning_details"] != cached_message["reasoning_details"]):
                    continue
                provider_ids = self._reasoning_tool_call_ids(cached_message)
                if call_ids != provider_ids and not self._remap_native_tool_results(
                        messages, message, call_ids, provider_ids):
                    continue
            restored_fields = []
            if not message.get("reasoning_content") and cached_message.get("reasoning_content"):
                message["reasoning_content"] = cached_message["reasoning_content"]
                restored_fields.append("reasoning_content")
            if not message.get("reasoning_details") and cached_message.get("reasoning_details"):
                message["reasoning_details"] = deepcopy(cached_message["reasoning_details"])
                reasoning_text = self._reasoning_text_from_details(message["reasoning_details"])
                if reasoning_text and not message.get("reasoning"):
                    message["reasoning"] = reasoning_text
                restored_fields.append("reasoning_details")
            if (not message.get("_serein_anthropic_content")
                    and cached_message.get("_serein_anthropic_content")):
                message["_serein_anthropic_content"] = deepcopy(
                    cached_message["_serein_anthropic_content"]
                )
                restored_fields.append("provider_content")
            if restored_fields:
                restored += 1

        if restored:
            self.pending_tool_reasoning[session_id] = self.pending_tool_reasoning.pop(session_id)
            logger.info(
                "Gateway restored reasoning context for %s assistant tool-call message(s) | session=%s",
                restored,
                session_id,
            )

    def _update_reasoning_cache(self, session_id: str, assistant_message: dict[str, Any]) -> None:
        now = time.monotonic()
        self._prune_reasoning_cache(now)
        signature = self._tool_call_signature(assistant_message)
        reasoning_content = assistant_message.get("reasoning_content")
        reasoning_details = assistant_message.get("reasoning_details")
        if not isinstance(reasoning_details, list):
            reasoning_details = []
        if signature and len(signature) == len(self._reasoning_tool_call_ids(assistant_message)):
            # Keep calls with no reasoning as ambiguity evidence too; otherwise
            # a later replay could borrow another call's reasoning via fallback.
            entry = {
                "content_text": self._coerce_message_text(assistant_message.get("content")),
                "reasoning_content": reasoning_content,
                "reasoning_details": deepcopy(reasoning_details),
                "tool_calls": deepcopy(assistant_message.get("tool_calls", [])),
                "_serein_anthropic_content": deepcopy(
                    assistant_message.get("_serein_anthropic_content", [])
                ),
            }
            # Bound the serialized payload before retaining it. Count native
            # blocks and their OpenAI projections, not merely response count.
            entry["_cache_bytes"] = len(json.dumps([signature, entry], ensure_ascii=False, default=str).encode("utf-8"))
            entry["_cached_at"] = now
            cache = self.pending_tool_reasoning.pop(session_id, {})
            cache.setdefault(signature, []).append(entry)
            self.pending_tool_reasoning[session_id] = cache
            self._prune_reasoning_cache(now)
            if reasoning_content or reasoning_details:
                logger.info(
                    "Gateway cached reasoning context for tool continuation | session=%s tool_calls=%s",
                    session_id,
                    len(signature),
                )
            return

        if not signature:
            self._drop_reasoning_session(session_id)

    @staticmethod
    def _reasoning_tool_call_ids(assistant_message: dict[str, Any]) -> tuple[str, ...]:
        calls = assistant_message.get("tool_calls")
        if not isinstance(calls, list) or not calls or any(not isinstance(call, dict) for call in calls):
            return ()
        return tuple(call.get("id") if isinstance(call.get("id"), str) else "" for call in calls)

    def _tool_call_signature(self, assistant_message: Any) -> tuple[str, ...]:
        if not isinstance(assistant_message, dict):
            return ()
        tool_calls = assistant_message.get("tool_calls")
        if not isinstance(tool_calls, list) or not tool_calls:
            return ()

        signature = []
        for index, tool_call in enumerate(tool_calls):
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function", {})
            if isinstance(function, dict) and function.get("name"):
                signature.append(
                    f"idx:{index}:{function.get('name', '')}:{self._normalize_tool_arguments(function.get('arguments', ''))}"
                )
                continue
            tool_id = tool_call.get("id")
            if tool_id:
                signature.append(f"id:{tool_id}")
        return tuple(signature)

    def _normalize_tool_arguments(self, arguments: Any) -> str:
        if isinstance(arguments, (dict, list)):
            return json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if isinstance(arguments, str):
            raw = arguments.strip()
            if not raw:
                return ""
            try:
                parsed = json.loads(raw)
            except ValueError:
                return " ".join(raw.split())
            return json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return str(arguments)

    def _trim_text(self, text: str, budget_tokens: int) -> str:
        if budget_tokens <= 0:
            return ""
        if count_tokens_approx(text) <= budget_tokens:
            return text
        trimmed = text
        while trimmed and count_tokens_approx(trimmed) > budget_tokens:
            cut = max(1, int(len(trimmed) * 0.85))
            trimmed = trimmed[:cut].rstrip()
        return trimmed

    @staticmethod
    def _usage_int(value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def _openai_message_to_anthropic_content(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        native_content = message.get("_serein_anthropic_content")
        if isinstance(native_content, list) and all(isinstance(block, dict) for block in native_content):
            return deepcopy(native_content)

        content_blocks: list[dict[str, Any]] = []
        content_blocks.extend(self._reasoning_details_to_anthropic_blocks(message.get("reasoning_details")))
        text = self._coerce_message_text(message.get("content"))
        if text:
            content_blocks.append({"type": "text", "text": text})

        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    continue
                function = tool_call.get("function")
                if not isinstance(function, dict):
                    continue
                name = str(function.get("name") or "")
                if not name:
                    continue
                content_blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(tool_call.get("id") or f"call_{len(content_blocks)}"),
                        "name": name,
                        "input": self._parse_tool_arguments(function.get("arguments")),
                    }
                )
        return content_blocks

    @staticmethod
    def _anthropic_thinking_block_to_reasoning_detail(
        block: dict[str, Any],
        *,
        index: int,
    ) -> dict[str, Any] | None:
        block_type = str(block.get("type") or "").strip()
        common = {
            "id": block.get("id"),
            "format": "anthropic-claude-v1",
            "index": index,
        }
        if block_type == "thinking":
            return {
                "type": "reasoning.text",
                "text": str(block.get("thinking") or ""),
                "signature": block.get("signature"),
                **common,
            }
        if block_type == "redacted_thinking":
            return {
                "type": "reasoning.encrypted",
                "data": str(block.get("data") or ""),
                **common,
            }
        return None

    @staticmethod
    def _reasoning_details_to_anthropic_blocks(details: Any) -> list[dict[str, Any]]:
        if not isinstance(details, list):
            return []

        blocks: list[dict[str, Any]] = []
        for detail in details:
            if not isinstance(detail, dict):
                continue
            detail_type = str(detail.get("type") or "").strip()
            detail_format = str(detail.get("format") or "").strip()
            if detail_format and detail_format != "anthropic-claude-v1":
                continue
            if detail_type == "reasoning.text":
                signature = detail.get("signature")
                if not isinstance(signature, str) or not signature:
                    continue
                blocks.append(
                    {
                        "type": "thinking",
                        "thinking": str(detail.get("text") or ""),
                        "signature": signature,
                    }
                )
                continue
            if detail_type == "reasoning.encrypted":
                data = detail.get("data")
                if isinstance(data, str) and data:
                    blocks.append({"type": "redacted_thinking", "data": data})
        return blocks

    def _parse_tool_arguments(self, raw_arguments: Any) -> Any:
        if isinstance(raw_arguments, dict):
            return raw_arguments
        if raw_arguments in (None, ""):
            return {}
        if not isinstance(raw_arguments, str):
            return {}
        try:
            parsed = json.loads(raw_arguments)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _anthropic_context_layout(
        self, messages: list[Any], upstream: dict[str, Any]
    ) -> list[Any]:
        """Project dynamic context only on the upstream request copy.

        Orbis marks request-only host data with a wire name. Keep it local to
        the adjacent user/tool-result turn when safe; unmatched data falls
        back to the legacy system path instead of being silently discarded.
        Unmarked late system instructions are moved only in the opt-in late
        mode, and only when an adjacent real user message can carry them.
        Leading system instructions and unmatched system messages retain their
        original handling. Do not insert anything between tool calls/results.
        """
        mode = upstream.get("anthropic_system_layout", "legacy")
        if mode not in {"host-data", "late-system"}:
            return messages
        result: list[Any] = []
        seen_dialogue = False
        index = 0
        while index < len(messages):
            message = messages[index]
            if not isinstance(message, dict) or message.get("role") != "system":
                result.append(message)
                if isinstance(message, dict) and message.get("role") in {"user", "assistant", "tool"}:
                    seen_dialogue = True
                index += 1
                continue
            end = index
            while end < len(messages) and isinstance(messages[end], dict) and messages[end].get("role") == "system":
                end += 1
            carrier = messages[end] if end < len(messages) else None
            if isinstance(carrier, dict) and carrier.get("role") == "tool":
                # Normalize just this carrier on the upstream copy so host data
                # can follow the tool results without altering their content.
                result_id = carrier.get("tool_call_id") or carrier.get("tool_use_id")
                if result_id:
                    carrier = {"role": "user", "content": [{
                        "type": "tool_result", "tool_use_id": str(result_id),
                        "content": self._coerce_message_text(carrier.get("content")),
                    }]}
            if not isinstance(carrier, dict) or carrier.get("role") != "user":
                # No safe adjacent carrier: preserve the source system messages
                # (legacy fallback) rather than lose data or attach to the wrong turn.
                result.extend(messages[index:end])
                index = end
                continue
            # A user content array can itself be a tool-result carrier.
            content = carrier.get("content")
            if not isinstance(content, (str, list)):
                result.extend(messages[index:end])
                index = end
                continue
            tool_blocks = (
                [block for block in content if isinstance(block, dict)
                 and block.get("type") in {"tool_result", "tool_use"}]
                if isinstance(content, list) else []
            )
            if tool_blocks:
                host_parts = []
                has_tool_result = any(block.get("type") == "tool_result" for block in tool_blocks)
                for system in messages[index:end]:
                    if system.get("name") != "orbis_host_data_v1":
                        result.append(system)
                        continue
                    text = self._coerce_message_text(system.get("content")).strip()
                    if text and has_tool_result:
                        host_parts.append(
                            "<serein_client_host_data>\n" + text + "\n</serein_client_host_data>"
                        )
                    elif not has_tool_result:
                        result.append(system)
                updated = deepcopy(carrier)
                if host_parts:
                    updated["content"] = [
                        *deepcopy(content),
                        {"type": "text", "text": "\n\n".join(host_parts)},
                    ]
                result.append(updated)
                seen_dialogue = True
                index = end + 1
                continue
            moved: list[str] = []
            for system in messages[index:end]:
                text = self._coerce_message_text(system.get("content")).strip()
                host_data = system.get("name") == "orbis_host_data_v1"
                if text and (host_data or (mode == "late-system" and seen_dialogue)):
                    # Keep the source and diminished instruction authority explicit.
                    tag = "serein_client_host_data" if host_data else "serein_late_system_context"
                    moved.append(f"<{tag}>\n{text}\n</{tag}>")
                elif not host_data:
                    result.append(system)
            if moved:
                updated = deepcopy(carrier)
                prefix = "\n\n".join(moved) + "\n\n"
                updated["content"] = prefix + content if isinstance(content, str) else [
                    {"type": "text", "text": prefix}, *deepcopy(content)
                ]
                result.append(updated)
            else:
                result.append(carrier)
            seen_dialogue = True
            index = end + 1
        return result

    def _anthropic_payload_for_upstream(
        self,
        payload: dict[str, Any],
        route: dict[str, Any],
    ) -> dict[str, Any]:
        upstream = route["upstream"]
        upstream_payload: dict[str, Any] = {
            "model": route["upstream_model"],
            "messages": [],
            "max_tokens": self._anthropic_max_tokens(payload),
        }

        system_parts: list[str] = []
        messages = self._anthropic_context_layout(payload.get("messages", []), upstream)
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "").strip()
            if role == "system":
                system_text = self._coerce_message_text(message.get("content")).strip()
                if system_text:
                    system_parts.append(system_text)
                continue
            if role == "tool":
                tool_use_id = str(message.get("tool_call_id") or message.get("tool_use_id") or "").strip()
                if tool_use_id:
                    upstream_payload["messages"].append(
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": tool_use_id,
                                    "content": self._coerce_message_text(message.get("content")),
                                }
                            ],
                        }
                    )
                continue
            if role not in {"user", "assistant"}:
                continue
            content = (
                self._openai_message_to_anthropic_content(message)
                if role == "assistant"
                else self._openai_content_to_anthropic_blocks(message.get("content"))
            )
            upstream_payload["messages"].append({"role": role, "content": content or ""})

        # Anthropic combines consecutive user turns. Coalesce result batches
        # explicitly so all tool_result blocks precede host text, even when
        # clients send one result per message or mix wire formats.
        merged_messages = []
        for message in upstream_payload["messages"]:
            content = message["content"]
            if (message["role"] == "user" and isinstance(content, list)
                    and any(block.get("type") == "tool_result" for block in content)
                    and merged_messages and merged_messages[-1]["role"] == "user"
                    and isinstance(merged_messages[-1]["content"], list)
                    and any(block.get("type") == "tool_result" for block in merged_messages[-1]["content"])):
                blocks = merged_messages[-1]["content"] + content
                merged_messages[-1]["content"] = (
                    [block for block in blocks if block.get("type") == "tool_result"]
                    + [block for block in blocks if block.get("type") != "tool_result"]
                )
            else:
                if message["role"] == "user" and isinstance(content, list) and any(
                        block.get("type") == "tool_result" for block in content):
                    message["content"] = (
                        [block for block in content if block.get("type") == "tool_result"]
                        + [block for block in content if block.get("type") != "tool_result"]
                    )
                merged_messages.append(message)
        upstream_payload["messages"] = merged_messages

        if system_parts:
            upstream_payload["system"] = "\n\n".join(system_parts)

        for field in ("temperature", "top_p", "stream"):
            if field in payload:
                upstream_payload[field] = payload[field]
        thinking = payload.get("_serein_anthropic_thinking")
        if isinstance(thinking, dict):
            upstream_payload["thinking"] = deepcopy(thinking)
        if "stop" in payload:
            upstream_payload["stop_sequences"] = payload["stop"]

        tools = self._openai_tools_to_anthropic(payload.get("tools"))
        if tools:
            upstream_payload["tools"] = tools
        tool_choice = self._openai_tool_choice_to_anthropic(payload.get("tool_choice"))
        if tool_choice is not None:
            upstream_payload["tool_choice"] = tool_choice

        self._apply_anthropic_prompt_cache(upstream_payload, upstream)
        return upstream_payload

    def _anthropic_max_tokens(self, payload: dict[str, Any]) -> int:
        try:
            return max(1, int(payload.get("max_tokens") or payload.get("max_completion_tokens") or self.gateway_cfg.get("anthropic_max_tokens") or 1024))
        except (TypeError, ValueError):
            return 1024

    def _has_anthropic_cache_marker(self, blocks: Any) -> bool:
        if not isinstance(blocks, list):
            return False
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if "cache_control" in block:
                return True
            if block.get("type") == "tool_result" and self._has_anthropic_cache_marker(block.get("content")):
                return True
        return False

    def _apply_anthropic_prompt_cache(
        self,
        payload: dict[str, Any],
        upstream: dict[str, Any],
    ) -> None:
        strategy = str(upstream.get("prompt_cache") or "").strip().lower()
        if strategy not in {"anthropic", "anthropic_explicit", "anthropic-explicit", "anthropic_block", "anthropic-block"}:
            return
        cache_control = self._anthropic_cache_control(upstream)
        if strategy == "anthropic":
            # Native clients may already use all four slots. Prefer their block markers.
            if (self._has_anthropic_cache_marker(payload.get("system"))
                    or self._has_anthropic_cache_marker(payload.get("tools"))
                    or any(self._has_anthropic_cache_marker(m.get("content"))
                           for m in payload.get("messages", []) if isinstance(m, dict))):
                payload.pop("cache_control", None)
                return
            if payload.get("cache_control"):
                return
            payload["cache_control"] = cache_control
            return

        self._apply_explicit_anthropic_cache_control(
            payload,
            cache_control,
            model=str(payload.get("model") or ""),
        )

    def _anthropic_cache_control(self, upstream: dict[str, Any]) -> dict[str, str]:
        cache_control: dict[str, str] = {"type": "ephemeral"}
        retention = str(
            upstream.get("prompt_cache_ttl")
            or upstream.get("prompt_cache_retention")
            or ""
        ).strip()
        if retention == "1h":
            cache_control["ttl"] = "1h"
        return cache_control

    def _openai_content_to_anthropic_blocks(self, content: Any) -> str | list[dict[str, Any]]:
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return str(content)

        blocks: list[dict[str, Any]] = []
        for item in content:
            if isinstance(item, str):
                blocks.append({"type": "text", "text": item})
                continue
            if not isinstance(item, dict):
                continue
            block_type = item.get("type")
            if block_type == "text":
                blocks.append({"type": "text", "text": str(item.get("text") or "")})
                continue
            if block_type == "image_url":
                image_url = item.get("image_url")
                url = str(image_url.get("url") if isinstance(image_url, dict) else image_url or "").strip()
                if not url:
                    continue
                blocks.append(self._openai_image_url_to_anthropic_block(url))
                continue
            if block_type == "tool_result" and item.get("tool_use_id"):
                blocks.append(deepcopy(item))
                continue
        return blocks

    def _openai_image_url_to_anthropic_block(self, url: str) -> dict[str, Any]:
        if url.startswith("data:") and ";base64," in url:
            header, data = url.split(";base64,", 1)
            media_type = header.replace("data:", "", 1) or "image/png"
            return {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": data,
                },
            }
        return {"type": "image", "source": {"type": "url", "url": url}}

    def _openai_tools_to_anthropic(self, tools: Any) -> list[dict[str, Any]]:
        if not isinstance(tools, list):
            return []
        converted: list[dict[str, Any]] = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            function = tool.get("function") if tool.get("type") == "function" else tool
            if not isinstance(function, dict):
                continue
            name = str(function.get("name") or "").strip()
            if not name:
                continue
            converted_tool = {
                "name": name,
                "input_schema": function.get("parameters") or function.get("input_schema") or {"type": "object"},
            }
            description = str(function.get("description") or "").strip()
            if description:
                converted_tool["description"] = description
            converted.append(converted_tool)
        return converted

    def _openai_tool_choice_to_anthropic(self, tool_choice: Any) -> Any:
        if tool_choice is None:
            return None
        if isinstance(tool_choice, str):
            return {"auto": {"type": "auto"}, "required": {"type": "any"}, "none": {"type": "none"}}.get(
                tool_choice,
                None,
            )
        if not isinstance(tool_choice, dict):
            return None
        if tool_choice.get("type") == "function":
            function = tool_choice.get("function")
            name = str(function.get("name") if isinstance(function, dict) else "").strip()
            if name:
                return {"type": "tool", "name": name}
        return None

    def _anthropic_response_body_to_openai_message(self, body: Any) -> dict[str, Any] | None:
        if not isinstance(body, dict):
            return None
        content = body.get("content")
        if not isinstance(content, list):
            return None
        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        reasoning_details: list[dict[str, Any]] = []
        for index, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                text = str(block.get("text") or "")
                if text:
                    text_parts.append(text)
                continue
            if block_type in {"thinking", "redacted_thinking"}:
                detail = self._anthropic_thinking_block_to_reasoning_detail(
                    block,
                    index=len(reasoning_details),
                )
                if detail:
                    reasoning_details.append(detail)
                continue
            if block_type == "tool_use":
                name = str(block.get("name") or "")
                if not name:
                    continue
                tool_calls.append(
                    {
                        "id": str(block.get("id") or f"call_{index}"),
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(
                                block.get("input") if isinstance(block.get("input"), dict) else {},
                                ensure_ascii=False,
                            ),
                        },
                    }
                )

        if not text_parts and not tool_calls and not reasoning_details:
            return None
        message: dict[str, Any] = {"role": "assistant", "content": "\n".join(text_parts) if text_parts else None}
        message["_serein_anthropic_content"] = deepcopy(content)
        if reasoning_details:
            message["reasoning_details"] = reasoning_details
            reasoning_text = self._reasoning_text_from_details(reasoning_details)
            if reasoning_text:
                message["reasoning"] = reasoning_text
                message["reasoning_content"] = reasoning_text
        if tool_calls:
            message["tool_calls"] = tool_calls
        return message

    def _merge_stream_message_delta(self, stream_state: dict[str, Any], delta: dict[str, Any]) -> None:
        message = stream_state["message"]
        if delta.get("role"):
            message["role"] = delta["role"]
        if isinstance(delta.get("content"), str):
            message["content"] += delta["content"]
        if isinstance(delta.get("reasoning_content"), str):
            message["reasoning_content"] += delta["reasoning_content"]
        elif isinstance(delta.get("reasoning"), str):
            message["reasoning_content"] += delta["reasoning"]
        reasoning_details = delta.get("reasoning_details")
        if isinstance(reasoning_details, list):
            for detail in reasoning_details:
                if isinstance(detail, dict):
                    self._merge_reasoning_detail_delta(stream_state, detail)

        tool_calls = delta.get("tool_calls")
        if not isinstance(tool_calls, list):
            return
        for tool_call in tool_calls:
            if not isinstance(tool_call, dict):
                continue
            index = int(tool_call.get("index", 0))
            target = stream_state["tool_calls_by_index"].setdefault(
                index,
                {"type": "function", "function": {"name": "", "arguments": ""}},
            )
            if tool_call.get("id"):
                target["id"] = tool_call["id"]
            if tool_call.get("type"):
                target["type"] = tool_call["type"]
            function = tool_call.get("function")
            if isinstance(function, dict):
                target_function = target.setdefault("function", {"name": "", "arguments": ""})
                if isinstance(function.get("name"), str):
                    target_function["name"] += function["name"]
                if isinstance(function.get("arguments"), str):
                    target_function["arguments"] += function["arguments"]

    def _build_stream_assistant_message(self, stream_state: dict[str, Any]) -> dict[str, Any] | None:
        message = deepcopy(stream_state.get("message", {}))
        tool_calls_by_index = stream_state.get("tool_calls_by_index", {})
        tool_calls = [
            deepcopy(tool_calls_by_index[index])
            for index in sorted(tool_calls_by_index)
            if isinstance(tool_calls_by_index[index], dict)
        ]
        reasoning_details_by_index = stream_state.get("reasoning_details_by_index", {})
        reasoning_details = [
            deepcopy(reasoning_details_by_index[index])
            for index in sorted(reasoning_details_by_index)
            if isinstance(reasoning_details_by_index[index], dict)
        ]

        content = message.get("content", "")
        reasoning_content = message.get("reasoning_content", "")
        if not (tool_calls or content or reasoning_content or reasoning_details):
            return None

        assistant_message: dict[str, Any] = {"role": message.get("role", "assistant")}
        assistant_message["content"] = content if content else None
        if reasoning_content:
            assistant_message["reasoning_content"] = reasoning_content
        if reasoning_details:
            assistant_message["reasoning_details"] = reasoning_details
        if tool_calls:
            assistant_message["tool_calls"] = tool_calls
        return assistant_message

    def _merge_reasoning_detail_delta(
        self,
        stream_state: dict[str, Any],
        detail: dict[str, Any],
    ) -> None:
        details_by_index = stream_state.setdefault("reasoning_details_by_index", {})
        index = self._usage_int(detail.get("index"))
        detail_type = str(detail.get("type") or "").strip()
        if detail_type not in {"reasoning.text", "reasoning.summary", "reasoning.encrypted"}:
            return
        target = details_by_index.setdefault(
            index,
            {
                "type": detail_type,
                "id": detail.get("id"),
                "format": detail.get("format") or "anthropic-claude-v1",
                "index": index,
            },
        )
        if detail.get("id") is not None:
            target["id"] = detail.get("id")
        if detail.get("format"):
            target["format"] = detail.get("format")
        if detail_type == "reasoning.text":
            target["type"] = detail_type
            target["text"] = str(target.get("text") or "") + str(detail.get("text") or "")
            if detail.get("signature") is not None:
                target["signature"] = str(target.get("signature") or "") + str(detail["signature"])
            else:
                target.setdefault("signature", None)
            return
        if detail_type == "reasoning.summary":
            target["type"] = detail_type
            target["summary"] = str(target.get("summary") or "") + str(detail.get("summary") or "")
            return
        target["type"] = detail_type
        target["data"] = str(target.get("data") or "") + str(detail.get("data") or "")
