"""Provision dedicated-database roles without touching any other database.

Run only as an explicit maintenance command. Never print connection URLs or SQL
exceptions: provisioning statements can contain generated database credentials.
"""
from pathlib import Path
import os
import sys

import psycopg
from psycopg import sql
from sqlalchemy.engine import make_url

APPEND_ONLY = ('auth_security_events', 'business_audit_events')


class DatabaseSetupProblem(ValueError):
    """Fixed operational guidance safe to display without credentials."""


def connection_args(value):
    url = make_url(value)
    if url.drivername != 'postgresql+psycopg' or url.query or not all((url.host, url.database, url.username, url.password)):
        raise DatabaseSetupProblem('数据库连接配置无效')
    if len(url.username.encode()) > 63 or '\x00' in url.password:
        raise DatabaseSetupProblem('数据库账号名称或密码格式无效')
    return dict(host=url.host, port=url.port or 5432, dbname=url.database, user=url.username, password=url.password)


def check_roles(connection, migration, runtime):
    admin, database = connection.execute('SELECT current_user, current_database()').fetchone()
    if migration['user'] == runtime['user'] or admin in (migration['user'], runtime['user']):
        raise DatabaseSetupProblem('初始化、迁移和运行账号必须不同')
    if any(migration[key] != runtime[key] for key in ('host', 'port', 'dbname')) or database != migration['dbname']:
        raise DatabaseSetupProblem('两种连接必须使用同一个目标数据库')
    if not connection.execute('SELECT rolsuper FROM pg_roles WHERE rolname=current_user').fetchone()[0]:
        raise DatabaseSetupProblem('权限初始化需要数据库管理员账号')
    for identity in (migration, runtime):
        if len(identity['password']) < 24:
            raise DatabaseSetupProblem('迁移及运行账号的数据库密码至少 24 位')
        name = identity['user']
        row = connection.execute('''SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls,
            EXISTS (SELECT 1 FROM pg_auth_members WHERE member=pg_roles.oid)
            FROM pg_roles WHERE rolname=%s''', (name,)).fetchone()
        if row and any(row):
            raise DatabaseSetupProblem('目标角色已有高权限或角色成员关系，请使用独立的新角色')
        verb = 'ALTER' if row else 'CREATE'
        connection.execute(sql.SQL(verb + ' ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD {}')
            .format(sql.Identifier(name), sql.Literal(identity['password'])))
    return admin, database


def transfer_objects(connection, admin, migration, runtime):
    """Explicit public objects only; REASSIGN OWNED could affect shared objects."""
    allowed = {admin, migration, runtime, 'pg_database_owner'}
    relations = connection.execute('''SELECT c.relname, c.relkind, pg_get_userbyid(c.relowner)
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','S','f')
        AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_class'::regclass
            AND d.objid=c.oid AND d.deptype='e')
        ORDER BY CASE WHEN c.relkind='S' THEN 1 ELSE 0 END''').fetchall()
    for name, kind, owner in relations:
        if owner not in allowed:
            raise DatabaseSetupProblem('目标库中存在其他账号拥有的对象，请先人工确认归属')
        object_type = {'r': 'TABLE', 'p': 'TABLE', 'v': 'VIEW', 'm': 'MATERIALIZED VIEW', 'S': 'SEQUENCE', 'f': 'FOREIGN TABLE'}[kind]
        connection.execute(sql.SQL('ALTER ' + object_type + ' {} OWNER TO {}').format(
            sql.Identifier('public', name), sql.Identifier(migration)))
    routines = connection.execute('''SELECT p.proname, pg_get_function_identity_arguments(p.oid), p.prokind,
            pg_get_userbyid(p.proowner)
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public'
        AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_proc'::regclass
            AND d.objid=p.oid AND d.deptype='e')''').fetchall()
    for name, args, kind, owner in routines:
        if owner not in allowed or kind not in ('f', 'p'):
            raise DatabaseSetupProblem('目标库包含未预期的自定义函数，请先人工确认')
        connection.execute(sql.SQL('ALTER ' + ('PROCEDURE' if kind == 'p' else 'FUNCTION') + ' {}({}) OWNER TO {}')
            .format(sql.Identifier('public', name), sql.SQL(args), sql.Identifier(migration)))


