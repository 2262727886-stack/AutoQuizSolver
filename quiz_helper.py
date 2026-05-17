#!/usr/bin/env python3
"""
答题截图助手 — 框选区域 → 截图 → 豆包视觉模型识别 → 返回答案
=================================================================
快捷键:
  Ctrl+Shift+Q   捕获框选区域，发送给豆包 AI 获取答案
  Ctrl+Shift+R   重新框选答题区域
  Ctrl+Shift+S   打开设置

依赖: pip install "openai>=1.0" Pillow pynput
"""

import tkinter as tk
from tkinter import ttk, messagebox
import json
import os
import sys
import base64
import threading
from io import BytesIO
from datetime import datetime

# ── 依赖检查 ────────────────────────────────────────────────
try:
    from PIL import Image, ImageGrab
except ImportError:
    print("请安装 Pillow: pip install Pillow"); sys.exit(1)
try:
    from openai import OpenAI
except ImportError:
    print('请安装 openai: pip install "openai>=1.0"'); sys.exit(1)
try:
    from pynput.keyboard import GlobalHotKeys, Key
except ImportError:
    print("请安装 pynput: pip install pynput"); sys.exit(1)

# ── 路径 & 常量 ──────────────────────────────────────────────
if getattr(sys, 'frozen', False):
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(APP_DIR, "quiz_config.json")
HISTORY_DIR = os.path.join(APP_DIR, "quiz_screenshots")
os.makedirs(HISTORY_DIR, exist_ok=True)

SYSTEM_PROMPT = """识别截图中的题目类型和答案。只输出答案，不要解析不要解释。

=== 单选题 ===
输出: 单选题\n正确答案：X\nX. 选项文字

=== 多选题 ===
输出: 多选题\n正确答案：XYZ\nX. 选项文字\nY. 选项文字

=== 填空题 ===
输出: 填空题\n答案：要填写的文字内容

=== 无题目 ===
输出: 无题目"""

VIDEO_PROMPT = """观察截图中的视频学习页面状态。只回复一个指令，不要多余内容。

指令列表:
- 播放中        (视频正在播放)
- 点击播放      (视频暂停或出现播放按钮)
- 点击下一节    (当前视频播放完毕,需要进入下一节)
- 已完成        (所有视频已学完或显示完成提示)"""

# ── 配置管理 ─────────────────────────────────────────────────
def load_config():
    defaults = {
        "api_key": "",
        "api_base": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-seed-2-0-pro-260215",
        "region": None,
        "temperature": 0.3,
        "max_tokens": 2048,
    }
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            defaults.update(loaded)
        except (json.JSONDecodeError, IOError):
            pass
    return defaults


def save_config(cfg):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


# ── 豆包 API 客户端 (火山引擎 Ark, OpenAI SDK) ─────────────
class DoubaoClient:
    def __init__(self, api_key, api_base, model, temperature=0.3, max_tokens=2048):
        self.api_key = api_key
        self.api_base = api_base.rstrip("/")
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self._client = OpenAI(base_url=self.api_base, api_key=self.api_key)

    def ask_with_image(self, image: Image.Image, extra_prompt: str = "") -> dict:
        """发送图片给豆包视觉模型，返回 {'ok': True, 'text': ...} 或 {'ok': False, 'error': ...}"""
        buf = BytesIO()
        image.save(buf, format="PNG")
        img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        prompt_text = extra_prompt if extra_prompt else SYSTEM_PROMPT

        try:
            response = self._client.responses.create(
                model=self.model,
                input=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_image",
                                "image_url": f"data:image/png;base64,{img_b64}",
                            },
                            {
                                "type": "input_text",
                                "text": prompt_text,
                            },
                        ],
                    }
                ],
            )
            # 从 Responses API 的输出中提取文本
            text = self._extract_text(response)
            return {"ok": True, "text": text}
        except Exception as e:
            return {"ok": False, "error": f"API 请求异常: {str(e)}"}

    @staticmethod
    def _extract_text(response) -> str:
        """从 responses.create 的返回中提取文本内容"""
        # 方式1: 遍历 output, 跳过 content=None 的项 (如推理项)
        try:
            for item in response.output:
                content_list = item.content
                if content_list is None:
                    continue
                for content_item in content_list:
                    if hasattr(content_item, "text"):
                        return content_item.text
        except Exception:
            pass
        # 方式2: 字典方式兜底
        try:
            raw = response.model_dump() if hasattr(response, "model_dump") else response
            output_list = raw.get("output", []) if isinstance(raw, dict) else raw.output
            for item in output_list:
                content_list = item.get("content", []) if isinstance(item, dict) else item.content
                if content_list is None:
                    continue
                for ci in content_list:
                    if isinstance(ci, dict) and "text" in ci:
                        return ci["text"]
                    if hasattr(ci, "text"):
                        return ci.text
        except Exception:
            pass
        # 方式3: 尝试直接访问 text 属性
        try:
            if hasattr(response, "text") and response.text:
                return response.text
        except Exception:
            pass
        return str(response)


