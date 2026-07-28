import logging
import os
import signal
import threading
import nest_asyncio
import time
import json
import re
import lark_oapi as lark
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger, P2CardActionTriggerResponse
from datetime import date, timedelta

import traceback
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
nest_asyncio.apply()

from config import FS_APPID, FS_APPSECRET
from task_worker import start_background_worker, task_queue, feishu, _TASK_HANDLERS, shutdown

from utils.db_manager import DatabaseManager
from services.customer_service import CustomerService
from services.card_service import CardService
from services.agent_service import AgentService
from utils.text_util import split_long_text

logger = logging.getLogger("main")
db = DatabaseManager()
customer_service = CustomerService(db)
agent_service = AgentService()

FSBOT_OPEN_ID = None

_recent_menu_clicks = {}  # key: f"{open_id}_{menu_key}", value: timestamp
_menu_lock = threading.Lock()  # 保护 _recent_menu_clicks 的并发读写
_MENU_DEBOUNCE_SECONDS = 10
_MENU_CLEANUP_SECONDS = 60  # 超过 60 秒的记录自动清理

_seen_message_ids = {}        # key: message_id, value: timestamp
_msg_dedup_lock = threading.Lock()
_MSG_DEDUP_TTL_SECONDS = 300   # 5 分钟内同 message_id 视为重复（覆盖重连重放窗口）

_recent_card_actions = {}          # key: dedup_key, value: timestamp
_card_action_lock = threading.Lock()
_CARD_ACTION_DEBOUNCE_SECONDS = 5  # 5 秒内同签名视为连点
_CARD_ACTION_CLEANUP_SECONDS = 120  # 超过 120 秒的记录自动清理


def _is_duplicate_card_action(dedup_key: str) -> bool:
    """卡片动作去重：命中返回 True（应忽略），未命中则登记并返回 False。"""
    if not dedup_key:
        return False
    now = time.time()
    with _card_action_lock:
        expired = [k for k, ts in _recent_card_actions.items() if now - ts > _CARD_ACTION_CLEANUP_SECONDS]
        for k in expired:
            del _recent_card_actions[k]
        if dedup_key in _recent_card_actions:
            return True
        _recent_card_actions[dedup_key] = now
        return False

AGENT_MSG_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="agent-msg")

# 需求分析智能体会话缓存
_agent_sessions = {}            # open_id -> {"conv_uuid": str, "last_ts": float}
_AGENT_SESSION_TTL = 1800       # 会话空闲存活时间（秒），30 分钟
_AGENT_EXPIRE_NOTIFY_WINDOW = 900  # 过期后多久内回普通消息仍提示一次（秒），15 分钟
_agent_expired_at = {}          # open_id -> 真实过期时刻（last_ts + TTL）
_agent_session_lock = threading.Lock()  # 保护 _agent_sessions / _agent_expired_at

# 流式输出参数
_STREAM_PATCH_INTERVAL = 0.8    # 占位卡片节流 patch 间隔（秒）
_CARD_TEXT_LIMIT = 28000        # 单卡片正文上限（字符），超出则改走长文本分片
_THINK_HEARTBEAT_INTERVAL = 3   # 「思考中」心跳刷新间隔（秒）

# 客户分析表单 → 模块 key 映射
MODULE_MAP = {
    "mod_cust_info": "cust_info", "mod_health": "health", "mod_usage": "usage",
    "mod_ticket": "ticket", "mod_learning": "learning", "mod_risk": "risk",
    "mod_conclusion": "conclusion"
}


def _extract_open_id(operator) -> str | None:
    """从飞书事件 operator 对象中提取 open_id"""
    if hasattr(operator, 'open_id') and operator.open_id:
        return operator.open_id
    if hasattr(operator, 'operator_id') and hasattr(operator.operator_id, 'open_id'):
        return operator.operator_id.open_id
    return None


def _extract_sender_open_id(event) -> str | None:

    sender = getattr(event, 'sender', None)
    if not sender:
        return None
    sid = getattr(sender, 'sender_id', None)
    if isinstance(sid, str):
        return sid
    if sid is not None:
        return getattr(sid, 'open_id', None)
    return None


@contextmanager
def _perf_timer(description: str):
    """性能监控上下文管理器，自动记录代码块耗时"""
    start = time.perf_counter()
    yield
    elapsed = (time.perf_counter() - start) * 1000
    logger.info("⚡ [性能监控] %s 真实耗时: %.2f ms", description, elapsed)


def _create_agent_session(open_id: str) -> str | None:

    conv_uuid = agent_service.create_conversation()
    if not conv_uuid:
        return None
    with _agent_session_lock:
        if open_id in _agent_sessions:
            existing = _agent_sessions[open_id]['conv_uuid']
            logger.info('♻️ [Agent] 跳过重复建会话，保留现有会话: %s', existing)
            return existing
        _agent_sessions[open_id] = {'conv_uuid': conv_uuid, 'last_ts': time.time()}
    logger.info('🆕 [Agent] 为用户 %s 创建新会话 %s', open_id, conv_uuid)
    return conv_uuid


def _create_agent_session_async(open_id: str):

    def _worker():
        try:
            conv_uuid = _create_agent_session(open_id)
        except Exception as e:
            logger.error('❌ [Agent] 异步建会话异常: %s', e)
            conv_uuid = None
        if not conv_uuid:
            feishu.send_text(open_id, '⚠️ 智能体服务暂时不可用，请稍后重试')
            _exit_agent_session(open_id)
    threading.Thread(target=_worker, daemon=True).start()


