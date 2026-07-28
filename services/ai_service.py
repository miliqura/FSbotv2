import time
import json
import logging
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

from config import AI_POWER_TOKEN, YD_RESULT_URL, \
    AI_FLOW_BREAKDOWN_URL, AI_FLOW_EXCEL_URL, AI_FLOW_CUSTOMER_URL, AI_FLOW_FORMAL_REPORT_URL,PROMPTS

logger = logging.getLogger("ai")

class AIService:
    QUOTA_EXHAUSTED_MSG = "您本月的 AI 积分额度已用尽"

    # 客户分析模块标题（用于数据分段标记）
    MODULE_TITLES = {
        "cust_info": "客户基本信息",
        "health": "使用健康度判断",
        "usage": "账号和应用使用分析",
        "ticket": "在线工单分析",
        "learning": "学习健康度",
        "risk": "风险与机会识别",
        "conclusion": "关键结论与建议行动"
    }

    
    def __init__(self):
        self.headers = {
            'Authorization': f'Bearer {AI_POWER_TOKEN}',
            'Content-Type': 'application/json'
        }
        self.result_url = YD_RESULT_URL

        self.flow_breakdown_url = AI_FLOW_BREAKDOWN_URL
        self.flow_excel_url = AI_FLOW_EXCEL_URL
        self.flow_customer_analysis_url = AI_FLOW_CUSTOMER_URL
        self.flow_formal_report_url = AI_FLOW_FORMAL_REPORT_URL
        logger.info("🧠 [AI] 影刀 AI 大模型服务已初始化...")

    def _poll_result(self, record_id: str, max_retries: int = 40, sleep_time: int = 3) -> dict:
        """[内部通用方法] 轮询获取任务结果"""
        for _ in range(max_retries):
            time.sleep(sleep_time)
            try:
                res = requests.get(f"{self.result_url}?runRecordId={record_id}", headers=self.headers, timeout=30).json()
                status = res.get('data', {}).get('status')

                if status == 'success':
                    return res
                elif status in ['failed', 'error']:
                    logger.error("❌ [AI] 任务执行失败, recordId: %s, 状态: %s", record_id, status)
                    return None
            except Exception as e:
                logger.warning("⚠️ [AI] 轮询网络异常 (%s): %s", record_id, e)

        logger.warning("⚠️ [AI] 轮询超时 (%s)", record_id)
        return None

    # 积分耗尽可稳定匹配的关键词（不依赖完整文案，避免飞书/影刀改文案即失效）
    QUOTA_KEYWORDS = ("积分额度", "额度已用尽", "积分已用尽", "quota", "insufficient")

    @staticmethod
    def _detect_quota_exhausted(res_json: dict) -> bool:
        if not isinstance(res_json, dict):
            return False
        raw = json.dumps(res_json, ensure_ascii=False)
        if AIService.QUOTA_EXHAUSTED_MSG in raw:
            return True
        msg_blob = " ".join(str(res_json.get(k, "")) for k in ("msg", "message", "errmsg", "error", "errorMsg"))
        if any(kw.lower() in msg_blob.lower() for kw in AIService.QUOTA_KEYWORDS):
            return True
        code = res_json.get("code", res_json.get("errcode"))
        success = res_json.get("success")
        if (success is False or (isinstance(code, int) and code != 0)) and any(
            kw.lower() in raw.lower() for kw in AIService.QUOTA_KEYWORDS
        ):
            return True
        return False

    def breakdown_requirement(self, requirement_text: str) -> str:
        """单条需求调用影刀大模型进行拆解"""
        logger.info("🔍 [AI] 开始调用需求拆解工作流...")
        payload = {
            "input": {
                "requirement_desc": requirement_text
            }
        }
        _req_preview = (requirement_text[:120] + "…") if len(requirement_text) > 120 else requirement_text
        logger.info("🔍 [AI需求] %s", _req_preview)

        try:
            response = requests.post(self.flow_breakdown_url, headers=self.headers, json=payload, timeout=30)
            res_json = response.json()

            if response.status_code != 200 or not res_json.get('data'):
                logger.error("❌ [AI] 拆解请求失败: %s", res_json)
                return None

            record_id = res_json['data']['runRecordId']
            logger.info("✅ [AI] 成功提交拆解任务，Record ID: %s，开始轮询...", record_id)

            result_data = self._poll_result(record_id)
            if result_data:
                logger.info("✅ [AI] 需求拆解执行完毕！")
                return result_data.get('data', {}).get('result', {}).get('output_text_0')
            return None

        except Exception as e:
            logger.error("❌ [AI] 拆解任务发生异常: %s", e)
            return None

    def evaluate_excel_batch(self, extracted_data: list) -> tuple:
        logger.info("\n🔍 [AI] 开始提交批量评估任务，共计 %s 行数据", len(extracted_data))
        logger.info("🔗 [AI] 请求批量评估的 URL 是: %s", self.flow_excel_url)

        if not extracted_data:
            logger.error("❌ [AI] 提取到的数据为空，终止评估。")
            return ([], None)

        task_map = []
        quota_error = None
        for item in extracted_data:
            payload = {
                "input": {k: item.get(k, "") for k in ["requirement_desc", "industry", "systems", "data_volume"]}
            }
            try:
                res = requests.post(self.flow_excel_url, headers=self.headers, json=payload, timeout=30)
                logger.info("📡 [AI] 任务 %s HTTP 状态码: %s", item.get('random_code'), res.status_code)

                res_json = res.json()
                logger.debug("📡 [AI] 任务 %s 接口返回: status=%s, has_data=%s",
                             item.get('random_code'), res.status_code, bool(res_json.get('data')))

                # 检测积分耗尽
                if self._detect_quota_exhausted(res_json):
                    logger.warning("⚠️ [AI] 积分耗尽！已提交 %s 条，剩余 %s 条跳过", len(task_map), len(extracted_data) - len(task_map))
                    quota_error = self.QUOTA_EXHAUSTED_MSG + "。如需继续使用，请联系企业管理员为您调整限额或充值额外积分。"
                    break  # 停止提交，已提交的继续轮询

                if res.status_code == 200 and res_json.get('data'):
                    rid = res_json['data']['runRecordId']
                    task_map.append((item['random_code'], rid))
                    logger.info("✅ [AI] 成功提交子任务: %s -> %s", item['random_code'], rid)
                else:
                    logger.error("❌ [AI] 任务 %s 提交失败，接口返回非200或缺少data", item.get('random_code'))
                    task_map.append((item['random_code'], None))
            except Exception as e:
                logger.error("❌ [AI] 提交批量请求异常 %s: %s", item.get('random_code'), e)
                task_map.append((item['random_code'], None))

        results = {}
        unfinished = [(code, rid) for code, rid in task_map if rid is not None]
        max_retries = 20
        retry_count = 0

        def _poll_one(code: str, rid: str):
            """查询单个子任务状态，返回 (code, kind, res)。kind: done/quota/failed/pending"""
            try:
                res = requests.get(f"{self.result_url}?runRecordId={rid}", headers=self.headers, timeout=30).json()
            except Exception:
                return (code, 'pending', None)
            status = res.get('data', {}).get('status')
            if status == 'success':
                return (code, 'done', res)
            if status in ('failed', 'error'):
                if self._detect_quota_exhausted(res):
                    return (code, 'quota', res)
                return (code, 'failed', res)
            return (code, 'pending', res)

        while unfinished and retry_count < max_retries and quota_error is None:
            time.sleep(3)
            retry_count += 1
            still_unfinished = []

            with ThreadPoolExecutor(max_workers=min(8, len(unfinished))) as ex:
                futures = {ex.submit(_poll_one, code, rid): (code, rid) for code, rid in unfinished}
                for fut in as_completed(futures):
                    code, rid = futures[fut]
                    _, kind, res = fut.result()
                    if kind == 'done':
                        results[code] = res
                        logger.info("✅ [AI] 子任务执行完毕: %s", code)
                    elif kind == 'quota':
                        logger.warning("⚠️ [AI] 轮询阶段检测到积分耗尽: %s", code)
                        quota_error = self.QUOTA_EXHAUSTED_MSG + "。如需继续使用，请联系企业管理员为您调整限额或充值额外积分。"
                    elif kind == 'failed':
                        logger.error("❌ [AI] 子任务执行失败: %s，详情: %s", code, res)
                    else:  # pending
                        still_unfinished.append((code, rid))

            unfinished = still_unfinished

            if quota_error:
                break  # 积分耗尽，退出外层轮询

        if unfinished:
            logger.warning("⚠️ [AI] 批量轮询结束，仍有 %s 个超时任务。", len(unfinished))

        output_list = []
        for code, raw_result in results.items():
            out_text = raw_result.get('data', {}).get('result', {}).get('output_text_1')

            if out_text:
                if isinstance(out_text, dict):
                    req_json = json.dumps(out_text, ensure_ascii=False)
                else:
                    req_json = str(out_text)

                output_list.append({
                    "random_code": code,
                    "requirement_json": req_json
                })
            else:
                logger.warning("⚠️ [AI] 任务 %s 轮询成功，但提取到的 output_text_1 为空！", code)

        return (output_list, quota_error)

    def analyze_customer_data(self, input_prompt: str, input_data: str) -> dict:
        logger.info("🔍 [AI] 开始调用客户业务深度分析工作流...")

        payload = {
            "input": {
                "input_text_0": input_prompt,
                "input_text_1": input_data
            }
        }

        try:
            payload_str = json.dumps(payload, default=str)

            response = requests.post(self.flow_customer_analysis_url, headers=self.headers, data=payload_str, timeout=30)
            res_json = response.json()

            if response.status_code != 200 or not res_json.get('data'):
                logger.error("❌ [AI] 分析请求提交失败: %s", res_json)
                return None

            record_id = res_json['data']['runRecordId']
            logger.info("✅ [AI] 成功提交客户分析任务，Record ID: %s，开始轮询...", record_id)

            result_data = self._poll_result(record_id)

            if result_data:
                logger.info("✅ [AI] 客户分析执行完毕！")
                return result_data.get('data', {}).get('result')
            return None

        except Exception as e:
            logger.error("❌ [AI] 客户分析任务发生异常: %s", e)
            return None

    def generate_formal_report(self, input_text: str) -> str:
        logger.info("📄 [AI] 开始调用正式报告生成工作流...")
        payload = {
            "input": {
                "input_text_0": input_text
            }
        }

        try:
            response = requests.post(self.flow_formal_report_url, headers=self.headers, json=payload, timeout=30)
            res_json = response.json()

            if response.status_code != 200 or not res_json.get('data'):
                logger.error("❌ [AI] 正式报告请求提交失败: %s", res_json)
                return None

            # 检测积分耗尽
            if self._detect_quota_exhausted(res_json):
                logger.warning("⚠️ [AI] 正式报告生成：积分耗尽！")
                return None

            record_id = res_json['data']['runRecordId']
            logger.info("✅ [AI] 正式报告任务已提交，Record ID: %s，开始轮询...", record_id)

            # 正式报告可能比较慢，增加轮询次数
            result_data = self._poll_result(record_id, max_retries=60, sleep_time=5)
            if result_data:
                logger.info("✅ [AI] 正式报告生成完毕！")
                return result_data.get('data', {}).get('result', {}).get('output_text_0')
            return None

        except Exception as e:
            logger.error("❌ [AI] 正式报告生成异常: %s", e)
            return None