# ── 区域选择器 ───────────────────────────────────────────────
class RegionSelector:
    """全屏半透明遮罩，鼠标拖拽框选截图区域"""

    def __init__(self, existing_region=None):
        self.region = existing_region
        self.root = tk.Tk()
        self.root.title("框选答题区域")
        self.root.attributes("-fullscreen", True)
        self.root.attributes("-alpha", 0.35)
        self.root.attributes("-topmost", True)
        self.root.configure(bg="gray")
        self.root.config(cursor="cross")

        # 提示文字
        self.label = tk.Label(
            self.root,
            text="拖拽鼠标框选答题区域\n按 ESC 取消 / 关闭窗口保留上次区域",
            font=("Microsoft YaHei", 16, "bold"),
            fg="white",
            bg="#333333",
            padx=20,
            pady=10,
        )
        self.label.pack(pady=40)

        self.canvas = tk.Canvas(self.root, cursor="cross", highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        self.start_x = None
        self.start_y = None
        self.rect_id = None

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.root.bind("<Escape>", lambda e: self._finish())

        # 如果有已保存的区域，虚线显示
        if existing_region:
            x1, y1, x2, y2 = existing_region
            self.canvas.create_rectangle(
                x1, y1, x2, y2, outline="#00FF00", width=3, dash=(8, 4)
            )

    def _on_press(self, event):
        self.start_x, self.start_y = event.x, event.y
        if self.rect_id:
            self.canvas.delete(self.rect_id)
        self.rect_id = self.canvas.create_rectangle(
            self.start_x, self.start_y, self.start_x, self.start_y,
            outline="#FF4444", width=3, dash=(4, 2),
        )

    def _on_drag(self, event):
        if self.rect_id:
            self.canvas.coords(self.rect_id, self.start_x, self.start_y, event.x, event.y)

    def _on_release(self, event):
        x1 = min(self.start_x, event.x)
        y1 = min(self.start_y, event.y)
        x2 = max(self.start_x, event.x)
        y2 = max(self.start_y, event.y)
        if x2 - x1 > 10 and y2 - y1 > 10:  # 至少 10px 才算有效选区
            self.region = (x1, y1, x2, y2)
            # 红色实线标示选中区域
            if self.rect_id:
                self.canvas.delete(self.rect_id)
            self.canvas.create_rectangle(
                x1, y1, x2, y2, outline="#FF4444", width=4
            )
            self.label.config(text=f"已选区域: ({x1},{y1}) → ({x2},{y2}) | 按 ESC 确认")
        else:
            self.label.config(text="选区太小，请重新拖拽 | 按 ESC 取消")

    def _finish(self):
        self.root.quit()

    def run(self):
        self.root.mainloop()
        self.root.destroy()
        return self.region


# ── 设置窗口 ─────────────────────────────────────────────────
class SettingsWindow:
    def __init__(self, parent, config, on_save):
        self.config = config
        self.on_save = on_save
        self.win = tk.Toplevel(parent)
        self.win.title("设置")
        self.win.geometry("480x320")
        self.win.resizable(False, False)
        self.win.attributes("-topmost", True)
        self._build()

    def _build(self):
        f = ttk.Frame(self.win, padding=15)
        f.pack(fill=tk.BOTH, expand=True)

        row = 0
        ttk.Label(f, text="API Key (火山引擎 Ark)", font=("", 10, "bold")).grid(
            row=row, column=0, sticky="w", pady=(0, 2)
        )
        row += 1
        self.api_key_var = tk.StringVar(value=self.config.get("api_key", ""))
        key_entry = ttk.Entry(f, textvariable=self.api_key_var, width=55, show="*")
        key_entry.grid(row=row, column=0, sticky="ew", pady=(0, 8))
        # 显示/隐藏切换
        self.show_key = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            f, text="显示", variable=self.show_key,
            command=lambda: key_entry.config(show="" if self.show_key.get() else "*")
        ).grid(row=row, column=1, padx=5)

        row += 1
        ttk.Label(f, text="API 地址").grid(row=row, column=0, sticky="w", pady=(0, 2))
        row += 1
        self.api_base_var = tk.StringVar(value=self.config.get("api_base", ""))
        ttk.Entry(f, textvariable=self.api_base_var, width=55).grid(
            row=row, column=0, sticky="ew", pady=(0, 8)
        )

        row += 1
        ttk.Label(f, text="模型名称（视觉模型）").grid(row=row, column=0, sticky="w", pady=(0, 2))
        row += 1
        self.model_var = tk.StringVar(value=self.config.get("model", ""))
        models = [
            "doubao-seed-2-0-pro-260215",
            "doubao-seed-1.6-vision-250815",
            "doubao-vision-pro-32k",
            "doubao-vision-pro-128k",
            "doubao-1.5-vision-pro-32k",
        ]
        combo = ttk.Combobox(f, textvariable=self.model_var, values=models, width=52)
        combo.grid(row=row, column=0, sticky="ew", pady=(0, 12))

        row += 1
        ttk.Label(f, text="Temperature (越低越确定, 0.0~1.0)").grid(
            row=row, column=0, sticky="w", pady=(0, 2)
        )
        row += 1
        self.temp_var = tk.DoubleVar(value=self.config.get("temperature", 0.3))
        ttk.Scale(f, from_=0.0, to=1.0, variable=self.temp_var, orient=tk.HORIZONTAL).grid(
            row=row, column=0, sticky="ew"
        )
        ttk.Label(f, textvariable=tk.StringVar(value="")).grid(row=row, column=1)

        row += 1
        btn_frame = ttk.Frame(f)
        btn_frame.grid(row=row, column=0, columnspan=2, pady=(15, 0))
        ttk.Button(btn_frame, text="保存", command=self._save).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text="取消", command=self.win.destroy).pack(side=tk.LEFT, padx=5)

        f.columnconfigure(0, weight=1)

    def _save(self):
        self.config["api_key"] = self.api_key_var.get().strip()
        self.config["api_base"] = self.api_base_var.get().strip()
        self.config["model"] = self.model_var.get().strip()
        self.config["temperature"] = self.temp_var.get()
        save_config(self.config)
        self.on_save()
        self.win.destroy()


