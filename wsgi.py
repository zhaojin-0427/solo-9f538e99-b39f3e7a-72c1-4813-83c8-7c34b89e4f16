"""Gunicorn / flask 入口：``wsgi:app``。"""

import os

from app import create_app

app = create_app()

if __name__ == "__main__":
    # 本地直接运行：python wsgi.py
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), threaded=True)
