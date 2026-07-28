import threading

from utils.db_manager import DatabaseManager

from config import USER_FEISHU_OPENID

from utils.sql_statements import GET_CUSTOMER_INFO,GET_CONTRACT_INFO,GET_NEW_DATA,GET_RUN_DATA,GET_CONTRACT_STATUS_INFO,GET_ACCOUNT_DATA,GET_ONLINE_WORKER_INFO,GET_BASE_COURSES,GET_ENT_USERS,GET_LRN_USER_COURSE

from concurrent.futures import ThreadPoolExecutor
import logging

logger = logging.getLogger("customer")

_DB_QUERY_SEM = threading.Semaphore(6)


class CustomerService:
    def __init__(self, db: DatabaseManager):
        self.db = db

    def _fetch(self, sql: str, args: tuple = None) -> list:
        """线程安全的查询封装，供 ThreadPoolExecutor 使用"""
        return DatabaseManager.unwrap(self.db.fetch_all(sql, args))

    def _fetch_raw_data(self, customer_name: str) -> dict:
        """
        内部方法：并发查询客户相关数据，返回原始数据字典。
        供 build_customer_context_for_ai 共用（strip_redundant 控制返回口径）。
        """
        search_str = f"%{customer_name}%"

        customer_info = DatabaseManager.unwrap(self.db.fetch_all(GET_CUSTOMER_INFO, (search_str, search_str)))
        if not customer_info:
            logger.warning("⚠️ [Customer] 未查询到客户【%s】，返回空数据", customer_name)
            return {}
        search_str = customer_info[0]["customer_name"]

        with _DB_QUERY_SEM:
            with ThreadPoolExecutor(max_workers=6) as executor:
                f_contract = executor.submit(self._fetch, GET_CONTRACT_INFO, (search_str,))
                f_new = executor.submit(self._fetch, GET_NEW_DATA, (search_str, '%新建应用%', '%百度%', '%影刀商城%'))
                f_run = executor.submit(self._fetch, GET_RUN_DATA, (search_str, '%新建应用%', '%百度%', '%影刀商城%'))
                f_account = executor.submit(self._fetch, GET_ACCOUNT_DATA, (search_str,))
                f_online = executor.submit(self._fetch, GET_ONLINE_WORKER_INFO, (search_str,))
                f_lrn_course = executor.submit(self._fetch, GET_LRN_USER_COURSE, (search_str,))
                f_base_courses = executor.submit(self._fetch, GET_BASE_COURSES, ())
                f_ent_users = executor.submit(self._fetch, GET_ENT_USERS, (search_str,))

                contract_info = f_contract.result()
                new_data = f_new.result()
                run_data = f_run.result()
                account_data = f_account.result()
                online_worker_data = f_online.result() or []
                id_user_course = f_lrn_course.result()
                id_course = {item['course_id']: item['course_name'] for item in f_base_courses.result()}
                id_user = {item['user_id']: item['user_name'] for item in f_ent_users.result()}

        return {
            "customer_info": customer_info,
            "contract_info": contract_info,
            "new_data": new_data,
            "run_data": run_data,
            "account_data": account_data,
            "online_worker_data": online_worker_data,
            "id_user_course": id_user_course,
            "id_course": id_course,
            "id_user": id_user,
        }

    @staticmethod
    def _build_lrn_info(id_user_course: list, id_course: dict, id_user: dict) -> list:
        """构建学习信息列表（去重字段后的学习记录）。

        id_user_course 中若缺 user_id/course_id 字段，用 .get 兜底，
        避免 KeyError 中断整个学习信息构建（单条脏数据不应拖垮整次分析）。
        """
        result = []
        for item in id_user_course or []:
            uid = item.get("user_id")
            cid = item.get("course_id")
            cleaned = {
                k: v for k, v in item.items()
                if k not in ("user_id", "course_id", "created_at", "updated_at")
            }
            cleaned["user_name"] = id_user.get(uid) if uid is not None else None
            cleaned["course_name"] = id_course.get(cid) if cid is not None else None
            result.append(cleaned)
        return result
    
    def get_customer_options_for_card(self, open_id: str) -> list:

        current_name = USER_FEISHU_OPENID.get(open_id)
        if not current_name:
            logger.warning("⚠️ [Customer] 未在 USER_FEISHU_OPENID 中找到 open_id: %s", open_id)
            return []
        customer_info = DatabaseManager.unwrap(self.db.fetch_all(GET_CONTRACT_STATUS_INFO, (current_name, current_name)))
        name_list = [item['customer_name'] for item in customer_info]
        options = []
        for name in name_list:
            options.append({
                "text": {"content": name, "tag": "plain_text"},
                "value": name
            })
        logger.info("📖 [Customer] %s 查询出 %s 个客户。", current_name, len(options))
        return options
    
    # 学习/主分析口径中需剔除的跨表冗余字段
    _STRIP_KEYS = {
        "customer_info": ("organization_uuid", "customer_name", "customer_brand",
                          "created_at", "updated_at", "customer_id",
                          "last_follow_up_time", "customer_no"),
        "new": ("app_uuid", "customer_name", "created_at", "updated_at"),
        "run": ("app_uuid", "customer_name", "created_at", "updated_at"),
        "account": ("customer_name", "tenant_id", "created_at", "updated_at", "user_id", "status"),
        "online": ("id", "enterprise_name", "created_at", "updated_at", "user_id", "status"),
    }

    @staticmethod
    def _strip_rows(rows: list, keys: tuple) -> list:
        """剔除每行中的冗余字段（空列表原样返回）"""
        if not rows:
            return rows
        return [{k: v for k, v in item.items() if k not in keys} for item in rows]

    def build_customer_context_for_ai(self, customer_name: str, strip_redundant: bool = False) -> list:

        raw = self._fetch_raw_data(customer_name)
        if not raw:
            return []

        lrn_info = self._build_lrn_info(raw["id_user_course"], raw["id_course"], raw["id_user"])

        if not strip_redundant:
            return [
                raw["customer_info"], raw["contract_info"], raw["new_data"],
                raw["run_data"], raw["account_data"], raw["online_worker_data"], lrn_info
            ]

        # 学习上下文口径：剔除跨表冗余字段
        customer_info = self._strip_rows(raw["customer_info"], self._STRIP_KEYS["customer_info"])
        new_data = self._strip_rows(raw["new_data"], self._STRIP_KEYS["new"])
        run_data = self._strip_rows(raw["run_data"], self._STRIP_KEYS["run"])
        account_data = self._strip_rows(raw["account_data"], self._STRIP_KEYS["account"])
        online_worker_data = self._strip_rows(raw["online_worker_data"], self._STRIP_KEYS["online"])
        return [customer_info, lrn_info, new_data, run_data, account_data, online_worker_data]