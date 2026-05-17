#!/usr/bin/env python3
"""
Auto Quiz Solver - 全自动答题助手
============================================================
打开网页 -> AI 截图识别 -> 自动点击正确答案 -> 进入下一题 -> 循环

用法:
  pip install "openai>=1.0" Pillow playwright
  playwright install chromium
  python quiz_auto.py

配置:
  首次运行点击 [设置] 填入 API Key (支持任意 OpenAI 兼容接口)
  火山引擎 Ark: https://ark.cn-beijing.volces.com/api/v3
  也可用其他兼容接口 (OpenAI, Azure, 本地模型等)

开源协议: MIT License
"""

import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext
import json, os, sys, re, time, random, queue, threading, subprocess, shutil
from io import BytesIO
from datetime import datetime

try:
    from PIL import Image
except ImportError:
    print("[错误] 请安装 Pillow: pip install Pillow"); sys.exit(1)
try:
    from openai import OpenAI
except ImportError:
    print('[错误] 请安装 openai: pip install "openai>=1.0"'); sys.exit(1)
try:
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
except ImportError:
    print("[错误] 请安装 playwright: pip install playwright"); sys.exit(1)

# 路径处理: 兼容 PyInstaller 打包和直接运行
if getattr(sys, 'frozen', False):
    # PyInstaller 打包后: exe 所在目录用于数据文件
    APP_DIR = os.path.dirname(sys.executable)
    BUNDLE_DIR = sys._MEIPASS
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    BUNDLE_DIR = APP_DIR

sys.path.insert(0, BUNDLE_DIR)
from quiz_helper import load_config, save_config, DoubaoClient, SYSTEM_PROMPT, VIDEO_PROMPT

HISTORY_DIR = os.path.join(APP_DIR, "quiz_auto_screenshots")
os.makedirs(HISTORY_DIR, exist_ok=True)

# 更新 quiz_helper 中的配置文件路径
import quiz_helper
quiz_helper.CONFIG_FILE = os.path.join(APP_DIR, "quiz_config.json")


# ============================================================================
# AI 回复解析器
# ============================================================================
class AnswerParser:
    """从豆包 AI 返回的文本中提取正确答案信息"""

    @staticmethod
    def parse(text: str) -> dict:
        result = {
            "ok": False, "letters": [], "letter": None,
            "option_texts": [], "option_text": None,
            "q_type": "choice",  # "choice" | "fill_blank"
            "fill_answer": "",   # 填空题答案
            "full_response": text, "is_finished": False,
        }
        clean_text = re.sub(r'\*{1,3}', '', text)

        if re.search(r'(没有.*题目|已完成|全部答完|测试结束|成绩|分数|总分|结果页|恭喜|完成作答|'
                     r'no\s+(more\s+)?questions?|completed|finished|results?|score|congratulations)',
                     clean_text, re.IGNORECASE):
            result["is_finished"] = True; result["ok"] = True
            return result

        # --- 检测填空题 ---
        if re.search(r'填空题|填空|fill\s*(in\s*)?(the\s*)?blank', clean_text, re.IGNORECASE):
            result["q_type"] = "fill_blank"
            # 提取答案
            m = re.search(r'答案[：:]\s*(.+?)(?:\n|$)', clean_text)
            if m:
                result["fill_answer"] = m.group(1).strip()
                result["ok"] = True
            # 备选: 直接搜 "答案：xxx"
            if not result["ok"]:
                m = re.search(r'(?:答案|填空)[：:]\s*(.+?)(?:\n|$)', clean_text)
                if m:
                    result["fill_answer"] = m.group(1).strip()
                    result["ok"] = True
            return result

        # 匹配正确答案: 支持单个 "B" 或多个 "ABC" / "A、B、C"
        letter_patterns = [
            r'正确答案[：:]\s*([A-Da-d]+(?:\s*[、,，\s]\s*[A-Da-d]+)*)',
            r'正确选项[：:]\s*([A-Da-d]+(?:\s*[、,，\s]\s*[A-Da-d]+)*)',
            r'答案[：:为是]\s*([A-Da-d]+(?:\s*[、,，\s]\s*[A-Da-d]+)*)',
            r'correct\s*answer[：:]\s*([A-Da-d]+(?:\s*[、,，\s]\s*[A-Da-d]+)*)',
            r'answer[：:]\s*([A-Da-d]+(?:\s*[、,，\s]\s*[A-Da-d]+)*)',
        ]
        letters_str = None
        for pat in letter_patterns:
            m = re.search(pat, clean_text)
            if m: letters_str = m.group(1).upper().strip(); break

        if not letters_str:
            return result

        # 解析字母: "ABC" -> ["A","B","C"], "A、B、C" -> ["A","B","C"]
        letters = re.findall(r'[A-D]', letters_str)
        if not letters:
            return result

        # 提取每个选项的文字
        option_texts = []
        for letter in letters:
            txt = None
            for line in clean_text.split('\n'):
                stripped = line.strip()
                m = re.match(rf'^{letter}[.、．)]\s*(.+)$', stripped)
                if m: txt = re.sub(r'[*_]{1,3}', '', m.group(1).strip()); break
            if not txt:
                m = re.search(rf'{letter}[.、．)]\s*(.+?)(?:\n|$)', clean_text)
                if m: txt = re.sub(r'[*_]{1,3}', '', m.group(1).strip())
            option_texts.append(txt or "")

        result["ok"] = True
        result["letters"] = letters
        result["letter"] = letters[0]
        result["option_texts"] = option_texts
        result["option_text"] = option_texts[0] if option_texts else ""

        return result


