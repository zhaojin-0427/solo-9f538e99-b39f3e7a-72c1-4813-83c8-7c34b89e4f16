#!/bin/sh
set -e

# 启动前幂等初始化 SQLite（建表 + 空库写入演示实测与初始登记）。
python -m app.db

exec "$@"