def _get_active_agent_session(open_id: str) -> dict | None:
    """仅查询活跃 session（不新建），过期自动清理；命中则续期并返回 session dict。"""
    now = time.time()
    expired = False
    expire_at = 0
    with _agent_session_lock:
        session = _agent_sessions.get(open_id)
        if not session:
            return None
        if now - session['last_ts'] > _AGENT_SESSION_TTL:
            expire_at = session['last_ts'] + _AGENT_SESSION_TTL
            _agent_sessions.pop(open_id, None)
            expired = True
        else:
            session['last_ts'] = now  # 续期（用户活跃，重置空闲计时）
    if expired:
        _record_expiry(open_id, expire_at)
        return None
    return session


def _record_expiry(open_id: str, expire_at: float):

    with _agent_session_lock:
        _agent_sessions.pop(open_id, None)
        _agent_expired_at[open_id] = expire_at
    logger.info('🧹 [Agent] 用户 %s session 过期，已清理并记录过期时刻', open_id)


def _notify_expired_session(open_id: str) -> bool:
    """B 方案：若用户会话刚过期（在提示窗口内），发一次温和提示并返回 True（只提示一次）；否则 False。"""
    now = time.time()
    exp_ts = _agent_expired_at.get(open_id)
    if not exp_ts:
        return False
    if now - exp_ts > _AGENT_EXPIRE_NOTIFY_WINDOW:
        # 过期太久，无需提示，清理标记
        _agent_expired_at.pop(open_id, None)
        return False
    # 在提示窗口内：发一次提示，并清理标记（只提示一次）
    _agent_expired_at.pop(open_id, None)
    try:
        feishu.send_text(
            open_id,
            'ℹ️ 你的需求分析会话已结束（超过 30 分钟未活跃），本条消息已按普通查询处理。'
            '如需继续，请点击菜单栏的「需求分析」重新进入',
        )
        logger.info('ℹ️ [Agent] 已向 %s 提示会话已过期', open_id)
    except Exception as e:
        logger.error('❌ [Agent] 发送过期提示失败 %s: %s', open_id, e)
    return True


def _get_or_create_agent_session(open_id: str) -> str | None:
    """获取已有会话 UUID；不存在/过期则新建（中途过期自动重建）"""
    session = _get_active_agent_session(open_id)
    if session:
        logger.info('♻️ [Agent] 复用用户 %s 的会话 %s', open_id, session['conv_uuid'])
        return session['conv_uuid']
    conv_uuid = _create_agent_session(open_id)
    if conv_uuid:
        feishu.send_text(open_id, '🤖 智能体已就绪，请继续输入你的问题。\n30 分钟无消息将自动结束会话')
    return conv_uuid


def _exit_agent_session(open_id: str) -> bool:
    """主动退出需求分析模式，返回是否真的有会话被清除"""
    with _agent_session_lock:
        if open_id in _agent_sessions:
            _agent_sessions.pop(open_id, None)
            logger.info('👋 [Agent] 用户 %s 主动退出需求分析模式', open_id)
            return True
    return False


def _handle_status_command(open_id: str):
    """A 方案：状态查询指令「状态」。用户可随时获知是否处于需求分析模式及会话剩余时间。"""
    now = time.time()
    with _agent_session_lock:
        session = _agent_sessions.get(open_id)
        if session:
            remaining = max(0, int(_AGENT_SESSION_TTL - (now - session['last_ts'])))
            msg = (f'🔹 当前状态：需求分析模式\n'
                   f'⏳ 会话剩余时间约 {remaining} 秒（30 分钟无消息自动结束）')
        else:
            exp_ts = _agent_expired_at.get(open_id)
            if exp_ts and (now - exp_ts) <= _AGENT_EXPIRE_NOTIFY_WINDOW:
                _agent_expired_at.pop(open_id, None)
                msg = ('🔹 当前状态：普通查询模式\n'
                       'ℹ️ 你上一次的需求分析会话刚刚结束（已超过 30 分钟无活跃）。\n'
                       '🚀 如需重新开始，请点击菜单栏的「需求分析」')
            else:
                msg = ('🔹 当前状态：普通查询模式\n'
                       '🚀 当前未在需求分析模式。点击菜单栏的「需求分析」即可进入，'
                       '之后直接发消息即可与智能体多轮对话')
    feishu.send_text(open_id, msg)



def _send_agent_response(open_id: str, text: str):
    """将智能体响应发送给用户，自动处理长文本分片（紫色卡片 = 智能体模式标识）"""
    if not text:
        feishu.send_text(open_id, '⚠️ 智能体未返回有效内容，请重试')
        return
    footer = '\n\n---\n💡 发送「退出」可随时结束需求分析模式'
    feishu.send_long_card(open_id, text, max_len=4500, template='purple', title='🤖 需求分析', footer=footer)


def _send_long_text(open_id: str, text: str):
    """超长文本分片以纯文本消息发送（每片 ≤4000 字符，按换行断开）"""
    for chunk in split_long_text(text, 4000):
        chunk = chunk.strip()
        if not chunk:
            continue
        feishu.send_text(open_id, chunk)


def _material_to_docx(mat: dict, open_id: str) -> bool:
    """把 agent 产出的 md 报告写入飞书云文档（逻辑下沉到 FeishuClient.material_to_docx）。"""
    return feishu.material_to_docx(mat, open_id)