# ── 结果展示窗 ───────────────────────────────────────────────
class ResultWindow:
    def __init__(self, parent, text):
        self.win = tk.Toplevel(parent)
        self.win.title("AI 解答")
        self.win.geometry("620x520")
        self.win.minsize(400, 300)
        self.win.attributes("-topmost", True)

        bar = ttk.Frame(self.win)
        bar.pack(fill=tk.X, padx=8, pady=(8, 0))
        ttk.Label(bar, text="豆包 AI 回答", font=("Microsoft YaHei", 11, "bold")).pack(side=tk.LEFT)
        ttk.Button(bar, text="复制", command=self._copy).pack(side=tk.RIGHT, padx=3)
        ttk.Button(bar, text="关闭", command=self.win.destroy).pack(side=tk.RIGHT, padx=3)

        self.text_widget = tk.Text(
            self.win, wrap=tk.WORD, font=("Microsoft YaHei", 11),
            padx=10, pady=10, relief=tk.FLAT, borderwidth=0,
        )
        self.text_widget.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        self.text_widget.insert("1.0", text)
        self.text_widget.config(state=tk.DISABLED)

    def _copy(self):
        self.win.clipboard_clear()
        self.win.clipboard_append(self.text_widget.get("1.0", tk.END).strip())
        messagebox.showinfo("已复制", "回答内容已复制到剪贴板", parent=self.win)


