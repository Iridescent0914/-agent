"""Prepare three independent teacher/class rosters through the running API.

Passwords are generated once in an explicitly named local credentials file.
Reruns reuse that file and add missing students; they never reset credentials,
delete existing records, create assignments, or invoke recognition models.
"""
from __future__ import annotations

import argparse
import configparser
import csv
import json
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx


USERNAMES = [f"teacher_test_{number:02d}" for number in range(1, 4)]
CLASS_NAMES = ["并发测试一班", "并发测试二班", "并发测试三班"]


def credentials(path: Path) -> configparser.ConfigParser:
    settings = configparser.ConfigParser(interpolation=None)
    if path.exists():
        settings.read(path, encoding="utf-8")
        if set(settings.sections()) != set(USERNAMES):
            raise RuntimeError("Credentials file does not contain the expected three test accounts")
    else:
        for username, class_name in zip(USERNAMES, CLASS_NAMES):
            settings[username] = {"username": username, "password": secrets.token_urlsafe(24), "class_name": class_name}
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            settings.write(output)
    return settings


def checked(response: httpx.Response, status: int = 200):
    if response.status_code != status:
        raise RuntimeError(f"{response.request.method} {response.request.url.path}: HTTP {response.status_code}")
    return response.json()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-base-url", default="http://127.0.0.1:8000/api/v1")
    parser.add_argument("--credentials-file", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--students-per-class", type=int, default=5, choices=range(1, 21))
    args = parser.parse_args()
    account_settings = credentials(args.credentials_file.resolve())
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    clients, groups, roster = [], [], []
    try:
        for index, (username, class_name) in enumerate(zip(USERNAMES, CLASS_NAMES), start=1):
            client = httpx.Client(base_url=args.api_base_url.rstrip("/") + "/", timeout=60)
            clients.append(client)
            bootstrap = client.get("auth/me")
            if bootstrap.headers.get("X-CSRF-Token"):
                client.headers["X-CSRF-Token"] = bootstrap.headers["X-CSRF-Token"]
            payload = {"username": username, "password": account_settings[username]["password"]}
            response = client.post("teaching-auth/login", json=payload)
            if response.status_code == 401:
                response = client.post("teaching-auth/register", json=payload)
                teacher = checked(response, 201)
            else:
                teacher = checked(response)
            if response.headers.get("X-CSRF-Token"):
                client.headers["X-CSRF-Token"] = response.headers["X-CSRF-Token"]
            if teacher["is_admin"]:
                raise RuntimeError("Concurrency test accounts must be ordinary teachers")
            classes = checked(client.get("classes"))
            school_class = next((row for row in classes if row["name"] == class_name), None)
            if school_class is None:
                school_class = checked(client.post("classes", json={"name": class_name,
                    "grade": "六年级上册", "school_year": "2026-2027", "teacher_name": f"并发测试教师{index:02d}"}), 201)
            students = checked(client.get("students", params={"class_id": school_class["id"], "page_size": 100}))["items"]
            by_code = {row["student_code"]: row for row in students}
            expected = []
            for number in range(1, args.students_per_class + 1):
                code = f"T{index:02d}-S{number:03d}"
                student = by_code.get(code)
                if student is None:
                    student = checked(client.post("students", json={"class_id": school_class["id"],
                        "student_code": code, "display_name": f"{index}班测试学生{number:02d}"}), 201)
                expected.append(student)
                roster.append({"teacher_username": username, "class_name": class_name,
                    "student_code": code, "display_name": student["display_name"], "student_id": student["id"]})
            groups.append({"username": username, "teacher_id": teacher["id"], "class_id": school_class["id"],
                "class_name": class_name, "students": expected})

        def verify(index):
            client, group = clients[index], groups[index]
            listing = checked(client.get("classes"))
            assert {row["id"] for row in listing} == {group["class_id"]}, "Unexpected class ownership"
            assert checked(client.get("import-auth/me"))["id"] == group["teacher_id"]
            assert checked(client.get("students"))["total"] == len(group["students"])
            foreign = groups[(index + 1) % len(groups)]["students"][0]["id"]
            assert client.get(f"students/{foreign}").status_code == 404, "Cross-teacher student was visible"
            summaries = []
            for student in group["students"]:
                profile = checked(client.get(f"students/{student['id']}/profile"))
                summaries.append(profile["summary"])
            return {"username": group["username"], "student_count": len(summaries),
                "total_attempt_count": sum(row["total_attempt_count"] for row in summaries),
                "assignment_count": checked(client.get("assignments"))["total"],
                "cross_teacher_access_blocked": True, "shared_import_session": True}

        with ThreadPoolExecutor(max_workers=3) as executor:
            verification = list(executor.map(verify, range(3)))
        with (output_dir / "students.csv").open("w", encoding="utf-8-sig", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=list(roster[0]))
            writer.writeheader()
            writer.writerows(roster)
        report = {"created_at": datetime.now(timezone.utc).isoformat(), "groups": groups, "verification": verification}
        (output_dir / "manifest.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"verification": verification, "credentials_file": str(args.credentials_file.resolve()),
            "roster_file": str(output_dir / "students.csv"), "manifest_file": str(output_dir / "manifest.json")}, ensure_ascii=True))
    finally:
        for client in clients:
            try:
                client.post("teaching-auth/logout", json={})
            finally:
                client.close()


if __name__ == "__main__":
    main()