def _handle_agent_message(open_id: str, content: str):

    conv_uuid = _get_or_create_agent_session(open_id)
    if not conv_uuid:
        logger.error('❌ [Agent] 无法为用户 %s 创建/获取会话', open_id)
        feishu.send_text(open_id, '⚠️ 智能体服务暂时不可用，请稍后重试')
        return
    logger.info('🔍 [Agent] 用户 %s 提问: %s', open_id, content[:80])

    def _on_material(mat):
        # 自动把 agent 产出的 md 报告写入飞书云文档，用云文档链接替换原 md 链接；
        # 非 md 文件 / 写入失败则退回发原 md 链接（兜底）。
        if _material_to_docx(mat, open_id):
            return
        url = mat.get('url')
        if not url:
            return
        fname = mat.get('filename') or '分析报告'
        feishu.send_text(open_id, f'📎 已生成分析报告：{fname}\n{url}')

    msg_id = feishu.send_card_with_id(open_id, CardService.build_agent_streaming_card('🤖 思考中…'))
    if not msg_id:
        # 占位卡片发送失败：退回非流式发送
        logger.warning('⚠️ [Agent] 占位卡片发送失败，退回非流式发送')
        feishu.send_text(open_id, '🤖 思考中…（智能体正在分析你的需求，请稍候）')
        response = agent_service.execute_and_collect(conv_uuid, content, on_material=_on_material)
        _send_agent_response(open_id, response)
        return

    state = {'last_patch': 0.0, 'latest': '', 'last_text_ts': 0.0}
    over_limit = {'flag': False}

    def _on_text(text):
        state['latest'] = text
        state['last_text_ts'] = time.time()
        if over_limit['flag']:
            return
        if not text.strip():
            return
        if len(text) > _CARD_TEXT_LIMIT:
            over_limit['flag'] = True
            return
        now = time.time()
        if now - state['last_patch'] >= _STREAM_PATCH_INTERVAL:
            try:
                feishu.patch_card(msg_id, CardService.build_agent_streaming_card(text))
                state['last_patch'] = now
            except Exception as e:
                logger.warning('⚠️ [Agent] 流式 patch 失败: %s', e)

    _THINK_PHRASES = [
        '🤖 思考中…',
        '🔍 正在分析你的需求',
        '📚 智能体正在检索相关信息',
        '⏳ 稍候片刻，马上就好',
    ]
    _think_state = {'alive': True, 'idx': 0}

    def _thinking_heartbeat():
        while _think_state['alive']:
            time.sleep(_THINK_HEARTBEAT_INTERVAL)
            if not _think_state['alive']:
                break
            # 刚收到正文时不要让「思考中」覆盖正文
            if time.time() - state['last_text_ts'] < _THINK_HEARTBEAT_INTERVAL:
                continue
            phrase = _THINK_PHRASES[_think_state['idx'] % len(_THINK_PHRASES)]
            _think_state['idx'] += 1
            try:
                feishu.patch_card(msg_id, CardService.build_agent_streaming_card(phrase))
            except Exception as e:
                logger.warning('⚠️ [Agent] 思考心跳 patch 失败: %s', e)

    _hb = threading.Thread(target=_thinking_heartbeat, daemon=True)
    _hb.start()
    try:
        response = agent_service.execute_and_collect(
            conv_uuid, content, on_text=_on_text, on_material=_on_material
        )
    except Exception:
        logger.error('❌ [Agent] 处理异常: %s', traceback.format_exc())
        response = None
    finally:
        _think_state['alive'] = False

    if response:
        if over_limit['flag'] or len(response) > _CARD_TEXT_LIMIT:
            # 超限：用长卡片分片发送最终回复
            _send_agent_response(open_id, response)
        else:
            # 未超限：把完整回复 patch 回占位卡片
            try:
                feishu.patch_card(msg_id, CardService.build_agent_streaming_card(response))
            except Exception:
                _send_agent_response(open_id, response)
    else:
        feishu.send_text(open_id, '⚠️ 智能体回复失败，请稍后重试')
    feishu.send_text(open_id, '（发送「退出」或「exit」可随时退出本skill）')


def _is_duplicate_message(message_id: str) -> bool:

    if not message_id:
        return False
    now = time.time()
    with _msg_dedup_lock:
        expired = [mid for mid, ts in _seen_message_ids.items() if now - ts > _MSG_DEDUP_TTL_SECONDS]
        for mid in expired:
            del _seen_message_ids[mid]
        if message_id in _seen_message_ids:
            return True
        _seen_message_ids[message_id] = now
        return False

_INTERNAL_ERR_RE = re.compile(
    r"(\[FeishuClient\]|发送文本失败|发送卡片失败|open_id cross app|"
    r"tenant_access_token|log_id|'code':\s*\d+|"
    r"^\s*[⚠️❌🔴]\s*\[)"  # 以「⚠️ [」「❌ [」等日志前缀开头
)


def _looks_like_internal_error(text: str) -> bool:
    """粗略判断一段文本是否像本系统的错误日志/飞书接口报错（而非正常用户查询）。"""
    if not text:
        return False
    return bool(_INTERNAL_ERR_RE.search(text))


def _is_mentioned_me(event, raw_text: str, bot_open_id: str | None) -> bool:

    # 1) mentions 字段（最可靠）：任一被 @ 者的 open_id == 机器人自身 open_id
    if bot_open_id:
        msg = getattr(event, "message", None) if event else None
        mentions = getattr(msg, "mentions", None) if msg else None
        if mentions:
            for m in mentions:
                mid = getattr(m, "id", None)
                if mid is None:
                    continue
                # mid 是 UserId 对象（取 .open_id）；个别情况可能是字符串
                open_id = mid.open_id if not isinstance(mid, str) else mid
                if open_id and open_id == bot_open_id:
                    return True

    # 2) 文本扫描兜底（content.text 直接使用 open_id 形式的极少数场景 / 字面 @机器人）
    if not raw_text:
        return False
    if bot_open_id and f"@_user_{bot_open_id}" in raw_text:
        return True
    if "@机器人" in raw_text:
        return True
    return False


