import os
import sys
import time
import json
import logging
import threading
import re
import uuid as _uuid
import requests
import lark_oapi as lark
from requests_toolbelt import MultipartEncoder

from config import FS_APPID, FS_APPSECRET, FS_CLOUD_DOC_FOLDER_TOKEN, FS_ADMIN_OPENID
from utils.text_util import split_long_text

# ==========================================
# PyInstaller 打包后 certifi 证书路径修复
# ==========================================
# 说明：certifi 打包到 exe 后，cacert.pem 被提取到 sys._MEIPASS 下，
#       但 certifi.where() 返回的路径拼接方式在 frozen 环境失效，
#       导致所有 HTTPS 请求抛出 "Could not find a suitable TLS CA certificate bundle"。
#       此处全局设置 SSL_CERT_FILE 环境变量，使 OpenSSL / requests 直接用正确路径。
if getattr(sys, 'frozen', False):
    _cert_paths = [
        os.path.join(sys._MEIPASS, 'certifi', 'cacert.pem'),
        os.path.join(sys._MEIPASS, 'certifi', 'certifi', 'cacert.pem'),
    ]
    for _cp in _cert_paths:
        if os.path.exists(_cp):
            os.environ['SSL_CERT_FILE'] = _cp
            os.environ['REQUESTS_CA_BUNDLE'] = _cp
            logging.getLogger("feishu").debug("🔐 已修复 frozen 环境证书路径: %s", _cp)
            break

logger = logging.getLogger("feishu")

