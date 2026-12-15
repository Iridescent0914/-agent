"""Real PostgreSQL least-privilege checks in a disposable database, no models."""
from dataclasses import dataclass
from datetime import datetime, timezone
import os
import secrets
import subprocess
import sys
from uuid import uuid4

from alembic import command
from alembic.config import Config
import psycopg
from psycopg import sql
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.database import engine
from app.core.database_permissions import protect_runtime_engine, verify_runtime_connection
from app.models import Assignment, BusinessAuditEvent, PaperInstance, SchoolClass, Student
from scripts.database_roles import connection_args, grant_runtime, provision
from scripts.generate_database_secrets import generate


@dataclass(repr=False)
class PermissionsDatabase:
    admin_url: str
    migration_url: str
    runtime_url: str
    owner: str
    app: str


@pytest.fixture(scope='module')
def protected_database():
    assert engine.url.database.endswith('_test'), 'Run only against an isolated test database'
    prefix = 'permissions_' + uuid4().hex[:16]
    database, owner, app = prefix + '_test', prefix + '_owner', prefix + '_app'
    admin_url = engine.url.set(database=database)
    owner_url = admin_url.set(username=owner, password=secrets.token_urlsafe(32) + '%@').render_as_string(hide_password=False)
    runtime_url = admin_url.set(username=app, password=secrets.token_urlsafe(32)).render_as_string(hide_password=False)
    cluster = engine.raw_connection()
    raw = cluster.driver_connection
    raw.autocommit = True
    try:
        raw.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(database)))
        with psycopg.connect(**connection_args(admin_url.render_as_string(hide_password=False))) as connection:
            connection.execute('CREATE TABLE public.legacy_probe (id bigserial PRIMARY KEY, value text NOT NULL)')
            connection.execute("INSERT INTO public.legacy_probe(value) VALUES ('preserved')")
            provision(connection, owner_url, runtime_url)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(get_settings(), 'database_url', owner_url)
            command.upgrade(Config('alembic.ini'), 'head')
        with psycopg.connect(**connection_args(owner_url)) as connection:
            grant_runtime(connection, owner, app)
        yield PermissionsDatabase(admin_url.render_as_string(hide_password=False), owner_url, runtime_url, owner, app)
    finally:
        # Exact random identifiers, isolated DB only. No shared development data.
        raw.execute(sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(sql.Identifier(database)))
        for name in (app, owner):
            raw.execute(sql.SQL('DROP ROLE IF EXISTS {}').format(sql.Identifier(name)))
        raw.autocommit = False
        cluster.close()


def test_runtime_reads_writes_audits_search_and_published_guards(protected_database):
    protected = create_engine(protected_database.runtime_url)
    protect_runtime_engine(protected)
    try:
        with protected.begin() as connection:
            assert connection.scalar(text('SELECT value FROM legacy_probe ORDER BY id LIMIT 1')) == 'preserved'
            assert connection.scalar(text("INSERT INTO legacy_probe(value) VALUES ('runtime') RETURNING id"))
            connection.execute(text("UPDATE legacy_probe SET value='updated' WHERE value='runtime'"))
            connection.execute(text("DELETE FROM legacy_probe WHERE value='updated'"))
            assert connection.scalar(text("SELECT similarity('math', 'math')")) == 1
            assert connection.scalar(text('SELECT version_num FROM alembic_version')) == '0058'
        with Session(protected) as db:
            school_class = SchoolClass(name='权限验证班级')
            db.add(school_class); db.flush()
            student = Student(student_code='permission-student', display_name='虚构学生', class_id=school_class.id, class_name=school_class.name)
            assignment = Assignment(title='权限验证作业', chapter_code='test', class_id=school_class.id)
            db.add_all([student, assignment]); db.flush()
            paper = PaperInstance(assignment_id=assignment.id, student_id=student.id, version_no=1)
            db.add(paper); db.flush()
            paper.status = 'published'
            paper.instance_code = 'PERM-' + uuid4().hex
            paper.published_at = datetime.now(timezone.utc)
            db.add(BusinessAuditEvent(action='permission_test', object_type='system', outcome='success', reason=''))
            db.commit()
            identifier = paper.id
        with protected.connect() as connection:
            with pytest.raises(Exception, match='immutable|published'):
                connection.execute(text('UPDATE paper_instances SET version_no=2 WHERE id=:id'), {'id': identifier})
            connection.rollback()
    finally:
        protected.dispose()


@pytest.mark.parametrize('statement', [
    'CREATE TABLE public.forbidden_table(id int)',
    'CREATE SCHEMA forbidden_schema',
    'CREATE TEMP TABLE forbidden_temp(id int)',
    'ALTER TABLE public.legacy_probe ADD COLUMN forbidden int',
    'ALTER TABLE public.legacy_probe DISABLE TRIGGER ALL',
    'DROP TABLE public.legacy_probe',
    'TRUNCATE public.legacy_probe',
    'CREATE ROLE forbidden_role',
    'UPDATE public.alembic_version SET version_num=version_num',
    'DELETE FROM public.business_audit_events',
    'UPDATE public.auth_security_events SET action=action',
    'SELECT setval(\'public.legacy_probe_id_seq\', 1)',
])
def test_runtime_cannot_escalate_or_change_structure_and_audit_history(protected_database, statement):
    with psycopg.connect(**connection_args(protected_database.runtime_url)) as connection:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(statement)
        connection.rollback()