# ── 主应用 ───────────────────────────────────────────────────
class QuizHelper:
    def __init__(self):
        self.config = load_config()
        self.hotkey_listener = None
        self._pending_capture = False
        self._pending_reselect = False
        self._pending_settings = False
        self._processing = False

        # 主窗口 (控制面板)
        self.root = tk.Tk()
        self.root.title("答题助手")
        self.root.geometry("280x200")
        self.root.resizable(False, False)
        self.root.attributes("-topmost", True)
        self.root.protocol("WM_DELETE_WINDOW", self._quit)

        self._build_ui()
        self._setup_hotkeys()
        self._poll_flags()  # 每 100ms 检查一次是否有待处理的快捷键

        # 首次运行：没有 API key 就弹设置窗
        if not self.config.get("api_key"):
            self.root.after(500, self.show_settings)

        # 没有保存区域就自动弹出区域选择
        if not self.config.get("region"):
            self.root.after(800, self.select_region)

    # ── UI ──────────────────────────────────────────────────
    def _build_ui(self):
        f = ttk.Frame(self.root, padding=12)
        f.pack(fill=tk.BOTH, expand=True)

        ttk.Label(f, text="答题截图助手", font=("Microsoft YaHei", 13, "bold")).pack(anchor="w")
        ttk.Label(f, text="框选题目区域后，按快捷键截图提问", font=("", 8)).pack(anchor="w", pady=(2,10))

        region_status = "已设置" if self.config.get("region") else "未设置"
        self.lbl_region = ttk.Label(f, text=f"📐 截图区域: {region_status}", font=("", 9))
        self.lbl_region.pack(anchor="w")

        self.lbl_model = ttk.Label(
            f, text=f"🤖 模型: {self.config.get('model','未配置')}", font=("", 9)
        )
        self.lbl_model.pack(anchor="w")

        self.lbl_status = ttk.Label(f, text="⏳ 就绪，等待快捷键...", font=("", 9))
        self.lbl_status.pack(anchor="w", pady=(8, 12))

        # 快捷键提示
        tips = (
            "Ctrl+Shift+Q  截图提问\n"
            "Ctrl+Shift+R  重新框选区域\n"
            "Ctrl+Shift+S  打开设置"
        )
        ttk.Label(f, text=tips, font=("Consolas", 8), foreground="#666").pack(anchor="w")

        # 手动按钮
        btn_frame = ttk.Frame(f)
        btn_frame.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(btn_frame, text="⚙ 设置", command=self.show_settings).pack(side=tk.LEFT, padx=2)
        ttk.Button(btn_frame, text="📐 框选区域", command=self.select_region).pack(side=tk.LEFT, padx=2)
        ttk.Button(btn_frame, text="📷 截图提问", command=self.capture_and_query).pack(side=tk.LEFT, padx=2)

    # ── 快捷键 ──────────────────────────────────────────────
    def _setup_hotkeys(self):
        """启动 pynput 全局快捷键监听"""
        try:
            self.hotkey_listener = GlobalHotKeys({
                "<ctrl>+<shift>+q": self._on_capture_hotkey,
                "<ctrl>+<shift>+r": self._on_reselect_hotkey,
                "<ctrl>+<shift>+s": self._on_settings_hotkey,
            })
            self.hotkey_listener.start()
        except Exception as e:
            messagebox.showwarning("快捷键", f"注册全局快捷键失败:\n{e}\n请使用面板按钮操作")

    def _on_capture_hotkey(self):
        self._pending_capture = True

    def _on_reselect_hotkey(self):
        self._pending_reselect = True

    def _on_settings_hotkey(self):
        self._pending_settings = True

    def _poll_flags(self):
        """在主线程轮询快捷键标记，安全地调度 UI 操作"""
        if self._pending_capture:
            self._pending_capture = False
            self.capture_and_query()
        if self._pending_reselect:
            self._pending_reselect = False
            self.select_region()
        if self._pending_settings:
            self._pending_settings = False
            self.show_settings()
        self.root.after(100, self._poll_flags)

    # ── 核心流程 ────────────────────────────────────────────
    def capture_and_query(self):
        if self._processing:
            messagebox.showinfo("提示", "正在处理上一次请求，请稍候...", parent=self.root)
            return

        region = self.config.get("region")
        if not region:
            messagebox.showwarning("无截图区域", "请先框选答题区域（点「框选区域」或 Ctrl+Shift+R）", parent=self.root)
            self.select_region()
            return

        api_key = self.config.get("api_key", "")
        if not api_key:
            messagebox.showwarning("未配置 API Key", "请先设置豆包 API Key（点「设置」或 Ctrl+Shift+S）", parent=self.root)
            self.show_settings()
            return

        self._processing = True
        self.lbl_status.config(text="📷 正在截图...")
        self.root.update()

        try:
            img = ImageGrab.grab(bbox=region)
        except Exception as e:
            self._processing = False
            self.lbl_status.config(text="❌ 截图失败")
            messagebox.showerror("截图失败", str(e), parent=self.root)
            return

        # 保存截图到历史
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        save_path = os.path.join(HISTORY_DIR, f"quiz_{ts}.png")
        img.save(save_path)
        self.lbl_status.config(text=f"📷 已截图 → 发送给 {self.config['model']}...")
        self.root.update()

        # 调用 API
        client = DoubaoClient(
            api_key=self.config["api_key"],
            api_base=self.config["api_base"],
            model=self.config["model"],
            temperature=self.config.get("temperature", 0.3),
            max_tokens=self.config.get("max_tokens", 2048),
        )
        result = client.ask_with_image(img)

        if result["ok"]:
            self.lbl_status.config(text="✅ 获取答案成功")
            ResultWindow(self.root, result["text"])
        else:
            self.lbl_status.config(text="❌ AI 请求失败")
            messagebox.showerror("API 错误", result["error"], parent=self.root)

        self._processing = False

    # ── 区域选择 ────────────────────────────────────────────
    def select_region(self):
        self.root.withdraw()  # 隐藏控制面板
        selector = RegionSelector(existing_region=self.config.get("region"))
        new_region = selector.run()

        if new_region:
            self.config["region"] = new_region
            save_config(self.config)
            self.lbl_region.config(
                text=f"📐 截图区域: ({new_region[0]},{new_region[1]})→({new_region[2]},{new_region[3]})"
            )
        self.root.deiconify()  # 恢复控制面板
        self.root.lift()
        self.root.focus_force()

    # ── 设置 ────────────────────────────────────────────────
    def show_settings(self):
        def on_save():
            self.config = load_config()
            self.lbl_model.config(text=f"🤖 模型: {self.config.get('model','未配置')}")

        SettingsWindow(self.root, self.config, on_save)

    # ── 退出 ────────────────────────────────────────────────
    def _quit(self):
        if self.hotkey_listener:
            self.hotkey_listener.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


# ── 入口 ─────────────────────────────────────────────────────
if __name__ == "__main__":
    app = QuizHelper()
    app.run()
