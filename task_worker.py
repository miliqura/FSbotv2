import os
import re
import time
import json
import queue
import uuid
import threading
import traceback
import logging
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

from config import FS_ADMIN_OPENID, YD_INTENT_AGENT_ID
from utils.db_manager import DatabaseManager
from utils.feishu_client import FeishuClient
from utils.image_renderer import ImageRenderer

from services.ai_service import AIService
from services.excel_service import ExcelService
from services.report_service import ReportService
from services.customer_service import CustomerService
from services.bossexcel_service import BossexcelDownload
from services.card_service import CardService
from services.agent_service import AgentService

logger = logging.getLogger("worker")

task_queue = queue.Queue()

db = DatabaseManager()
feishu = FeishuClient()
renderer = ImageRenderer()

ai_service = AIService()
excel_service = ExcelService()
report_service = ReportService(db, feishu, renderer)
customer_service = CustomerService(db)
boss_excel = BossexcelDownload()
intent_agent = AgentService(agent_id=YD_INTENT_AGENT_ID)


def _build_report_input_text(all_rows: list) -> str:
    """根据 read_all_rows_for_report 返回的数据，构建正式的 input_text_0 文本"""
    lines = []
    lines.append("# 需求表解析摘要")
    lines.append("")

    total = len(all_rows)

    # 描述缺失
    missing_desc = sum(1 for r in all_rows if not r.get("场景描述", ""))
    lines.append(f"- 有效需求行数：{total}")
    lines.append(f"- 描述缺失或暂不清楚：{missing_desc}")

    # 含待确认问题（有值且不是"需求描述不清晰"）
    has_questions = sum(1 for r in all_rows
                        if r.get("待确认问题", "") and "需求描述不清晰" not in str(r.get("待确认问题", "")))
    lines.append(f"- 含待确认问题：{has_questions}")

    # 涉及系统 Top
    system_counter = {}
    for r in all_rows:
        s = r.get("涉及系统", "").strip()
        if s and s not in ("未填写", "暂不清楚", ""):
            system_counter[s] = system_counter.get(s, 0) + 1
    top_systems = sorted(system_counter.items(), key=lambda x: -x[1])
    lines.append(f"- 涉及系统 Top：{[[s, c] for s, c in top_systems]}")

    # 优先级分布
    priority_counter = {}
    for r in all_rows:
        p = r.get("优先级建议", "").strip()
        if p and p != "需求描述不清晰":
            # 取优先级等级（比如"中。xxxx"→只取"中"）
            simple = p.split("。")[0].strip() if "。" in p else p
            priority_counter[simple] = priority_counter.get(simple, 0) + 1
    top_priorities = sorted(priority_counter.items(), key=lambda x: -x[1])
    lines.append(f"- 优先级分布：{[[p, c] for p, c in top_priorities]}")

    # 提出人 Top
    proposer_counter = {}
    for r in all_rows:
        pr = r.get("提出人", "").strip()
        if pr:
            proposer_counter[pr] = proposer_counter.get(pr, 0) + 1
    top_proposers = sorted(proposer_counter.items(), key=lambda x: -x[1])
    lines.append(f"- 提出人 Top：{[[p, c] for p, c in top_proposers]}")

    lines.append("")
    lines.append("## 需求行摘要")
    lines.append("")

    for idx, row in enumerate(all_rows, 1):
        desc = row.get("场景描述", "").strip()
        # 标题用场景描述的第一行或截断
        title = desc.split("\n")[0].strip()
        if len(title) > 50:
            title = title[:50] + "..."
        if not title:
            title = "(无描述)"

        lines.append(f"### {idx}. {title}")

        # 有值才显示
        for key in ["提出人", "部门", "涉及系统"]:
            val = row.get(key, "").strip()
            if val and val != "暂不清楚":
                lines.append(f"- {key}：{val}")

        # 优先级
        priority_val = row.get("优先级建议", "").strip()
        if priority_val and priority_val != "需求描述不清晰":
            lines.append(f"- 优先级：{priority_val}")

        # 场景描述
        if desc:
            lines.append(f"- 场景描述：{desc}")

        # 可行性判断
        feasibility = row.get("可行性判断", "").strip()
        if feasibility and feasibility != "需求描述不清晰":
            lines.append(f"- 可行性判断：{feasibility}")

        # 能力模块
        module_val = row.get("能力模块", "").strip()
        if module_val:
            lines.append(f"- 能力模块：{module_val}")

        # 待确认问题
        questions = row.get("待确认问题", "").strip()
        if questions and questions != "需求描述不清晰":
            lines.append(f"- 待确认问题：{questions}")

        lines.append("")

    return "\n".join(lines)


