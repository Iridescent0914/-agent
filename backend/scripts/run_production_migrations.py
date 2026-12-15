"""One-shot bootstrap + non-superuser migrations + final runtime ACLs."""
import os
import sys
from alembic import command
from alembic.config import Config
import psycopg
from scripts.database_roles import main as bootstrap, connection_args, grant_runtime, read_secret, DatabaseSetupProblem
from scripts.repair_migration_0034 import main as repair


def main():
    bootstrap()
    repair()
    command.upgrade(Config('alembic.ini'), 'head')
    migration_url = read_secret(os.environ['DATABASE_URL_FILE'])
    runtime_url = read_secret(os.environ['DB_RUNTIME_URL_FILE'])
    migration, runtime = connection_args(migration_url), connection_args(runtime_url)
    with psycopg.connect(**migration) as connection:
        grant_runtime(connection, migration['user'], runtime['user'])
    print('database migration: complete; runtime permissions applied')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        detail = str(exc) if isinstance(exc, DatabaseSetupProblem) else '请检查数据库与密钥配置，凭据已隐藏'
        print(f'数据库迁移未完成（{type(exc).__name__}）：{detail}；业务服务不会启动', file=sys.stderr)
        sys.exit(1)
