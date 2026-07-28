import os
import time
import uuid
import logging
import concurrent.futures
from datetime import datetime, timedelta

from utils.db_manager import DatabaseManager
from utils.feishu_client import FeishuClient
from utils.image_renderer import ImageRenderer
from utils.sql_statements import GET_CUSTOMER_INFO, GET_NEW_DATA, GET_RUN_DATA, GET_PRIVATE_CUST

logger = logging.getLogger("report")

# ==========================================
# 🎨 完美继承原版的 HTML CSS 模板
# ==========================================
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: sans-serif; background-color: transparent; overflow: hidden; }
    .table-wrapper { position: relative; padding: 15px; background-color: white; }
    .data-table { position: relative; z-index: 2; width: 100%; border-collapse: collapse; table-layout: auto; }
    .data-table th { display: none; }
    .data-table td { padding: 14px 12px; vertical-align: middle; color: #555; font-size: 15px; }
    td.col-title { white-space: normal; word-break: break-all; max-width: 250px; color: #333; font-size: 20px; }
    .col-data { white-space: nowrap; text-align: right; padding-left: 30px !important; }
    .badge { display: inline-block; padding: 3px 7px; font-size: 13px; font-weight: bold; border-radius: 4px; text-align: center; min-width: 24px; }
    .badge-newapp { background-color: rgb(253, 219, 218); color: rgb(206, 82, 79); }
    .badge-runapp { background-color: rgb(224, 242, 224); color: rgb(76, 155, 83); }
</style>
</head>
<body>
    <div class="table-wrapper">
        <table class="data-table"><tbody>#ROWS_HTML#</tbody></table>
    </div>
</body>
</html>
"""

class ReportService:
    """
    数据报表业务服务类 (完全继承原 FS_report_bot.py 的业务逻辑)
    """
    def __init__(self, db: DatabaseManager, feishu: FeishuClient, renderer: ImageRenderer):
        self.db = db
        self.feishu = feishu
        self.renderer = renderer
        logger.info("📈 [Report] 报表业务服务已初始化 (真实业务版)...")

    def _get_date_range_str(self) -> tuple:
        """查表日期逻辑：昨天的30天前 到 昨天"""
        today = datetime.now().date()
        yesterday = today - timedelta(days=1)
        day_30_before_yesterday = yesterday - timedelta(days=30)
        return day_30_before_yesterday.strftime('%Y-%m-%d'), yesterday.strftime('%Y-%m-%d')

    def _cleanup_file(self, file_path: str):
        """清理生成的临时截图"""
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass

    def _generate_html(self, app_type: str, data_rows: list) -> str:
        """继承原版 _generate_rows_html 逻辑"""
        rows_html = ""
        badge_class = "badge-newapp" if app_type == "newapp" else "badge-runapp"
        
        for row in data_rows:
            if app_type == "newapp":
                rows_html += f"<tr><td style=\"width: 40px;\"><span class=\"badge {badge_class}\">{row['index']}</span></td><td class=\"col-title\">{row['app_name']}</td><td class=\"col-data\">{row['createby']}</td><td class=\"col-data\">{row['createtime']}</td></tr>"
            elif app_type == "runapp":
                rows_html += f"<tr><td style=\"width: 40px;\"><span class=\"badge {badge_class}\">{row['index']}</span></td><td class=\"col-title\">{row['app_name']}</td><td class=\"col-data\">{row['run_hours']}</td><td class=\"col-data\">{row['run_times']}</td><td class=\"col-data\">{row['createtime']}</td></tr>"
                
        return HTML_TEMPLATE.replace("#ROWS_HTML#", rows_html)

    def run_report_task(self, input_brand: str, chat_id: str) -> bool:
        """执行报表生成总流程。

        Returns:
            True  = 查到品牌并已发送报表；
            False = 未查到品牌（不再发「未找到」提示，交由上层做意图识别兜底）。
        """
        t0 = time.time()
        logger.info("🚀 [Report] 正在查询品牌【%s】的报表数据...", input_brand)
        
        search_str = f"%{input_brand}%"
        customer_info = DatabaseManager.unwrap(self.db.fetch_all(GET_CUSTOMER_INFO, (search_str, search_str)))
        
        if not customer_info:
            logger.info("🔎 [Report] 未查到品牌【%s】，交由意图识别兜底", input_brand)
            return False

        for item in customer_info:
            customer_name = item["customer_name"]
            
            basic_info = [
                item.get("sales", ""), 
                item.get("csm", ""), 
                item.get("technical", ""), 
                item.get("senior_account") or item.get("seniorAccounts") or "", 
                str(item.get("expiration_date", ""))[:10], 
                str(item.get("app_amount", ""))
            ]
            if "私有云" in str(item.get('rpa_deployment_type', '')):
                private_data = DatabaseManager.unwrap(self.db.fetch_all(GET_PRIVATE_CUST, (customer_name,)))
                if private_data:
                    private_values = list(private_data[0].values())
                    args = basic_info[:5] + private_values[1:13]
                    self.feishu.send_report_template_card(args, "private", chat_id)
            
            else:
                start, end = self._get_date_range_str()

                new_data = DatabaseManager.unwrap(self.db.fetch_all(GET_NEW_DATA, (customer_name,'%新建应用%', '%百度%', '%影刀商城%')))
                new_data = [item for item in new_data
                            if item.get("create_time") and start <= str(item['create_time'])[:10] <= end]
                run_data = DatabaseManager.unwrap(self.db.fetch_all(GET_RUN_DATA, (customer_name,'%新建应用%', '%百度%', '%影刀商城%')))
                run_data = [item for item in run_data
                            if item.get("last_run_time") and start <= str(item['last_run_time'])[:10] <= end]

                
                new_info = [{"index": i, "app_name": d['app_name'], "createby": d.get('owner_account', ''),
                             "createtime": str(d.get('create_time', ''))[:10]}
                            for i, d in enumerate(new_data, 1)]
                run_info = []
                for i, d in enumerate(run_data, 1):
                    try:
                        run_hours = float(d.get('month_run_dura') or 0)
                    except (ValueError, TypeError):
                        run_hours = 0.0
                    run_info.append({
                        "index": i, "app_name": d.get('app_name', ''),
                        "run_hours": run_hours,
                        "run_times": d.get('month_run_cnt', 0),
                        "createtime": str(d.get('last_run_time', ''))[:19]
                    })

                new_html = self._generate_html("newapp", new_info)
                run_html = self._generate_html("runapp", run_info)
                
                temp_id = uuid.uuid4().hex
                new_img_path = os.path.join(os.getcwd(), f"new_{temp_id}.jpg")
                run_img_path = os.path.join(os.getcwd(), f"run_{temp_id}.jpg")
                
                render_tasks = [
                    {"html": new_html, "path": new_img_path},
                    {"html": run_html, "path": run_img_path}
                ]
                ok_render = self.renderer.render_multiple_htmls(render_tasks)
                if not ok_render:
                    # 截图渲染失败（如 Chromium 内核异常）：降级为文本提示，避免对
                    # 不存在的截图文件调用上传接口导致 FileNotFoundError 向上抛到 worker。
                    logger.error("❌ [Report] 公有云截图渲染失败，降级为文本提示（品牌=%s）", customer_name)
                    self.feishu.send_text(
                        chat_id,
                        f"⚠️ 查询到客户【{customer_name}】，但报表截图渲染失败（可能是浏览器内核异常），"
                        "请稍后重试或联系管理员。")
                    self._cleanup_file(new_img_path)
                    self._cleanup_file(run_img_path)
                    return True

                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                    future_new = executor.submit(self.feishu.upload_image, new_img_path)
                    future_run = executor.submit(self.feishu.upload_image, run_img_path)
                    new_media_id = future_new.result()
                    run_media_id = future_run.result()

                if not new_media_id or not run_media_id:
                    # 截图文件存在但上传飞书失败：同理解降级，避免把空 media_id 塞进模板卡
                    logger.error("❌ [Report] 公有云图片上传失败，降级为文本提示（品牌=%s）", customer_name)
                    self.feishu.send_text(
                        chat_id,
                        f"⚠️ 查询到客户【{customer_name}】，但报表截图上传飞书失败，请稍后重试。")
                    self._cleanup_file(new_img_path)
                    self._cleanup_file(run_img_path)
                    return True

                args = [customer_name, f"日期区间：{start} 至 {end}"] + basic_info + [new_media_id, run_media_id]
                self.feishu.send_report_template_card(args, "public", chat_id)

                self._cleanup_file(new_img_path)
                self._cleanup_file(run_img_path)

        logger.info("🏁 [Report] 客户【%s】报表全流程执行完毕，总耗时: %.3f 秒\n", input_brand, time.time() - t0)
        return True