def _send_long_report(chat_id: str, report_text: str, title: str = "📋 正式需求分析报告"):
    """长报告自动分片，多层卡片发送（单张失败不影响后续）"""
    feishu.send_long_card(chat_id, report_text, max_len=4500, template="turquoise", title=title)


def _save_report_as_md(report_text: str, file_name: str) -> str:
    """将报告内容保存为 .md 临时文件（存于当前运行目录），返回文件路径"""
    safe_name = os.path.splitext(os.path.basename(file_name))[0]
    safe_name = "".join(c for c in safe_name if c.isalnum() or c in "._-（）()").strip() or "report"
    md_path = os.path.join(os.getcwd(), f"{safe_name}_正式需求分析报告_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md")
    with open(md_path, 'w', encoding='utf-8') as f:
        f.write(report_text)
    logger.info("💾 [TW] 报告已保存为: %s", md_path)
    return md_path


def _handle_ai_breakdown(task):
    """处理 ai_breakdown 任务：单聊 AI 需求拆解"""
    req_text = task.get("text")
    chat_id = task.get("chat_id")
    message_id = task.get("message_id")

    if message_id:
        gray_card = CardService.build_ai_breakdown_working_card(req_text)
        feishu.patch_card(message_id, gray_card)

    ai_output = ai_service.breakdown_requirement(req_text)

    if ai_output:
        result_card = {
            "schema": "2.0",
            "header": {"template": "turquoise", "title": {"content": "✨ AI 需求拆解报告", "tag": "plain_text"}},
            "body": {"elements": [{"tag": "markdown", "content": ai_output}]}
        }
        feishu.send_card(chat_id, result_card)
    else:
        feishu.send_text(chat_id, "❌ 抱歉，AI 拆解失败或超时，请稍后再试。")