def do_p2_im_message_receive_v1(data: lark.im.v1.P2ImMessageReceiveV1) -> None:
    """事件：收到聊天消息 (纯文本 或 Excel)"""
    msg_type = data.event.message.message_type
    chat_id = data.event.message.chat_id
    chat_type = data.event.message.chat_type  # "p2p"(私聊) / "group"(群聊)
    content = data.event.message.content
    message_id = data.event.message.message_id
    sender_open_id = _extract_sender_open_id(data.event)

    if _is_duplicate_message(message_id):
        logger.warning("⚠️ [幂等] 重复投递消息 %s，已忽略", message_id)
        return

    if msg_type == "text":
        with _perf_timer("收到消息->入队"):
            logger.info("\n📥 [Webhook收到消息] 聊天类型: %s | 消息类型: %s", chat_id, msg_type)

            raw_text = json.loads(content).get("text", "").strip()

            if chat_type == "group":
                # 惰性补取：若启动阶段取值失败（FSBOT_OPEN_ID 仍为 None），首次群消息时再试一次
                global FSBOT_OPEN_ID
                if not FSBOT_OPEN_ID:
                    try:
                        FSBOT_OPEN_ID = feishu.get_bot_open_id()
                    except Exception as e:
                        logger.error("❌ [前台] 惰性获取机器人 open_id 异常: %s", e)


                if not _is_mentioned_me(data.event, raw_text, FSBOT_OPEN_ID):
                    logger.info("🔕 [前台] 群聊消息未 @ 机器人，已忽略")
                    return

            clean_text = re.sub(r'(@_user_[^\s]*|@_all)\s*', '', raw_text).strip()

            if chat_type == "group" and "@_all" in raw_text:
                logger.info("🔕 [前台] 群聊 @所有人 广播消息，已忽略，不触发任何动作")
                return

            logger.info("📥 [前台] 收到文本查询指令: 原始【%s】-> 清洗后【%s】", raw_text, clean_text)

            if not clean_text:
                feishu.send_text(chat_id, "❌ 请输入需要查询的品牌名，例如：@机器人 一心堂")
                return

            if _looks_like_internal_error(clean_text):
                logger.warning("⚠️ [前台] 忽略疑似内部错误/非查询内容: %s", clean_text[:120])
                feishu.send_text(
                    chat_id,
                    "⚠️ 这条内容看起来像系统日志/报错信息，我无法当作查询处理。"
                    "如有问题请直接描述你的需求。")
                return

            # 退出指令
            if clean_text in ("退出", "退出会话", "结束对话", "exit", "quit", "/exit"):
                if sender_open_id and _exit_agent_session(sender_open_id):
                    feishu.send_text(chat_id, "👋 已退出需求分析模式")
                return

            # 状态查询
            if "状态" in clean_text or clean_text.lower() in ("status", "state"):
                if sender_open_id:
                    _handle_status_command(sender_open_id)
                return

            # 需求分析模式：已有活跃会话则转发智能体
            if sender_open_id and _get_active_agent_session(sender_open_id):
                AGENT_MSG_EXECUTOR.submit(_handle_agent_message, sender_open_id, clean_text)
                return

            # /RequirementsAnalysis 前缀：进入会话模式并直接处理
            if clean_text.startswith("/RequirementsAnalysis"):
                agent_content = clean_text[len("/RequirementsAnalysis"):].strip()
                if not agent_content:
                    feishu.send_text(chat_id, "🤖 已进入需求分析模式，直接输入你的问题即可（无需前缀）")
                    return
                if sender_open_id:
                    AGENT_MSG_EXECUTOR.submit(_handle_agent_message, sender_open_id, agent_content)
                return

            # 会话刚过期：发一次温和提示，再按普通查询处理
            if sender_open_id and _notify_expired_session(sender_open_id):
                pass  # 提示已发，继续走普通查询

            # 后台线程发送 WITTY 表情回复，不阻塞主流程
            threading.Thread(target=feishu.add_reaction, args=(message_id, "WITTY"), daemon=True).start()

            task_queue.put({"type": "report", "brand_name": clean_text,
                            "chat_id": chat_id, "open_id": sender_open_id,
                            "chat_type": chat_type})

    elif msg_type == "file":
        file_info = json.loads(content)
        file_key = file_info.get("file_key")
        file_name = file_info.get("file_name")

        if file_name and file_name.endswith('.xlsx'):
            logger.info("📥 [前台] 收到 Excel 文件: %s", file_name)
            feishu.send_text(chat_id, "📥 文件已收到，系统已加入 AI 评估队列，请稍候...")
            task_queue.put({
                "type": "parse_excel",
                "chat_id": chat_id,
                "open_id": sender_open_id,
                "chat_type": chat_type,
                "message_id": message_id,
                "file_key": file_key,
                "file_name": file_name
            })
        elif file_name and file_name.lower().endswith('.md'):
            # 用户上传 Markdown 文件 → 入队转云文档（授予上传者只读权限）
            logger.info("📥 [前台] 收到 Markdown 文件: %s", file_name)
            feishu.send_text(chat_id, "📥 文件已收到，正在生成云文档，请稍候...")
            task_queue.put({
                "type": "md_to_docx",
                "chat_id": chat_id,
                "message_id": message_id,
                "file_key": file_key,
                "file_name": file_name,
                "open_id": sender_open_id,
            })


