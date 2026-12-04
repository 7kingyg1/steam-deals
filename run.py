# -*- coding: utf-8 -*-
"""启动站点。

本地看：      python run.py
局域网访问：  $env:HOST='0.0.0.0'; python run.py
公网（穿透）：保持 127.0.0.1，然后用 cloudflared / localhost.run 把 5000 端口映出去
调试模式：    $env:DEV='1'; python run.py   （用 Flask 自带服务器，改代码自动重载）

默认用 waitress 跑，比 Flask 自带服务器稳，公网访问时不会因为单线程卡住。
"""

import os

from app import app

DEFAULT_HOST = '0.0.0.0' if any(
    os.environ.get(k) for k in ('RENDER', 'RAILWAY_ENVIRONMENT', 'ZEABUR', 'DOCKER')
) else '127.0.0.1'
HOST = os.environ.get('HOST', DEFAULT_HOST)
PORT = int(os.environ.get('PORT', '5000'))
DEV = os.environ.get('DEV') == '1'


def main():
    print('Steam 国区查价 · http://%s:%d' % (HOST, PORT))
    if DEV:
        app.run(host=HOST, port=PORT, debug=True)
        return
    try:
        from waitress import serve
    except ImportError:
        print('没装 waitress，回退到 Flask 自带服务器（python -m pip install waitress）')
        app.run(host=HOST, port=PORT, debug=False)
        return
    serve(app, host=HOST, port=PORT, threads=8, ident='steam-deals')


if __name__ == '__main__':
    main()