# ============================================================================
# Playwright 浏览器自动化引擎
# ============================================================================
class QuizAutomator:
    COMMON_NEXT_TEXTS = [
        "下一题", "下一页", "确认", "确定",
        "Next", "Continue", "下一頁", "提交答案",
        "下一道", "进入下一题", "继续", "OK", "下一项",
    ]
    # 最后一题的标志: 按钮变成这些文字说明到头了
    FINAL_BUTTON_TEXTS = ["保存", "交卷", "提交", "Submit", "提交试卷", "交作业"]

    def __init__(self, config: dict):
        self.config = config
        self.event_queue = queue.Queue()
        self._stop_flag = False
        self._pause_flag = False
        self._browser = None; self._playwright = None
        self._page = None; self._context = None
        self._phase1_done = threading.Event()
        self._phase2_go = threading.Event()
        self._scan_requested = threading.Event()
        self._solve_params = {}

    def _emit(self, event_type: str, **data):
        self.event_queue.put((event_type, data))

    # ================================================================
    # Phase 1: 打开浏览器 (不干预页面加载)
    # ================================================================
    def open_browser(self, url: str):
        self._stop_flag = False; self._pause_flag = False
        self._phase1_done.clear(); self._phase2_go.clear()
        self._scan_requested.clear()
        threading.Thread(target=self._open_browser_thread, args=(url,), daemon=True).start()

    def _find_browser_path(self):
        """跨平台查找 Chrome / Edge / Chromium 路径"""
        custom = self.config.get("browser_path", "").strip()
        if custom and os.path.isfile(custom):
            return custom

        if sys.platform == "win32":
            paths = [
                "C:/Program Files/Google/Chrome/Application/chrome.exe",
                "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
                "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
                "C:/Program Files/Microsoft/Edge/Application/msedge.exe",
            ]
            for cmd in ["chrome", "google-chrome", "msedge", "chromium"]:
                found = shutil.which(cmd)
                if found: paths.insert(0, found)
        elif sys.platform == "darwin":
            paths = [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
            ]
            for cmd in ["google-chrome-stable", "google-chrome", "chromium", "microsoft-edge"]:
                found = shutil.which(cmd)
                if found: paths.insert(0, found)
        else:  # Linux
            paths = []
            for cmd in ["google-chrome-stable", "google-chrome", "chromium",
                         "chromium-browser", "microsoft-edge", "msedge"]:
                found = shutil.which(cmd)
                if found: paths.append(found)

        for p in paths:
            if os.path.isfile(p):
                return p
        return None

    def _launch_and_connect(self, url, browser_path, attempt_num):
        """单次尝试: 启动浏览器 + CDP 连接 + 导航. 返回 (page, title, body_len) 或 (None, '', 0)"""
        # 清理端口
        try:
            r = subprocess.run('netstat -ano | findstr :9222',
                                shell=True, capture_output=True, text=True, timeout=5)
            for line in r.stdout.strip().split('\n'):
                parts = line.strip().split()
                pid = parts[-1] if len(parts) >= 5 else ""
                if pid.isdigit():
                    subprocess.run(f'taskkill /F /PID {pid}',
                                    shell=True, capture_output=True, timeout=5)
            time.sleep(1)
        except Exception:
            pass

        self._emit("status", text=f"正在启动浏览器... (第{attempt_num}次)")
        user_data = os.path.join(APP_DIR, "edge_profile")
        os.makedirs(user_data, exist_ok=True)

        # 清理上次会话文件 (防止 Edge 恢复旧标签)
        # 清理会话文件, 防止 Edge 恢复上次的标签页
        default_dir = os.path.join(user_data, "Default")
        for f in ["Last Session", "Last Tabs", "Current Session", "Current Tabs",
                  "Preferences", "Secure Preferences"]:
            # 不删 Preferences, 只删会话文件
            pass
        for fname in os.listdir(default_dir) if os.path.isdir(default_dir) else []:
            if fname.startswith("Last") or fname.startswith("Current"):
                try: os.remove(os.path.join(default_dir, fname))
                except: pass
        sessions_dir = os.path.join(default_dir, "Sessions")
        if os.path.isdir(sessions_dir):
            for fname in os.listdir(sessions_dir):
                try: os.remove(os.path.join(sessions_dir, fname))
                except: pass

        # 启动浏览器 (空白页)
        subprocess.Popen(
            [browser_path,
             "--remote-debugging-port=9222",
             f"--user-data-dir={user_data}",
             "--no-first-run",
             "--no-default-browser-check",
             "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

        # 连接 CDP
        if self._playwright is None:
            self._playwright = sync_playwright().start()
        for _ in range(20):
            time.sleep(1)
            try:
                self._browser = self._playwright.chromium.connect_over_cdp(
                    "http://localhost:9222", timeout=3000
                )
                break
            except Exception:
                continue
        else:
            return None, "", 0

        self._emit("log", text="已连接到浏览器")

        # 获取页面
        contexts = self._browser.contexts
        if contexts:
            self._context = contexts[0]
            pages = self._context.pages
            self._page = pages[0] if pages else self._context.new_page()
        else:
            self._context = self._browser.new_context()
            self._page = self._context.new_page()

        # 只导航一次: 接受所有重定向, 不检查结果URL
        self._emit("log", text=f"正在导航到: {url[:60]}...")
        try:
            self._page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except PlaywrightTimeout:
            self._emit("log", text="[!] 页面加载较慢(30s超时)")
        except Exception as e:
            self._emit("log", text=f"[!] 导航异常: {e}")
        # 等 JS 渲染
        try:
            self._page.wait_for_timeout(3000)
        except Exception:
            pass

        # 关闭多余标签
        try:
            all_pages = self._context.pages
            if len(all_pages) > 1:
                for p in all_pages[:-1]:
                    try: p.close()
                    except: pass
        except Exception:
            pass

        # 确保存活
        try:
            self._page.bring_to_front()
        except Exception:
            try:
                self._page = self._context.new_page()
                self._page.goto(url, timeout=30000)
                self._page.bring_to_front()
            except Exception:
                return None, "", 0

        # 注入反检测
        try:
            self._page.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
            """)
        except Exception:
            pass

        # 等待加载
        try:
            self._page.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:
            pass

        title, body_len = "", 0
        try:
            title = self._page.title()
            body_len = len((self._page.text_content('body') or '').strip())
        except Exception:
            pass

        return self._page, title, body_len

    def _open_browser_thread(self, url):
        try:
            browser_path = self._find_browser_path()
            if not browser_path:
                self._emit("error", text="未找到 Chrome/Edge, 请安装其中一款浏览器")
                self._emit("browser_ready")  # 仍发信号让按钮恢复
                return

            self._emit("log", text=f"使用浏览器: {os.path.basename(browser_path)}")

            # 如果已有浏览器连接, 先断开
            self._close_browser()

            page, title, body_len = self._launch_and_connect(url, browser_path, 1)

            if page is None:
                self._emit("log", text="[!] 连接失败, 请重试 [打开浏览器]")
                self._emit("browser_ready")
                return

            self._emit("log", text=f"页面标题: {title or '(无)'}, 内容长度: {body_len}")

            if not title and body_len <= 50:
                self._emit("log", text="[!] 页面内容较少, 如果未正常显示请关闭浏览器窗口后重新点击 [打开浏览器]")

            # 尝试自动登录
            if self.config.get("auto_login") and self.config.get("login_username"):
                self._emit("status", text="正在自动登录...")
                self._emit("log", text="检测到登录配置, 尝试自动登录...")
                logged_in = self._try_auto_login()
                if logged_in:
                    self._emit("log", text="自动登录成功")
                else:
                    self._emit("log", text="自动登录未完成, 请手动登录或处理验证码")
                    self._emit("status", text="需要手动登录 - 完成后点击 [正式启动]")

            self._emit("status", text="浏览器就绪 - 请登录并导航到第一题")
            self._emit("log", text=f"浏览器就绪 ({os.path.basename(browser_path)})")
            self._emit("browser_ready")
            self._phase1_done.set()

            # ---- 等待用户操作 (扫描 / 正式启动) ----
            while not self._phase2_go.is_set() and not self._stop_flag:
                if self._scan_requested.is_set():
                    self._scan_requested.clear()
                    self._do_scan()
                time.sleep(0.3)

            if self._stop_flag:
                self._cleanup(); return

            # Phase 2: 答题循环 或 视频学习
            params = self._solve_params
            if params.get("video_mode"):
                self._run_video_loop(params.get("check_interval", 30))
            else:
                self._run_solve_loop(
                    params.get("max_q", 50), params.get("delay", 1.5),
                    params.get("opt_sel", ""), params.get("next_sel", ""),
                )

        except Exception as e:
            self._emit("error", text=f"引擎错误: {e}")
            self._emit("log", text=f"致命错误: {e}")
            self._cleanup()

    # ================================================================
    # 扫描题目 (在浏览器线程执行, 不另开线程)
    # ================================================================
    def scan_question(self):
        """请求一次截图+AI识别 (在浏览器线程执行)"""
        if not self._page or not self._phase1_done.is_set():
            self._emit("log", text="[!] 浏览器尚未就绪, 请先点击 [打开浏览器]")
            return
        self._scan_requested.set()

    def _do_scan(self):
        """在浏览器线程内执行扫描 (避免跨线程错误)"""
        try:
            self._emit("status", text="正在截图并调用AI...")
            screenshot = self._page.screenshot(type="png", full_page=False)
            img = Image.open(BytesIO(screenshot))

            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            save_path = os.path.join(HISTORY_DIR, f"scan_{ts}.png")
            img.save(save_path)
            self._emit("log", text=f"[扫描] 截图已保存: scan_{ts}.png")

            client = DoubaoClient(
                api_key=self.config["api_key"], api_base=self.config["api_base"],
                model=self.config["model"],
                temperature=self.config.get("temperature", 0.3),
                max_tokens=self.config.get("max_tokens", 2048),
            )
            result = client.ask_with_image(img)

            if result["ok"]:
                self._emit("log", text="[扫描] AI 识别成功")
                self._emit("scan_result", text=result["text"])
                self._emit("status", text="扫描完成 - 请查看AI回复")
            else:
                self._emit("log", text=f"[扫描] AI 调用失败: {result['error']}")
                self._emit("status", text="扫描失败 - 请检查日志")
        except Exception as e:
            self._emit("log", text=f"[扫描] 异常: {e}")
            self._emit("status", text="扫描异常")

    # ================================================================
    # 视频学习模式
    # ================================================================
    def start_video_mode(self, check_interval=30):
        """启动视频学习模式"""
        if not self._phase1_done.is_set():
            self._emit("log", text="[!] 请先打开浏览器")
            return
        self._solve_params = {"video_mode": True, "check_interval": check_interval}
        self._phase2_go.set()

    def _run_video_loop(self, check_interval=30):
        """视频学习主循环: 每N秒截图让AI观察并执行指令"""
        self._emit("status", text="视频学习模式启动...")
        self._emit("log", text=f"=== 视频学习模式 (每{check_interval}秒观测) ===")
        page = self._page
        consec_stuck = 0

        while not self._stop_flag:
            while self._pause_flag and not self._stop_flag:
                self._emit("status", text="已暂停")
                time.sleep(0.3)
            if self._stop_flag:
                break

            self._emit("status", text="[视频] AI观测中...")
            try:
                screenshot = page.screenshot(type="png", full_page=False)
                img = Image.open(BytesIO(screenshot))
            except Exception as e:
                self._emit("log", text=f"[视频] 截图失败: {e}")
                time.sleep(5); continue

            client = DoubaoClient(
                api_key=self.config["api_key"], api_base=self.config["api_base"],
                model=self.config["model"],
                temperature=0.0, max_tokens=512,
            )
            result = client.ask_with_image(img, extra_prompt=VIDEO_PROMPT)

            if not result["ok"]:
                self._emit("log", text=f"[视频] AI调用失败: {result['error']}")
                time.sleep(check_interval); continue

            cmd = result["text"].strip()
            self._emit("log", text=f"[视频] AI观测: {cmd[:80]}")

            if "点击播放" in cmd:
                if self._click_video_play(page):
                    consec_stuck = 0
                else:
                    consec_stuck += 1
            elif "点击下一节" in cmd:
                if self._click_next_section(page):
                    consec_stuck = 0
                    time.sleep(3)  # 等新视频加载
                else:
                    consec_stuck += 1
            elif "已完成" in cmd:
                self._emit("log", text="[视频] 所有视频已完成!")
                self._emit("status", text="视频学习完成")
                self._stop_flag = True; break
            elif "播放中" in cmd:
                consec_stuck = 0
                self._emit("status", text="[视频] 播放中...")
            else:
                consec_stuck += 1
                self._emit("log", text=f"[视频] 未知指令, 等待...")

            if consec_stuck >= 5:
                self._emit("log", text="[视频] 连续5次未变化, 自动停止")
                break

            time.sleep(check_interval)

        self._emit("status", text="视频学习结束")
        self._emit("log", text="=== 视频学习结束 ===")
        self._emit("finished")

    def _click_video_play(self, page) -> bool:
        """点击视频播放按钮"""
        play_selectors = [
            'button[aria-label*="play" i]', 'button[aria-label*="播放" i]',
            '.play-btn', '.play-button', '[class*="play" i]',
            'video', '.video-player', '[class*="video" i] button',
            'button:has-text("播放")',
        ]
        for sel in play_selectors:
            try:
                el = page.locator(sel).first
                if el.count() > 0 and el.is_visible(timeout=2000):
                    el.click(timeout=3000)
                    self._emit("log", text="   [视频] 已点击播放")
                    return True
            except Exception:
                continue
        # 直接点 video 元素
        try:
            v = page.locator('video').first
            if v.count() > 0:
                v.click(timeout=2000)
                self._emit("log", text="   [视频] 点击video元素")
                return True
        except Exception:
            pass
        return False

    def _click_next_section(self, page) -> bool:
        """点击下一节视频"""
        next_selectors = [
            'a:has-text("下一节")', 'button:has-text("下一节")',
            '[class*="next" i]', '.next-btn', '#next-btn',
            'a:has-text("下一课")', 'button:has-text("下一课")',
            'a:has-text("Next")', 'button:has-text("Next")',
            '[class*="continue" i]',
        ]
        for sel in next_selectors:
            try:
                el = page.locator(sel).first
                if el.count() > 0 and el.is_visible(timeout=2000):
                    el.scroll_into_view_if_needed(timeout=2000)
                    el.click(timeout=3000)
                    self._emit("log", text="   [视频] 已点击下一节")
                    return True
            except Exception:
                continue
        return False

    # ================================================================
    # 自动登录
    # ================================================================
    def _try_auto_login(self) -> bool:
        """尝试自动填写登录表单。返回 True 表示登录成功(无登录页或已完成)"""
        cfg = self.config
        username = cfg.get("login_username", "").strip()
        password = cfg.get("login_password", "").strip()
        if not username:
            return True  # 没配登录, 跳过

        try:
            page = self._page

            # 等待登录表单出现
            time.sleep(2)
            user_sel = cfg.get("username_selector", "").strip()
            pass_sel = cfg.get("password_selector", "").strip()
            login_btn_sel = cfg.get("login_button_selector", "").strip()

            # 如果没有指定选择器, 尝试自动检测常见登录表单
            if not user_sel:
                for sel in ['input[type="text"]', 'input[name*="user" i]',
                            'input[name*="account" i]', 'input[placeholder*="账号" i]',
                            'input[placeholder*="手机" i]', 'input[placeholder*="邮箱" i]',
                            '#username', '#account', '.username input']:
                    try:
                        el = page.locator(sel).first
                        if el.count() > 0 and el.is_visible(timeout=1000):
                            user_sel = sel; break
                    except Exception:
                        continue

            if not pass_sel:
                for sel in ['input[type="password"]', '#password', '.password input']:
                    try:
                        el = page.locator(sel).first
                        if el.count() > 0 and el.is_visible(timeout=1000):
                            pass_sel = sel; break
                    except Exception:
                        continue

            if not login_btn_sel:
                for sel in ['button[type="submit"]', 'input[type="submit"]',
                            'button:has-text("登录")', 'button:has-text("登 录")',
                            'button:has-text("Sign in")', '.login-btn', '#login-btn']:
                    try:
                        el = page.locator(sel).first
                        if el.count() > 0 and el.is_visible(timeout=1000):
                            login_btn_sel = sel; break
                    except Exception:
                        continue

            # 填写表单
            if user_sel:
                try:
                    inp = page.locator(user_sel).first
                    if inp.count() > 0 and inp.is_visible(timeout=2000):
                        inp.click(timeout=2000)
                        inp.fill("")
                        inp.type(username, delay=random.randint(50, 120))
                        self._emit("log", text="[登录] 已填写用户名")
                except Exception as e:
                    self._emit("log", text=f"[登录] 填写用户名失败: {e}")

            if pass_sel:
                try:
                    inp = page.locator(pass_sel).first
                    if inp.count() > 0 and inp.is_visible(timeout=2000):
                        inp.click(timeout=2000)
                        inp.fill("")
                        inp.type(password, delay=random.randint(50, 120))
                        self._emit("log", text="[登录] 已填写密码")
                except Exception as e:
                    self._emit("log", text=f"[登录] 填写密码失败: {e}")

            # 尝试解决验证码
            captcha = self._detect_captcha()
            if captcha:
                self._try_solve_slider()

            # 点击登录
            if login_btn_sel:
                try:
                    btn = page.locator(login_btn_sel).first
                    if btn.count() > 0 and btn.is_visible(timeout=2000):
                        btn.click(timeout=3000)
                        self._emit("log", text="[登录] 已点击登录按钮")
                        time.sleep(3)
                except Exception as e:
                    self._emit("log", text=f"[登录] 点击登录按钮失败: {e}")

            # 登录后再检查是否还有滑块
            self._try_solve_slider()

            # 等登录完成
            time.sleep(2)
            return True

        except Exception as e:
            self._emit("log", text=f"[登录] 自动登录异常: {e}")
            return False

    # ================================================================
    # 滑块验证解决器
    # ================================================================
    def _detect_captcha(self):
        """检测页面是否有人机验证, 返回验证码类型描述"""
        page = self._page
        captcha_indicators = [
            ('.slider', '滑块验证'),
            ('.slide-btn', '滑块验证'),
            ('.nc_iconfont', '滑块验证'),
            ('.captcha-slider', '滑块验证'),
            ('[class*="slider" i]', '滑块验证'),
            ('iframe[src*="captcha"]', '验证码(iframe)'),
            ('iframe[src*="recaptcha"]', 'reCAPTCHA'),
            ('iframe[src*="hcaptcha"]', 'hCaptcha'),
            ('iframe[src*="verify"]', '验证码(iframe)'),
            ('.g-recaptcha', 'reCAPTCHA'),
            ('.h-captcha', 'hCaptcha'),
            ('[class*="captcha" i]', '验证码'),
            ('[class*="verify" i]', '人机验证'),
            ('#captcha', '验证码'),
            ('[src*="captcha"]', '验证码图片'),
        ]
        for sel, desc in captcha_indicators:
            try:
                el = page.locator(sel).first
                if el.count() > 0 and el.is_visible(timeout=500):
                    return desc
            except Exception:
                continue
        return None

    def _wait_for_captcha_gone(self, timeout=60):
        """等待用户手动完成验证码, 超时返回 False"""
        self._emit("log", text="[验证] 等待手动完成验证码...")
        start = time.time()
        while time.time() - start < timeout:
            time.sleep(1)
            if not self._detect_captcha():
                self._emit("log", text="[验证] 验证码已通过!")
                return True
        self._emit("log", text="[验证] 等待超时, 请检查验证码")
        return False

    def _try_solve_slider(self):
        """尝试解决简单的滑块验证码，失败时通知用户手动处理"""
        captcha_type = self._detect_captcha()
        if not captcha_type:
            return

        self._emit("log", text=f"[验证] 检测到{captcha_type}, 尝试自动处理...")
        self._emit("status", text=f"检测到{captcha_type}, 请等待...")

        page = self._page

        # 尝试自动滑块
        slider_selectors = [
            '.slider', '.slide-btn', '.nc_iconfont', '.slidetounlock',
            '.slide-verify-slider', '.captcha-slider', '[class*="slider" i]',
            '.verify-slider-btn', '#slider',
        ]
        slider_el = None
        for sel in slider_selectors:
            try:
                el = page.locator(sel).first
                if el.count() > 0 and el.is_visible(timeout=1000):
                    slider_el = el; break
            except Exception:
                continue

        if not slider_el:
            self._notify_captcha_manual(captcha_type)
            return

        self._emit("log", text="[滑块] 尝试自动拖动...")
        box = slider_el.bounding_box()
        if not box:
            self._notify_captcha_manual(captcha_type)
            return

        # 尝试找滑块轨道
        track_el = None
        for sel in ['.slider-track', '.slide-track', '.nc-lang-cnt',
                    '[class*="track" i]', '.slider-wrap']:
            try:
                el = page.locator(sel).first
                if el.count() > 0 and el.is_visible(timeout=1000):
                    track_el = el; break
            except Exception:
                continue

        # 计算滑动距离
        if track_el:
            track_box = track_el.bounding_box()
            if track_box:
                slide_distance = track_box['width'] - box['width'] + random.randint(-5, 5)
            else:
                slide_distance = 260
        else:
            slide_distance = 260

        self._emit("log", text=f"[滑块] 滑动距离: {slide_distance:.0f}px")

        # 模拟人类拖动
        start_x = box['x'] + box['width'] / 2
        start_y = box['y'] + box['height'] / 2

        page.mouse.move(start_x, start_y)
        page.mouse.down()

        steps = random.randint(30, 50)
        current_x = start_x
        for i in range(steps):
            progress = (i + 1) / steps
            eased = 1 - (1 - progress) ** 3
            target_x = start_x + slide_distance * eased
            target_y = start_y + random.uniform(-1.5, 1.5)
            current_x += (target_x - current_x) * 0.8
            page.mouse.move(current_x, target_y)
            time.sleep(random.uniform(0.005, 0.02))

        page.mouse.move(start_x + slide_distance + random.uniform(0, 3),
                        start_y + random.uniform(-1, 1))
        time.sleep(random.uniform(0.1, 0.3))
        page.mouse.up()

        self._emit("log", text="[滑块] 拖动完成")
        time.sleep(1.5)

        # 拖动后检查验证码是否消失
        captcha_left = self._detect_captcha()
        if captcha_left:
            self._notify_captcha_manual(captcha_left)

    def _notify_captcha_manual(self, captcha_type="人机验证"):
        """通知用户手动处理验证码, 并等待完成后自动恢复"""
        self._emit("log", text=f"[验证] {captcha_type}需手动处理!")
        self._emit("status", text=f"请在浏览器中完成{captcha_type}...")
        self._emit("captcha_needed")
        # 蜂鸣提示
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass
        # 等待用户手动完成 (最多2分钟)
        self._wait_for_captcha_gone(timeout=120)

    # ================================================================
    # Phase 2: 正式启动答题
    # ================================================================
    def start_solving(self, max_questions=50, question_delay=1.5,
                      option_selector="", next_selector=""):
        if not self._phase1_done.is_set():
            self._emit("log", text="[!] 请先打开浏览器")
            return
        self._solve_params = {
            "max_q": max_questions, "delay": question_delay,
            "opt_sel": option_selector, "next_sel": next_selector,
        }
        self._phase2_go.set()

    def _run_solve_loop(self, max_q, delay, opt_sel, next_sel):
        self._emit("status", text="正式开始答题...")
        self._emit("log", text=f"=== 正式启动 (最多 {max_q} 题) ===")

        consec_errors = 0
        last_body_hash = ""  # 用于检测页面是否真的变了
        same_page_count = 0
        q_num = 1
        while q_num <= max_q:
            while self._pause_flag and not self._stop_flag:
                self._emit("status", text="已暂停")
                time.sleep(0.3)
            if self._stop_flag:
                break

            # 截图前先检查页面是否和上次一样 (翻页失败检测)
            try:
                cur_hash = hash((self._page.text_content('body') or "")[:500])
            except Exception:
                cur_hash = hash(str(time.time()))
            if cur_hash == last_body_hash:
                same_page_count += 1
                if same_page_count >= 2:
                    self._emit("log", text="[完成] 页面连续未变化, 判定为最后一题")
                    # 尝试找最终提交按钮
                    for ft in self.FINAL_BUTTON_TEXTS:
                        try:
                            btn = self._page.get_by_text(ft, exact=True).first
                            if btn.count() > 0 and btn.is_visible(timeout=1000):
                                btn.click(timeout=3000)
                                self._emit("log", text=f"已点击 {ft}")
                                break
                        except Exception:
                            pass
                    break
            else:
                same_page_count = 0
                last_body_hash = cur_hash

            self._emit("progress", current=q_num, total=max_q)
            self._emit("status", text=f"第 {q_num}/{max_q} 题 - 截图识别中...")
            time.sleep(delay)

            try:
                ok = self._process_question(self._page, q_num, opt_sel, next_sel)
                if not ok:
                    consec_errors += 1
                    self._emit("log", text=f"[重试] 第{q_num}题失败 (连续{consec_errors}次)")
                    if consec_errors >= 3:
                        self._emit("log", text="连续3次失败, 自动停止")
                        self._emit("status", text="已停止(连续失败)"); break
                    time.sleep(delay)
                    continue
                consec_errors = 0

                self._emit("status", text=f"第 {q_num} 题完成, 等待翻页...")
                time.sleep(2 + random.uniform(0, 2))
                self._advance_to_next(self._page, next_sel)
                time.sleep(delay)
                q_num += 1
            except Exception as e:
                consec_errors += 1
                self._emit("log", text=f"第 {q_num} 题异常: {e}")
                if consec_errors >= 3:
                    self._emit("log", text="连续3次异常, 自动停止"); break
                time.sleep(delay); continue

        self._emit("status", text="答题结束")
        self._emit("log", text="=== 自动化结束 ===")
        self._emit("finished")
        self._cleanup()

    # ---- 控制接口 ----
    def stop(self):
        self._stop_flag = True; self._pause_flag = False
        self._phase2_go.set()
    def pause(self):
        self._pause_flag = True
    def resume(self):
        self._pause_flag = False

    def _close_browser(self):
        """仅断开浏览器, 保留 playwright"""
        try:
            if self._browser:
                self._browser.close()
        except Exception:
            pass
        self._browser = None; self._page = None; self._context = None

    def _cleanup(self):
        self._close_browser()
        try:
            if self._playwright:
                self._playwright.stop()
        except Exception:
            pass
        self._playwright = None
        self._page = None
        self._context = None

    # ---- 处理单道题 ----
    def _process_question(self, page, q_num, opt_sel, next_sel) -> bool:
        screenshot = page.screenshot(type="png", full_page=False)
        img = Image.open(BytesIO(screenshot))
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        img.save(os.path.join(HISTORY_DIR, f"auto_q{q_num}_{ts}.png"))
        self._emit("log", text=f"[截图] 第{q_num}题")

        self._emit("status", text=f"第 {q_num} 题 - 调用豆包AI...")
        client = DoubaoClient(
            api_key=self.config["api_key"], api_base=self.config["api_base"],
            model=self.config["model"],
            temperature=self.config.get("temperature", 0.3),
            max_tokens=self.config.get("max_tokens", 2048),
        )
        result = client.ask_with_image(img)
        if not result["ok"]:
            self._emit("log", text=f"[错误] AI调用失败: {result['error']}"); return False

        ai_text = result["text"]
        parsed = AnswerParser.parse(ai_text)
        self._emit("question", text=ai_text)

        if parsed["is_finished"]:
            self._emit("log", text="[完成] 已无更多题目")
            self._emit("status", text="答题已完成")
            self._stop_flag = True; return True
        if not parsed["ok"]:
            self._emit("log", text=f"[警告] 无法解析AI回复\n{ai_text[:200]}"); return False

        # --- 填空题处理 ---
        if parsed.get("q_type") == "fill_blank":
            fill_answer = parsed.get("fill_answer", "")
            self._emit("log", text=f">>> 填空题答案: {fill_answer} <<<")
            if self._fill_blank_input(page, fill_answer):
                self._emit("log", text=f">>> 第{q_num}题(填空)完成 <<<")
                self._emit("answer_log", q_num=q_num, letter="填空",
                           option_text=fill_answer, ai_response=ai_text)
                return True
            self._emit("log", text="[警告] 填空失败, 未找到输入框")
            return False

        # --- 选择题处理 ---
        all_letters = parsed.get("letters", [parsed["letter"]])
        all_texts = parsed.get("option_texts", [parsed.get("option_text", "")])
        # 去重: 防止AI回复中同一选项出现多次导致toggle取消
        seen_letters = set()
        letters, texts = [], []
        for l, t in zip(all_letters, all_texts):
            if l not in seen_letters:
                seen_letters.add(l)
                letters.append(l)
                texts.append(t)
        if len(letters) < len(all_letters):
            self._emit("log", text=f"[去重] {len(all_letters)}→{len(letters)}个选项")
        answer_str = "、".join(f"{l}. {t}" for l, t in zip(letters, texts))
        self._emit("log", text=f">>> 正确答案: {answer_str} <<<")

        is_multi = len(letters) > 1
        # 点击所有正确选项
        for i, (letter, otext) in enumerate(zip(letters, texts)):
            single = {"letter": letter, "option_text": otext, "letters": [letter]}
            if is_multi:
                # 多选题优先用 check() 确保只勾选不取消
                ok = self._check_option(page, letter, otext, opt_sel)
            else:
                ok = self._click_option(page, single, opt_sel)
            if not ok:
                self._emit("log", text=f"[警告] 点击选项 {letter} 失败")
                if i == 0:
                    return False
            time.sleep(random.uniform(0.3, 0.6))

        self._emit("log", text=f">>> 第{q_num}题完成 <<<")
        # 发送答题记录
        self._emit("answer_log", q_num=q_num,
                   letter="、".join(letters),
                   option_text=answer_str,
                   ai_response=parsed.get("full_response", ""))
        return True

    # ---- 填空题: 自动填写 ----
    def _fill_blank_input(self, page, answer: str) -> bool:
        """查找页面上的输入框并填入答案"""
        if not answer:
            return False
        selectors = [
            'input[type="text"]', 'input:not([type])', 'textarea',
            'input[name*="answer" i]', 'input[class*="answer" i]',
            'input[placeholder*="答案" i]', 'input[placeholder*="填空" i]',
            '.fill-blank input', '.blank-input', '#answer-input',
        ]
        for sel in selectors:
            try:
                inputs = page.locator(sel).all()
                for inp in inputs:
                    if inp.is_visible() and inp.is_enabled():
                        val = inp.input_value() or ""
                        if val.strip() == "":  # 只填空的输入框
                            inp.click(timeout=2000)
                            inp.fill("")
                            inp.type(answer, delay=random.randint(30, 80))
                            self._emit("log", text=f"[填空] 已填入: {answer[:40]}")
                            return True
            except Exception:
                continue
        return False

    # ---- 多选题勾选 (check 防 toggle) ----
    def _check_option(self, page, letter, option_text, opt_sel) -> bool:
        """多选题: 找到选项并确保勾选, 多种策略防漏选"""
        search_text = re.sub(r'\s+', ' ', (option_text or "").strip())
        self._emit("log", text=f"   [多选] 目标: {letter}. {search_text[:40]}")

        # 策略1: 用文字找到标签元素, 再找关联的 checkbox 并 check
        for text_to_find in ([search_text[:15]] if search_text else []) + [
            f"{letter}.", f"{letter}、", f"{letter}）", f"{letter})", f"{letter} "
        ]:
            if not text_to_find or len(text_to_find) < 1:
                continue
            try:
                el = page.get_by_text(text_to_find, exact=False).first
                if el.count() > 0 and el.is_visible(timeout=3000):
                    # 先尝试点文本元素本身 (很多自定义多选按钮点文字就能勾选)
                    try:
                        el.scroll_into_view_if_needed(timeout=2000)
                        el.click(timeout=3000)
                        self._emit("log", text=f"   [OK] 多选点击({letter}): {text_to_find[:20]}")
                        return True
                    except Exception:
                        pass
                    # 再尝试找父级中的 checkbox
                    for ancestor in ['..', '../..', '../../..', '../label', 'label']:
                        try:
                            cb = el.locator(ancestor).locator(
                                'input[type="checkbox"], input[type="radio"], '
                                '[role="checkbox"], [role="radio"]'
                            ).first
                            if cb.count() > 0:
                                cb.check(force=True, timeout=3000)
                                self._emit("log", text=f"   [OK] check({letter}) via ancestor")
                                return True
                        except Exception:
                            continue
                    # 找兄弟 checkbox
                    try:
                        cb = el.locator(
                            '~ input[type="checkbox"], ~ input[type="radio"]').first
                        if cb.count() > 0:
                            cb.check(force=True, timeout=3000)
                            self._emit("log", text=f"   [OK] check({letter}) via sibling")
                            return True
                    except Exception:
                        pass
            except Exception:
                continue

        # 策略2: 直接找包含字母标签的 label/div 并点击
        for cls in ['label', 'div', 'li', 'span']:
            try:
                els = page.locator(f'{cls}:has-text("{letter}.")').all()
                for el in els:
                    content = (el.text_content() or "").strip()
                    if search_text[:10] in content and el.is_visible():
                        el.scroll_into_view_if_needed(timeout=2000)
                        el.click(timeout=3000)
                        self._emit("log", text=f"   [OK] 多选({letter}) via {cls}")
                        return True
            except Exception:
                continue

        # 策略3: CSS选择器精确匹配
        if opt_sel:
            try:
                for el in page.query_selector_all(opt_sel):
                    content = (el.text_content() or "").strip()
                    if f"{letter}." in content[:6] or search_text[:10] in content:
                        el.scroll_into_view_if_needed(timeout=2000)
                        el.click(timeout=3000)
                        self._emit("log", text=f"   [OK] 多选({letter}) via CSS")
                        return True
            except Exception:
                pass

        # 策略4: 遍历所有 checkbox 精确匹配
        for input_sel in ['input[type="checkbox"]', 'input[type="radio"]',
                          '[role="checkbox"]', '[role="radio"]']:
            try:
                for inp in page.locator(input_sel).all():
                    if not inp.is_visible():
                        continue
                    for depth in range(1, 6):
                        try:
                            ancestor_sel = '/'.join(['..'] * depth)
                            ctx = inp.locator(ancestor_sel).text_content() or ""
                            if (f"{letter}." in ctx[:10] or f"{letter}、" in ctx[:10] or
                                (search_text[:10] and search_text[:10] in ctx)):
                                inp.check(force=True, timeout=3000)
                                self._emit("log", text=f"   [OK] check({letter}) depth={depth}")
                                return True
                        except Exception:
                            break
            except Exception:
                continue

        # 策略5: 兜底 click
        self._emit("log", text=f"   [..] 多选未找到checkbox, 尝试click({letter})")
        single = {"letter": letter, "option_text": option_text, "letters": [letter]}
        return self._click_option(page, single, opt_sel)

    # ---- 点击选项 (7种策略) ----
    def _click_option(self, page, parsed, opt_sel) -> bool:
        letter = parsed["letter"]
        search_text = re.sub(r'\s+', ' ', (parsed.get("option_text") or "").strip())

        strategies = []
        if opt_sel:
            strategies.append(("CSS选择器", lambda: self._click_by_css(page, opt_sel, search_text)))
        if search_text:
            strategies.append(("精确文字", lambda: self._click_by_text(page, search_text, exact=True)))
        if len(search_text) > 1:
            strategies.append(("模糊文字", lambda: self._click_by_text(page, search_text, exact=False)))
        strategies.append(("字母标签", lambda: self._click_letter(page, letter)))
        if search_text:
            strategies.append(("字母+文字", lambda: self._click_letter_with_text(page, letter, search_text)))
        if len(search_text) >= 8:
            strategies.append(("前8字", lambda: self._click_by_text(page, search_text[:8], exact=False)))
        strategies.append(("关联输入", lambda: self._click_nearby_input(page, letter, search_text)))

        for name, func in strategies:
            try:
                if func():
                    self._emit("log", text=f"   [OK] 点击成功({name})")
                    self._highlight(page); return True
            except Exception as e:
                self._emit("log", text=f"   [..] {name}: {e}")
        return False

    def _click_by_text(self, page, text, exact):
        if not text: return False
        try:
            loc = page.get_by_text(text, exact=exact).first
            if loc.is_visible(timeout=3000):
                loc.scroll_into_view_if_needed(timeout=2000)
                loc.click(timeout=3000); return True
        except: pass
        try:
            loc = page.locator(f':has-text("{text.replace(chr(34),chr(92)+chr(34))}")').first
            if loc.is_visible(timeout=2000):
                loc.scroll_into_view_if_needed(timeout=2000)
                loc.click(timeout=3000); return True
        except: pass
        return False

    def _click_by_css(self, page, selector, text):
        try:
            for el in page.query_selector_all(selector):
                content = (el.text_content() or "").strip()
                if text in content or (content and content[:20] in text):
                    if el.is_visible():
                        el.scroll_into_view_if_needed(timeout=2000)
                        el.click(timeout=3000); return True
        except: pass
        return False

    def _click_letter(self, page, letter):
        for pat in [f"{letter}.", f"{letter}、", f"{letter}．", f"{letter})", f"{letter}）", f"{letter} "]:
            try:
                loc = page.get_by_text(pat, exact=False).first
                if loc.is_visible(timeout=2000):
                    loc.scroll_into_view_if_needed(timeout=2000)
                    loc.click(timeout=3000); return True
            except: continue
        return False

    def _click_letter_with_text(self, page, letter, text):
        if not text: return False
        for pat in [f"{letter}.", f"{letter}、", f"{letter}．", f"{letter})", f"{letter}）"]:
            try:
                for el in page.locator(f':has-text("{pat}")').all():
                    content = (el.text_content() or "").strip()
                    if text[:8] in content and el.is_visible():
                        el.scroll_into_view_if_needed(timeout=2000)
                        el.click(timeout=3000); return True
            except: continue
        return False

    def _click_nearby_input(self, page, letter, text):
        search = text[:10] if text else letter
        try:
            container = page.locator(f':has-text("{search.replace(chr(34),chr(92)+chr(34))}")').first
            if container.count() > 0 and container.is_visible(timeout=2000):
                for sel in ['input[type="radio"]', 'input[type="checkbox"]']:
                    inp = container.locator(sel).first
                    if inp.count() > 0:
                        inp.check(timeout=3000, force=True); return True
                container.scroll_into_view_if_needed(timeout=2000)
                container.click(timeout=3000); return True
        except: pass
        return False

    def _highlight(self, page):
        try:
            page.evaluate("""const el=document.activeElement;if(el){const o=el.style.outline;
                el.style.outline='3px solid #00FF00';setTimeout(()=>{el.style.outline=o},800);}""")
        except: pass

    # ---- 进入下一题 (7种策略) ----
    def _advance_to_next(self, page, next_sel):
        self._emit("status", text="进入下一题...")

        if next_sel:
            try:
                btn = page.locator(next_sel).first
                if btn.is_visible(timeout=2000):
                    btn.scroll_into_view_if_needed(timeout=2000)
                    btn.click(timeout=3000)
                    self._emit("log", text="   -> 下一题(CSS)"); return
            except: pass
        for text in self.COMMON_NEXT_TEXTS:
            try:
                btn = page.get_by_text(text, exact=True).first
                if btn.is_visible(timeout=1000):
                    btn.scroll_into_view_if_needed(timeout=2000)
                    btn.click(timeout=3000)
                    self._emit("log", text=f"   -> 下一题({text})"); return
            except: continue
        for cls in ['next', 'btn-next', 'continue']:
            try:
                btn = page.locator(f'[class*="{cls}" i]').first
                if btn.is_visible(timeout=1000):
                    btn_text = (btn.text_content() or "").strip()
                    # 跳过"上一题"/"保存"/"交卷"等按钮
                    if any(skip in btn_text for skip in
                           ['上一题', '上一页', 'Previous', '上一步'] +
                           list(self.FINAL_BUTTON_TEXTS)):
                        continue
                    btn.scroll_into_view_if_needed(timeout=2000)
                    btn.click(timeout=3000)
                    self._emit("log", text=f"   -> 下一题(class={cls})"); return
            except: continue
        try:
            btn = page.locator('[class*="btn" i]').last
            if btn.is_visible(timeout=1000):
                btn_text = (btn.text_content() or "").strip()
                # 如果最后一个btn是"保存/交卷", 按最终提交处理
                if any(ft in btn_text for ft in self.FINAL_BUTTON_TEXTS):
                    self._emit("log", text=f"[完成] 最后按钮: {btn_text}")
                    btn.scroll_into_view_if_needed(timeout=2000)
                    btn.click(timeout=3000)
                    self._emit("log", text="已提交最后一题")
                    self._stop_flag = True
                    return
                btn.scroll_into_view_if_needed(timeout=2000)
                btn.click(timeout=3000)
                self._emit("log", text="   -> 按钮(btn)"); return
        except: pass
        # 所有翻页策略都失败 → 检测是否是最后一题
        for final_text in self.FINAL_BUTTON_TEXTS:
            try:
                btn = page.get_by_text(final_text, exact=True).first
                if btn.count() > 0 and btn.is_visible(timeout=1000):
                    self._emit("log", text=f"[完成] 检测到最后按钮: {final_text}")
                    btn.scroll_into_view_if_needed(timeout=2000)
                    btn.click(timeout=3000)
                    self._emit("log", text="已提交最后一题")
                    self._stop_flag = True
                    return
            except Exception:
                continue

        self._emit("log", text="   -> 等待自动跳转..."); time.sleep(5)


# ============================================================================
# 设置窗口
# ============================================================================
class SettingsDialog:
    """API 和参数配置窗口"""

    PRESETS = {
        "火山引擎 Ark (豆包)": {
            "api_base": "https://ark.cn-beijing.volces.com/api/v3",
            "model": "doubao-seed-2-0-pro-260215",
        },
        "OpenAI": {
            "api_base": "https://api.openai.com/v1",
            "model": "gpt-4o",
        },
        "自定义": {
            "api_base": "",
            "model": "",
        },
    }

    def __init__(self, parent, config, on_save):
        self.config = config
        self.on_save = on_save
        self.win = tk.Toplevel(parent)
        self.win.title("设置 / Settings")
        self.win.geometry("560x680")
        self.win.resizable(False, True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg="#f0f4f8")
        self._build()

    def _section_header(self, parent, title, color):
        """绘制醒目的分区标题条"""
        bar = tk.Frame(parent, bg=color, height=28)
        bar.pack(fill=tk.X, pady=(12, 4))
        bar.pack_propagate(False)
        tk.Label(bar, text=f"  {title}", font=("Microsoft YaHei", 10, "bold"),
                 bg=color, fg="#ffffff").pack(side=tk.LEFT, padx=10, pady=3)
        return bar

    def _build(self):
        C = {"BG": "#f0f4f8", "FG": "#2d3436", "ACCENT": "#4a90d9",
             "CARD": "#ffffff", "BTN": "#e8ecf0", "SEL": "#d0d8e0",
             "SUB": "#888888", "GREEN": "#27ae60", "RED": "#ef4444",
             "YELLOW": "#f59e0b", "PURPLE": "#8b5cf6"}
        FONT = ("Microsoft YaHei", 9)
        FONT_B = ("Microsoft YaHei", 10, "bold")
        FONT_T = ("Segoe UI", 18, "bold")

        # 外层可滚动
        canvas = tk.Canvas(self.win, bg=C["BG"], highlightthickness=0)
        scrollbar = tk.Scrollbar(self.win, orient=tk.VERTICAL, command=canvas.yview)
        self.scroll_frame = tk.Frame(canvas, bg=C["BG"])
        self.scroll_frame.bind("<Configure>", lambda e: canvas.configure(
            scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=self.scroll_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        # 鼠标滚轮
        def _on_mwheel(event): canvas.yview_scroll(int(-1*(event.delta/120)), "units")
        canvas.bind_all("<MouseWheel>", _on_mwheel)
        self.win.bind("<Destroy>", lambda e: canvas.unbind_all("<MouseWheel>"))

        f = tk.Frame(self.scroll_frame, bg=C["BG"])
        f.pack(fill=tk.BOTH, expand=True, padx=16, pady=12)

        # 标题
        tk.Label(f, text="Auto Quiz Solver 设置", font=FONT_T, bg=C["BG"],
                 fg=C["ACCENT"]).pack(anchor="w", pady=(0, 14))

        # ==================== API 设置 ====================
        self._section_header(f, "API 配置", C["ACCENT"])

        card1 = tk.Frame(f, bg=C["CARD"], highlightthickness=1,
                         highlightbackground="#bfdbfe", padx=14, pady=10)
        card1.pack(fill=tk.X, pady=(0, 10))

        tk.Label(card1, text="API 预设", font=FONT_B, bg=C["CARD"], fg=C["FG"]).pack(anchor="w")
        preset_names = list(self.PRESETS.keys())
        self.preset_var = tk.StringVar(value=preset_names[0])
        cb = ttk.Combobox(card1, textvariable=self.preset_var, values=preset_names,
                          state="readonly", font=FONT)
        cb.pack(fill=tk.X, pady=(2, 8)); cb.bind("<<ComboboxSelected>>", self._on_preset)

        tk.Label(card1, text="API Key", font=FONT_B, bg=C["CARD"], fg=C["FG"]).pack(anchor="w")
        kf = tk.Frame(card1, bg=C["CARD"]); kf.pack(fill=tk.X, pady=(2, 8))
        self.api_key_var = tk.StringVar(value=self.config.get("api_key", ""))
        self.key_entry = tk.Entry(kf, textvariable=self.api_key_var, show="*",
                                   font=FONT, bg=C["BTN"], fg=C["FG"], relief=tk.FLAT)
        self.key_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=2)
        self.show_key = tk.BooleanVar(value=False)
        tk.Checkbutton(kf, text="显示", variable=self.show_key, bg=C["CARD"], fg=C["SUB"],
                       selectcolor=C["BTN"], activebackground=C["CARD"],
                       command=lambda: self.key_entry.config(
                           show="" if self.show_key.get() else "*")).pack(side=tk.LEFT, padx=4)

        tk.Label(card1, text="API 地址", font=FONT_B, bg=C["CARD"], fg=C["FG"]).pack(anchor="w")
        self.api_base_var = tk.StringVar(value=self.config.get("api_base", ""))
        tk.Entry(card1, textvariable=self.api_base_var, font=("Consolas", 8),
                 bg=C["BTN"], fg=C["FG"], relief=tk.FLAT).pack(fill=tk.X, pady=(2, 8), ipady=2)

        tk.Label(card1, text="模型名称", font=FONT_B, bg=C["CARD"], fg=C["FG"]).pack(anchor="w")
        self.model_var = tk.StringVar(value=self.config.get("model", ""))
        ttk.Combobox(card1, textvariable=self.model_var, values=[
            "doubao-seed-2-0-pro-260215", "doubao-seed-1.6-vision-250815",
            "doubao-vision-pro-32k", "gpt-4o", "gpt-4o-mini", "claude-sonnet-4-6",
        ], font=FONT).pack(fill=tk.X, pady=(2, 0))

        # Temperature + Tokens
        pf = tk.Frame(card1, bg=C["CARD"]); pf.pack(fill=tk.X, pady=(10, 0))
        tk.Label(pf, text=f"Temperature: {self.config.get('temperature', 0.0):.1f}",
                 font=FONT, bg=C["CARD"], fg=C["SUB"]).pack(side=tk.LEFT)
        self.temp_var = tk.DoubleVar(value=self.config.get("temperature", 0.0))
        self.lbl_temp = pf.winfo_children()[-1]
        self.temp_var.trace_add("write",
            lambda *a: self.lbl_temp.config(text=f"Temperature: {self.temp_var.get():.1f}"))
        tk.Scale(pf, from_=0.0, to=1.0, resolution=0.1, variable=self.temp_var,
                 orient=tk.HORIZONTAL, length=100, bg=C["CARD"], fg=C["FG"],
                 troughcolor=C["BTN"], activebackground=C["ACCENT"],
                 highlightthickness=0).pack(side=tk.LEFT, padx=8)

        tk.Label(pf, text="Max Tokens:", font=FONT, bg=C["CARD"], fg=C["SUB"]).pack(side=tk.LEFT, padx=(10, 0))
        self.max_tok_var = tk.IntVar(value=self.config.get("max_tokens", 1024))
        tk.Spinbox(pf, from_=64, to=32768, textvariable=self.max_tok_var, width=6,
                    font=FONT, bg=C["BTN"], fg=C["FG"], buttonbackground=C["BTN"],
                    relief=tk.FLAT, borderwidth=1).pack(side=tk.LEFT, padx=4)

        # ==================== 默认参数 ====================
        self._section_header(f, "默认答题参数", C["PURPLE"])

        card2 = tk.Frame(f, bg=C["CARD"], highlightthickness=1,
                         highlightbackground="#ddd6fe", padx=14, pady=10)
        card2.pack(fill=tk.X, pady=(0, 10))

        df = tk.Frame(card2, bg=C["CARD"]); df.pack(fill=tk.X)
        tk.Label(df, text="默认最大题数:", font=FONT, bg=C["CARD"], fg=C["FG"]).pack(side=tk.LEFT)
        self.def_max_q = tk.IntVar(value=self.config.get("max_questions", 50))
        tk.Spinbox(df, from_=1, to=999, textvariable=self.def_max_q, width=5,
                    font=FONT, bg=C["BTN"], fg=C["FG"], relief=tk.FLAT).pack(side=tk.LEFT, padx=4)
        tk.Label(df, text="    默认延迟(秒):", font=FONT, bg=C["CARD"], fg=C["FG"]).pack(side=tk.LEFT)
        self.def_delay = tk.DoubleVar(value=self.config.get("question_delay", 1.5))
        tk.Spinbox(df, from_=0.5, to=30, increment=0.5, textvariable=self.def_delay, width=5,
                    font=FONT, bg=C["BTN"], fg=C["FG"], relief=tk.FLAT).pack(side=tk.LEFT, padx=4)

        tk.Label(card2, text="浏览器路径 (留空=自动检测)", font=FONT, bg=C["CARD"],
                 fg=C["SUB"]).pack(anchor="w", pady=(8, 2))
        self.browser_path_var = tk.StringVar(value=self.config.get("browser_path", ""))
        tk.Entry(card2, textvariable=self.browser_path_var, font=("Consolas", 8),
                 bg=C["BTN"], fg=C["FG"], relief=tk.FLAT).pack(fill=tk.X, ipady=2)

        # ==================== 自动登录 ====================
        self._section_header(f, "自动登录 (可选)", C["GREEN"])

        card3 = tk.Frame(f, bg=C["CARD"], highlightthickness=1,
                         highlightbackground="#bbf7d0", padx=14, pady=10)
        card3.pack(fill=tk.X, pady=(0, 10))

        self.auto_login_var = tk.BooleanVar(value=self.config.get("auto_login", False))
        tk.Checkbutton(card3, text="  启用自动登录", variable=self.auto_login_var,
                       font=FONT_B, bg=C["CARD"], fg=C["FG"], activebackground=C["CARD"],
                       selectcolor=C["CARD"]).pack(anchor="w")

        for label, key, is_pass in [
            ("用户名/手机号", "login_username", False),
            ("密码", "login_password", True),
        ]:
            row = tk.Frame(card3, bg=C["CARD"]); row.pack(fill=tk.X, pady=(4, 0))
            tk.Label(row, text=label, font=FONT, bg=C["CARD"], fg=C["SUB"],
                     width=12, anchor="e").pack(side=tk.LEFT, padx=(0, 6))
            var = tk.StringVar(value=self.config.get(key, ""))
            setattr(self, f"{key}_var", var)
            tk.Entry(row, textvariable=var, font=FONT, bg=C["BTN"], fg=C["FG"],
                     relief=tk.FLAT, show="*" if is_pass else "").pack(side=tk.LEFT, fill=tk.X,
                                                                        expand=True, ipady=2)

        tk.Label(card3, text="登录表单选择器 (留空=自动检测)", font=("Microsoft YaHei", 7),
                 bg=C["CARD"], fg=C["SUB"]).pack(anchor="w", pady=(8, 2))
        for label, key in [
            ("用户名输入框:", "username_selector"),
            ("密码输入框:", "password_selector"),
            ("登录按钮:", "login_button_selector"),
        ]:
            row = tk.Frame(card3, bg=C["CARD"]); row.pack(fill=tk.X)
            tk.Label(row, text=label, font=("Microsoft YaHei", 7), bg=C["CARD"], fg=C["SUB"],
                     width=12, anchor="e").pack(side=tk.LEFT, padx=(0, 4))
            var = tk.StringVar(value=self.config.get(key, ""))
            setattr(self, f"login_{key}_var", var)
            tk.Entry(row, textvariable=var, font=("Consolas", 7), bg=C["BTN"], fg=C["FG"],
                     relief=tk.FLAT).pack(side=tk.LEFT, fill=tk.X, expand=True)

        # ==================== 存储管理 ====================
        self._section_header(f, "存储管理", C["RED"])

        card4 = tk.Frame(f, bg=C["CARD"], highlightthickness=1,
                         highlightbackground="#fecaca", padx=14, pady=10)
        card4.pack(fill=tk.X, pady=(0, 10))

        cache_size = self._get_cache_size()
        tk.Label(card4, text=f"当前截图缓存大小: {cache_size}", font=("Microsoft YaHei", 11, "bold"),
                 bg=C["CARD"], fg=C["FG"]).pack(anchor="w", pady=(0, 8))

        tk.Button(card4, text="清  除  截  图  缓  存", command=self._clear_cache,
                  font=("Microsoft YaHei", 11, "bold"), bg=C["RED"], fg="#ffffff",
                  activebackground="#dc2626", relief=tk.FLAT,
                  padx=20, pady=8, cursor="hand2").pack(fill=tk.X)
        tk.Button(card4, text="清除浏览器登录数据 (需重新登录)", command=self._clear_browser_data,
                  font=("Microsoft YaHei", 8), bg=C["YELLOW"], fg="#1e1e2e",
                  activebackground="#e08f00", relief=tk.FLAT,
                  padx=14, pady=4, cursor="hand2").pack(fill=tk.X, pady=(4, 0))

        # ==================== 保存 ====================
        bf = tk.Frame(f, bg=C["BG"]); bf.pack(pady=(4, 0))
        tk.Button(bf, text="保  存  设  置", command=self._save,
                  font=("Microsoft YaHei", 12, "bold"),
                  bg=C["GREEN"], fg="#ffffff", activebackground="#16a34a",
                  relief=tk.FLAT, padx=40, pady=8, cursor="hand2").pack(side=tk.LEFT, padx=5)
        tk.Button(bf, text="取  消", command=self.win.destroy,
                  font=("Microsoft YaHei", 10), bg=C["BTN"], fg=C["FG"],
                  activebackground=C["SEL"], relief=tk.FLAT, padx=24, pady=8,
                  cursor="hand2").pack(side=tk.LEFT, padx=5)

    def _get_cache_size(self):
        """获取截图缓存大小"""
        import glob
        total = 0
        for d in [os.path.join(APP_DIR, "quiz_auto_screenshots"),
                  os.path.join(APP_DIR, "quiz_screenshots")]:
            if os.path.isdir(d):
                for f in glob.glob(os.path.join(d, "*")):
                    try:
                        total += os.path.getsize(f)
                    except Exception:
                        pass
        if total > 1024 * 1024 * 1024:
            return f"{total / (1024**3):.1f} GB"
        elif total > 1024 * 1024:
            return f"{total / (1024**2):.1f} MB"
        elif total > 1024:
            return f"{total / 1024:.0f} KB"
        return "0 KB"

    def _clear_cache(self):
        """清除截图缓存"""
        import glob, shutil as _shutil
        cleared = 0
        for d in [os.path.join(APP_DIR, "quiz_auto_screenshots"),
                  os.path.join(APP_DIR, "quiz_screenshots")]:
            if os.path.isdir(d):
                for f in glob.glob(os.path.join(d, "*.png")):
                    try:
                        os.remove(f); cleared += 1
                    except Exception:
                        pass
        messagebox.showinfo("完成", f"已清除 {cleared} 张截图缓存", parent=self.win)
        self.win.destroy()

    def _clear_browser_data(self):
        """清除浏览器 Profile 数据"""
        import shutil as _shutil
        if messagebox.askyesno("确认", "清除浏览器数据后需重新登录。确定?", parent=self.win):
            for d in ["edge_profile", "browser_profile"]:
                path = os.path.join(APP_DIR, d)
                if os.path.isdir(path):
                    _shutil.rmtree(path, ignore_errors=True)
            messagebox.showinfo("完成", "浏览器数据已清除", parent=self.win)

    def _on_preset(self, event=None):
        preset = self.PRESETS.get(self.preset_var.get(), {})
        if preset.get("api_base"):
            self.api_base_var.set(preset["api_base"])
        if preset.get("model"):
            self.model_var.set(preset["model"])

    def _save(self):
        self.config["api_key"] = self.api_key_var.get().strip()
        self.config["api_base"] = self.api_base_var.get().strip()
        self.config["model"] = self.model_var.get().strip()
        self.config["temperature"] = self.temp_var.get()
        self.config["max_tokens"] = self.max_tok_var.get()
        self.config["max_questions"] = self.def_max_q.get()
        self.config["question_delay"] = self.def_delay.get()
        self.config["browser_path"] = self.browser_path_var.get().strip()
        self.config["auto_login"] = self.auto_login_var.get()
        self.config["login_username"] = self.login_username_var.get().strip()
        self.config["login_password"] = self.login_password_var.get().strip()
        self.config["username_selector"] = self.username_selector_var.get().strip()
        self.config["password_selector"] = self.password_selector_var.get().strip()
        self.config["login_button_selector"] = self.login_button_selector_var.get().strip()
        save_config(self.config)
        self.on_save()
        self.win.destroy()


# ============================================================================
# 答题回顾窗口 - 可视化题目小球
# ============================================================================
class ReviewWindow:
    """显示所有已答题目的可视化面板，鼠标悬停小球显示详情"""

    def __init__(self, parent, history, theme):
        self.history = history  # [{q_num, letter, option_text, ai_response}, ...]
        self.theme = theme
        self.tooltip = None

        self.win = tk.Toplevel(parent)
        self.win.title("答题回顾")
        self.win.geometry("680x520")
        self.win.minsize(400, 300)
        self.win.configure(bg=theme["BG"])
        self.win.attributes("-topmost", True)

        self._build()

    def _build(self):
        C = self.theme

        # 标题
        hf = tk.Frame(self.win, bg=C["CARD"], height=40, highlightthickness=1,
                      highlightbackground="#dce3ea")
        hf.pack(fill=tk.X); hf.pack_propagate(False)
        tk.Label(hf, text="  答题回顾", font=("Microsoft YaHei", 12, "bold"),
                 bg=C["CARD"], fg=C["FG"]).pack(side=tk.LEFT, padx=12, pady=6)
        tk.Label(hf, text=f"共 {len(self.history)} 题  ",
                 font=("Microsoft YaHei", 9), bg=C["CARD"], fg=C["SUB"]).pack(side=tk.RIGHT, padx=12)

        # 可滚动画布
        container = tk.Frame(self.win, bg=C["BG"])
        container.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        canvas = tk.Canvas(container, bg=C["BG"], highlightthickness=0)
        scrollbar = tk.Scrollbar(container, orient=tk.VERTICAL, command=canvas.yview)
        self.scroll_frame = tk.Frame(canvas, bg=C["BG"])

        self.scroll_frame.bind("<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        canvas.create_window((0, 0), window=self.scroll_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # 绑定鼠标滚轮
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        canvas.bind_all("<MouseWheel>", _on_mousewheel)
        self.win.bind("<Destroy>", lambda e: canvas.unbind_all("<MouseWheel>"))

        # 绘制小球网格
        self._draw_balls()

    def _draw_balls(self):
        C = self.theme
        BALL_SIZE = 48
        COLS = 10
        PAD_X, PAD_Y = 14, 14

        for i, item in enumerate(self.history):
            row, col = divmod(i, COLS)
            x = PAD_X + col * (BALL_SIZE + PAD_X)
            y = PAD_Y + row * (BALL_SIZE + PAD_Y + 28)  # +28 for label

            # 单个题目的容器
            cell = tk.Frame(self.scroll_frame, bg=C["BG"], width=BALL_SIZE + PAD_X,
                            height=BALL_SIZE + PAD_Y + 28)
            cell.grid(row=row, column=col, padx=2, pady=2)
            cell.pack_propagate(False)

            # 圆形小球
            ball = tk.Canvas(cell, width=BALL_SIZE, height=BALL_SIZE,
                             bg=C["BG"], highlightthickness=0)
            ball.pack()
            ball.create_oval(2, 2, BALL_SIZE - 2, BALL_SIZE - 2,
                             fill=C["GREEN"], outline="", tags="ball")
            ball.create_text(BALL_SIZE // 2, BALL_SIZE // 2,
                             text=str(item["q_num"]),
                             font=("Segoe UI", 13, "bold"),
                             fill="#ffffff", tags="num")

            # 题号标签
            tk.Label(cell, text=f"Q{item['q_num']}", font=("Microsoft YaHei", 7),
                     bg=C["BG"], fg=C["SUB"]).pack()

            # 鼠标事件 - 显示 tooltip
            ball.bind("<Enter>", lambda e, it=item, b=ball: self._show_tooltip(b, it))
            ball.bind("<Leave>", lambda e: self._hide_tooltip())
            # 点击事件 - 查看AI回复
            ball.bind("<Button-1>", lambda e, it=item: self._show_detail(it))

        # 如果没有记录
        if not self.history:
            tk.Label(self.scroll_frame, text="暂无答题记录\n\n点击 [正式启动] 开始答题后\n每题结果会显示在这里",
                     font=("Microsoft YaHei", 11), bg=C["BG"], fg=C["SUB"],
                     justify=tk.CENTER).pack(expand=True, pady=60)

    def _show_tooltip(self, ball, item):
        C = self.theme
        if self.tooltip:
            self.tooltip.destroy()

        # 创建浮动提示
        x = ball.winfo_rootx() + 54
        y = ball.winfo_rooty() - 10

        self.tooltip = tk.Toplevel(self.win)
        self.tooltip.wm_overrideredirect(True)
        self.tooltip.wm_geometry(f"+{x}+{y}")
        self.tooltip.configure(bg=C["CARD"])

        f = tk.Frame(self.tooltip, bg=C["CARD"], highlightthickness=1,
                     highlightbackground=C["ACCENT"], padx=10, pady=8)
        f.pack()

        tk.Label(f, text=f"第 {item['q_num']} 题", font=("Microsoft YaHei", 10, "bold"),
                 bg=C["CARD"], fg=C["FG"]).pack(anchor="w")
        tk.Label(f, text=f"答案: {item['letter']}. {item['option_text'][:60]}",
                 font=("Microsoft YaHei", 9), bg=C["CARD"], fg=C["ACCENT"],
                 wraplength=260, justify=tk.LEFT).pack(anchor="w", pady=(3, 0))
        tk.Label(f, text="点击小球查看完整AI回复",
                 font=("Microsoft YaHei", 7), bg=C["CARD"], fg=C["SUB"]).pack(anchor="w", pady=(2, 0))

    def _hide_tooltip(self):
        if self.tooltip:
            self.tooltip.destroy()
            self.tooltip = None

    def _show_detail(self, item):
        """点击小球查看该题的完整AI回复"""
        C = self.theme
        detail = tk.Toplevel(self.win)
        detail.title(f"第 {item['q_num']} 题详情")
        detail.geometry("580x420")
        detail.configure(bg=C["BG"])
        detail.attributes("-topmost", True)

        hf = tk.Frame(detail, bg=C["CARD"], height=36, highlightthickness=1,
                      highlightbackground="#dce3ea")
        hf.pack(fill=tk.X); hf.pack_propagate(False)
        tk.Label(hf, text=f"  第 {item['q_num']} 题 - 答案: {item['letter']}. {item['option_text'][:50]}",
                 font=("Microsoft YaHei", 10, "bold"), bg=C["CARD"], fg=C["ACCENT"]).pack(side=tk.LEFT, padx=10, pady=6)

        st = scrolledtext.ScrolledText(detail, font=("Microsoft YaHei", 10), wrap=tk.WORD,
                                        bg=C["CARD"], fg=C["FG"], relief=tk.FLAT, borderwidth=0)
        st.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        st.insert("1.0", item.get("ai_response", "无AI回复"))
        st.config(state=tk.DISABLED)


# ============================================================================
# 控制面板 UI
# ============================================================================
class AutoControlPanel:
    def __init__(self):
        self.config = load_config()
        self.automator = QuizAutomator(self.config)
        self._browser_open = False
        self._solving = False
        self._paused = False
        self._last_answer_text = ""
        self._answer_history = []  # [{q_num, letter, option_text, ai_response}, ...]

        self.root = tk.Tk()
        self.root.title("Auto Quiz Solver v2.1")
        self.root.configure(bg="#f0f4f8")

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        self._apply_theme(style)

        self.root.geometry("620x720")
        self.root.minsize(500, 560)
        self.root.attributes("-topmost", True)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self.root.update_idletasks()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w, h = 620, 720
        self.root.geometry(f"{w}x{h}+{(sw-w)//2}+{(sh-h)//2}")

        self._build_ui()
        self._poll_events()
        self.root.mainloop()

    def _apply_theme(self, style):
        """现代清新主题"""
        BG = "#f5f7fa"; FG = "#1a1a2e"; ACCENT = "#5b8def"
        CARD = "#ffffff"; BTN_BG = "#eef1f5"; SEL_BG = "#dfe6f0"
        GREEN = "#22c55e"; RED = "#ef4444"; YELLOW = "#f59e0b"
        SUB = "#94a3b8"; BORDER = "#e2e8f0"; HOVER = "#f0f4ff"

        style.configure(".", background=BG, foreground=FG, fieldbackground=CARD)
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=FG)
        style.configure("TLabelframe", background=BG, foreground=SUB, borderwidth=1,
                        relief="solid")
        style.configure("TLabelframe.Label", background=BG, foreground=ACCENT,
                        font=("Microsoft YaHei", 8, "bold"))
        style.configure("TEntry", fieldbackground=CARD, foreground=FG, borderwidth=1,
                        relief="solid")
        style.configure("TSpinbox", fieldbackground=CARD, foreground=FG, borderwidth=1,
                        relief="solid")

        self._theme = {"BG": BG, "FG": FG, "ACCENT": ACCENT, "CARD": CARD,
                       "BTN": BTN_BG, "SEL": SEL_BG, "GREEN": GREEN,
                       "RED": RED, "YELLOW": YELLOW, "SUB": SUB,
                       "BORDER": BORDER, "HOVER": HOVER}

    def _card(self, parent, **kw):
        """创建带边框的卡片容器，返回可直接 pack 的内部 frame"""
        C = self._theme
        outer = tk.Frame(parent, bg=C["BORDER"], highlightthickness=1,
                         highlightbackground=C["BORDER"])
        inner = tk.Frame(outer, bg=C["CARD"], **kw)
        inner.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)
        return outer, inner

    def _build_ui(self):
        FONT = ("Microsoft YaHei", 9)
        FONT_B = ("Microsoft YaHei", 10, "bold")
        FONT_T = ("Segoe UI", 16, "bold")
        FONT_LOG = ("Cascadia Code", 8)
        C = self._theme

        main = tk.Frame(self.root, bg=C["BG"])
        main.pack(fill=tk.BOTH, expand=True)

        # ---- 标题栏 ----
        header = tk.Frame(main, bg=C["CARD"], height=48)
        header.pack(fill=tk.X)
        header.pack_propagate(False)
        # 左侧 Logo 区
        logo = tk.Frame(header, bg=C["ACCENT"], width=4); logo.pack(side=tk.LEFT, fill=tk.Y)
        tk.Label(header, text="  Auto Quiz Solver", font=FONT_T, bg=C["CARD"],
                 fg=C["FG"]).pack(side=tk.LEFT, padx=(10, 0), pady=8)
        tk.Label(header, text="v2.2", font=("Segoe UI", 8, "bold"),
                 bg=C["ACCENT"], fg="#ffffff").pack(side=tk.LEFT, padx=8, pady=2)
        # 右侧状态标签
        self.header_status = tk.Label(header, text="  ● 待机  ", font=("Microsoft YaHei", 9),
                                       bg=C["CARD"], fg=C["SUB"])
        self.header_status.pack(side=tk.RIGHT, padx=12)

        content = tk.Frame(main, bg=C["BG"])
        content.pack(fill=tk.BOTH, expand=True, padx=16, pady=12)

        # ---- URL 输入卡片 ----
        tk.Label(content, text="目标网址", font=FONT_B, bg=C["BG"], fg=C["FG"]).pack(anchor="w")
        url_outer, url_inner = self._card(content)
        url_outer.pack(fill=tk.X, pady=(4, 12))
        self.url_var = tk.StringVar(value=self.config.get("last_url", ""))
        self.url_entry = tk.Entry(url_inner, textvariable=self.url_var, font=FONT,
                                   bg=C["CARD"], fg=C["FG"], insertbackground=C["ACCENT"],
                                   relief=tk.FLAT, borderwidth=0)
        self.url_entry.pack(fill=tk.X, padx=10, pady=4, ipady=4)

        # ---- 参数行 ----
        pf = tk.Frame(content, bg=C["BG"]); pf.pack(fill=tk.X, pady=(0, 12))
        self.max_q_var = tk.IntVar(value=self.config.get("max_questions", 50))
        self.delay_var = tk.DoubleVar(value=self.config.get("question_delay", 1.5))
        for label, var in [("题目上限", self.max_q_var), ("题间延迟(秒)", self.delay_var)]:
            item = tk.Frame(pf, bg=C["BG"]); item.pack(side=tk.LEFT, padx=(0, 24))
            tk.Label(item, text=label, font=("Microsoft YaHei", 8), bg=C["BG"], fg=C["SUB"]).pack(anchor="w")
            s = tk.Spinbox(item, from_=1, to=999 if var is self.max_q_var else 30,
                            increment=1 if var is self.max_q_var else 0.5,
                            textvariable=var, width=6, font=FONT, bg=C["CARD"],
                            fg=C["FG"], buttonbackground=C["BTN"],
                            relief=tk.FLAT, borderwidth=1, highlightthickness=1,
                            highlightbackground=C["BORDER"])
            s.pack(ipady=2)

        # ---- 选择器 (折叠) ----
        adv = tk.LabelFrame(content, text=" CSS 选择器 ", font=("Microsoft YaHei", 8, "bold"),
                            bg=C["BG"], fg=C["SUB"], highlightthickness=1,
                            highlightbackground=C["BORDER"], padx=10, pady=8)
        adv.pack(fill=tk.X, pady=(0, 12))
        # 选项选择器
        row1 = tk.Frame(adv, bg=C["BG"]); row1.pack(fill=tk.X, pady=(0, 4))
        tk.Label(row1, text="选项元素", font=("Microsoft YaHei", 8), bg=C["BG"], fg=C["SUB"],
                 width=10, anchor="e").pack(side=tk.LEFT, padx=(0, 6))
        self.opt_sel_var = tk.StringVar(value=self.config.get("option_selector", ""))
        tk.Entry(row1, textvariable=self.opt_sel_var, font=("Consolas", 8),
                 bg=C["CARD"], fg=C["FG"], relief=tk.FLAT, borderwidth=1,
                 highlightthickness=1, highlightbackground=C["BORDER"],
                 insertbackground=C["ACCENT"]).pack(side=tk.LEFT, fill=tk.X, expand=True)
        # 下一题选择器
        row2 = tk.Frame(adv, bg=C["BG"]); row2.pack(fill=tk.X, pady=(0, 4))
        tk.Label(row2, text="下一题按钮", font=("Microsoft YaHei", 8), bg=C["BG"], fg=C["SUB"],
                 width=10, anchor="e").pack(side=tk.LEFT, padx=(0, 6))
        self.next_sel_var = tk.StringVar(value=self.config.get("next_selector", ""))
        tk.Entry(row2, textvariable=self.next_sel_var, font=("Consolas", 8),
                 bg=C["CARD"], fg=C["FG"], relief=tk.FLAT, borderwidth=1,
                 highlightthickness=1, highlightbackground=C["BORDER"],
                 insertbackground=C["ACCENT"]).pack(side=tk.LEFT, fill=tk.X, expand=True)

        # ---- 状态卡片 ----
        sc_outer, sc_inner = self._card(content)
        sc_outer.pack(fill=tk.X, pady=(0, 12))
        si = tk.Frame(sc_inner, bg=C["CARD"]); si.pack(fill=tk.X, padx=14, pady=10)
        self.status_dot = tk.Canvas(si, width=12, height=12, bg=C["CARD"], highlightthickness=0)
        self.status_dot.pack(side=tk.LEFT, padx=(0, 10))
        self._draw_dot(C["SUB"])
        self.lbl_progress = tk.Label(si, text="就绪", font=FONT_B, bg=C["CARD"], fg=C["FG"])
        self.lbl_progress.pack(side=tk.LEFT)
        self.lbl_status = tk.Label(si, text="等待操作", font=("Microsoft YaHei", 8),
                                    bg=C["CARD"], fg=C["SUB"])
        self.lbl_status.pack(side=tk.RIGHT)

        # ---- 日志 ----
        lf = tk.LabelFrame(content, text=" 操作日志 ", font=("Microsoft YaHei", 8, "bold"),
                           bg=C["BG"], fg=C["SUB"], highlightthickness=1,
                           highlightbackground=C["BORDER"], padx=4, pady=4)
        lf.pack(fill=tk.BOTH, expand=True, pady=(0, 12))
        self.log_area = scrolledtext.ScrolledText(
            lf, height=4, font=FONT_LOG, wrap=tk.WORD, bg="#fafbfd", fg=C["FG"],
            insertbackground=C["ACCENT"], relief=tk.FLAT, borderwidth=0, state=tk.DISABLED)
        self.log_area.pack(fill=tk.BOTH, expand=True)

        # ---- 按钮区 ----
        ba = tk.Frame(content, bg=C["BG"]); ba.pack(fill=tk.X)

        # 操作按钮行
        row1 = tk.Frame(ba, bg=C["BG"]); row1.pack(fill=tk.X, pady=(0, 8))
        self.btn_open = tk.Button(row1, text="  打开浏览器  ", command=self._on_open,
                                   font=("Microsoft YaHei", 9, "bold"), bg=C["CARD"],
                                   fg=C["FG"], activebackground=C["HOVER"],
                                   activeforeground=C["FG"],
                                   relief=tk.FLAT, borderwidth=1, highlightthickness=1,
                                   highlightbackground=C["BORDER"], padx=18, pady=6,
                                   cursor="hand2")
        self.btn_open.pack(side=tk.LEFT, padx=2)
        self.btn_stop = tk.Button(row1, text="  停止  ", command=self._on_stop,
                                   font=("Microsoft YaHei", 9, "bold"),
                                   bg=C["CARD"], fg=C["RED"], activebackground="#fef2f2",
                                   relief=tk.FLAT, borderwidth=1, highlightthickness=1,
                                   highlightbackground=C["BORDER"], padx=18, pady=6,
                                   state=tk.DISABLED, cursor="hand2")
        self.btn_stop.pack(side=tk.LEFT, padx=2)

        # 右侧工具按钮
        for txt, cmd, clr in [
            ("回顾", self._show_review, C["ACCENT"]),
            ("AI回复", self._show_last_answer, C["SUB"]),
            ("设置", self._on_settings, C["SUB"]),
        ]:
            tk.Button(row1, text=txt, command=cmd, font=("Microsoft YaHei", 8),
                      bg=C["CARD"], fg=clr, activebackground=C["HOVER"], relief=tk.FLAT,
                      borderwidth=1, highlightthickness=1, highlightbackground=C["BORDER"],
                      padx=10, pady=5, cursor="hand2").pack(side=tk.RIGHT, padx=2)

        # 主启动按钮
        row2 = tk.Frame(ba, bg=C["BG"]); row2.pack(fill=tk.X)
        self.btn_launch = tk.Button(row2, text="正  式  启  动", command=self._on_launch,
                                     font=("Microsoft YaHei", 13, "bold"),
                                     bg=C["ACCENT"], fg="#ffffff",
                                     activebackground="#4a7de0", activeforeground="#ffffff",
                                     relief=tk.FLAT, borderwidth=0,
                                     padx=20, pady=14, state=tk.DISABLED, cursor="hand2")
        self.btn_launch.pack(fill=tk.X, pady=(0, 4))

        # 视频学习按钮
        self.btn_video = tk.Button(row2, text="视  频  学  习", command=self._on_video_mode,
                                    font=("Microsoft YaHei", 10, "bold"),
                                    bg=self._theme["GREEN"], fg="#ffffff",
                                    activebackground="#16a34a", activeforeground="#ffffff",
                                    relief=tk.FLAT, borderwidth=0,
                                    padx=20, pady=8, state=tk.DISABLED, cursor="hand2")
        self.btn_video.pack(fill=tk.X)

        self.btn_pause = tk.Button(row2, text="暂  停", command=self._on_pause,
                                    font=("Microsoft YaHei", 13, "bold"),
                                    bg=C["YELLOW"], fg="#ffffff",
                                    activebackground="#e08f00", relief=tk.FLAT,
                                    borderwidth=0, padx=20, pady=14, cursor="hand2")

    def _draw_dot(self, color):
        self.status_dot.delete("all")
        self.status_dot.create_oval(1, 1, 11, 11, fill=color, outline="")

    def _set_header_status(self, text, color):
        self.header_status.config(text=f"  ● {text}  ", fg=color)

    def _flash_window(self):
        """闪烁窗口提醒用户"""
        try:
            self.root.attributes("-topmost", True)
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass

    # ---- 事件轮询 ----
    def _poll_events(self):
        try:
            while True:
                evt, data = self.automator.event_queue.get_nowait()
                if evt == "status":
                    self.lbl_status.config(text=data['text'])
                elif evt == "progress":
                    self.lbl_progress.config(text=f"第 {data['current']}/{data['total']} 题")
                    self._draw_dot("#89b4fa")  # 蓝色=运行中
                elif evt == "log":
                    self._log(data["text"])
                elif evt == "question":
                    self._last_answer_text = data["text"]
                elif evt == "answer_log":
                    # 记录答题历史: {q_num, letter, option_text, ai_response}
                    self._answer_history.append(data)
                    # 限制最多保留 200 条
                    if len(self._answer_history) > 200:
                        self._answer_history = self._answer_history[-200:]
                elif evt == "captcha_needed":
                    self._set_header_status("验证码", self._theme["RED"])
                    self._draw_dot(self._theme["RED"])
                    self.lbl_status.config(text="请手动完成人机验证, 完成后点击 [正式启动]")
                    # 闪烁窗口
                    self._flash_window()
                elif evt == "browser_ready":
                    self._browser_open = True
                    self.btn_open.config(state=tk.NORMAL)
                    self.btn_launch.config(state=tk.NORMAL, bg=self._theme["ACCENT"], fg="#ffffff")
                    self.btn_video.config(state=tk.NORMAL)
                    self.btn_stop.config(state=tk.NORMAL)
                    self._draw_dot(self._theme["GREEN"])
                    self._set_header_status("就绪", self._theme["GREEN"])
                    self._log("浏览器就绪 - 点击 [正式启动] 答题 或 [视频学习]")
                elif evt == "finished":
                    self._log("答题完成!")
                    self._draw_dot(self._theme["GREEN"])
                    self._set_header_status("完成", self._theme["GREEN"])
                    self._reset_ui()
                elif evt == "error":
                    self._log(f"[!] {data['text']}")
                    self._draw_dot(self._theme["RED"])
                    self._set_header_status("错误", self._theme["RED"])
                    self._reset_ui()
        except queue.Empty:
            pass
        self.root.after(100, self._poll_events)

    def _log(self, text):
        self.log_area.config(state=tk.NORMAL)
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_area.insert(tk.END, f"[{ts}] {text}\n")
        self.log_area.see(tk.END)
        self.log_area.config(state=tk.DISABLED)

    def _show_review(self):
        """打开答题回顾窗口"""
        ReviewWindow(self.root, self._answer_history, self._theme)

    def _show_ai_response(self, text, title="AI 回复"):
        C = self._theme
        win = tk.Toplevel(self.root)
        win.title(title)
        win.geometry("620x480")
        win.configure(bg=C["BG"])
        win.attributes("-topmost", True)
        st = scrolledtext.ScrolledText(win, font=("Microsoft YaHei", 10), wrap=tk.WORD,
                                        bg=C["CARD"], fg=C["FG"], insertbackground=C["FG"],
                                        relief=tk.FLAT, borderwidth=0)
        st.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        st.insert("1.0", text); st.config(state=tk.DISABLED)

    def _show_last_answer(self):
        if self._last_answer_text:
            self._show_ai_response(self._last_answer_text, "AI 回复")
        else:
            messagebox.showinfo("提示", "暂无AI回复记录", parent=self.root)

    # ---- 按钮逻辑 ----
    def _reset_ui(self):
        self._browser_open = False; self._solving = False; self._paused = False
        self.btn_open.config(state=tk.NORMAL)
        self.btn_launch.config(state=tk.NORMAL, text="正  式  启  动",
                               bg=self._theme["ACCENT"], fg="#ffffff")
        self.btn_launch.pack(fill=tk.X, pady=(0, 4))
        if self.btn_video.winfo_ismapped():
            self.btn_video.pack(fill=tk.X)
        if self.btn_pause.winfo_ismapped():
            self.btn_pause.pack_forget()
            self.btn_launch.pack(fill=tk.X, pady=(0, 4))
            self.btn_video.pack(fill=tk.X)
        self.btn_stop.config(state=tk.DISABLED)
        self._draw_dot(self._theme["SUB"])
        self._set_header_status("待机", self._theme["SUB"])

    def _on_settings(self):
        """打开设置窗口"""

        def on_save():
            self.config = load_config()
            self.max_q_var.set(self.config.get("max_questions", 50))
            self.delay_var.set(self.config.get("question_delay", 1.5))
            self._log("设置已保存")

        SettingsDialog(self.root, self.config, on_save)

    def _on_open(self):
        url = self.url_var.get().strip()
        if not url:
            messagebox.showwarning("缺少网址", "请输入目标答题网页地址", parent=self.root); return
        if not url.startswith("http"):
            url = "https://" + url; self.url_var.set(url)
        api_key = self.config.get("api_key", "")
        if not api_key:
            messagebox.showwarning("缺少API Key", "请先在设置中填入 API Key", parent=self.root); return

        self.config["last_url"] = url
        self.config["max_questions"] = self.max_q_var.get()
        self.config["question_delay"] = self.delay_var.get()
        self.config["option_selector"] = self.opt_sel_var.get().strip()
        self.config["next_selector"] = self.next_sel_var.get().strip()
        save_config(self.config)

        self._log(f"打开浏览器: {url}")
        self.lbl_status.config(text="正在打开浏览器...")
        self._draw_dot(self._theme["YELLOW"])
        self._set_header_status("加载中", self._theme["YELLOW"])
        self.btn_open.config(state=tk.DISABLED)
        self.btn_launch.config(state=tk.DISABLED, bg=self._theme["BTN"])
        self.btn_video.config(state=tk.DISABLED)
        self.btn_stop.config(state=tk.NORMAL)
        self._answer_history.clear()
        self.automator.open_browser(url=url)

    def _on_video_mode(self):
        """启动视频学习模式"""
        self._solving = True; self._paused = False
        self._log("启动视频学习模式")
        self._draw_dot(self._theme["GREEN"])
        self._set_header_status("视频学习", self._theme["GREEN"])
        self.btn_launch.pack_forget()
        self.btn_video.pack_forget()
        self.btn_pause.pack(fill=tk.X)
        self.automator.start_video_mode(check_interval=30)

    def _on_launch(self):
        self._solving = True; self._paused = False
        self._log("正式启动自动答题")
        self._draw_dot(self._theme["ACCENT"])
        self._set_header_status("答题中", self._theme["ACCENT"])
        self.btn_launch.pack_forget()
        self.btn_video.pack_forget()
        self.btn_pause.pack(fill=tk.X)
        self.btn_launch.config(state=tk.DISABLED)

        self.automator.start_solving(
            max_questions=self.max_q_var.get(),
            question_delay=self.delay_var.get(),
            option_selector=self.opt_sel_var.get().strip(),
            next_selector=self.next_sel_var.get().strip(),
        )

    def _on_pause(self):
        if self._paused:
            self.automator.resume()
            self.btn_pause.config(text="暂  停", bg=self._theme["YELLOW"])
            self._paused = False
            self._draw_dot(self._theme["ACCENT"])
            self._set_header_status("答题中", self._theme["ACCENT"])
            self._log("继续答题")
        else:
            self.automator.pause()
            self.btn_pause.config(text="继  续", bg=self._theme["GREEN"])
            self._paused = True
            self._draw_dot(self._theme["YELLOW"])
            self._set_header_status("已暂停", self._theme["YELLOW"])
            self._log("已暂停")

    def _on_stop(self):
        self.automator.stop()
        self._reset_ui()
        self.lbl_status.config(text="已停止")
        self._log("用户停止")

    def _on_close(self):
        self.automator.stop()
        self.root.destroy()


if __name__ == "__main__":
    AutoControlPanel()