def do_p2_application_bot_menu_v6(data: lark.application.v6.P2ApplicationBotMenuV6) -> None:
    """事件：底部菜单点击（含防抖，10秒内重复点击直接忽略；异步派发到后台 worker）"""

    raw_menu_key = data.event.event_key
    if not raw_menu_key:
        return

    # 剔除菜单 event_key 中可能混入的零宽字符/不可见空白，避免路由匹配失败
    menu_key = re.sub(r'[\u200b-\u200d\ufeff\u00a0\s]', '', raw_menu_key)

    operator = data.event.operator
    open_id = _extract_open_id(operator)

    if not open_id:
        logger.error("❌ [前台] 无法获取 open_id")
        return

    now = time.time()
    dedup_key = f"{open_id}_{menu_key}"

    with _menu_lock:
        # 顺带清理 60 秒前的过期记录，防止 dict 无限增长
        expired_keys = [k for k, v in _recent_menu_clicks.items() if now - v > _MENU_CLEANUP_SECONDS]
        for k in expired_keys:
            del _recent_menu_clicks[k]
        if expired_keys:
            logger.info("🧹 [防抖] 已清理 %d 条过期记录，当前缓存: %d 条", len(expired_keys), len(_recent_menu_clicks))

        if dedup_key in _recent_menu_clicks and (now - _recent_menu_clicks[dedup_key]) < _MENU_DEBOUNCE_SECONDS:
            logger.warning("⚠️ [防抖] 用户 %s 在 %d 秒内重复点击菜单 %s，已忽略", open_id, _MENU_DEBOUNCE_SECONDS, menu_key)
            return
        _recent_menu_clicks[dedup_key] = now
        logger.info("✅ [防抖] 记录菜单点击: %s", dedup_key)

    # 入队，由后台 worker 异步派发（不阻塞 WS 事件线程）
    task_queue.put({"type": "menu", "menu_key": menu_key, "open_id": open_id})
    logger.info("📤 [菜单] 已入队，等待后台 worker 处理: %s", menu_key)


def _dispatch_menu_action(menu_key: str, open_id: str):
    """菜单实际派发（在后台 worker 线程执行，不阻塞 WS 事件线程）"""
    if menu_key == "guide_menu_key":
        logger.info("🔘 [菜单] 匹配到指南菜单 %s，下发使用指南卡片...", menu_key)
        with _perf_timer("下发指南卡片"):
            is_subscribed = db.check_subscription(open_id)
            guide_card = CardService.build_guide_card(is_subscribed)
            feishu.send_card(open_id, guide_card)

    elif menu_key == "requirement_event":
        logger.info("🔘 [菜单] 匹配到菜单 %s，下发原始表单卡片...", menu_key)
        with _perf_timer("下发需求拆解表单"):
            card_content = CardService.build_requirement_card()
            feishu.send_card(open_id, card_content)

    elif menu_key == "NewCustomerUsage":
        logger.info("🔘 [菜单] 匹配到菜单 %s，下发原始表单卡片...", menu_key)
        with _perf_timer("下发客户分析表单"):
            customer_options = customer_service.get_customer_options_for_card(open_id)

            if not customer_options:
                feishu.send_text(open_id, "⚠️ 数据库中暂无可分析的客户信息。")
                return

            card_content = CardService.build_customer_analysis_card(customer_options)
            feishu.send_card(open_id, card_content)

    elif menu_key == "RequirementsAnalysis":
        logger.info("🔘 [菜单] 匹配到需求分析菜单 %s，下发引导卡片并后台建会话...", menu_key)
        feishu.send_card(open_id, CardService.build_agent_guide_card())
        _create_agent_session_async(open_id)

    elif menu_key == "LrnNoticeSubscription":
        logger.info("🔘 [菜单] 匹配到学习通知订阅菜单 %s，下发按客户订阅卡片...", menu_key)
        customer_options = customer_service.get_customer_options_for_card(open_id)
        if not customer_options:
            feishu.send_text(open_id, "⚠️ 数据库中暂无可分析的客户信息。")
            return
        # 按客户维度展示：已订阅客户列表 + 订阅新客户表单
        subscribed = db.get_user_lrn_subscribed(open_id)
        card_content = CardService.build_lrn_notice_subscription_card(customer_options, subscribed_list=subscribed)
        feishu.send_card(open_id, card_content)

    else:
        logger.warning("⚠️ [菜单] 未匹配到任何已知菜单 event_key=%r", menu_key)


def _handle_menu_task(task):
    """后台队列任务：执行菜单派发"""
    _dispatch_menu_action(task.get("menu_key"), task.get("open_id"))


_TASK_HANDLERS["menu"] = _handle_menu_task


def _handle_subscribe_action(open_id: str, action_value: dict) -> P2CardActionTriggerResponse:
    """处理订阅 / 退订 AI 日报"""
    if action_value.get("action") == "subscribe_daily_news":
        logger.info("🔔 [前台] 用户 %s 点击了订阅资讯！", open_id)
        db.update_subscription(open_id, "AI_daily_news", 1)
        resp = P2CardActionTriggerResponse()
        resp.toast = {"type": "success", "content": "订阅成功！我们将每天为您推送最新的 AI 资讯！"}
        return resp

    if action_value.get("action") == "unsubscribe_daily_news":
        logger.info("🚫 [前台] 用户 %s 点击了退订资讯！", open_id)
        db.update_subscription(open_id, "AI_daily_news", 0)
        resp = P2CardActionTriggerResponse()
        resp.toast = {"type": "success", "content": "已收到退订请求，已为您取消后续推送！"}
        return resp


def _handle_exit_agent_session(open_id: str) -> P2CardActionTriggerResponse:
    """处理「退出会话」按钮：结束需求分析模式"""
    if _exit_agent_session(open_id):
        logger.info("👋 [前台] 用户 %s 点击按钮退出需求分析模式", open_id)
        resp = P2CardActionTriggerResponse()
        resp.toast = {"type": "success", "content": "已退出需求分析模式"}
        return resp
    resp = P2CardActionTriggerResponse()
    resp.toast = {"type": "info", "content": "当前不在需求分析模式中"}
    return resp


