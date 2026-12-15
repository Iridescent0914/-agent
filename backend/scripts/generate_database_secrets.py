"""Generate local secret files using only Python's standard library."""
import argparse
import getpass
import os
from pathlib import Path
import secrets
import sys
from urllib.parse import quote


def generate(directory, *, host='postgres', database='math_agent', existing_admin_password=None):
    directory = Path(directory)
    names = ('db_admin_password', 'db_migration_url', 'db_runtime_url')
    if any((directory / name).exists() for name in names):
        raise ValueError('密钥文件已存在，拒绝覆盖；已有数据库必须保留原初始化密码')
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    password = existing_admin_password if existing_admin_password is not None else secrets.token_urlsafe(36)
    if not password or '\x00' in password or '\n' in password or '\r' in password:
        raise ValueError('数据库管理员密码为空或包含无效字符')
    def url(user):
        return f'postgresql+psycopg://{user}:{secrets.token_urlsafe(36)}@{host}:5432/{quote(database, safe="")}'
    contents = (password, url('math_agent_migrator'), url('math_agent_app'))
    created = []
    try:
        for name, content in zip(names, contents):
            path = directory / name
            with open(path, 'x', encoding='utf-8', opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
                created.append(path)
                stream.write(content + '\n')
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return created


def main():
    parser = argparse.ArgumentParser(description='生成独立的数据库初始化、迁移和业务运行密钥，不显示密码')
    parser.add_argument('--directory', type=Path, default=Path(__file__).resolve().parents[2] / '.secrets' / 'production')
    parser.add_argument('--existing-admin', action='store_true', help='为已有生产库隐藏输入原数据库初始化密码')
    args = parser.parse_args()
    password = getpass.getpass('请输入该生产库现有的数据库初始化密码（不回显）: ') if args.existing_admin else None
    for path in generate(args.directory, existing_admin_password=password):
        print(f'已创建密钥文件：{path}')
    print('请限制密钥目录的访问权限，勿提交、分享或放入数据上传目录。')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'密钥生成失败（{type(exc).__name__}）；已有文件不会覆盖，密码不输出', file=sys.stderr)
        sys.exit(1)