class FeishuClient:
    """
    统一的飞书 API 交互工具类
    融合了官方 SDK (发消息/卡片) 与 REST API (多媒体上传/下载)
    """
    FEISHU_API_BASE = "https://open.feishu.cn/open-apis"

    def __init__(self):
        self.sdk = lark.Client.builder() \
            .app_id(FS_APPID) \
            .app_secret(FS_APPSECRET) \
            .log_level(lark.LogLevel.WARNING) \
            .build()
        
        self._token_cache = None
        self._token_expire = 0
        self._token_lock = threading.Lock()  # 保护 token 缓存读写，避免多线程并发刷新/读取竞态
        self.session = requests.Session()

        # 机器人自身 open_id（群聊 @ 门槛判定用），启动时拉取并缓存
        self._bot_open_id = None

    def _build_send_url(self, receive_id: str) -> str:
        """根据 receive_id 前缀自动拼接消息发送 URL"""
        recv_type = "open_id" if receive_id.startswith("ou_") else "chat_id"
        return f"{self.FEISHU_API_BASE}/im/v1/messages?receive_id_type={recv_type}"

    def _build_auth_headers(self) -> dict:
        """构建带 Authorization 和 Content-Type 的通用 headers"""
        return {
            "Authorization": f"Bearer {self.get_token()}",
            "Content-Type": "application/json; charset=utf-8",
        }

    def get_token(self, force: bool = False) -> str | None:
        """获取飞书 tenant_access_token (带缓存机制，具备自愈能力，线程安全)

        - 缓存有效期采用飞书返回的 expire 字段（预留 5 分钟余量），而非硬编码 6900 秒。
        - 获取失败时不清空已有缓存、也不设置过期时间，使下次调用能立即重试，
          避免长期缓存一个失效 token。
        - force=True 时忽略缓存，强制重新获取（用于探测到 token 失效后的刷新重试）。
        - 全程持 _token_lock（双重检查），避免多线程并发刷新/读取导致竞态
          （重复取 token、或一线程刚清空缓存另一线程正用旧 token 发请求）。
        """
        # 快速路径：未强制且命中有效缓存，无需加锁
        if not force and self._token_cache and time.time() < self._token_expire:
            return self._token_cache

        with self._token_lock:
            # 双重检查：加锁后可能已被其它线程刷新过
            if not force and self._token_cache and time.time() < self._token_expire:
                return self._token_cache

            url = f"{self.FEISHU_API_BASE}/auth/v3/tenant_access_token/internal"
            payload = {"app_id": FS_APPID, "app_secret": FS_APPSECRET}
            try:
                resp = self.session.post(url, json=payload, timeout=5).json()
            except Exception as e:
                logger.error("❌ [FeishuClient] 获取 token 异常: %s", e)
                # 网络瞬时故障：保留旧 token 继续用，不刷新过期时间，下次到期再重试
                return self._token_cache

            if resp.get("code") == 0 and resp.get("tenant_access_token"):
                self._token_cache = resp["tenant_access_token"]
                expire = int(resp.get("expire", 7200))  # 飞书默认 7200 秒
                # 预留 5 分钟安全余量，避免恰好踩在过期边界
                self._token_expire = time.time() + max(expire - 300, 60)
                logger.info("🔑 [FeishuClient] tenant_access_token 已刷新，约 %d 秒后过期", expire - 300)
                return self._token_cache

            logger.error("❌ [FeishuClient] 获取 token 失败: %s", resp)
            # 失败：清空缓存，使下次调用立即重试，避免长期缓存失效 token
            self._token_cache = None
            self._token_expire = 0
            return None

    def get_bot_open_id(self) -> str | None:
        """获取机器人自身 open_id（群聊 @ 门槛判定用）。带缓存，失败返回 None。

        飞书 bot/v3/info 返回 bot.open_id（机器人在飞书里的 open_id）；
        群消息中 @ 机器人的原文格式为 '@_user_<bot_open_id>'，据此判断是否 @ 到本机器人。
        取不到时不缓存、下次重试，不阻断其它功能。
        """
        if self._bot_open_id:
            return self._bot_open_id
        url = f"{self.FEISHU_API_BASE}/bot/v3/info"
        resp = self._authed_request("GET", url, timeout=5)
        if resp is None:
            logger.error("❌ [FeishuClient] 获取 bot 信息请求失败")
            return None
        try:
            data = resp.json()
        except Exception as e:
            logger.error("❌ [FeishuClient] bot 信息响应解析失败: %s", e)
            return None
        if data.get("code") != 0:
            logger.error("❌ [FeishuClient] 获取 bot 信息失败: %s", data)
            return None
        bot_oid = (data.get("bot") or {}).get("open_id")
        if bot_oid:
            self._bot_open_id = bot_oid
            logger.info("🤖 [FeishuClient] 已获取机器人自身 open_id: %s", bot_oid)
        else:
            logger.warning("⚠️ [FeishuClient] bot 信息未包含 open_id: %s", data)
        return bot_oid

    def _authed_request(self, method: str, url: str, **kwargs) -> "requests.Response | None":
        """带 token 失效自动刷新的通用请求封装（文本/卡片/文件等所有接口复用）。

        检测到 99991663 (Invalid access token) 时，强制刷新 token 并用新 token 重试一次。
        返回 requests.Response 对象（调用方自行解析 .json() / .content）；
        异常 / 连接失败返回 None。
        """
        headers = self._build_auth_headers()
        if "headers" in kwargs:
            headers.update(kwargs.pop("headers"))
        try:
            resp = self.session.request(method, url, headers=headers, **kwargs)
        except Exception as e:
            logger.error("❌ [FeishuClient] 请求异常: %s", e)
            return None

        # token 失效：强制刷新并重试一次（get_token 内部加锁，刷新后重建 headers）
        if self._is_token_invalid(resp):
            logger.warning("🔄 [FeishuClient] 检测到 token 失效，刷新后重试一次")
            self.get_token(force=True)
            headers = self._build_auth_headers()
            try:
                resp = self.session.request(method, url, headers=headers, **kwargs)
            except Exception as e:
                logger.error("❌ [FeishuClient] 重试请求异常: %s", e)
                return None

        return resp

    @staticmethod
    def _is_token_invalid(resp: "requests.Response") -> bool:
        """判断响应是否为 token 失效（99991663）。非 JSON / 无 code 字段视为正常。"""
        try:
            data = resp.json()
        except Exception:
            return False
        return isinstance(data, dict) and data.get("code") == 99991663

    def _do_request(self, url: str, payload: dict, method: str = "post") -> dict | None:
        """带 token 失效自动刷新的 JSON 请求封装（文本/卡片发送等使用）。"""
        resp = self._authed_request(method, url, json=payload, timeout=5)
        if resp is None:
            return None
        try:
            return resp.json()
        except Exception as e:
            logger.error("❌ [FeishuClient] 响应解析失败: %s", e)
            return None

    # ==========================================
    # 表情互动模块
    # ==========================================
    def add_reaction(self, message_id: str, emoji_type: str = "WITTY"):
        """对指定消息添加表情回复 (reaction)
        
        Args:
            message_id: 飞书消息 ID
            emoji_type: 表情类型，默认 WITTY（😏）
            常见表情：WITTY, OK, HEART, THUMBSUP, THUMBSDOWN, COMPLIMENT 等
        """
        url = f"{self.FEISHU_API_BASE}/im/v1/messages/{message_id}/reactions"
        headers = self._build_auth_headers()
        payload = {"reaction_type": {"emoji_type": emoji_type}}
        
        try:
            response = self.session.post(url, headers=headers, json=payload, timeout=5)
            if response.status_code == 200 and response.json().get("code") == 0:
                logger.info("👍 [FeishuClient] 表情回复成功: %s", emoji_type)
            else:
                logger.error("❌ [FeishuClient] 表情回复失败! %s", response.text)
        except Exception as e:
            logger.error("❌ [FeishuClient] 表情回复异常: %s", e)

    # ==========================================
    # 消息与卡片模块 (调用官方 SDK)
    # ==========================================
    def send_text(self, receive_id: str, text: str):
        """发送纯文本消息 (带 token 失效自愈)"""
        recv_type = "open_id" if receive_id.startswith("ou_") else "chat_id"
        url = self._build_send_url(receive_id)
        payload = {
            "receive_id": receive_id,
            "msg_type": "text",
            "content": json.dumps({"text": text}),
        }
        t0 = time.time()
        data = self._do_request(url, payload, "post")
        if data and data.get("code") == 0:
            logger.info("⚡ [FeishuClient] 文本发送完毕，耗时: %.3f 秒", time.time() - t0)
        elif data is not None:
            logger.error("❌ [FeishuClient] 发送文本失败! recv_type=%s recv=%s err=%s",
                         recv_type, receive_id, data)

    def send_card(self, receive_id: str, card_content: dict) -> bool:
        """发送交互式卡片消息 (带 token 失效自愈)"""
        recv_type = "open_id" if receive_id.startswith("ou_") else "chat_id"
        url = self._build_send_url(receive_id)
        payload = {
            "receive_id": receive_id,
            "msg_type": "interactive",
            "content": json.dumps(card_content),
        }
        t0 = time.time()
        data = self._do_request(url, payload, "post")
        if data and data.get("code") == 0:
            logger.info("⚡ [FeishuClient] 卡片发送极速完成，耗时: %.3f 秒", time.time() - t0)
            return True
        elif data is not None:
            logger.error("❌ [FeishuClient] 发送卡片失败! recv_type=%s recv=%s err=%s",
                         recv_type, receive_id, data)
            if "ErrMsg: card table number over limit" in str(data):
                self.send_text(receive_id, f"卡片内容超长，将直接返回源信息。\n\n{card_content}")
        return False

    def send_card_with_id(self, receive_id: str, card_content: dict) -> str | None:
        """发送交互式卡片并返回 message_id（用于后续流式 patch 更新）。

        Returns:
            message_id 字符串；失败返回 None
        """
        url = self._build_send_url(receive_id)
        payload = {
            "receive_id": receive_id,
            "msg_type": "interactive",
            "content": json.dumps(card_content),
        }
        t0 = time.time()
        data = self._do_request(url, payload, "post")
        if data and data.get("code") == 0:
            msg_id = data.get("data", {}).get("message_id")
            logger.info("⚡ [FeishuClient] 卡片发送极速完成，耗时: %.3f 秒, msg_id=%s", time.time() - t0, msg_id)
            return msg_id
        elif data is not None:
            logger.error("❌ [FeishuClient] 发送卡片失败! %s", data)
            if "ErrMsg: card table number over limit" in str(data):
                self.send_text(receive_id, f"卡片内容超长，将直接返回源信息。\n\n{card_content}")
        return None

    def patch_card(self, message_id: str, card_content: dict):
        """更新已发出的卡片内容（流式刷新用，带 token 失效自愈）"""
        url = f"{self.FEISHU_API_BASE}/im/v1/messages/{message_id}"
        payload = {
            "content": json.dumps(card_content),
        }
        t0 = time.time()
        data = self._do_request(url, payload, "patch")
        if data and data.get("code") == 0:
            logger.info("⚡ [FeishuClient] 卡片更新完毕，耗时: %.3f 秒", time.time() - t0)
        elif data is not None:
            logger.error("❌ [FeishuClient] 更新卡片失败! %s", data)

    def send_report_template_card(self, args: list, card_type: str, chat_id: str):
        """发送旧版业务的报表模板卡片 (完全继承自原 FS_report_bot.py)"""
        keys_private = ('sales', 'csm', 'technical', 'seniorAccounts', 'deadTime', 'companyName', 'serviceNo', 'customerNo', 'deploytime', 'deployer', 'deploymode', 'deployarch', 'deploymethod', 'deploylocationtype', 'deployserverconfig', 'remark')
        keys_public = ('companyName', 'postTime', 'sales', 'csm', 'technical', 'seniorAccounts', 'deadTime', 'totalApplication', 'newappimg', 'runappimg')
        
        keys = keys_private if card_type == "private" else keys_public
        template_variable = dict(zip(keys, args))
        template_id = "AAqtO20R0en2s" if card_type == "private" else "AAqtO2m84rjdv"

        card_content = {
            "type": "template",
            "data": {
                "template_id": template_id,
                "template_variable": template_variable
            }
        }
        logger.info("💬 [FeishuClient] 准备发送报表卡片: %s", template_variable.get('companyName', ''))
        self.send_card(chat_id, card_content)

    def send_long_card(self, receive_id: str, text: str, max_len: int = 4500,
                       template: str = "purple", title: str = "🤖 需求分析",
                       footer: str = "", config: dict | None = None) -> None:
        """长文本自动分片并以交互卡片发送（默认紫色，按换行边界断开）。

        - 复用 utils.text_util.split_long_text 的切分算法；
        - footer 仅追加到末片，避免每片都刷屏；
        - 多片时标题带 (i/total)；
        - 单张卡片发送失败仅记录警告，不影响后续分片（容错）。

        Args:
            receive_id: open_id 或 chat_id
            text: 待发送的长文本
            max_len: 单卡最大字符数
            template: 卡片 header 配色
            title: 卡片标题（多片时自动追加序号）
            footer: 仅末片追加的脚注
            config: 可选卡片级 config（如 {"update_multi": True}）
        """
        if not text:
            return
        chunks = split_long_text(text, max_len)
        total = len(chunks)
        for i, chunk in enumerate(chunks, 1):
            is_last = (i == total)
            chunk_title = f"{title} ({i}/{total})" if total > 1 else title
            content = chunk + (footer if is_last else "")
            card = {
                "schema": "2.0",
                "header": {"template": template, "title": {"content": chunk_title, "tag": "plain_text"}},
                "body": {"elements": [{"tag": "markdown", "content": content}]},
            }
            if config:
                card["config"] = config
            try:
                self.send_card(receive_id, card)
            except Exception as e:
                logger.warning("⚠️ [FeishuClient] 长卡片分片 %s/%s 发送失败: %s", i, total, e)

    # ==========================================
    # 文件与多媒体模块 (调用 REST API)
    # ==========================================
    def upload_image(self, img_path: str) -> str:
        """上传图片并返回 image_key（带 token 失效自愈）"""
        url = f"{self.FEISHU_API_BASE}/im/v1/images"
        filename = os.path.basename(img_path)
        with open(img_path, 'rb') as f:
            form = {'image_type': 'message', 'image': (filename, f, 'image/jpeg')}
            multi_form = MultipartEncoder(form)
            headers = {'Content-Type': multi_form.content_type}
            response = self._authed_request("POST", url, data=multi_form, headers=headers, timeout=15)
        if response is None:
            logger.error("❌ [FeishuClient] 上传图片请求失败")
            return ""
        try:
            data = response.json()
        except Exception:
            logger.error("❌ [FeishuClient] 上传图片响应解析失败: %s", response.text)
            return ""
        if data.get("code") == 0 and data.get("msg") == 'success':
            media_id = data["data"]["image_key"]
            logger.info("✅ [FeishuClient] 图片上传完毕: %s,media_id:%s", filename, media_id)
            return media_id
        else:
            logger.error("❌ [FeishuClient] 上传图片失败: %s", data)
            return ""

    def download_excel(self, message_id: str, file_key: str, save_path: str) -> str:
        """下载飞书会话中的 Excel 文件（带 token 失效自愈）"""
        url = f"{self.FEISHU_API_BASE}/im/v1/messages/{message_id}/resources/{file_key}"
        logger.info("⏳ [FeishuClient] 正在下载 Excel 文件...")
        response = self._authed_request("GET", url, params={"type": "file"}, timeout=30)
        if response is not None and response.status_code == 200:
            with open(save_path, "wb") as f:
                f.write(response.content)
            return save_path
        logger.error("❌ [FeishuClient] 下载 Excel 失败: %s", response)
        return None

    # ==========================================
    # Markdown → 云文档 共享转换（agent 产物 / 用户上传）
    # ==========================================
    def download_text_from_url(self, url: str, timeout: int = 60) -> str:
        """下载文本类资源（如 agent 产出的 md 文件）内容。"""
        resp = requests.get(url, timeout=timeout)
        resp.raise_for_status()
        # md 多为 utf-8；优先用 apparent_encoding 探测，回落 utf-8
        resp.encoding = resp.apparent_encoding or 'utf-8'
        return resp.text

    def download_message_file_text(self, message_id: str, file_key: str,
                                   timeout: int = 30) -> str | None:
        """下载会话中上传的文件并以文本返回（用于用户上传的 .md）。"""
        url = f"{self.FEISHU_API_BASE}/im/v1/messages/{message_id}/resources/{file_key}"
        response = self._authed_request("GET", url, params={"type": "file"}, timeout=timeout)
        if response is not None and response.status_code == 200:
            return response.content.decode("utf-8", errors="replace")
        logger.error("❌ [FeishuClient] 下载消息文件失败: %s", response)
        return None

    def _write_docx_and_notify(self, title: str, md_content: str, open_id: str) -> bool:
        """MD 内容已就绪：写云文档并通知用户。成功返回 True。"""
        try:
            doc_id = self.write_markdown_to_docx(title, md_content, open_id=open_id)
        except Exception as e:
            logger.error("❌ [FeishuClient] 写云文档失败(%s): %s", title, e)
            return False
        if not doc_id:
            return False
        doc_url = f"https://feishu.cn/docx/{doc_id}"
        self.send_text(open_id, f"📄 已生成云文档报告：{title}\n{doc_url}")
        logger.info("✅ [FeishuClient] md 已写入云文档: %s -> %s", title, doc_url)
        return True

    def material_to_docx(self, mat: dict, open_id: str) -> bool:
        """把 agent 产出的 md 报告写入飞书云文档（供 on_material 回调复用）。

        仅处理 .md；非 md / 下载失败 / 内容为空 / 写云文档失败均返回 False，
        由调用方退回发原 md 链接兜底。
        """
        url = mat.get('url') or ''
        fname = mat.get('filename') or ''
        if not (fname.lower().endswith('.md') or '.md' in url.lower()):
            return False
        if not url:
            return False
        try:
            md_content = self.download_text_from_url(url)
        except Exception as e:
            logger.error("❌ [FeishuClient] 下载 md 失败(%s): %s", url, e)
            return False
        if not md_content or not md_content.strip():
            logger.error("❌ [FeishuClient] md 内容为空，跳过云文档写入(%s)", url)
            return False
        title = re.sub(r'\.md$', '', fname, flags=re.IGNORECASE) or fname
        return self._write_docx_and_notify(title, md_content, open_id)

    def file_to_docx(self, message_id: str, file_key: str, filename: str,
                     open_id: str) -> bool:
        """把用户上传的 .md 文件写入飞书云文档。非 .md / 下载或写入失败返回 False。"""
        if not (filename or '').lower().endswith('.md'):
            return False
        try:
            md_content = self.download_message_file_text(message_id, file_key)
        except Exception as e:
            logger.error("❌ [FeishuClient] 下载上传 md 失败: %s", e)
            return False
        if not md_content or not md_content.strip():
            logger.error("❌ [FeishuClient] 上传 md 内容为空，跳过云文档写入")
            return False
        title = re.sub(r'\.md$', '', filename, flags=re.IGNORECASE) or filename
        return self._write_docx_and_notify(title, md_content, open_id)

    # ==========================================
    # 云文档 (docx) 模块
    # ==========================================
    def create_docx_document(self, title: str | None = None,
                             folder_token: str | None = None,
                             force_root: bool = False) -> str | None:
        """创建一篇 docx 类型的飞书云文档（带 token 失效自愈）。

        对应接口：POST /open-apis/docx/v1/documents
        （server-docs/docs/docs/docx-v1/document/create）
        - 鉴权：tenant_access_token（复用 _do_request）；
        - 该接口只支持指定标题，不支持带内容创建，内容需后续用「创建块」接口写入；
        - folder_token 为空且非强制根目录时，默认取 config.FS_CLOUD_DOC_FOLDER_TOKEN；
          tenant_access_token 只能指定应用自建的文件夹（否则报 1770040 无权限）。

        Args:
            title: 文档标题（纯文本，1~800 字符），不传则为无标题文档
            folder_token: 目标文件夹 Token，不传/传空则取 config 默认值、再为空则放根目录
            force_root: True 时忽略 folder_token，强制创建到根目录（用于排除文件夹权限问题）

        Returns:
            成功返回 document_id，失败返回 None
        """
        if force_root:
            folder_token = None
        elif not folder_token:
            folder_token = FS_CLOUD_DOC_FOLDER_TOKEN
        url = f"{self.FEISHU_API_BASE}/docx/v1/documents"
        payload: dict = {}
        if title:
            payload["title"] = title
        if folder_token:
            payload["folder_token"] = folder_token

        logger.info("⏳ [FeishuClient] 正在创建云文档: title=%s, folder=%s",
                    title, folder_token or "(根目录)")
        data = self._do_request(url, payload, "post")
        if data and data.get("code") == 0:
            doc = (data.get("data") or {}).get("document") or {}
            document_id = doc.get("document_id")
            logger.info("✅ [FeishuClient] 云文档创建成功: document_id=%s", document_id)
            return document_id
        logger.error("❌ [FeishuClient] 创建云文档失败: %s", data)
        return None

    def grant_doc_read_permission(self, document_id: str, open_id: str) -> bool:
        """给新建的云文档授予接收者(open_id)只读权限，否则用户点链接会「无权限」。

        对应 drive/v1/permissions/{token}/members（tenant_access_token 鉴权）：
        - token = document_id（docx 文档 token 即 document_id），query type=docx；
        - body: member_type=openid, member_id=open_id, perm=view；
        - tenant_access_token 模式下不能传 need_notification（否则报错）。
        """
        if not document_id or not open_id:
            return False
        if not open_id.startswith("ou_"):
            logger.warning("⚠️ [FeishuClient] 授权跳过：open_id 非 ou_ 开头（可能不是个人用户）: %s", open_id)
            return False
        url = f"{self.FEISHU_API_BASE}/drive/v1/permissions/{document_id}/members"
        params = {"type": "docx"}
        payload = {"member_type": "openid", "member_id": open_id, "perm": "view"}
        headers = {"Content-Type": "application/json; charset=utf-8"}
        resp = self._authed_request("POST", url, json=payload, params=params, headers=headers, timeout=30)
        if resp is None:
            logger.error("❌ [FeishuClient] 云文档授权请求失败: doc=%s, open_id=%s", document_id, open_id)
            return False
        try:
            data = resp.json()
        except Exception:
            logger.error("❌ [FeishuClient] 云文档授权响应解析失败: %s", resp.text)
            return False
        if data.get("code") == 0:
            logger.info("✅ [FeishuClient] 已授予云文档只读权限: doc=%s -> %s", document_id, open_id)
            return True
        logger.error("❌ [FeishuClient] 授予云文档权限失败: %s", data)
        return False

    def convert_markdown_to_blocks(self, content: str,
                                    content_type: str = "markdown") -> list | None:
        """将 Markdown/HTML 内容转换为文档块（飞书 docx v1 转换接口）。

        对应接口：POST /open-apis/docx/v1/documents/blocks/convert
        （server-docs/docs/docs/docx-v1/document/convert）
        - 鉴权：tenant_access_token（复用 _authed_request，显式带 charset=utf-8）；
        - content_type: "markdown" 或 "html"；content 为待转换文本（≤10485760 字符）；
        - 返回 data.data.blocks（块数组，结构可直接作为「创建嵌套块」的 children 入参）。

        Args:
            content: Markdown/HTML 文本
            content_type: "markdown"（默认）或 "html"

        Returns:
            成功返回块数组（list[dict]），失败返回 None
        """
        url = f"{self.FEISHU_API_BASE}/docx/v1/documents/blocks/convert"
        payload = {"content_type": content_type, "content": content}
        headers = {"Content-Type": "application/json; charset=utf-8"}
        resp = self._authed_request("POST", url, json=payload, headers=headers, timeout=60)
        if resp is None:
            return None
        try:
            data = resp.json()
        except Exception as e:
            logger.error("❌ [FeishuClient] 转换接口响应解析失败: %s", e)
            return None
        if data.get("code") == 0:
            blocks = ((data.get("data") or {}).get("blocks")) or []
            logger.info("✅ [FeishuClient] Markdown 转换成功，得到 %d 个块", len(blocks))
            return blocks
        logger.error("❌ [FeishuClient] Markdown 转换失败: %s", data)
        return None

    @staticmethod
    def _clean_block_for_descendant(block: dict) -> dict:
        """清洗单个块供 descendant 接口使用。

        convert 返回的块已是「临时 block_id + children 用 id 引用」的结构，正好契合
        descendant 接口的 descendants 数组。这里只需剔除只读/冗余字段：
        - parent_id（创建时无需传）
        - merge_info（表格只读属性，传入会报 177xxxx）
        - table.cells（与 children 重复引用单元格，传多余字段易报错，删除由 children 承载）
        - table.property.merge_info
        注意：table_cell 保持 ``{}`` 空对象即可（飞书不要求 property）；block_type 为 int，
        与 convert 返回值一致，无需改动。
        """
        nb = {k: v for k, v in block.items() if k != "parent_id"}
        nb.pop("merge_info", None)
        tbl = nb.get("table")
        if isinstance(tbl, dict):
            tbl.pop("merge_info", None)
            tbl.pop("cells", None)
            prop = tbl.get("property")
            if isinstance(prop, dict):
                prop.pop("merge_info", None)
        return nb

    @staticmethod
    def _rebuild_hierarchy(blocks: list) -> list:
        """重建 convert 扁平输出的文档层级结构。

        **根因**：飞书 convert 接口返回的块几乎全部为扁平同级（仅表格 type 31→32 保留内部父子），
        标题/正文/引用/代码块等全变成根节点的兄弟节点。直接送入 descendant API 会把所有内容
        塞到文档顶层，导致标题层级丢失、顺序混乱。

        **修复**：用「heading 栈」算法按原始块顺序遍历：
          - 遇到 heading(N) → 弹出栈中层级 ≥ N 的标题 → 入栈；
            若栈深 > 1 则该 heading 成为栈顶前一级的子节点。
          - 遇到非 heading 的孤儿块 → 归入当前栈顶 heading 的 children。
          - 已被其他块引用的块（如表格内部节点）跳过不动。

        Args:
            blocks: convert_markdown_to_blocks 返回的原始扁平块数组

        Returns:
            同一列表引用（原地修改了各块的 children 字段），可直接传给 create_blocks
        """
        # heading block_type → 层级深度（数值越小越顶层）
        HEADING_LEVEL = {3: 1, 4: 2, 5: 3, 6: 4, 7: 5, 8: 6}

        idmap: dict = {}
        referenced: set = set()
        for b in blocks:
            bid = b.get("block_id")
            if not bid or not isinstance(b, dict):
                continue
            idmap[bid] = b
            for c in (b.get("children") or []):
                if isinstance(c, str):
                    referenced.add(c)

        heading_stack: list[tuple[int, str]] = []  # [(level, block_id), ...]
        extra_children: dict[str, list[str]] = {}  # parent_id -> [child_ids]

        for b in blocks:
            bid = b.get("block_id")
            if not bid:
                continue
            bt = b.get("block_type", 0)

            if bt in HEADING_LEVEL:
                level = HEADING_LEVEL[bt]
                # 弹出同层或更深层的旧 heading
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, bid))

                # 有父级 heading 时挂为子节点
                if len(heading_stack) >= 2:
                    extra_children.setdefault(heading_stack[-2][1], []).append(bid)
                # 否则（栈只有自己）保持为根节点
            else:
                # 已有父块的节点不重排（表格内部等）
                if bid in referenced:
                    continue
                # 孤儿块归入当前栈顶 heading
                if heading_stack:
                    extra_children.setdefault(heading_stack[-1][1], []).append(bid)
                # 无 heading 上下文时保持为根

        # 将 extra_children 合并到各父块的 children 列表
        for pid, cids in extra_children.items():
            parent = idmap.get(pid)
            if parent is not None:
                existing = parent.get("children") or []
                parent["children"] = existing + cids

        # 日志：汇报重建效果
        new_root_count = sum(
            1 for b in blocks
            if b.get("block_id") and b.get("block_id") not in referenced
               and b.get("block_id") not in {c for cs in extra_children.values() for c in cs}
        )
        logger.info("🔧 [FeishuClient] 层级重建完成：根块 %d → %d（原 %d 个孤儿已挂入 heading 子树）",
                     sum(1 for b in blocks if b.get("block_id") and b.get("block_id") not in referenced),
                     new_root_count,
                     len(blocks) - len(referenced) - new_root_count)
        return blocks

    # ---------- 自建 Markdown → 飞书 docx 块树转换器 ----------

    @staticmethod
    def _uid() -> str:
        """生成临时 block_id（UUID4 去连字符，短且唯一）。"""
        return _uuid.uuid4().hex

    @staticmethod
    def _make_text_run(content: str, bold: bool = False,
                        italic: bool = False,
                        strikethrough: bool = False) -> dict:
        """构造一个 text_run 元素。"""
        run: dict = {"text_run": {"content": content}}
        style: dict = {}
        if bold:
            style["bold"] = True
        if italic:
            style["italic"] = True
        if strikethrough:
            style["strikethrough"] = True
        if style:
            run["text_run"]["text_element_style"] = style
        return run

    @staticmethod
    def _parse_inline_rich(text: str) -> list[dict]:
        """将一行 Markdown 内联文本转为飞书 rich text elements 列表。

        处理 **粗体**、*斜体*、`行内代码`、~~删除线~~。
        不处理链接/图片（可后续扩展）。
        """
        if not text:
            # 飞书 text_run 类块（text/heading/quote...）要求 elements 至少有一个元素，
            # 空字符串 content 也比空数组安全；否则 elements=[] 会触发 1770041 open schema mismatch。
            return [{"text_run": {"content": ""}}]
        # 简单状态机：按特殊标记切分
        elements: list[dict] = []
        # 正则：按 **..** / *..* / `..` / ~~..~~ 分割
        pattern = r'(\*\*[^*]+\*\*|\*[^*]+\*|`[^`]+`|~~[^~]+~~)'
        parts = re.split(pattern, text)
        for part in parts:
            if not part:
                continue
            if part.startswith("**") and part.endswith("**"):
                elements.append(FeishuClient._make_text_run(part[2:-2], bold=True))
            elif part.startswith("*") and part.endswith("*"):
                elements.append(FeishuClient._make_text_run(part[1:-1], italic=True))
            elif part.startswith("`") and part.endswith("`"):
                elements.append({
                    "text_run": {
                        "content": part[1:-1],
                        "text_element_style": {"inline_code": True}
                    }
                })
            elif part.startswith("~~") and part.endswith("~~"):
                elements.append(FeishuClient._make_text_run(
                    part[2:-2], strikethrough=True))
            else:
                elements.append(FeishuClient._make_text_run(part))
        # 合并相邻同风格 run（避免碎片化）
        merged: list[dict] = []
        for el in elements:
            if (merged and el.get("text_run")
                    and not el["text_run"].get("text_element_style")
                    and merged[-1].get("text_run")
                    and not merged[-1]["text_run"].get("text_element_style")):
                merged[-1]["text_run"]["content"] += el["text_run"]["content"]
            else:
                merged.append(el)
        return merged if elements else [FeishuClient._make_text_run(text or "")]

    @staticmethod
    def _parse_md_to_blocks(md_content: str) -> list[dict]:
        """自建 Markdown 解析器 → 飞书 docx 块树。

        **完全绕开 convert API**：逐行状态机扫描 md 文本，按阅读顺序构建嵌套块树。
        支持元素：heading(1-6) / 正文段落 / 引用块 / 代码块 / 表格 / 分隔线 /
                 无序列表(-/*) / 有序列表(数字.) / todo(-[ ]/-[x]) / callout(>[!...])。

        Args:
            md_content: Markdown 原文

        Returns:
            根级块列表（每块含 block_id + block_type + property + children），
            可直接展平后送入 descendant 接口。
        """
        lines = md_content.split("\n")
        n = len(lines)

        # ---- 工具函数 ----
        root_blocks: list[dict] = []          # 最终根级块
        heading_stack: list[tuple[int, dict]] = []  # [(level, block), ...]

        def _add_to_tree(block: dict):
            """把块挂到当前 heading 栈顶或根级。始终将块对象加入 root_blocks 以便展平。"""
            if heading_stack:
                heading_stack[-1][1].setdefault("children", []).append(block["block_id"])
            root_blocks.append(block)  # ★ 始终加入，确保 create_blocks 的 idmap 能找到
            return block

        def _pop_heading(level: int):
            """弹出 ≥ level 的 heading。"""
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()

        def _emit_table_block(rows: list, ncols: int):
            """把一组表格行（已含表头）构建为 1 个 table 块 + 单元格块，挂入树。"""
            tbid = FeishuClient._uid()
            cell_blocks: list[dict] = []
            cell_ids: list[str] = []
            for row_cells in rows:
                # 行内单元格不足/超出列数时按 ncols 补齐或截断，保证表格结构合法
                norm = (list(row_cells) + [""] * ncols)[:ncols]
                for cell_text in norm:
                    cid = FeishuClient._uid()
                    cblock: dict = {
                        "block_id": cid,
                        "block_type": 32,  # table_cell
                        "table_cell": {},
                        "children": [],
                    }
                    tid = FeishuClient._uid()
                    tblock: dict = {
                        "block_id": tid,
                        "block_type": 2,  # text（单元格内容）
                        "text": {
                            "elements": FeishuClient._parse_inline_rich(cell_text),
                            "style": {},
                        },
                        "children": [],
                    }
                    cblock["children"] = [tid]
                    cell_blocks.append(cblock)
                    cell_blocks.append(tblock)
                    cell_ids.append(cid)
            tbl_block: dict = {
                "block_id": tbid,
                "block_type": 31,  # table
                "table": {
                    "property": {
                        "row_size": len(rows),
                        "column_size": ncols,
                    },
                },
                "children": cell_ids,
            }
            _add_to_tree(tbl_block)
            for cb in cell_blocks:
                root_blocks.append(cb)

        i = 0
        while i < n:
            line = lines[i]
            stripped = line.strip()

            # ── 空行跳过 ──
            if not stripped:
                i += 1
                continue

            # ════════════ Heading (# ~ ######) ════════════
            hm = re.match(r'^(#{1,6})\s+(.+)$', stripped)
            if hm:
                hlevel = len(hm.group(1))
                htext = hm.group(2).strip()
                _pop_heading(hlevel)
                bid = FeishuClient._uid()
                hblock: dict = {
                    "block_id": bid,
                    "block_type": 2 + hlevel,  # H1=3 … H6=8
                    f"heading{hlevel}": {
                        "style": {},
                        "elements": FeishuClient._parse_inline_rich(htext or ""),
                    },
                    "children": [],
                }
                _add_to_tree(hblock)
                heading_stack.append((hlevel, hblock))
                i += 1
                continue

            # ════════════ 代码块 (```lang ... ```) ════════════
            if re.match(r'^```(\w*)\s*$', stripped):
                lang = re.match(r'^```(\w*)', stripped).group(1) or ""
                code_lines: list[str] = []
                i += 1
                while i < n and not re.match(r'^```\s*$', lines[i].strip()):
                    code_lines.append(lines[i])
                    i += 1
                # i 指向结束的 ```
                cbid = FeishuClient._uid()
                # 语言名→整数映射（飞书 code.style.language 枚举 1-72）
                _LANG_MAP = {
                    "": 0, "text": 1, "python": 11, "java": 13, "javascript": 14,
                    "typescript": 15, "go": 18, "rust": 19, "sql": 22, "shell": 23,
                    "bash": 23, "sh": 23, "json": 24, "yaml": 25, "yml": 25,
                    "html": 27, "css": 28, "xml": 29, "markdown": 30,
                    "mermaid": 1, "c": 3, "cpp": 4, "csharp": 5, "php": 16,
                    "ruby": 17, "swift": 20, "kotlin": 21, "r": 26,
                    "diff": 31, "ini": 32, "toml": 33,
                }
                lang_int = _LANG_MAP.get(lang.lower(), 0) if lang else 0
                cblock: dict = {
                    "block_id": cbid,
                    "block_type": 14,  # code（代码块）
                    "code": {
                        "style": {"language": lang_int} if lang_int else {},
                        "elements": [{
                            "text_run": {
                                "content": "\n".join(code_lines),
                            }
                        }],
                    },
                    "children": [],
                }
                _add_to_tree(cblock)
                i += 1
                continue

            # ════════════ 引用块 (> ...) ════════════
            if stripped.startswith(">"):
                quote_lines: list[str] = []
                while i < n and (lines[i].strip().startswith(">")
                                  or (lines[i].strip() == "" and i + 1 < n
                                      and lines[i + 1].strip().startswith(">"))):
                    ql = lines[i].strip()
                    if ql.startswith(">"):
                        quote_lines.append(ql[1:].strip() if len(ql) > 1 else "")
                    elif quote_lines:
                        quote_lines.append("")
                    i += 1
                # 引用块：飞书标准结构为 quote.elements 承载内容 + style（飞书要求 elements 必填，见 99992402）。
                qtext = "\n".join(q for q in quote_lines if q != "")
                qbid = FeishuClient._uid()
                qblock: dict = {
                    "block_id": qbid,
                    "block_type": 15,  # quote（引用）
                    "quote": {
                        "style": {},
                        "elements": FeishuClient._parse_inline_rich(qtext),
                    },
                    "children": [],
                }
                _add_to_tree(qblock)
                continue

            # ════════════ 分割线 (--- / *** / ___) ════════════
            if re.match(r'^-{3,}\s*$|^\*{3,}\s*$|^_{3,}\s*$', stripped):
                dbid = FeishuClient._uid()
                dblock: dict = {
                    "block_id": dbid,
                    "block_type": 22,  # divider（分割线）
                    "divider": {},
                    "children": [],
                }
                _add_to_tree(dblock)
                i += 1
                continue

            # ════════════ 表格 (| col | ...) ════════════
            if stripped.startswith("|") and "|" in stripped[1:]:
                tbl_rows: list[list[str]] = []
                while i < n and lines[i].strip().startswith("|"):
                    row_str = lines[i].strip()
                    cells = [c.strip() for c in row_str.split("|")[1:-1]]
                    # 跳过分隔行 (|---|---|)
                    if all(re.match(r'^:?-+:?$', c.strip()) for c in cells if c.strip()):
                        i += 1
                        continue
                    tbl_rows.append(cells)
                    i += 1
                if tbl_rows:
                    ncols = max(len(r) for r in tbl_rows) if tbl_rows else 0
                    # 单张表块数 = 1(表块) + 2*R*C(每单元格=table_cell+text)。
                    # 飞书 descendant 接口单次 descendants 上限 1000，留安全余量按
                    # 500 拆分：每张表最多 ~249/(列数) 行，避免写块报 99992402。
                    max_rows = max(1, (500 - 1) // (2 * ncols)) if ncols else 1
                    # 首片含表头行；后续片为纯数据续接（不重复表头，保持一张逻辑表观感）
                    for start in range(0, len(tbl_rows), max_rows):
                        chunk = tbl_rows[start:start + max_rows]
                        if chunk:
                            _emit_table_block(chunk, ncols)
                continue

            # ════════════ 无序列表 (- item / * item) ════════════
            ul_match = re.match(r'^[-*]\s+(?:\[( |x)\]\s+)?(.+)$', stripped)
            if ul_match:
                is_todo = ul_match.group(1) is not None
                done = ul_match.group(1) == "x" if is_todo else False
                items: list[tuple[str, bool]] = []
                while i < n:
                    s = lines[i].strip()
                    if not s:
                        break
                    im = re.match(r'^[-*]\s+(?:\[( |x)\]\s+)?(.+)$', s)
                    if im:
                        it_is_todo = im.group(1) is not None
                        it_done = im.group(1) == "x" if it_is_todo else False
                        items.append((im.group(2).strip(), it_done))
                        i += 1
                    else:
                        break
                # bullet/todo：飞书标准结构为 elements 承载内容 + style（无 children）。
                for itxt, idone in items:
                    iid = FeishuClient._uid()
                    rich = FeishuClient._parse_inline_rich(itxt)
                    if is_todo:
                        iblock: dict = {
                            "block_id": iid,
                            "block_type": 17,  # todo
                            "todo": {
                                "style": {"done": idone},
                                "elements": rich,
                            },
                            "children": [],
                        }
                    else:
                        iblock = {
                            "block_id": iid,
                            "block_type": 12,  # bullet（无序列表项）
                            "bullet": {
                                "style": {"folded": False},
                                "elements": rich,
                            },
                            "children": [],
                        }
                    _add_to_tree(iblock)
                continue

            # ════════════ 有序列表 (1. item) ════════════
            ol_match = re.match(r'^\d+\.\s+(.+)$', stripped)
            if ol_match:
                oitems: list[str] = []
                while i < n:
                    s = lines[i].strip()
                    if not s:
                        break
                    om = re.match(r'^\d+\.\s+(.+)$', s)
                    if om:
                        oitems.append(om.group(1).strip())
                        i += 1
                    else:
                        break
                # 有序列表：飞书标准结构为 elements 承载内容 + style（无 children）。
                for otxt in oitems:
                    oid = FeishuClient._uid()
                    rich = FeishuClient._parse_inline_rich(otxt)
                    oblock: dict = {
                        "block_id": oid,
                        "block_type": 13,  # ordered（有序列表项）
                        "ordered": {
                            "style": {"folded": False},
                            "elements": rich,
                        },
                        "children": [],
                    }
                    _add_to_tree(oblock)
                continue

            # ════════════ 正文段落（兜底） ════════════
            # 收集连续非空非特殊行组成一个段落
            para_lines: list[str] = [stripped]
            i += 1
            while i < n:
                sl = lines[i].strip()
                if not sl:
                    break
                # 如果遇到新元素起始符，停止收集
                if (sl.startswith("#") or sl.startswith(">")
                        or sl.startswith("```") or sl.startswith("|")
                        or sl.startswith("---") or re.match(r'^[-*\d]', sl)
                        or re.match(r'^-{3,}', sl)):
                    break
                para_lines.append(sl)
                i += 1
            para_text = "\n".join(para_lines)
            pbid = FeishuClient._uid()
            pblock: dict = {
                "block_id": pbid,
                "block_type": 2,  # text
                "text": {
                    "elements": FeishuClient._parse_inline_rich(para_text),
                    "style": {},
                },
                "children": [],
            }
            _add_to_tree(pblock)

        # 统计日志
        total = len(root_blocks)
        headings = sum(1 for b in root_blocks if b.get("block_type", 0) in (3, 4, 5, 6, 7, 8))
        logger.info("📝 [FeishuClient] MD 自建解析完成：%d 个根块（%d 个 heading）",
                     total, headings)
        return root_blocks

    def create_blocks(self, document_id: str, blocks: list,
                      max_blocks_per_batch: int = 1000,
                      skip_rebuild: bool = False) -> bool:
        """将块写入目标文档（飞书 docx v1 创建嵌套块 descendant 接口）。

        对应接口：POST /open-apis/docx/v1/documents/{document_id}/blocks/{parent_id}/descendant
        - 官方语义：URL 路径的 ``{parent_id}`` 即**父块真实 id**；文档根节点用 document_id，
          嵌套块用其真实 id（分批写后由响应 ``block_id_relations`` 的
          temporary_block_id -> block_id 映射回填）。
        - 请求体 ``children_id`` = 本批挂到该父块下的**直接子块临时 id**列表（仅第一层）；
          ``descendants`` = 整棵子树（每块带临时 block_id、children 用 id 互相引用），
          父块必须先于子块出现（否则 1770041 open schema mismatch）。
        - ``index=-1`` 表示追加到父块子列表末尾，故按文档正向顺序发送即得正向结构（无需反序）。
        - 单批 descendants 上限 max_blocks_per_batch（默认 1000 = 飞书上限）；超过时先写子块
          占位（空 children）、再递归把各子块自己的子树挂到对应真实父块下，从而保持任意深度的
          正确嵌套与正向顺序。

        Args:
            document_id: 目标文档 ID（来自 create_docx_document）
            blocks: 块数组——可来自 convert_markdown_to_blocks 或 _parse_md_to_blocks
            max_blocks_per_batch: 每批总块数上限，默认 1000（飞书 descendants 上限）
            skip_rebuild: True 时跳过 _rebuild_hierarchy（自建解析器已保证层级正确时使用）

        Returns:
            全部批次成功返回 True，任一失败返回 False
        """
        if not blocks:
            logger.warning("⚠️ [FeishuClient] 无可写入的块")
            return False

        # convert API 返回扁平结构时需重建 heading 层级树；自建解析器已保证顺序则跳过
        if not skip_rebuild:
            self._rebuild_hierarchy(blocks)

        # 计算引用关系与根块（不被任何块引用的块即为文档顶层块）
        referenced: set = set()
        idmap: dict = {}
        children_of: dict = {}
        for b in blocks:
            if not isinstance(b, dict) or not b.get("block_id"):
                continue
            bid = b["block_id"]
            idmap[bid] = b
            kids = [c for c in (b.get("children") or []) if isinstance(c, str)]
            children_of[bid] = kids
            referenced.update(kids)
        # 文档/拓扑顺序索引：保证子块在父块之后出现（飞书 descendant 接口要求
        # 父块先于其子块写入，否则 1770041 open schema mismatch）。
        order = {b["block_id"]: i for i, b in enumerate(blocks)
                 if isinstance(b, dict) and b.get("block_id")}
        roots = [b["block_id"] for b in blocks
                 if isinstance(b, dict) and b.get("block_id") and b["block_id"] not in referenced]
        if not roots:
            logger.error("❌ [FeishuClient] 未找到顶层块（引用关系异常）")
            return False

        # 递归分片写入（正确嵌套 + 正向顺序）：
        # 飞书 descendant 接口官方语义——URL 路径 blocks/{block_id} 的 block_id = 父块真实 id；
        # 文档根节点用 document_id，嵌套块用其真实 id（分批写后由 block_id_relations 回填）。
        # children_id 仅列本批直接子块临时 id，descendants 含整棵子树（父先于子）。
        # index=-1 追加到父块子列表末尾，故正向发送即得正向结构。单批 descendants 上限 1000，
        # 超限时先写子块占位、再递归把各子块子树挂到对应真实父块下，保持任意深度正确嵌套。
        def reachable(ids):
            seen, stack = set(), list(ids)
            while stack:
                cur = stack.pop()
                if cur in seen:
                    continue
                seen.add(cur)
                stack.extend(children_of.get(cur, []))
            return seen

        url_base = f"{self.FEISHU_API_BASE}/docx/v1/documents/{document_id}/blocks"
        headers = {"Content-Type": "application/json; charset=utf-8"}
        ok = True
        call_idx = [0]
        temp_to_real: dict = {}  # 临时 block_id -> 飞书真实 block_id（分批写后回填，供嵌套挂载）

        def _send(parent_real_id, children_id_list, descendant_ids):
            """把 descendant_ids 这批块作为 parent_real_id 的子块写入。

            **飞书 descendant 接口正确语义（官方文档）**：
            - URL 路径 ``blocks/{block_id}/descendant`` 的 block_id = **父块真实 id**
              （文档根节点用 document_id；嵌套块用其真实 id）。
            - 请求体 ``children_id`` = 本批挂到该父块下的**直接子块临时 id**列表（仅第一层，
              更深层级靠 descendants 内的 children 引用，无需写进 children_id）。
            - ``descendants`` = 整棵子树（临时 id 互相引用），父块先于子块。
            - ``index=-1`` 追加到父块子列表末尾，故按正向顺序发送即得正向结构。
            - 响应 ``data.block_id_relations`` 给出 temporary_block_id -> block_id 映射，
              供后续把更深层子树挂到已创建的真实父块下。
            """
            nonlocal ok
            if not descendant_ids:
                return
            # 按文档/拓扑顺序输出：父块先于子块（修复 1770041 写块乱序失败）
            _ordered_ids = sorted(descendant_ids, key=lambda x: order.get(x, 0))
            descendants = [self._clean_block_for_descendant(idmap[i]) for i in _ordered_ids]
            payload = {"index": -1, "children_id": list(children_id_list), "descendants": descendants}
            url = f"{url_base}/{parent_real_id}/descendant?document_revision_id=-1"
            resp = self._authed_request("POST", url, json=payload, headers=headers, timeout=120)
            idx = call_idx[0]
            call_idx[0] += 1
            if resp is None:
                logger.error("❌ [FeishuClient] 写块请求异常（批 %d，%d 块）", idx, len(descendants))
                ok = False
                return
            try:
                data = resp.json()
            except Exception as e:
                logger.error("❌ [FeishuClient] 写块响应解析失败（批 %d）: %s", idx, e)
                ok = False
                return
            if data.get("code") == 0:
                relations = (data.get("data") or {}).get("block_id_relations") or []
                for _rel in relations:
                    _tb = _rel.get("temporary_block_id")
                    _rb = _rel.get("block_id")
                    if _tb and _rb:
                        temp_to_real[_tb] = _rb
                logger.info("✅ [FeishuClient] 写块成功（批 %d，parent=%s，%d 顶层 / %d 总块）",
                            idx, parent_real_id, len(children_id_list), len(descendants))
            else:
                logger.error("❌ [FeishuClient] 写块失败（批 %d）: %s", idx, data)
                # 1770041 = open schema mismatch：全量扫描本批块，找出 schema 可疑块
                if data.get("code") == 1770041:
                    from collections import Counter as _Cnt
                    _cnt = _Cnt(_b.get("block_type") for _b in descendants)
                    logger.error("   ↳ 批 %d 块类型计数: %s", idx, dict(sorted(_cnt.items())))
                    # 全量 dump 到文件，便于离线精确定位
                    try:
                        _dump = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                             "..", f"_failed_batch_{idx}.json")
                        with open(_dump, "w", encoding="utf-8") as _fh:
                            json.dump(descendants, _fh, ensure_ascii=False)
                        logger.error("   ↳ 已 dump 批 %d 完整 payload -> %s", idx, _dump)
                    except Exception as _e:
                        logger.error("   ↳ dump 失败: %s", _e)
                    # 扫描所有块（不 break），收集违规
                    _rich = ("text", "heading1", "heading2", "heading3", "heading4",
                             "heading5", "heading6", "quote", "bullet", "ordered", "todo")
                    _propkey = {2: "text", 3: "heading1", 4: "heading2", 5: "heading3",
                                6: "heading4", 7: "heading5", 8: "heading6", 12: "bullet",
                                13: "ordered", 14: "code", 15: "quote", 17: "todo",
                                22: "divider", 31: "table", 32: "table_cell"}
                    _off = []
                    for _b in descendants:
                        _bt = _b.get("block_type")
                        _pk = _propkey.get(_bt)
                        if _pk is None:
                            _off.append((_b.get("block_id"), f"未知 block_type={_bt}")); continue
                        if _pk not in _b:
                            _off.append((_b.get("block_id"), f"缺属性 {_pk}")); continue
                        _extra = [k for k in _b if k not in ("block_id", "block_type", _pk, "children")]
                        if _extra:
                            _off.append((_b.get("block_id"), f"多余顶层字段 {_extra} bt={_bt}")); continue
                        _prop = _b[_pk]
                        if _pk in _rich:
                            _els = (_prop or {}).get("elements")
                            if not isinstance(_els, list) or not _els:
                                _off.append((_b.get("block_id"), f"{_pk}.elements 空/非法 bt={_bt}")); continue
                            for _el in _els:
                                if not isinstance(_el, dict) or len(_el) != 1:
                                    _off.append((_b.get("block_id"), f"{_pk} 畸形 element {_el!r}")); break
                                _k = next(iter(_el))
                                if _k == "text_run":
                                    _tr = _el["text_run"]
                                    if not isinstance(_tr.get("content"), str):
                                        _off.append((_b.get("block_id"), f"text_run.content 非字符串 {_tr!r}")); break
                                    _st = _tr.get("text_element_style")
                                    if _st is not None and not isinstance(_st, dict):
                                        _off.append((_b.get("block_id"), f"text_element_style 非dict {_st!r}")); break
                        if _bt == 31:
                            _p = (_prop or {}).get("property") or {}
                            _rs, _cs = _p.get("row_size"), _p.get("column_size")
                            if not isinstance(_rs, int) or not isinstance(_cs, int):
                                _off.append((_b.get("block_id"), f"table row/col 非int rs={_rs} cs={_cs}")); continue
                            if _rs * _cs != len(_b.get("children") or []):
                                _off.append((_b.get("block_id"), f"table 单元数 {len(_b.get('children') or [])} != {_rs*_cs}"))
                        if _bt == 32 and len(_b.get("children") or []) != 1:
                            _off.append((_b.get("block_id"), f"cell children {len(_b.get('children') or [])} != 1"))
                    logger.error("   ↳ 批 %d 违规块数: %d", idx, len(_off))
                    for _bid, _msg in _off[:12]:
                        logger.error("      - id=%s : %s", _bid, _msg)
                ok = False

        def _append_children(parent_real_id, child_temps):
            """把 child_temps（临时 id）及其各自子树，作为 parent_real_id 的直接子块写入。

            parent_real_id 是已存在块的**真实 id**（根节点传 document_id，嵌套块传其真实 id）。
            单批 descendants 上限 max_blocks_per_batch；超限时先写子块占位（空 children），
            再递归把各子块自己的子树挂到对应真实子块下，从而保持任意深度的正确嵌套与正向顺序。
            """
            if not child_temps:
                return
            # 本批涉及的块总数（含所有子树），用于判断是否超过单批上限
            all_ids = set()
            for c in child_temps:
                all_ids |= reachable({c})
            if len(all_ids) <= max_blocks_per_batch:
                # 单批：临时把各子块的 children 设为其真实子节点，统一清洗发送（正向顺序）
                _origs = {}
                for c in child_temps:
                    _origs[c] = idmap[c].get("children")
                    idmap[c]["children"] = list(children_of.get(c, []))
                _send(parent_real_id, list(child_temps), all_ids)
                for c in child_temps:
                    idmap[c]["children"] = _origs[c]
            else:
                # 分批：先写子块占位（空 children），再递归展开各子块子树
                _origs = {}
                for c in child_temps:
                    _origs[c] = idmap[c].get("children")
                    idmap[c]["children"] = []
                _ph_list = list(child_temps)
                if len(_ph_list) > max_blocks_per_batch:
                    # 直接子块数也超限：按上限切片（index=-1 追加，正向顺序）
                    for _k in range(0, len(_ph_list), max_blocks_per_batch):
                        _chunk = _ph_list[_k:_k + max_blocks_per_batch]
                        _send(parent_real_id, _chunk, set(_chunk))
                else:
                    _send(parent_real_id, _ph_list, set(_ph_list))
                for c in child_temps:
                    idmap[c]["children"] = _origs[c]
                # 递归：把每个子块自己的子树挂到其真实 id 下
                # （各自父块不同、互不干扰；index=-1 追加，正向顺序无需反序）
                for c in child_temps:
                    _kids = children_of.get(c, [])
                    if _kids:
                        _append_children(temp_to_real.get(c, c), _kids)

        # 顶层：把各根块作为文档根节点的直接子块写入（document_id 即根节点真实 id）。
        # index=-1 追加到末尾，正向发送即得正向结构，无需反序。
        _append_children(document_id, roots)
        return ok

    def _notify_orphan_doc_to_admin(self, document_id: str, title: str = "") -> None:
        """写块失败的孤儿云文档不再自动删除（应用无 drive 删除权限），
        改为通知人工清理。

        通知通道：直接私聊管理员 FS_ADMIN_OPENID，确保通知不丢。

        原因：应用未开通 drive:drive / space:document:delete，自动删除会失败（99991672）。
        降级策略：仅通知、不删除，避免无谓报错；链接由人工在飞书后台删除。
        """
        if not document_id:
            return
        doc_url = f"https://feishu.cn/docx/{document_id}"
        label = f"（标题：{title}）" if title else ""
        msg = (f"🧹 [孤儿云文档待清理] 以下云文档写入失败，需你手动删除：\n"
               f"链接：{doc_url}\n"
               f"标题：{label}\n"
               f"document_id：{document_id}")
        # 直接私聊管理员（原告警 webhook 通道已移除）
        try:
            self.send_text(FS_ADMIN_OPENID, msg)
            logger.warning("⚠️ [FeishuClient] 已私聊管理员清理孤儿文档: %s", document_id)
        except Exception as e:
            logger.error("❌ [FeishuClient] 通知孤儿文档清理失败: %s | doc=%s", e, document_id)

    def write_markdown_to_docx(self, title: str, md_content: str,
                               folder_token: str | None = None,
                               force_root: bool = False,
                               open_id: str | None = None) -> str | None:
        """端到端：创建云文档 → 解析 Markdown → 批量写块。

        串联 create_docx_document → _parse_md_to_blocks（自建解析，保证阅读顺序和层级正确）
        → create_blocks（descendant 接口写入）。

        Args:
            title: 文档标题
            md_content: Markdown 正文
            folder_token: 可选，不传则取 config.FS_CLOUD_DOC_FOLDER_TOKEN
            force_root: True 时忽略 folder_token，强制创建到根目录

        Returns:
            成功返回 document_id，失败返回 None（过程中会打印具体失败点）
        """
        document_id = self.create_docx_document(title, folder_token, force_root)
        if not document_id:
            return None
        blocks = self._parse_md_to_blocks(md_content)
        if not blocks:
            logger.error("❌ [FeishuClient] MD 解析未得到块，文档为空：%s", document_id)
            self._notify_orphan_doc_to_admin(document_id, title)
            return None
        # 自建解析器已保证层级正确，跳过 _rebuild_hierarchy
        # 直接送入 descendant 写入
        if not self.create_blocks(document_id, blocks, skip_rebuild=True):
            logger.error("❌ [FeishuClient] 写入块失败：%s", document_id)
            self._notify_orphan_doc_to_admin(document_id, title)
            return None
        # 授予接收者只读权限，否则用户点链接会「无权限」（失败不阻断，仍返回 doc_id）
        if open_id:
            self.grant_doc_read_permission(document_id, open_id)
        logger.info("🎉 [FeishuClient] Markdown 已写入云文档: %s", document_id)
        return document_id

    def upload_and_send_excel(self, receive_id: str, file_path: str):
        """上传处理后的 Excel 并发送回飞书会话"""
        logger.info("⏳ [FeishuClient] 正在上传并发送结果文件: %s", file_path)
        return self._upload_and_send_file(receive_id, file_path,
                                          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    def upload_and_send_file(self, receive_id: str, file_path: str):
        """上传任意文件并发送到飞书会话"""
        logger.info("⏳ [FeishuClient] 正在上传并发送文件: %s", file_path)
        return self._upload_and_send_file(receive_id, file_path, "application/octet-stream")

    def _upload_and_send_file(self, receive_id: str, file_path: str, mime_type: str) -> bool:
        """内部方法：上传文件并发送到飞书（upload_and_send_excel 和 upload_and_send_file 共用逻辑，带 token 失效自愈）

        飞书 im/v1/files 官方约定（server-docs/im-v1/file/create）：
        - HTTP POST，file_type / file_name / file 三者均为 multipart body 表单字段（无 query 参数）；
        - file_type 合法枚举：opus / mp4 / pdf / doc / xls / ppt / stream；
          Excel 等不属于前 6 类的文件统一用 ``stream``（此前误当非法值改成 file 反而触发 234001）。
        """
        upload_url = f"{self.FEISHU_API_BASE}/im/v1/files"
        filename = os.path.basename(file_path)

        # 防御：文件不存在或为空直接报错返回，避免飞书返回 234001（Invalid request param）
        if not os.path.isfile(file_path):
            logger.error("❌ [FeishuClient] 待上传文件不存在: %s", file_path)
            return False
        try:
            if os.path.getsize(file_path) == 0:
                logger.error("❌ [FeishuClient] 待上传文件为空(0字节): %s", file_path)
                return False
        except OSError as e:
            logger.error("❌ [FeishuClient] 读取文件大小失败: %s (%s)", file_path, e)
            return False

        def _do_post(fp) -> "requests.Response | None":
            # data= 普通字段 + files= 文件字段，requests 自动合并为同一个 multipart body
            data = {"file_type": "stream", "file_name": filename}
            files = {"file": (filename, fp, mime_type)}
            token = self.get_token()
            if not token:
                logger.error("❌ [FeishuClient] 获取 token 失败，无法上传文件")
                return None
            return self.session.post(
                upload_url,
                headers={"Authorization": f"Bearer {token}"},
                data=data, files=files, timeout=30,
            )

        try:
            # 文件流不可二次读取：token 失效重试时必须重新打开文件，避免发送空体触发 234001
            with open(file_path, "rb") as f:
                res = _do_post(f)

            if res is not None and self._is_token_invalid(res):
                logger.warning("🔄 [FeishuClient] 上传时 token 失效，刷新后重试一次")
                self.get_token(force=True)
                with open(file_path, "rb") as f2:
                    res = _do_post(f2)

            if res is None:
                logger.error("❌ [FeishuClient] 文件上传请求失败")
                return False
            try:
                res_json = res.json()
            except Exception:
                logger.error("❌ [FeishuClient] 文件上传响应解析失败: %s", res.text)
                return False

            file_key = res_json.get("data", {}).get("file_key")
            if not file_key:
                logger.error("❌ [FeishuClient] 文件上传失败: %s", res_json)
                return False

            send_url = self._build_send_url(receive_id)
            payload = {
                "receive_id": receive_id,
                "msg_type": "file",
                "content": json.dumps({"file_key": file_key})
            }
            send_resp = self._authed_request("POST", send_url, json=payload, timeout=30)
            if send_resp is None:
                logger.error("❌ [FeishuClient] 文件消息发送请求失败")
                return False
            try:
                send_json = send_resp.json()
            except Exception:
                logger.error("❌ [FeishuClient] 文件消息发送响应解析失败: %s", send_resp.text)
                return False
            if send_json.get("code") == 0:
                logger.info("✅ [FeishuClient] 文件发送成功！")
                return True
            else:
                logger.error("❌ [FeishuClient] 文件消息发送失败: %s", send_json)
                return False
        except Exception as e:
            logger.error("❌ [FeishuClient] 上传/发送文件异常: %s", e)
            return False