def _handle_parse_excel(task):
    """处理 parse_excel 任务：Excel 批量 AI 评估（多阶段流程）"""
    chat_id = task.get("chat_id")
    msg_id = task.get("message_id")
    file_key = task.get("file_key")
    file_name = task.get("file_name", "temp.xlsx")

    safe_name = os.path.basename(file_name) or "temp.xlsx"
    local_path = os.path.join(os.getcwd(), f"需求评估完成_{uuid.uuid4().hex[:8]}_{safe_name}")

    if not feishu.download_excel(msg_id, file_key, local_path):
        return

    extracted_data, skipped_count, already_eval_count = excel_service.extract_excel_data(local_path)

    if not extracted_data and skipped_count == 0 and already_eval_count == 0:
        feishu.send_text(chat_id, "⚠️ 没有在 Excel 中找到有效的数据行。")
        if os.path.exists(local_path):
            os.remove(local_path)
        return

    skip_ai_evaluation = False
    if not extracted_data and already_eval_count > 0:
        skip_ai_evaluation = True
        feishu.send_text(chat_id,
            f"📊 该文件共 {already_eval_count} 行，均已有评估结果，无需重新评估。"
            + (f"\n⚠️ 另有 {skipped_count} 行描述不清晰，已标记。" if skipped_count > 0 else "")
        )

    # 仅剩空描述跳过的行（无已评估行），不复用原文件
    if not extracted_data and not skip_ai_evaluation:
        info_msg = f"📊 该文件共处理 {skipped_count} 行。\n• {skipped_count} 行描述不清晰，已标记"
        feishu.send_text(chat_id, info_msg)
        excel_service.finalize_excel(local_path)
        feishu.upload_and_send_excel(chat_id, local_path)
        if os.path.exists(local_path):
            os.remove(local_path)
        return

    total_processed = 0

    if not skip_ai_evaluation:
        feishu.send_text(chat_id, f"✅ 已提取 {len(extracted_data)} 行有效需求，开始调用大模型批量评估...")
        if already_eval_count > 0:
            feishu.send_text(chat_id, f"📌 已有 {already_eval_count} 行具备评估结果，本次仅对新提交的 {len(extracted_data)} 行进行评估。")

        results, error_msg = ai_service.evaluate_excel_batch(extracted_data)

        if results:
            excel_service.write_requirements_to_excel(local_path, results)

        if error_msg:
            if results:
                excel_service.finalize_excel(local_path)
                feishu.upload_and_send_excel(chat_id, local_path)
            feishu.send_text(chat_id, f"❌ {error_msg}")
            if os.path.exists(local_path):
                os.remove(local_path)
            return  # 积分耗尽时不做二次评估

        remaining = excel_service.check_remaining_empty(local_path)
        if remaining:
            feishu.send_text(chat_id, f"⚠️ 校验到有 {len(remaining)} 行尚未评估，正在进行二次评估...")
            results2, error_msg2 = ai_service.evaluate_excel_batch(remaining)

            if results2:
                excel_service.write_requirements_to_excel(local_path, results2)

            if error_msg2:
                excel_service.finalize_excel(local_path)
                feishu.upload_and_send_excel(chat_id, local_path)
                feishu.send_text(chat_id, f"❌ 二次评估中断：{error_msg2}")
                if os.path.exists(local_path):
                    os.remove(local_path)
                return

            # 二次评估后再次检查
            still_empty = excel_service.check_remaining_empty(local_path)
            if still_empty:
                feishu.send_text(chat_id, f"⚠️ 仍有 {len(still_empty)} 行评估失败，已全部标记。")
                for row in still_empty:
                    fail_item = {
                        "random_code": row["random_code"],
                        "requirement_json": json.dumps(
                            {"可行性判断": "评估失败", "优先级建议": "", "待确认问题": [], "推荐课程": []},
                            ensure_ascii=False
                        )
                    }
                    excel_service.write_requirements_to_excel(local_path, [fail_item])

        # --- 最终美化 + 回传 ---
        excel_service.finalize_excel(local_path)
        feishu.upload_and_send_excel(chat_id, local_path)

        total_processed = len(extracted_data) + skipped_count + already_eval_count
    else:
        total_processed = already_eval_count + skipped_count

    all_report_rows = excel_service.read_all_rows_for_report(local_path)

    json_data_path = os.path.join(
        os.getcwd(),
        f"report_data_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.json"
    )
    with open(json_data_path, 'w', encoding='utf-8') as tmp:
        json.dump(all_report_rows, tmp, ensure_ascii=False)
    logger.info("💾 [TW] 报告数据已暂存至: %s", json_data_path)

    ask_report_card = CardService.build_ask_report_card(total_processed, chat_id, file_name, json_data_path)
    feishu.send_card(chat_id, ask_report_card)

    if os.path.exists(local_path):
        os.remove(local_path)


def _handle_report(task):

    brand_name = task.get("brand_name")
    chat_id = task.get("chat_id")
    open_id = task.get("open_id")
    chat_type = task.get("chat_type", "")

    found = report_service.run_report_task(brand_name, chat_id)
    if found:
        # 查到真实报表说明用户已回到主流程，清掉残留的兜底会话，避免上下文污染
        _invalidate_intent_conv(chat_id)
    else:
        # 查无品牌：记一条 report 失败，让报表查询成功率真实（否则 report 永远只有 success）
        _handle_intent_fallback(brand_name, chat_id, open_id, chat_type)


_intent_conv_cache: dict[str, tuple[str, float]] = {}
_INTENT_CONV_TTL = 30 * 60  # 30 分钟
_intent_conv_lock = threading.Lock()


