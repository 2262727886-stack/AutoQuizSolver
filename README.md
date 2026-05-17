# Auto Quiz Solver

<p align="center">
  <b>AI 驱动的全自动答题/刷课助手</b><br>
  截图 → AI 识别 → 自动点击 → 下一题 → 循环<br>
  支持选择题(单选/多选)、填空题、视频自动学习
</p>

---

## 功能

- **全自动答题** — 截图当前页面 → AI 视觉模型识别题目和选项 → 自动点击正确答案 → 自动翻页
- **多选题支持** — 智能去重，逐个勾选不反选
- **填空题支持** — 自动查找输入框填入答案
- **视频自动学习** — 每30秒截图观测，自动播放、自动进入下一节
- **自动登录** — 可配置账号密码，自动填写登录表单
- **滑块验证码** — 检测并尝试自动拖动滑块
- **答题回顾** — 可视化小球展示所有已答题目，悬停查看答案
- **清新现代 UI** — 浅色主题 + 状态指示灯

## 安装

```bash
# 1. 安装依赖
pip install -r requirements_quiz.txt

# 2. Playwright (仅用于 CDP 连接)
pip install playwright
```

## 配置

```bash
cp quiz_config.example.json quiz_config.json
# 编辑 quiz_config.json 填入 API Key
```

支持任意 OpenAI 兼容接口：火山引擎 Ark / OpenAI / Azure / Ollama 等。

## 使用

```bash
python quiz_auto.py        # 全自动答题
python quiz_helper.py      # 手动截图模式
```

### 答题流程
1. 输入目标网址 → 打开浏览器 → 在弹出 Edge 中登录 → 导航到第一题
2. 点击 **正式启动** → 全自动答题循环
3. 可选 **视频学习** 模式自动刷课

## 系统要求

- Python >= 3.10
- Chrome 或 Edge 浏览器
- Windows / macOS / Linux

## License

MIT