def test_migration_role_upgrades_and_future_tables_work_without_superuser(protected_database):
    info = protected_database
    with psycopg.connect(**connection_args(info.migration_url)) as connection:
        assert connection.execute('SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname=current_user').fetchone() == (False, False, False)
        connection.execute('CREATE TABLE public.future_probe(id bigint generated always as identity, value text)')
        connection.execute("CREATE FUNCTION public.future_helper() RETURNS int LANGUAGE SQL AS 'SELECT 1'")
    with psycopg.connect(**connection_args(info.runtime_url)) as connection:
        assert connection.execute("INSERT INTO future_probe(value) VALUES ('new migration') RETURNING id").fetchone()[0] == 1
        assert not connection.execute("SELECT has_function_privilege('public.future_helper()', 'EXECUTE')").fetchone()[0]
    # Provisioning again must preserve rows and not affect other database owners.
    with psycopg.connect(**connection_args(info.admin_url)) as connection:
        provision(connection, info.migration_url, info.runtime_url)
        assert connection.execute('SELECT value FROM legacy_probe ORDER BY id LIMIT 1').fetchone()[0] == 'preserved'


def test_guard_rejects_admin_owner_and_added_membership(protected_database):
    info = protected_database
    for url in (info.admin_url, info.migration_url):
        with psycopg.connect(**connection_args(url)) as connection:
            with pytest.raises(RuntimeError, match='权限过大'): verify_runtime_connection(connection)
    with psycopg.connect(**connection_args(info.admin_url)) as connection:
        connection.execute(sql.SQL('GRANT {} TO {}').format(sql.Identifier(info.owner), sql.Identifier(info.app)))
    try:
        with psycopg.connect(**connection_args(info.runtime_url)) as connection:
            with pytest.raises(RuntimeError, match='权限过大'): verify_runtime_connection(connection)
    finally:
        with psycopg.connect(**connection_args(info.admin_url)) as connection:
            connection.execute(sql.SQL('REVOKE {} FROM {}').format(sql.Identifier(info.owner), sql.Identifier(info.app)))
    with psycopg.connect(**connection_args(info.admin_url)) as connection:
        connection.execute(sql.SQL('CREATE SCHEMA pgx_permission_probe AUTHORIZATION {}').format(sql.Identifier(info.app)))
    try:
        with psycopg.connect(**connection_args(info.runtime_url)) as connection:
            with pytest.raises(RuntimeError, match='权限过大'): verify_runtime_connection(connection)
    finally:
        with psycopg.connect(**connection_args(info.admin_url)) as connection:
            connection.execute('DROP SCHEMA pgx_permission_probe')


def test_secret_generation_file_loading_and_non_overwrite(tmp_path, monkeypatch):
    for key in ('DATABASE_URL', 'DATABASE_URL_FILE'): monkeypatch.delenv(key, raising=False)
    paths = generate(tmp_path)
    original = [p.read_bytes() for p in paths]
    assert len(paths) == 3 and all(len(content.strip()) >= 24 for content in original)
    with pytest.raises(ValueError, match='拒绝覆盖'): generate(tmp_path)
    assert [p.read_bytes() for p in paths] == original
    settings = Settings(_env_file=None, database_url_file=paths[2])
    assert connection_args(settings.database_url)['user'] == 'math_agent_app'
    invalid = tmp_path / 'invalid'; invalid.write_text('not-a-url')
    with pytest.raises(ValueError, match='密钥文件'): Settings(_env_file=None, database_url_file=invalid)


def test_actual_runtime_process_rejects_admin_and_accepts_restricted_account(protected_database, tmp_path):
    code = "from app.core.database import verify_runtime_database; verify_runtime_database()"
    for url, allowed in ((protected_database.admin_url, False), (protected_database.runtime_url, True)):
        secret = tmp_path / 'database_url'; secret.write_text(url)
        env = {**os.environ, 'APP_ENV': 'production', 'DATABASE_URL_FILE': str(secret)}
        env.pop('DATABASE_URL', None)
        result = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, timeout=30)
        assert (result.returncode == 0) is allowed
        if not allowed: assert '权限过大' in result.stderr


def test_one_shot_production_migration_command_is_idempotent(protected_database, tmp_path):
    info = protected_database
    values = {
        'DATABASE_URL_FILE': info.migration_url,
        'DB_RUNTIME_URL_FILE': info.runtime_url,
        'DB_ADMIN_PASSWORD_FILE': connection_args(info.admin_url)['password'],
    }
    env = {**os.environ, 'APP_ENV': 'production', 'DB_BOOTSTRAP_USER': connection_args(info.admin_url)['user']}
    env.pop('DATABASE_URL', None)
    for key, value in values.items():
        path = tmp_path / key.lower(); path.write_text(value)
        env[key] = str(path)
    result = subprocess.run([sys.executable, '-m', 'scripts.run_production_migrations'], env=env,
        capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'runtime permissions applied' in result.stdout