def _get_or_create_intent_conv(chat_id: str) -> str | None:
    """获取（或新建）某用户的兜底意图会话 UUID；复用同一会话以支持连续对话。"""
    now = time.time()
    with _intent_conv_lock:
        cached = _intent_conv_cache.get(chat_id)
        if cached:
            conv_uuid, ts = cached
            if now - ts < _INTENT_CONV_TTL:
                _intent_conv_cache[chat_id] = (conv_uuid, now)  # 续期
                return conv_uuid
            _intent_conv_cache.pop(chat_id, None)  # 过期移除
    conv_uuid = intent_agent.create_conversation(title="意图识别")
    if conv_uuid:
        with _intent_conv_lock:
            _intent_conv_cache[chat_id] = (conv_uuid, now)
    return conv_uuid


def _invalidate_intent_conv(chat_id: str) -> None:
    """清除某用户的兜底会话缓存（如查到真实报表、agent 不可用时）。"""
    with _intent_conv_lock:
        _intent_conv_cache.pop(chat_id, None)


def _handle_intent_fallback(text: str, chat_id: str, open_id: str | None, chat_type: str = ""):

    fallback_msg = f"⚠️ 未找到包含【{text}】的客户信息，请检查名称。"

    # 群聊忽略兜底 agent：直接回落「未找到」提示，不调意图识别、不发等待卡
    if chat_type == "group":
        logger.info("🔕 [兜底] 群聊(%s)查询未命中，已忽略兜底 agent，直接回落未找到", chat_id)
        feishu.send_text(chat_id, fallback_msg)
        return

    # 先发「正在识别」卡片，拿到 message_id 以便原地刷新（复用主 agent 流式卡片）
    msg_id = feishu.send_card_with_id(
        chat_id, CardService.build_agent_streaming_card("🔍 正在识别你的意图，请稍候…",
                                                         title="🤖 智能小助手"))
    waiting = bool(msg_id)

    def _deliver(content: str, as_markdown: bool = True):
        """有等待卡片则原地 patch；否则按原方式发送（卡片失败时的回落路径）。"""
        if waiting:
            feishu.patch_card(msg_id, CardService.build_agent_streaming_card(content,
                                                                             title="🤖 智能小助手"))
        elif as_markdown:
            feishu.send_long_card(chat_id, content, template="purple", title="🤖 智能小助手")
        else:
            feishu.send_text(chat_id, content)

    def _on_fallback_material(mat):
        """兜底 agent 产出 md 时，写入云文档并通知；失败则退回发原 md 链接。"""
        if feishu.material_to_docx(mat, open_id):
            return
        url = mat.get('url')
        if url:
            feishu.send_text(chat_id, f'📎 已生成分析报告：{mat.get("filename") or "分析报告"}\n{url}')

    # 复用同一用户的意图会话，实现连续对话（带 TTL，过期自动重建）
    conv_uuid = _get_or_create_intent_conv(chat_id)
    if not conv_uuid:
        _deliver(fallback_msg, as_markdown=False)
        return

    reply = intent_agent.execute_and_collect(conv_uuid, text, on_material=_on_fallback_material)
    if not reply:
        # agent 不可用：清掉缓存，下次兜底重建会话
        _invalidate_intent_conv(chat_id)
        _deliver(fallback_msg, as_markdown=False)
        return

    parsed = _try_parse_intent_json(reply)

    reply_text = (parsed or {}).get("reply") or (parsed or {}).get("content") or reply
    # 裁掉底部「数据来源」等页脚区块，避免把内部溯源信息透传给用户
    reply_text = _strip_section_by_heading(reply_text, "数据来源")
    if not reply_text:
        _deliver(fallback_msg, as_markdown=False)
        return
    # 超长内容无法塞进单卡，改用分片卡片 + 等待卡提示
    if waiting and len(reply_text) > 4000:
        feishu.patch_card(msg_id, CardService.build_agent_streaming_card(
            "✅ 已为你生成详细回答", title="🤖 智能小助手"))
        feishu.send_long_card(chat_id, reply_text, template="purple", title="🤖 智能小助手")
    else:
        _deliver(reply_text, as_markdown=True)


