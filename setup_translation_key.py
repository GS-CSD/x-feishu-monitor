#!/usr/bin/env python3
"""Local terminal alternative to settings UI; never puts secrets in argv/files."""
import getpass
import json
import sys

from x_monitor.secrets import save_secret
from x_monitor.translation import CONFIG_PATH


def main():
    if sys.platform != 'darwin' or not sys.stdin.isatty():
        raise SystemExit('请在 Mac 的本机交互终端运行；不要把密钥发到聊天中。')
    config = json.loads(CONFIG_PATH.read_text())
    endpoint = config.get('base_url', '')
    if not endpoint.startswith('https://'):
        raise SystemExit('请先在本地设置页配置 HTTPS 接口地址。')
    password = getpass.getpass('翻译服务 API Key（输入隐藏）：')
    if not password:
        raise SystemExit('未输入，不修改。')
    save_secret(endpoint, password)
    print('已保存至本项目对应地址的专用钥匙串条目。')


if __name__ == '__main__':
    main()