def _handle_formal_report_action(open_id: str, action_value: dict) -> P2CardActionTriggerResponse:
    """处理正式报告询问（需要 / 不需要）"""
    if action_value.get("action") == "request_formal_report_yes":
        logger.info("📄 [前台] 用户 %s 点击了「需要正式报告」", open_id)
        target_chat_id = action_value.get("chat_id", open_id)
        source_file_name = action_value.get("file_name", "未知文件")
        json_data_path = action_value.get("json_data_path", "")

        resp = P2CardActionTriggerResponse()
        resp.card = {"type": "raw", "data": CardService.build_formal_report_working_card()}
        resp.toast = {"type": "success", "content": "已收到！正在为您生成正式报告..."}

        task_queue.put({
            "type": "generate_formal_report",
            "chat_id": target_chat_id,
            "open_id": open_id,
            "file_name": source_file_name,
            "json_data_path": json_data_path
        })
        return resp

    if action_value.get("action") == "request_formal_report_no":
        logger.info("🚫 [前台] 用户 %s 点击了「不需要正式报告」", open_id)
        json_path = action_value.get("json_data_path", "")
        if json_path and os.path.exists(json_path):
            try:
                os.remove(json_path)
                logger.info("🧹 [前台] 已清理过程文件: %s", json_path)
            except Exception as e:
                logger.warning("⚠️ [前台] 清理过程文件失败: %s", e)

        resp = P2CardActionTriggerResponse()
        resp.card = {"type": "raw", "data": CardService.build_formal_report_cancelled_card()}
        resp.toast = {"type": "info", "content": "好的，已取消"}
        return resp


def _handle_ai_breakdown_form(open_id: str, message_id, form_data: dict) -> P2CardActionTriggerResponse:
    """处理 AI 需求拆解表单提交"""
    req_text = form_data.get("requirement_input", "")
    logger.info("✅ [前台] 需求已抛入后台队列！需求描述：%s", req_text)
    task_queue.put({
        "type": "ai_breakdown",
        "text": req_text,
        "chat_id": open_id,
        "message_id": message_id
    })
    resp = P2CardActionTriggerResponse()
    resp.toast = {"type": "success", "content": "提交成功，AI已开始分析！"}
    return resp


def _handle_customer_analysis(open_id: str, message_id, form_data: dict, action_value: dict) -> P2CardActionTriggerResponse:
    """处理客户分析：第二步（日期选择+下载）→ 第一步（下拉选择客户+模块）"""
    # ---- 第二步：日期选择 + 下载 Excel ----
    start_date = form_data.get("start_date")
    end_date = form_data.get("end_date")

    if start_date and end_date:
        customer_name = action_value.get("customer_name")
        selected_modules_str = action_value.get("selected_modules", "[]")
        selected_modules = json.loads(selected_modules_str)

        if not customer_name:
            resp = P2CardActionTriggerResponse()
            resp.toast = {"type": "error", "content": "客户信息丢失，请重新操作！"}
            return resp

        try:
            start_dt = date.fromisoformat(start_date[:10])
            end_dt = date.fromisoformat(end_date[:10])
            yesterday = date.today() - timedelta(days=1)
            earliest = yesterday - timedelta(days=364)

            if start_dt < earliest or end_dt < earliest or start_dt > yesterday or end_dt > yesterday:
                resp = P2CardActionTriggerResponse()
                resp.toast = {"type": "error", "content": f"日期超出范围！仅支持选择 {earliest} 至 {yesterday} 之间的日期"}
                return resp
            if start_dt > end_dt:
                resp = P2CardActionTriggerResponse()
                resp.toast = {"type": "error", "content": "开始日期不能晚于结束日期，请重新选择！"}
                return resp

            # 直接用已解析的 date 对象格式化，避免飞书日期选择器返回的时区后缀
            # （如 "2026-07-01 +0800"）被 replace 保留成 "20260701 +0800"
            start_date_fmt = start_dt.strftime("%Y%m%d")
            end_date_fmt = end_dt.strftime("%Y%m%d")
        except Exception:
            resp = P2CardActionTriggerResponse()
            resp.toast = {"type": "error", "content": "日期格式异常，请重新选择！"}
            return resp

        logger.info("📥 [前台] 客户分析 + 下载: %s, 模块: %s, 时间: %s ~ %s",
                     customer_name, selected_modules, start_date_fmt, end_date_fmt)
        task_queue.put({
            "type": "customer_analysis", "customer_name": customer_name,
            "selected_modules": selected_modules, "chat_id": open_id,
            "message_id": message_id, "download_excel": True,
            "start_date": start_date_fmt, "end_date": end_date_fmt
        })
        resp = P2CardActionTriggerResponse()
        resp.toast = {"type": "success", "content": f"正在拉取【{customer_name}】的数据并下载Excel..."}
        return resp

    # ---- 第一步：选择客户 + 勾选分析模块 ----
    customer_name = form_data.get("customer_name_input")
    if not customer_name:
        resp = P2CardActionTriggerResponse()
        resp.toast = {"type": "error", "content": "请先选择要分析的客户！"}
        return resp

    selected_modules = []
    for form_key, module_key in MODULE_MAP.items():
        if form_data.get(form_key) is True:
            selected_modules.append(module_key)

    download_excel = form_data.get("mod_downloadexcel") is True

    if download_excel:
        logger.info("📥 [前台] 客户分析目标: %s, 勾选模块: %s, 需下载Excel", customer_name, selected_modules)
        step2_card = CardService.build_customer_download_date_card(customer_name, selected_modules)
        resp = P2CardActionTriggerResponse()
        resp.card = {"type": "raw", "data": step2_card}
        resp.toast = {"type": "info", "content": "请选择使用数据的起止日期"}
        return resp

    logger.info("📥 [前台] 客户分析目标: %s, 勾选模块: %s", customer_name, selected_modules)
    task_queue.put({
        "type": "customer_analysis", "customer_name": customer_name,
        "selected_modules": selected_modules, "chat_id": open_id,
        "message_id": message_id
    })
    resp = P2CardActionTriggerResponse()
    resp.toast = {"type": "success", "content": f"正在拉取【{customer_name}】的数据..."}
    return resp