def _try_parse_intent_json(reply: str) -> dict | None:
    """从 agent 回复中尽量解析出 JSON（容错去除 ```json 围栏、提取首个 {...} 块）。"""
    if not reply:
        return None
    s = reply.strip()
    # 去掉 markdown 代码围栏
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s).strip()
    # 直接尝试
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except (json.JSONDecodeError, TypeError):
        pass
    # 兜底：截取首个 { 到末个 } 之间的内容
    l, r = s.find("{"), s.rfind("}")
    if l != -1 and r != -1 and r > l:
        try:
            obj = json.loads(s[l:r + 1])
            return obj if isinstance(obj, dict) else None
        except (json.JSONDecodeError, TypeError):
            return None
    return None


def _strip_section_by_heading(text: str, keyword: str) -> str:

    if not text or not keyword:
        return text
    lines = text.split("\n")
    cut = None
    for i, line in enumerate(lines):
        s = line.strip()
        # Markdown 标题行：# 数据来源 / ## 数据来源与引用 ...
        if re.match(r"^#{1,6}\s*.*" + re.escape(keyword), s):
            cut = i
            break
        # 独立加粗行：**数据来源** / **数据来源：**
        if s in (f"**{keyword}**", f"**{keyword}：", f"**{keyword}:**"):
            cut = i
            break
    if cut is None:
        return text
    return "\n".join(lines[:cut]).strip()


