# C:\mume_meritz\secrets_manager.py

"""
비밀번호/토큰 등 민감정보를 안전하게 저장/조회하는 헬퍼 모듈.

현재 역할:
- 사용자별 공동인증서 비밀번호
- 사용자별 계좌 비밀번호 (같은 사용자의 모든 계좌에 공통 적용)
- 계좌별 메리츠 Open API 앱키·시크릿 (앱키 하나 = 계좌 하나)

저장 위치:
- Windows Credential Manager (keyring 사용)
"""

from __future__ import annotations
import keyring
import logging

# 서비스 이름 상수 (Windows Credential Manager에서 구분용)
SERVICE_CERT = "mume_meritz_cert"      # 공동인증서 비밀번호
SERVICE_ACCOUNT = "mume_meritz_account"  # 계좌 비밀번호
SERVICE_API = "mume_meritz_api"          # Open API 앱키·시크릿 (사용자:계좌순번 별)


def set_cert_password(user: str, password: str) -> None:
    """
    사용자별 공동인증서 비밀번호 저장.
    - user: 웹UI에서 사용하는 사용자 이름 ("홍승표", "김경민" 등)
    """
    if not user:
        raise ValueError("user는 빈 문자열일 수 없습니다.")
    if password is None:
        raise ValueError("password는 None일 수 없습니다.")

    keyring.set_password(SERVICE_CERT, user, password)
    logging.info(f"[secrets_manager] 공동인증서 비밀번호 저장 완료: user={user}")


def get_cert_password(user: str) -> str | None:
    """
    사용자별 공동인증서 비밀번호 조회.
    - 설정되어 있지 않으면 None 반환.
    """
    if not user:
        return None
    pw = keyring.get_password(SERVICE_CERT, user)
    if pw is None:
        logging.warning(f"[secrets_manager] 공동인증서 비밀번호가 설정되지 않음: user={user}")
    return pw


def set_account_password(user: str, password: str) -> None:
    """
    사용자별 계좌 비밀번호 저장.
    - 같은 사용자의 모든 계좌에 동일 비밀번호 사용.
    """
    if not user:
        raise ValueError("user는 빈 문자열일 수 없습니다.")
    if password is None:
        raise ValueError("password는 None일 수 없습니다.")

    keyring.set_password(SERVICE_ACCOUNT, user, password)
    logging.info(f"[secrets_manager] 계좌 비밀번호 저장 완료: user={user}")


def get_account_password(user: str) -> str | None:
    """
    사용자별 계좌 비밀번호 조회.
    - 설정되어 있지 않으면 None 반환.
    """
    if not user:
        return None
    pw = keyring.get_password(SERVICE_ACCOUNT, user)
    if pw is None:
        logging.warning(f"[secrets_manager] 계좌 비밀번호가 설정되지 않음: user={user}")
    return pw


def delete_cert_password(user: str) -> bool:
    """
    사용자별 공동인증서 비밀번호 삭제.
    - 성공 시 True, 실패 시 False 반환.
    """
    if not user:
        return False
    try:
        keyring.delete_password(SERVICE_CERT, user)
        logging.info(f"[secrets_manager] 공동인증서 비밀번호 삭제 완료: user={user}")
        return True
    except keyring.errors.PasswordDeleteError:
        logging.warning(f"[secrets_manager] 공동인증서 비밀번호 삭제 실패 (존재하지 않음): user={user}")
        return False


def delete_account_password(user: str) -> bool:
    """
    사용자별 계좌 비밀번호 삭제.
    - 성공 시 True, 실패 시 False 반환.
    """
    if not user:
        return False
    try:
        keyring.delete_password(SERVICE_ACCOUNT, user)
        logging.info(f"[secrets_manager] 계좌 비밀번호 삭제 완료: user={user}")
        return True
    except keyring.errors.PasswordDeleteError:
        logging.warning(f"[secrets_manager] 계좌 비밀번호 삭제 실패 (존재하지 않음): user={user}")
        return False


def _api_username(user: str, account_index: int) -> str:
    return f"{user}:{int(account_index)}"


def set_api_credentials(user: str, account_index: int, app_key: str, app_secret: str) -> None:
    """계좌별 Open API 앱키·시크릿 저장 (JSON 한 덩어리로)."""
    import json
    if not user or not app_key or not app_secret:
        raise ValueError("user, app_key, app_secret은 빈 값일 수 없습니다.")
    keyring.set_password(SERVICE_API, _api_username(user, account_index),
                         json.dumps({"app_key": app_key, "app_secret": app_secret}))
    logging.info(f"[secrets_manager] Open API 앱키 저장 완료: user={user}, account={account_index}")


def get_api_credentials(user: str, account_index: int) -> tuple[str, str] | None:
    """계좌별 Open API (앱키, 시크릿). 없거나 읽지 못하면 None (경고 없음 — 앱키 없는 계좌는 HTS로 처리)."""
    import json
    if not user:
        return None
    try:
        raw = keyring.get_password(SERVICE_API, _api_username(user, account_index))
        if not raw:
            return None
        d = json.loads(raw)
        return (d["app_key"], d["app_secret"]) if d.get("app_key") and d.get("app_secret") else None
    except Exception as e:
        logging.warning(f"[secrets_manager] Open API 앱키 읽기 실패: user={user}, account={account_index}: {type(e).__name__}")
        return None


def delete_api_credentials(user: str, account_index: int) -> bool:
    """계좌별 Open API 앱키·시크릿 삭제."""
    if not user:
        return False
    try:
        keyring.delete_password(SERVICE_API, _api_username(user, account_index))
        logging.info(f"[secrets_manager] Open API 앱키 삭제 완료: user={user}, account={account_index}")
        return True
    except keyring.errors.PasswordDeleteError:
        return False
