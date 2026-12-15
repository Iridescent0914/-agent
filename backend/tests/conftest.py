"""Keep pytest file retention jobs away from the running app's data volume.

TestClient starts the application maintenance loop. Its orphan scan compares
on-disk batch folders with the test database, so a test database must never
share the live application's upload directories.
"""

from pathlib import Path
import os
import tempfile


_test_storage = tempfile.TemporaryDirectory(prefix="math-agent-pytest-")
_root = Path(_test_storage.name)
os.environ["QUESTION_IMPORT_AUTH_ENABLED"] = "false"
os.environ["TEACHING_AUTH_ENABLED"] = "false"
# Legacy business fixtures bypass admission controls; dedicated security tests
# explicitly enable invitation mode and shared limits on the isolated database.
os.environ["AUTH_REGISTRATION_MODE"] = "open"
os.environ["AUTH_RATE_LIMIT_ENABLED"] = "false"
os.environ["AUTH_CSRF_ENABLED"] = "false"
os.environ["ASSIGNMENT_EXPORT_EMBEDDED_WORKER"] = "false"
for _name, _path in {
    "WEB_ASSET_DIR": _root / "web",
    "TEACHER_ASSET_DIR": _root / "web" / "teacher",
    "RECOGNITION_UPLOAD_DIR": _root / "uploads" / "m6",
    "QUESTION_IMPORT_DIR": _root / "uploads" / "question_imports",
    "ASSIGNMENT_EXPORT_DIR": _root / "uploads" / "assignment_exports",
}.items():
    os.environ[_name] = str(_path)