def _handle_customer_analysis(task):
    
    chat_id = task.get("chat_id")
    customer_name = task.get("customer_name")
    msg_id = task.get("message_id")
    selected_modules = task.get("selected_modules", [])
    download_excel_flag = task.get("download_excel", False)
    excel_start_date = task.get("start_date", "")
    excel_end_date = task.get("end_date", "")

    if not selected_modules:
        selected_modules = ["cust_info", "health", "usage", "ticket", "conclusion"]

    if msg_id:
        gray_card = CardService.build_customer_analysis_working_card(customer_name)
        feishu.patch_card(msg_id, gray_card)

    data_list = customer_service.build_customer_context_for_ai(customer_name)

    if not data_list or len(data_list) != 7 or not data_list[0]:
        feishu.send_text(chat_id, f"❌ 数据库中未找到完整客户【{customer_name}】的信息。")
        return

    cust_info, contract_info, new_data, run_data, account_data, online_worker_data, lrn_info = data_list


    download_holder = {"path": None, "error": None, "no_uuid": False}
    download_thread = None
    if download_excel_flag and excel_start_date and excel_end_date:
        organization_uuid = cust_info[0].get("organization_uuid", "") if cust_info else ""
        if organization_uuid:
            def _download_worker():
                try:
                    enterpriseinfo = {customer_name: organization_uuid}
                    logger.info("📥 [TW] (并行)开始下载Excel: %s, %s ~ %s",
                                customer_name, excel_start_date, excel_end_date)
                    download_holder["path"] = boss_excel.get_usingdata_excel(
                        enterpriseinfo, excel_start_date, excel_end_date
                    )
                except Exception as e:
                    logger.error("❌ [TW] (并行)Excel下载失败: %s", e)
                    traceback.print_exc()
                    download_holder["error"] = str(e)
            download_thread = threading.Thread(target=_download_worker, daemon=True)
            download_thread.start()
        else:
            download_holder["no_uuid"] = True

    ticket_data = online_worker_data if online_worker_data else "暂无进线数据"

    data_map = {
        "cust_info": cust_info[0] if cust_info else {},
        "health": contract_info,
        "usage": {"account_data": account_data, "new_data": new_data, "run_data": run_data},
        "ticket": ticket_data,
        "learning": lrn_info,
        "risk": {},
        "conclusion": {},
    }

    input_prompt_parts = []
    input_data_parts = []

    for mod in selected_modules:
        if mod in ai_service.PROMPTS:
            input_prompt_parts.append(ai_service.PROMPTS[mod])
        if mod in data_map and data_map[mod]:
            title = ai_service.MODULE_TITLES.get(mod, mod)
            data_str = json.dumps(data_map[mod], ensure_ascii=False, default=str)
            input_data_parts.append(f"【{title}】\n{data_str}")

    input_prompt = "\n\n".join(input_prompt_parts)
    input_data = "\n\n".join(input_data_parts)

    result_dict = ai_service.analyze_customer_data(input_prompt, input_data)

    if result_dict:
        ai_report = result_dict.get('output_text_0', "AI 分析完毕，但未提取到有效文本")
        result_card = {
            "schema": "2.0",
            "header": {"template": "turquoise",
                       "title": {"content": f"✨ {customer_name} 业务分析报告", "tag": "plain_text"}},
            "body": {"elements": [{"tag": "markdown", "content": ai_report}]}
        }
        feishu.send_card(chat_id, result_card)


        if download_excel_flag and excel_start_date and excel_end_date:
            if download_holder["no_uuid"]:
                feishu.send_text(chat_id,
                                 f"⚠️ 未找到客户【{customer_name}】的 organization_uuid，无法下载使用数据。")
            elif download_thread is not None:
                download_thread.join()  # 等待后台下载线程结束（get_usingdata_excel 内部已有 30 分钟上限）
                excel_path = download_holder["path"]
                if download_holder["error"]:
                    feishu.send_text(chat_id, f"⚠️ Excel 使用数据下载失败: {download_holder['error'][:100]}")
                elif excel_path and os.path.exists(excel_path):
                    try:
                        feishu.upload_and_send_excel(chat_id, excel_path)
                        os.remove(excel_path)
                        logger.info("🧹 [TW] 已清理下载的Excel: %s", excel_path)
                    except Exception as e:
                        logger.error("❌ [TW] Excel上传/清理失败: %s", e)
                        traceback.print_exc()
                        feishu.send_text(chat_id, f"⚠️ Excel 上传失败: {str(e)[:100]}")
                else:
                    feishu.send_text(chat_id, f"⚠️ Excel 使用数据下载失败，请稍后重试或联系管理员。")

    else:
        feishu.send_text(chat_id, f"❌ 抱歉，针对【{customer_name}】的 AI 分析失败或超时，请稍后再试。")
        
        if download_thread is not None:
            try:
                download_thread.join()
                leftover = download_holder.get("path")
                if leftover and os.path.exists(leftover):
                    os.remove(leftover)
                    logger.info("🧹 [TW] AI 失败，已清理并行下载的孤儿 Excel: %s", leftover)
            except Exception as e:
                logger.warning("⚠️ [TW] 清理孤儿 Excel 失败: %s", e)


def _handle_generate_formal_report(task):
    
    chat_id = task.get("chat_id")
    open_id = task.get("open_id") or task.get("chat_id")
    json_data_path = task.get("json_data_path", "")
    file_name = task.get("file_name", "")

    if not json_data_path or not os.path.exists(json_data_path):
        feishu.send_text(chat_id, "❌ 报告数据已过期，请重新上传 Excel 进行评估。")
        return

    with open(json_data_path, 'r', encoding='utf-8') as f:
        all_rows = json.load(f)

    if not all_rows:
        feishu.send_text(chat_id, "❌ 未找到有效的需求数据，无法生成报告。")
        os.remove(json_data_path)
        return

    input_text = _build_report_input_text(all_rows)
    report_text = ai_service.generate_formal_report(input_text)

    if report_text:
        
        title = file_name or "正式需求分析报告"
        doc_id = None
        try:
            doc_id = feishu.write_markdown_to_docx(title, report_text, open_id=open_id)
        except Exception as e:
            logger.error("❌ [TW] 写云文档失败，退回 .md 附件: %s", e)
        if doc_id:
            doc_url = f"https://feishu.cn/docx/{doc_id}"
            feishu.send_text(chat_id, f"📄 已生成云文档报告：{title}\n{doc_url}")
            logger.info("✅ [TW] 正式报告已写入云文档: %s -> %s", title, doc_url)
        else:
            # 兜底：写云文档失败，退回原来的 .md 文件附件（仍保持极简，不上传分片卡片）
            logger.warning("⚠️ [TW] 云文档写入失败，退回发送 .md 附件")
            md_path = _save_report_as_md(report_text, file_name)
            if md_path:
                try:
                    feishu.upload_and_send_file(chat_id, md_path)
                except Exception as e:
                    logger.warning("⚠️ [TW] 发送 .md 文件失败: %s", e)
                finally:
                    try:
                        os.remove(md_path)
                    except Exception as e:
                        logger.warning("⚠️ [TW] 清理 md 临时文件失败: %s", e)
                        feishu.send_text(FS_ADMIN_OPENID, f"⚠️ [异常通知] 清理临时文件失败: {e}")
    else:
        feishu.send_text(chat_id, "❌ 正式报告生成失败，可能是 AI 服务超时或积分不足，请稍后再试。")

    if os.path.exists(json_data_path):
        os.remove(json_data_path)