def grant_runtime(connection, migration, runtime):
    app, owner = sql.Identifier(runtime), sql.Identifier(migration)
    connection.execute(sql.SQL('REVOKE ALL ON SCHEMA public FROM PUBLIC, {}').format(app))
    connection.execute(sql.SQL('GRANT USAGE ON SCHEMA public TO {}').format(app))
    connection.execute(sql.SQL('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, {}').format(app))
    connection.execute(sql.SQL('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}').format(app))
    connection.execute(sql.SQL('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC, {}').format(app))
    connection.execute(sql.SQL('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}').format(app))
    # The owner of a trusted extension may remain the bootstrap administrator.
    # Do not revoke its routines here: search uses pg_trgm's operators/functions.
    routines = connection.execute('''SELECT p.proname, pg_get_function_identity_arguments(p.oid), p.prokind
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public'
        AND p.proowner=(SELECT oid FROM pg_roles WHERE rolname=%s)''', (migration,)).fetchall()
    for name, args, kind in routines:
        if kind not in ('f', 'p'): continue
        connection.execute(sql.SQL('REVOKE ALL ON ' + ('PROCEDURE' if kind == 'p' else 'FUNCTION') + ' {}({}) FROM PUBLIC, {}')
            .format(sql.Identifier('public', name), sql.SQL(args), app))
    for name in ('alembic_version', *APPEND_ONLY):
        if connection.execute('SELECT to_regclass(%s)', ('public.' + name,)).fetchone()[0]:
            connection.execute(sql.SQL('REVOKE ALL ON TABLE {} FROM {}').format(sql.Identifier('public', name), app))
            privileges = 'SELECT' if name == 'alembic_version' else 'SELECT, INSERT'
            connection.execute(sql.SQL('GRANT ' + privileges + ' ON TABLE {} TO {}').format(sql.Identifier('public', name), app))
    connection.execute(sql.SQL('ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}').format(owner, app))
    connection.execute(sql.SQL('ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {}').format(owner, app))
    connection.execute(sql.SQL('ALTER DEFAULT PRIVILEGES FOR ROLE {} REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC').format(owner))


def provision(connection, migration_url, runtime_url):
    migration, runtime = connection_args(migration_url), connection_args(runtime_url)
    admin, database = check_roles(connection, migration, runtime)
    schema_owner = connection.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='public'").fetchone()[0]
    if schema_owner not in {admin, migration['user'], runtime['user'], 'pg_database_owner'}:
        raise DatabaseSetupProblem('public 模式归属不明，请先人工确认')
    target = sql.Identifier(database)
    connection.execute(sql.SQL('REVOKE ALL ON DATABASE {} FROM PUBLIC, {}').format(target, sql.Identifier(runtime['user'])))
    connection.execute(sql.SQL('GRANT CONNECT ON DATABASE {} TO {}').format(target, sql.Identifier(runtime['user'])))
    connection.execute(sql.SQL('GRANT CONNECT, CREATE, TEMPORARY ON DATABASE {} TO {}').format(target, sql.Identifier(migration['user'])))
    for name in (migration['user'], runtime['user']):
        connection.execute(sql.SQL('ALTER ROLE {} IN DATABASE {} SET search_path = public').format(sql.Identifier(name), target))
    connection.execute(sql.SQL('ALTER SCHEMA public OWNER TO {}').format(sql.Identifier(migration['user'])))
    transfer_objects(connection, admin, migration['user'], runtime['user'])
    grant_runtime(connection, migration['user'], runtime['user'])


def read_secret(path):
    file = Path(path)
    if file.stat().st_size > 16384:
        raise DatabaseSetupProblem('数据库密钥文件过大')
    return file.read_text(encoding='utf-8').strip()


def main():
    migration_url = read_secret(os.environ['DATABASE_URL_FILE'])
    runtime_url = read_secret(os.environ['DB_RUNTIME_URL_FILE'])
    target = connection_args(migration_url)
    with psycopg.connect(host=target['host'], port=target['port'], dbname=target['dbname'],
            user=os.environ.get('DB_BOOTSTRAP_USER', 'math_agent'),
            password=read_secret(os.environ['DB_ADMIN_PASSWORD_FILE'])) as connection:
        provision(connection, migration_url, runtime_url)
    print('database roles: prepared; existing rows preserved')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        detail = str(exc) if isinstance(exc, DatabaseSetupProblem) else '请检查目标库、密钥文件及角色归属，凭据已隐藏'
        print(f'数据库权限初始化失败（{type(exc).__name__}）：{detail}', file=sys.stderr)
        sys.exit(1)
