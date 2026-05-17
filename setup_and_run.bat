@echo off
chcp 65001 >/dev/null
title Auto Quiz Solver Setup
echo ============================================
echo   Auto Quiz Solver - 安装 & 启动
echo ============================================
echo.
echo [1/2] 安装依赖...
pip install -r requirements_quiz.txt -q
echo.
echo [2/2] 启动程序...
python quiz_auto.py
echo.
echo 程序已退出. 按任意键关闭...
pause >/dev/null
