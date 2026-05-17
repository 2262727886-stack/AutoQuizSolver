#!/bin/bash
echo "===== Auto Quiz Solver ====="
echo "安装依赖..."
pip install -r requirements_quiz.txt -q
echo "启动..."
python quiz_auto.py
