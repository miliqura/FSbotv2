import logging
import time
import pymysql
from dbutils.pooled_db import PooledDB

from config import DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME
from utils.sql_statements import UPSERT_SUBSCRIPTION_INFO,GET_SUBSCRIPTION_STATUS,LRN_GET_ACADEMY_ID,LRN_CHECK_ENTERPRISE_EXISTS,LRN_UPDATE_COLLECTED,LRN_INSERT_INFO_OVERVIEW,LRN_UPDATE_COLLECTED_RESET,LRN_GET_USER_SUBSCRIBED,LRN_COUNT_ACTIVE_SUBS,LRN_GET_ENTERPRISE_SUBSCRIBERS

logger = logging.getLogger("db")

# 连接获取重试（应对 MySQL 服务端瞬时 "Too many connections" 1040）
_MAX_RETRY = 3
_RETRY_BACKOFF = 2.0  # 秒

def _is_too_many_connections(e: Exception) -> bool:
    return (
        isinstance(e, pymysql.err.OperationalError)
        and len(e.args) >= 1
        and e.args[0] == 1040
    )

class DatabaseManager:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        logger.info("🔌 [DB] 正在初始化数据库连接池...")
        self.last_error = None  # 最近一次查询的错误信息
        try:
            self.pool = PooledDB(
                creator=pymysql,
                maxconnections=6,
                mincached=1,
                maxcached=3,
                blocking=True,
                ping=1,
                host=DB_HOST,
                port=DB_PORT,
                user=DB_USER,
                password=DB_PASSWORD,
                database=DB_NAME,
                charset='utf8mb4',
                cursorclass=pymysql.cursors.DictCursor
            )
            logger.info("✅ [DB] 数据库连接池初始化成功！")
        except Exception as e:
            logger.error("❌ [DB] 数据库连接池初始化失败: %s", e)
            raise e

    @staticmethod
    def unwrap(result: dict, default=None):
        if result.get("ok"):
            return result.get("data")
        logger.warning("⚠️ [DB] 查询失败: %s", result.get('error', '未知错误'))
        return default if default is not None else []

    def _query(self, sql: str, args, fetch_op, empty_default):
        last_err = None
        for _attempt in range(1, _MAX_RETRY + 1):
            try:
                conn = self.pool.connection()
            except Exception as e:
                if _is_too_many_connections(e) and _attempt < _MAX_RETRY:
                    logger.warning(
                        "⚠️ [DB] 连接池获取失败(1040 Too many connections)，%ss 后重试(%d/%d)",
                        _RETRY_BACKOFF, _attempt, _MAX_RETRY,
                    )
                    time.sleep(_RETRY_BACKOFF)
                    last_err = e
                    continue
                self.last_error = str(e)
                return {"ok": False, "error": f"连接池获取失败: {e}", "data": empty_default}
            try:
                with conn.cursor() as cursor:
                    cursor.execute(sql, args)
                    return {"ok": True, "data": fetch_op(cursor)}
            except Exception as e:
                self.last_error = str(e)
                logger.error("❌ [DB] 查询异常 (%s): %s\nSQL: %s", fetch_op.__name__, e, sql)
                return {"ok": False, "error": str(e), "data": empty_default}
            finally:
                conn.close()
        self.last_error = str(last_err)
        return {
            "ok": False,
            "error": f"连接池获取失败(1040 Too many connections): {last_err}",
            "data": empty_default,
        }

    def fetch_all(self, sql: str, args: tuple = None) -> dict:
        return self._query(sql, args, lambda c: c.fetchall(), [])

    def fetch_one(self, sql: str, args: tuple = None) -> dict:
        return self._query(sql, args, lambda c: c.fetchone(), None)

    def _commit_op(self, sql: str, args) -> int:
        for _attempt in range(1, _MAX_RETRY + 1):
            try:
                conn = self.pool.connection()
            except Exception as e:
                if _is_too_many_connections(e) and _attempt < _MAX_RETRY:
                    logger.warning(
                        "⚠️ [DB] 连接池获取失败(1040 Too many connections)，%ss 后重试(%d/%d)",
                        _RETRY_BACKOFF, _attempt, _MAX_RETRY,
                    )
                    time.sleep(_RETRY_BACKOFF)
                    continue
                raise
            try:
                with conn.cursor() as cursor:
                    affected_rows = cursor.execute(sql, args)
                conn.commit()
                return affected_rows
            except Exception as e:
                conn.rollback()
                logger.error("❌ [DB] 执行异常 (execute): %s\nSQL: %s", e, sql)
                return 0
            finally:
                conn.close()
        raise pymysql.err.OperationalError(1040, "Too many connections (retry exhausted)")

    def execute(self, sql: str, args: tuple = None) -> int:
        """执行 INSERT / UPDATE / DELETE 语句，返回受影响的行数"""
        return self._commit_op(sql, args)

    def update_subscription(self, open_id: str, event: str = "AI_daily_news", status: int = 1):
        """
        更新用户的订阅状态
        :param status: 1-订阅，0-退订
        """
        try:
            self.execute(UPSERT_SUBSCRIPTION_INFO, (open_id, event, status))
            logger.info("✅ [DB] 用户 %s 的订阅状态已更新: %s -> %s", open_id, event, '订阅(1)' if status == 1 else '退订(0)')
        except Exception as e:
            logger.error("❌ [DB] 订阅状态更新失败: %s", e)

    def check_subscription(self, open_id: str, event: str = "AI_daily_news") -> bool:
        """
        检查用户是否已经订阅
        :return: True 表示已订阅，False 表示未订阅或已退订
        """
        try:
            res = self.fetch_one(GET_SUBSCRIPTION_STATUS, (open_id, event))
            if res.get("ok"):
                data = res["data"]
                if data and data.get('status') == 1:
                    return True
            return False
        except Exception as e:
            logger.error("❌ [DB] 查询订阅状态失败: %s", e)
            return False

    # ==========================================
    # 学习通知订阅：企业学习信息收集标记 + 概览写入
    # ==========================================
    def get_lrn_academy_id(self, enterprise_name: str):
        """
        按企业名称获取 academy_id（用于 ml_lrn_info_overview.class_id）。
        下拉框 enterprise_name 与 ml_custinfo.customer_name 并非 100% 一致，
        匹配不到时返回 None，由调用方容错。
        """
        try:
            res = self.fetch_one(LRN_GET_ACADEMY_ID, (enterprise_name,))
            if res.get("ok") and res.get("data"):
                return res["data"].get("academy_id")
            return None
        except Exception as e:
            logger.error("❌ [DB] 查询 academy_id 失败 (enterprise=%s): %s", enterprise_name, e)
            return None

    def check_lrn_enterprise_exists(self, enterprise_name: str) -> bool:
        """
        判断 ml_lrn_enterprise 是否已存在该企业（按 enterprise_name）。
        订阅落库前的守卫：仅当企业已建档时才允许触碰企业表，绝不向该表新增行。
        """
        try:
            res = self.fetch_one(LRN_CHECK_ENTERPRISE_EXISTS, (enterprise_name,))
            return bool(res.get("ok") and res.get("data"))
        except Exception as e:
            logger.error("❌ [DB] 查询 ml_lrn_enterprise 企业存在性失败 (enterprise=%s): %s", enterprise_name, e)
            return False

    def update_lrn_enterprise_collected(self, enterprise_name: str) -> int:
        """
        将 ml_lrn_enterprise 中该企业 is_collected_learning_info 置 1（标记已收集学习信息）。
        按 enterprise_name 更新（复合主键含 tenant_id/academy_id，这里按名称批量标记）。
        返回受影响行数；企业不存在时返回 0。
        """
        try:
            affected = self.execute(LRN_UPDATE_COLLECTED, (enterprise_name,))
            logger.info("✅ [DB] 企业 %s 的 is_collected_learning_info 已置 1 (影响 %s 行)", enterprise_name, affected)
            return affected
        except Exception as e:
            logger.error("❌ [DB] 更新 is_collected_learning_info 失败 (enterprise=%s): %s", enterprise_name, e)
            return 0

    def insert_lrn_info_overview(self, customer_name: str, class_id: str, date_str: str) -> int:
        """
        向 ml_lrn_info_overview 插入一条企业学习概览（订阅时初始化）。
        使用 INSERT IGNORE，主键 (class_id, date, custumer_name) 已存在时直接跳过（幂等），
        因此重复订阅/取消后重订同一天不会报 1062 重复错误，也不会覆盖已有行。
        custumer_name=下拉框企业名, class_id=academy_id, date=YYYYMMDD(昨天),
        其余数值字段置 0；created_at/updated_at 走表默认值。
        :return: 受影响行数（1=新插入；0=当日已存在被跳过）
        """
        try:
            affected = self.execute(LRN_INSERT_INFO_OVERVIEW, (customer_name, class_id, date_str))
            if affected:
                logger.info("✅ [DB] 已插入 ml_lrn_info_overview: %s / %s / %s", customer_name, class_id, date_str)
            else:
                logger.info("ℹ️ [DB] ml_lrn_info_overview 当日已存在，跳过插入: %s / %s / %s", customer_name, class_id, date_str)
            return affected
        except Exception as e:
            logger.error("❌ [DB] 插入 ml_lrn_info_overview 失败 (%s/%s/%s): %s", customer_name, class_id, date_str, e)
            return 0

    def update_lrn_enterprise_collected_reset(self, enterprise_name: str) -> int:
        """
        取消订阅时把企业 is_collected_learning_info 置 0（单用户场景下即停止收集该企业学习信息）。
        多用户共享库场景如需严谨，应在置 0 前确认是否还有其他用户订阅该企业（当前单用户，直接置 0）。
        :return: 受影响行数
        """
        try:
            affected = self.execute(LRN_UPDATE_COLLECTED_RESET, (enterprise_name,))
            logger.info("✅ [DB] 企业 %s 的 is_collected_learning_info 已置 0 (影响 %s 行)", enterprise_name, affected)
            return affected
        except Exception as e:
            logger.error("❌ [DB] 重置 is_collected_learning_info 失败 (enterprise=%s): %s", enterprise_name, e)
            return 0

    def get_user_lrn_subscribed(self, open_id: str) -> list:
        """
        返回该用户已订阅（按客户维度）的企业名列表。
        订阅记录以 event='learning_notice:<企业名>' 存储于 ml_subscription，
        此处去掉前缀 'learning_notice:' 还原企业名。无订阅或出错返回 []。
        """
        try:
            res = self.fetch_all(LRN_GET_USER_SUBSCRIBED, (open_id,))
            if not res.get("ok"):
                return []
            rows = res.get("data") or []
            return [r["event"].split(":", 1)[1] for r in rows if r.get("event", "").startswith("learning_notice:")]
        except Exception as e:
            logger.error("❌ [DB] 查询用户学习通知订阅失败 (open_id=%s): %s", open_id, e)
            return []

    def count_active_lrn_subscribers(self, enterprise_name: str) -> int:
        """
        统计某企业（learning_notice:<企业名>）当前的活跃订阅人数（status=1）。
        用于取消订阅时按「引用计数」判断是否还需保留企业级 is_collected 标志：
        仅当返回 0 时才将其重置为 0，避免误伤其他仍在订阅的用户。出错返回 0。
        """
        try:
            res = self.fetch_one(LRN_COUNT_ACTIVE_SUBS, (f"learning_notice:{enterprise_name}",))
            if res.get("ok") and res.get("data"):
                return res["data"].get("cnt", 0) or 0
            return 0
        except Exception as e:
            logger.error("❌ [DB] 统计企业活跃订阅失败 (enterprise=%s): %s", enterprise_name, e)
            return 0

    def get_lrn_enterprise_subscribers(self, enterprise_name: str) -> list:
        """
        返回某客户（learning_notice:<企业名>）的活跃订阅用户 open_id 列表（status=1，按 open_id 升序）。
        用于每日发送时按「客户→其订阅人」精确分发：把该客户的卡片只发给订阅了它的用户，
        而非让一人收全部客户的通知。无订阅或出错返回 []。
        enterprise_name 为去前缀后的企业名（内部自动拼 'learning_notice:' 前缀）。
        """
        try:
            res = self.fetch_all(LRN_GET_ENTERPRISE_SUBSCRIBERS, (f"learning_notice:{enterprise_name}",))
            if not res.get("ok"):
                return []
            rows = res.get("data") or []
            return [r["open_id"] for r in rows if r.get("open_id")]
        except Exception as e:
            logger.error("❌ [DB] 查询企业订阅用户失败 (enterprise=%s): %s", enterprise_name, e)
            return []
