

import os
import json
import logging
import tempfile
import requests
from typing import Callable
from config import YD_AGENT_TOKEN, YD_AGENT_ID

logger = logging.getLogger("agent")

AGENT_BASE_URL = "https://power-api.yingdao.com/oapi/agent/v1"


class AgentService:
    """影刀 Agent 多轮对话服务"""

    def __init__(self, agent_id: str | None = None):
        self.headers = {
            "Authorization": f"Bearer {YD_AGENT_TOKEN}",
            "Content-Type": "application/json",
        }
        self._agent_id = agent_id or YD_AGENT_ID
        logger.info("🤖 [Agent] 影刀智能体服务已初始化 (agent: %s)", self._agent_id)

    def create_conversation(self, title: str = "需求分析") -> str | None:
        """创建新会话，返回 conversationUuid"""
        url = f"{AGENT_BASE_URL}/agents/{self._agent_id}/conversations"
        payload = {"title": title}

        try:
            resp = requests.post(url, headers=self.headers, json=payload, timeout=15)
            data = resp.json()
            if resp.status_code == 200:
                conv_uuid = data.get("data", {}).get("conversationUuid")
                logger.info("✅ [Agent] 会话创建成功: %s", conv_uuid)
                return conv_uuid
            logger.error("❌ [Agent] 创建会话失败 HTTP %s: %s", resp.status_code, data)
            return None
        except Exception as e:
            logger.error("❌ [Agent] 创建会话异常: %s", e)
            return None

    def execute_and_collect(
        self,
        conversation_uuid: str,
        content: str,
        attachments: list | None = None,
        on_text: Callable[[str], None] | None = None,
        on_material: Callable[[dict], None] | None = None,
    ) -> str | None:

        url = f"{AGENT_BASE_URL}/conversations/{conversation_uuid}/execute/stream"
        payload = {
            "content": content,
            "attachments": attachments or [],
        }

        logger.info("📤 [Agent] 发送消息到会话 %s: %s", conversation_uuid, content[:80])

        try:
            part_type: dict[str, str] = {}       # partID -> type
            part_full_text: dict[str, str] = {}  # partID -> 最新完整 text（来自 part.updated）
            part_delta: dict[str, list[str]] = {}  # partID -> 增量片段（兜底）
            part_order: list[str] = []           # partID 首次出现顺序，保证多段拼接有序
            fallback_parts: list[str] = []       # message.updated 完整文本（最终兜底）
            seen_materials: set = set()          # 已处理的产物 url，去重

            _debug_dump = os.getenv("YD_AGENT_DEBUG_DUMP") == "1"
            _dump_fp = None
            if _debug_dump:
                _dump_path = os.path.join(
                    tempfile.gettempdir(),
                    f"yd_agent_sse_{conversation_uuid[:8]}.log",
                )
                _dump_fp = open(_dump_path, "w", encoding="utf-8")
                logger.info("🐛 [Agent] SSE 原始帧将 dump 到: %s", _dump_path)

            def _touch(pid: str) -> None:
                if pid and pid not in part_order:
                    part_order.append(pid)

            def _current_text() -> str:
                """按出现顺序拼接所有 text 类型 part 的当前累积内容。"""
                chunks: list[str] = []
                for pid in part_order:
                    if part_type.get(pid) != "text":
                        continue
                    txt = part_full_text.get(pid) or "".join(part_delta.get(pid, []))
                    if txt.strip():
                        chunks.append(txt.strip())
                return "\n\n".join(chunks).strip()

            def _try_material(node: dict, props_node: dict) -> None:
                if not on_material:
                    return
                for cand in (node, props_node):
                    if not isinstance(cand, dict):
                        continue
                    if cand.get("name") != "save_material":
                        continue
                    out = cand.get("output")
                    mat = None
                    if isinstance(out, dict):
                        # 常见结构：output.material
                        if isinstance(out.get("material"), dict):
                            mat = out["material"]
                        # 兼容：output 本身就是 material
                        elif out.get("url"):
                            mat = out
                    if not mat:
                        continue
                    url = mat.get("url")
                    if not url or url in seen_materials:
                        continue
                    seen_materials.add(url)
                    logger.info("📎 [Agent] 捕获到保存产物: %s", mat.get("filename") or url)
                    on_material(mat)

            def _try_material_from_tool(part: dict) -> None:
                if not on_material or not isinstance(part, dict):
                    return
                if part.get("type") != "tool":
                    return
                state = part.get("state")
                if isinstance(state, str):
                    try:
                        state = json.loads(state)
                    except (json.JSONDecodeError, TypeError):
                        return
                if not isinstance(state, dict):
                    return
                mat = (state.get("metadata") or {}).get("material")
                if not isinstance(mat, dict):
                    return
                url = mat.get("url")
                if not url or url in seen_materials:
                    return
                seen_materials.add(url)
                logger.info("📎 [Agent] 捕获到保存产物(tool): %s", mat.get("filename") or url)
                on_material(mat)

            with requests.post(
                url, headers=self.headers, json=payload, stream=True, timeout=120
            ) as resp:
                resp.encoding = "utf-8"  # 强制 UTF-8，避免中文被误解码为 latin-1
                if resp.status_code != 200:
                    logger.error("❌ [Agent] execute 失败 HTTP %s", resp.status_code)
                    try:
                        logger.error("❌ [Agent] 响应体: %s", resp.text[:500])
                    except Exception:
                        pass
                    if _dump_fp is not None:
                        _dump_fp.close()
                    return None

                # 按 SSE 块累积 event/data，空行触发解析
                buf_event: str | None = None
                buf_data: list[str] = []

                def _flush(ev: str | None, dlines: list[str]) -> None:
                    if not dlines:
                        return
                    raw = "".join(dlines)

                    if _dump_fp is not None:
                        _dump_fp.write(f"===== event: {ev} =====\n{raw}\n\n")
                        _dump_fp.flush()

                    try:
                        obj = json.loads(raw)
                    except (json.JSONDecodeError, TypeError):
                        return
                    inner = obj.get("data")
                    try:
                        i2 = json.loads(inner) if isinstance(inner, str) else inner
                    except (json.JSONDecodeError, TypeError):
                        return
                    if not isinstance(i2, dict):
                        return

                    etype = i2.get("type")
                    props = i2.get("properties") or {}
                    if not isinstance(props, dict):
                        props = {}

                    # part.updated：登记 part 类型 + 累积完整文本
                    if etype == "message.part.updated":
                        part = props.get("part") or {}
                        pid = part.get("id")
                        ptype = part.get("type")
                        if pid:
                            _touch(pid)
                            if ptype:
                                part_type[pid] = ptype
                            if "text" in part and part["text"] is not None:
                                part_full_text[pid] = str(part["text"])
                                if on_text and ptype == "text":
                                    on_text(_current_text())
                            if ptype == "tool":
                                _try_material_from_tool(part)
                    elif etype == "message.part.delta" and props.get("field") == "text":
                        pid = props.get("partID")
                        delta = props.get("delta")
                        if pid and delta:
                            _touch(pid)
                            part_delta.setdefault(pid, []).append(str(delta))
                            if on_text and part_type.get(pid) == "text":
                                on_text(_current_text())
                    elif etype == "message.updated" and props.get("info", {}).get("role") == "assistant":
                        for p in props.get("parts", []):
                            if p.get("type") == "text" and p.get("text"):
                                fallback_parts.append(str(p["text"]))

                    _try_material(i2, props)

                for line in resp.iter_lines(decode_unicode=True):
                    if line is None:
                        continue
                    line = line.strip()
                    if line == "":
                        _flush(buf_event, buf_data)
                        buf_event = None
                        buf_data = []
                        continue
                    if line.startswith("event:"):
                        buf_event = line[6:].strip()
                    elif line.startswith("data:"):
                        buf_data.append(line[5:].strip())
                    # 其它 SSE 字段（id: 等）忽略

                _flush(buf_event, buf_data)  # 收尾最后一块

            if _dump_fp is not None:
                _dump_fp.close()

            text_chunks: list[str] = []
            for pid in part_order:
                if part_type.get(pid) != "text":
                    continue  # 跳过 reasoning / tool / step-* 等
                txt = part_full_text.get(pid) or "".join(part_delta.get(pid, []))
                if txt.strip():
                    text_chunks.append(txt.strip())

            clean = "\n\n".join(text_chunks).strip()
            if clean:
                logger.info(
                    "✅ [Agent] 会话 %s 正文收集完毕 (text part %d 段, %d 字符)",
                    conversation_uuid, len(text_chunks), len(clean),
                )
                return clean

            # 兜底：message.updated 完整文本
            fb = "\n\n".join(fallback_parts).strip()
            if fb:
                logger.info("✅ [Agent] 会话 %s 使用兜底完整文本 (%d 字符)", conversation_uuid, len(fb))
                return fb

            logger.warning("⚠️ [Agent] 会话 %s 未解析到 text part 内容", conversation_uuid)
            return None

        except requests.exceptions.Timeout:
            logger.error("❌ [Agent] 会话 %s 流式请求超时", conversation_uuid)
            if _dump_fp is not None:
                _dump_fp.close()
            return None
        except Exception as e:
            logger.error("❌ [Agent] 会话 %s 流式执行异常: %s", conversation_uuid, e)
            if _dump_fp is not None:
                _dump_fp.close()
            return None
