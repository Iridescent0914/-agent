"""Password policy applies to new self-registrations, never to existing login."""
import unicodedata

from fastapi import HTTPException

PASSWORD_MIN_LENGTH = 15
PASSWORD_MAX_LENGTH = 128
COMMON_PASSWORDS = {
    "passwordpassword", "password123456789", "password1234567890", "123456789012345",
    "1234567890123456", "123456789123456789", "qwertyuiopasdfgh", "qwertyuiop123456",
    "letmeinletmeinletmein", "iloveyouiloveyou", "adminadminadmin", "welcome123456789",
}
PROJECT_PASSWORDS = {"mathagent", "mathteachingagent", "tongjimath", "数学教学agent", "数学教学知识库"}


def canonical(value: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKC", value).casefold() if ch.isalnum())


def validate_registration_password(password: str, username: str) -> None:
    if not PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH:
        raise HTTPException(422, "密码长度须为 15–128 位")
    if any(unicodedata.category(ch) in {"Cc", "Cs"} for ch in password):
        raise HTTPException(422, "密码不能包含换行、制表符或控制字符")
    compact, account = canonical(password), canonical(username)
    repeated = any(password == (password[:size] * (len(password) // size + 1))[:len(password)] for size in range(1, 5))
    if (len(compact) < 8 or len(set(password)) < 4 or repeated
        or compact in COMMON_PASSWORDS or compact.rstrip("0123456789") in PROJECT_PASSWORDS
        or compact == account or compact.rstrip("0123456789") == account.rstrip("0123456789")
        or (len(account) >= 6 and account in compact)):
        raise HTTPException(422, "密码过于简单或与账号、项目名称过于相似，请使用更长且独立的密码短语")
