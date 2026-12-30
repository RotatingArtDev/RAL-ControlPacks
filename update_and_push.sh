#!/bin/bash
echo ""
echo "========================================"
echo "  RAL 控件包仓库 - 自动更新脚本"
echo "========================================"
echo ""

set -e
cd "$(dirname "$0")"

echo "[1/3] 生成 repository.json 和缩略图..."
python3 generate_repository.py

echo ""
echo "[2/3] 添加到 Git..."
git add -A -- packs previews repository.json

echo ""
echo "[3/3] 提交并推送..."
git commit -m "🔄 更新控件包仓库"
git push

echo ""
echo "========================================"
echo "  完成！"
echo "========================================"