def _handle_lrn_notice_subscribe(open_id: str, form_data: dict, message_id: str = None) -> P2CardActionTriggerResponse:
    """处理学习通知订阅表单提交：记录订阅状态 + 标记企业已收集学习信息 + 写入概览，并即时刷新卡片为已订阅态。"""
    customer_name = form_data.get("customer_name_input")
    if not customer_name:
        resp = P2CardActionTriggerResponse()
        resp.toast = {"type": "error", "content": "请先选择要订阅学习通知的客户！"}
        return resp

    # 1) 用户 × 客户 订阅标记：event 编码为 learning_notice:<企业名>
    db.update_subscription(open_id, f"learning_notice:{customer_name}", 1)

    # 2) 仅当 ml_lrn_enterprise 已存在该企业时才触碰企业表（绝不向该表新增行）
    if db.check_lrn_enterprise_exists(customer_name):
        db.update_lrn_enterprise_collected(customer_name)
        academy_id = db.get_lrn_academy_id(customer_name)
        # 3) 写入企业学习概览：下拉框企业名为 custumer_name，class_id=academy_id，
        #    date=昨天(YYYYMMDD)，其余数值字段置 0；created_at/updated_at 走表默认值
        if academy_id:
            yesterday = (date.today() - timedelta(days=1)).strftime("%Y%m%d")
            db.insert_lrn_info_overview(customer_name, academy_id, yesterday)
            logger.info("🔔 [前台] 用户 %s 订阅了客户 %s 的学习通知 (academy_id=%s)", open_id, customer_name, academy_id)
            content = f"✅ 已订阅【{customer_name}】的学习通知！"
        else:
            # 企业已建档但无 academy_id（数据不全），仅标记 collected，不写概览
            logger.warning(
                "⚠️ [前台] 企业 %s 已在 ml_lrn_enterprise 建档但无 academy_id，仅标记 collected，跳过概览",
                customer_name,
            )
            content = f"✅ 已订阅【{customer_name}】的学习通知（企业已建档，暂未取得 academy_id）"
    else:
        # 企业未在 ml_lrn_enterprise 建档 → 仅记录用户级订阅，绝不向企业表新增数据
        logger.warning(
            "⚠️ [前台] 用户 %s 订阅学习通知，但企业 %s 未在 ml_lrn_enterprise 建档，跳过企业表操作",
            open_id, customer_name,
        )
        content = f"✅ 已记录【{customer_name}】的学习通知订阅（该企业尚未在 ml_lrn_enterprise 建档，未写入企业表）"

    # 直接在响应中返回更新后的卡片（飞书推荐做法）。
    # 注意：form_submit 类按钮若仅返回 toast 而不返回 card，飞书会把卡片回滚到提交前状态，
    # 导致刚写上的「已订阅客户」闪一下就消失。用 resp.card 取代 patch_card 可彻底避免该竞态。
    subscribed = db.get_user_lrn_subscribed(open_id)
    customer_options = customer_service.get_customer_options_for_card(open_id)
    resp = P2CardActionTriggerResponse()
    resp.card = {"type": "raw", "data": CardService.build_lrn_notice_subscription_card(customer_options or [], subscribed_list=subscribed)}
    resp.toast = {"type": "success", "content": content}
    return resp


def _handle_lrn_notice_unsubscribe(open_id: str, form_data: dict, message_id: str = None, action_value: dict = None) -> P2CardActionTriggerResponse:
    """处理单个客户的学习通知退订。

    取消来源有两种：
    - 表单提交（form_data 含 customer_name_input）；
    - 已订阅列表里某行的「取消」独立按钮（enterprise 在 action_value 中）。
    取消仅置该用户对该客户的订阅状态为 0，并重置企业 is_collected（单用户场景），
    不影响其他已订阅客户；即时刷新卡片。
    """
    enterprise = (form_data or {}).get("customer_name_input") or (action_value or {}).get("enterprise")
    if not enterprise:
        resp = P2CardActionTriggerResponse()
        resp.toast = {"type": "error", "content": "未获取到要取消的客户！"}
        return resp

    db.update_subscription(open_id, f"learning_notice:{enterprise}", 0)
    logger.info("🚫 [前台] 用户 %s 取消了对客户 %s 的学习通知订阅", open_id, enterprise)

    # 引用计数：仅当该企业已无任何活跃订阅者时才重置企业级 is_collected 标志；
    # 否则保留为 1，避免误伤其他仍在订阅的用户（多人订阅同一客户时尤其重要）
    remaining = db.count_active_lrn_subscribers(enterprise)
    if remaining == 0:
        db.update_lrn_enterprise_collected_reset(enterprise)
        logger.info("🔄 [前台] 企业 %s 已无活跃订阅者，重置 is_collected_learning_info=0", enterprise)
    else:
        logger.info("🔄 [前台] 企业 %s 仍有 %d 个活跃订阅者，保留 is_collected_learning_info=1", enterprise, remaining)

    # 直接在响应中返回更新后的卡片（飞书推荐做法），避免卡片回滚竞态；
    # 下拉项单独兜底：即便客户列表查询失败，也要保证已订阅区正常刷新
    subscribed = db.get_user_lrn_subscribed(open_id)
    try:
        customer_options = customer_service.get_customer_options_for_card(open_id)
    except Exception as opt_err:
        logger.warning("⚠️ [前台] 退订后获取客户下拉项失败(用空列表兜底): %s", opt_err)
        customer_options = []
    resp = P2CardActionTriggerResponse()
    resp.card = {"type": "raw", "data": CardService.build_lrn_notice_subscription_card(customer_options or [], subscribed_list=subscribed)}
    resp.toast = {"type": "success", "content": f"✅ 已取消【{enterprise}】的学习通知订阅"}
    return resp


# ==========================================
# 2. 飞书事件回调处理函数 — 卡片交互主入口
# ==========================================

