"""Fail closed if a production runtime connection has schema/admin powers."""
from sqlalchemy import event


def verify_runtime_connection(connection):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls,
              EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid),
              has_database_privilege(current_database(), 'CREATE,TEMP'),
              EXISTS (SELECT 1 FROM pg_namespace n WHERE left(n.nspname, 3) <> 'pg_'
                      AND n.nspname <> 'information_schema' AND has_schema_privilege(n.oid, 'CREATE')),
              EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                      WHERE left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema' AND c.relowner=r.oid),
              EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                      WHERE left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema' AND p.proowner=r.oid),
              EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                      WHERE left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema' AND c.relkind IN ('r','p','v','m','f')
                      AND has_table_privilege(c.oid, 'TRUNCATE,TRIGGER,REFERENCES')),
              EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                      WHERE left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema' AND p.prosecdef AND has_function_privilege(p.oid, 'EXECUTE')),
              EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                      WHERE n.nspname='public' AND c.relname IN
                        ('alembic_version','auth_security_events','business_audit_events')
                      AND has_table_privilege(c.oid, CASE WHEN c.relname='alembic_version'
                        THEN 'INSERT,UPDATE,DELETE' ELSE 'UPDATE,DELETE' END))
            FROM pg_roles r WHERE r.rolname=current_user
        """)
        flags = cursor.fetchone()
    if flags is None or any(flags):
        connection.rollback()
        raise RuntimeError('生产业务数据库账号权限过大，请先执行独立数据库权限初始化与迁移')
    connection.rollback()  # Do not leak the verification transaction into pooling.


def protect_runtime_engine(engine):
    @event.listens_for(engine, 'connect')
    def check(dbapi_connection, _record):
        verify_runtime_connection(dbapi_connection)