def _handle_md_to_docx(task):
    
    chat_id = task.get("chat_id")
    message_id = task.get("message_id")
    file_key = task.get("file_key")
    file_name = task.get("file_name")
    open_id = task.get("open_id") or chat_id
    if not file_key:
        logger.warning("⚠️ [md_to_docx] 缺少 file_key，跳过")
        return
    ok = feishu.file_to_docx(message_id, file_key, file_name, open_id)
    if not ok:
        
        feishu.send_text(chat_id, f"⚠️ 云文档生成失败，请稍后重试或联系管理员。文件：{file_name}")


# ─── 任务处理器路由表 ───
_TASK_HANDLERS = {
    "ai_breakdown":           _handle_ai_breakdown,
    "parse_excel":            _handle_parse_excel,
    "report":                 _handle_report,
    "customer_analysis":      _handle_customer_analysis,
    "generate_formal_report": _handle_generate_formal_report,
    "md_to_docx":            _handle_md_to_docx,
}




_WORKER_MAX_THREADS = 6
_task_executor = ThreadPoolExecutor(max_workers=_WORKER_MAX_THREADS, thread_name_prefix="fsbot-worker")


def _run_handler(handler, task, chat_id, task_type):
    """在线程池中执行具体任务处理器，隔离异常（原 background_worker 内联逻辑）"""
    try:
        handler(task)
    except Exception as e:
        logger.error("❌ [Worker] 任务 %s 执行异常: %s", task_type, e)
        traceback.print_exc()


def background_worker():
    
    logger.info("⚙️ [Worker] 后台任务调度中心已启动（并发线程数=%d），随时待命...", _WORKER_MAX_THREADS)

    while True:
        task = None
        try:
            task = task_queue.get()
            if task is None:
                break  # 收到结束哨兵，退出循环

            task_type = task.get("type")
            chat_id = task.get("chat_id", "unknown")

            logger.info("⚡ [TW] 收到任务: %s", task_type)

            handler = _TASK_HANDLERS.get(task_type)
            if handler:
                # 提交到线程池并发执行；task_done 在出队后立即标记（分发即视为完成）
                _task_executor.submit(_run_handler, handler, task, chat_id, task_type)
            else:
                logger.warning("⚠️ [Worker] 未知任务类型: %s", task_type)

        except Exception as e:
            logger.error("❌ [Worker] 调度器级异常: %s", e)
            traceback.print_exc()
        finally:
            if task is not None:
                task_queue.task_done()

def start_background_worker():
    """启动独立守护线程"""
    thread = threading.Thread(target=background_worker, daemon=True)
    thread.start()


def shutdown():
    
    try:
        task_queue.put(None)  # 结束哨兵，background_worker 收之即退出循环
    except Exception:
        pass
    try:
        _task_executor.shutdown(wait=False, cancel_futures=True)
    except Exception:
        pass
    
    try:
        renderer.close()
    except Exception:
        pass