def do_card_action_trigger(data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
    """卡片交互事件总入口，按 action 或表单内容路由到子 handler"""
    logger.info("👉 [Webhook] 收到卡片交互事件...")
    try:
        operator = data.event.operator
        open_id = _extract_open_id(operator)

        action = data.event.action
        action_value = action.value if hasattr(action, 'value') and action.value else {}
        form_data = action.form_value if hasattr(action, 'form_value') and action.form_value else {}

        message_id = None
        if hasattr(data.event, 'context') and data.event.context:
            message_id = getattr(data.event.context, 'open_message_id', None) or getattr(data.event.context, 'message_id', None)

        # ── 按 action 路由 ──
        btn_action = action_value.get("action")

        # 卡片防连点：open_id + 动作签名做时间窗去重，阻止弱网/连点导致的重复提交
        if btn_action:
            dedup_key = f"{open_id}:btn:{btn_action}"
            # 学习通知订阅/退订按「客户维度」去重：同一客户才算重复，
            # 避免 5s 内连点不同客户的取消/订阅按钮被误拦（否则第二个客户被静默忽略）。
            if btn_action in ("lrn_notice_subscribe", "lrn_notice_unsubscribe"):
                ent = (form_data or {}).get("customer_name_input") \
                    or (action_value or {}).get("enterprise") or "unknown"
                dedup_key = f"{dedup_key}:{ent}"
        else:
            card_id = message_id or "unknown"
            form_type = "requirement_input" if form_data.get("requirement_input") else "customer_analysis"
            dedup_key = f"{open_id}:form:{form_type}:{card_id}"
        if _is_duplicate_card_action(dedup_key):
            logger.warning("⚠️ [防连点] 用户 %s 重复触发卡片动作 %s，已忽略", open_id, dedup_key)
            if btn_action == "request_formal_report_yes":
                # 返回「正在生成」卡片锁住 UI，避免回滚到提问卡后被再次点击重复计费
                resp = P2CardActionTriggerResponse()
                resp.card = {"type": "raw", "data": CardService.build_formal_report_working_card()}
                resp.toast = {"type": "info", "content": "报告正在生成中，请勿重复点击"}
                return resp
            resp = P2CardActionTriggerResponse()
            resp.toast = {"type": "info", "content": "操作已处理，请勿重复点击"}
            return resp

        if btn_action in ("subscribe_daily_news", "unsubscribe_daily_news"):
            return _handle_subscribe_action(open_id, action_value)
        if btn_action in ("request_formal_report_yes", "request_formal_report_no"):
            return _handle_formal_report_action(open_id, action_value)
        if btn_action == "exit_agent_session":
            return _handle_exit_agent_session(open_id)
        if btn_action == "lrn_notice_subscribe":
            return _handle_lrn_notice_subscribe(open_id, form_data, message_id)
        if btn_action == "lrn_notice_unsubscribe":
            return _handle_lrn_notice_unsubscribe(open_id, form_data, message_id, action_value)

        # ── 按表单内容路由 ──
        if form_data.get("requirement_input"):
            return _handle_ai_breakdown_form(open_id, message_id, form_data)

        return _handle_customer_analysis(open_id, message_id, form_data, action_value)

    except Exception:
        logger.error("\n❌ [卡片回调崩溃] 代码抛出异常：\n%s", traceback.format_exc())
        resp = P2CardActionTriggerResponse()
        resp.toast = {"type": "error", "content": "服务器开小差了，请看后台日志"}
        return resp


def do_nothing_handler(data):
    return None

# ==========================================
# 3. 注册并启动长连接
# ==========================================

event_handler = lark.EventDispatcherHandler.builder("", "") \
    .register_p2_im_message_receive_v1(do_p2_im_message_receive_v1) \
    .register_p2_application_bot_menu_v6(do_p2_application_bot_menu_v6) \
    .register_p2_im_chat_access_event_bot_p2p_chat_entered_v1(do_nothing_handler) \
    .register_p2_card_action_trigger(do_card_action_trigger) \
    .build()


if __name__ == "__main__":
    logger.info("""
======================================
🚀 企业级 RPA 机器人中枢启动中...
======================================
    """)

    # 注册终止信号：强制退出进程。worker 线程池默认非守护，Ctrl+C 仅杀主线程时
    # 在途的 agent 流式任务会拽着进程不退出（表现为「停不掉」）。这里收到 SIGINT/SIGTERM
    # 直接关停调度循环与线程池并 os._exit，契合项目「退出走 SIGTERM、无需 atexit 收尾」的设计。
    def _graceful_exit(signum, frame):
        logger.warning("🛑 [系统] 收到终止信号(%s)，正在退出...", signum)
        try:
            shutdown()
        except Exception:
            pass
        logging.shutdown()
        os._exit(0)

    signal.signal(signal.SIGINT, _graceful_exit)
    signal.signal(signal.SIGTERM, _graceful_exit)

    start_background_worker()

    # 启动即拉取机器人自身 open_id（群聊 @ 门槛判定用）；失败仅告警、不阻断启动，
    # 此时 FSBOT_OPEN_ID 仍为 None，群聊门槛退化为「仅识别字面 @机器人」。
    try:
        FSBOT_OPEN_ID = feishu.get_bot_open_id()
        if not FSBOT_OPEN_ID:
            logger.warning("⚠️ [启动] 未能获取机器人 open_id，群聊 @ 门槛将退化为仅识别 '@机器人'")
    except Exception as e:
        logger.error("❌ [启动] 获取机器人 open_id 异常: %s", e)

    ws_client = lark.ws.Client(FS_APPID, FS_APPSECRET, event_handler=event_handler)
    logger.info("🌐 [系统] WebSocket 长连接已建立，等待事件推送...")
    try:
        ws_client.start()
    except (KeyboardInterrupt, SystemExit):
        logger.warning("🛑 [系统] 主线程终止，正在退出...")
        try:
            shutdown()
        except Exception:
            pass
        logging.shutdown()
        os._exit(0)
