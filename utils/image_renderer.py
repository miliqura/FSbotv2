import os
import sys
import logging
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from playwright.sync_api import sync_playwright

logger = logging.getLogger("renderer")


def _find_chromium() -> str | None:
    """exe 模式下查找 exe 同级目录下的捆绑 Chromium（headless shell 优先）"""
    if getattr(sys, 'frozen', False):
        base = Path(sys.executable).parent / 'chromium'
        # headless=True 时 Playwright 优先用 headless shell
        headless = base / 'chrome-headless-shell-win64' / 'chrome-headless-shell.exe'
        if headless.exists():
            return str(headless)
        # 兜底：普通 Chrome
        chrome = base / 'chrome-win64' / 'chrome.exe'
        if chrome.exists():
            return str(chrome)
    return None


class ImageRenderer:
    """
    网页截图渲染引擎 (单线程常驻版)

    ⚠️ 线程安全铁律：Playwright 的 sync API 基于 greenlet 事件循环，该循环与「创建它的线程」
    绑定。若浏览器在 A 线程创建、在 B 线程使用/关闭，会抛
    「Cannot switch to a different thread」。本项目后台 worker 是 6 线程池，report 任务可能
    落在任意线程，因此**所有** Playwright 操作（拉起内核、截图、关闭）都必须在同一个专用线程
    内完成——本类用 max_workers=1 的线程池保证这一点：
      · 首次渲染时在该专用线程内 sync_playwright().start() + launch()，浏览器归属该线程；
      · 后续渲染都 submit 到同一线程，线程安全且永不跨线程；
      · close() 也 submit 到同一线程执行，浏览器与 Node driver 在同一线程内优雅退出，
        不会触发 EPIPE，也不会因跨线程 close 再次抛 greenlet 错误。
    """
    def __init__(self):
        self._chromium_path = _find_chromium()
        if self._chromium_path:
            logger.info("🎨 [Renderer] 捆绑 Chromium 路径: %s", self._chromium_path)
        logger.info("🎨 [Renderer] 图片渲染引擎已就绪 (单线程常驻模式)...")
        # 专用单线程执行器：所有 Playwright 操作都经它派发，确保始终在同一线程跑
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fsbot-renderer")
        # 仅浏览器状态，永远只在 _executor 的线程内读写
        self._playwright = None
        self._browser = None

    def _get_browser(self):
        """在渲染专用线程内调用：获取常驻浏览器，加入自愈机制"""
        try:
            if self._browser is None or not self._browser.is_connected():
                logger.info("🚀 [Renderer] 正在拉起全新 Chromium 内核...")
                if self._playwright is None:
                    self._playwright = sync_playwright().start()
                # 注意：chromium.launch() 不接受 user_data_dir 参数（该参数仅属于
                # launch_persistent_context），传入会直接抛 TypeError 导致内核反复重启。
                # Chromium 的 nul 等保留名文件是写到进程 cwd 而非 user_data_dir，
                # 因此隔离 user_data_dir 并不能解决 nul 问题；nul 由 _cleanup_stray_nul 兜底清理。
                launch_args = {'headless': True}
                if self._chromium_path:
                    launch_args['executable_path'] = self._chromium_path
                self._browser = self._playwright.chromium.launch(**launch_args)
            return self._browser
        except Exception as e:
            logger.warning("⚠️ [Renderer] 浏览器内核异常，尝试强制重启: %s", e)
            self._browser = None
            return self._get_browser()

    def render_multiple_htmls(self, render_tasks: list, width: int = 1200) -> bool:
        """
        批量渲染多张 HTML。对外是同步接口（调用方需拿到截图结果后再上传），
        内部把真实渲染派发到专用线程并阻塞等待结果。
        """
        try:
            future = self._executor.submit(self._render_impl, render_tasks, width)
            return future.result()
        except Exception as e:
            logger.error("❌ [Renderer] 批量渲染提交/等待异常: %s", e)
            return False

    def _render_impl(self, render_tasks, width) -> bool:
        """专用线程内执行：创建/复用浏览器并截图。"""
        try:
            browser = self._get_browser()

            for task in render_tasks:
                page = browser.new_page()
                page.set_viewport_size({"width": width, "height": 800})
                page.set_content(task['html'])

                wrapper_handle = page.query_selector(".table-wrapper")
                if wrapper_handle:
                    wrapper_handle.screenshot(path=task['path'], type='jpeg', quality=85)
                else:
                    page.screenshot(path=task['path'], full_page=True, type='jpeg', quality=85)

                page.close()

            return True

        except Exception as e:
            logger.error("❌ [Renderer] 批量渲染截图发生异常: %s", e)
            return False
        finally:
            # 兜底：清除 Chromium 可能在项目目录（cwd）误生成的保留名文件 nul
            self._cleanup_stray_nul()

    def close(self) -> None:
        """干净关闭浏览器与 Playwright 驱动（进程退出前调用）。

        必须在同一专用线程内执行 stop()，否则会再次触发跨线程 greenlet 错误；
        同时这也能让 Node driver 子进程正常终止，避免 os._exit 掐断管道触发 EPIPE。
        """
        try:
            # 把关闭动作派发到拥有浏览器的专用线程并等待完成
            future = self._executor.submit(self._close_impl)
            future.result(timeout=30)
        except Exception:
            pass
        finally:
            # 不再 wait 在途任务，渲染专用线程随进程退出自然消亡
            try:
                self._executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

    def _close_impl(self) -> None:
        """专用线程内执行：关闭浏览器与驱动。"""
        try:
            if self._browser is not None:
                self._browser.close()
        except Exception:
            pass
        finally:
            self._browser = None
        try:
            if self._playwright is not None:
                self._playwright.stop()
        except Exception:
            pass
        finally:
            self._playwright = None

    @staticmethod
    def _cleanup_stray_nul() -> None:
        """删除 cwd 下残留的 nul 文件（Windows 设备名怪癖，Chromium 可能误生成）。

        用 \\\\?\\ 前缀才能对保留名文件做删除；删除失败（不存在/是设备）则静默忽略。
        """
        for name in ("nul", "nul "):
            try:
                os.remove(r"\\?\\" + os.path.abspath(os.path.join(os.getcwd(), name)))
            except Exception:
                pass