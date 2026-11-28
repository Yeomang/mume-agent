"""
콘솔 웹에서 Open API 앱키를 받을 때 쓰는 이 서버 전용 암호화 키 (RSA-OAEP-SHA256, 2048비트).

흐름: 브라우저가 이 서버의 공개키로 앱키를 암호화 → 콘솔은 암호문만 전달 → 이 서버만 개인키로 푼다.
콘솔(운영자)도 앱키를 볼 수 없고, 에이전트 주소가 http여도 오가는 앱키가 그대로 보이지 않는다.
(중간에서 공개키를 바꿔치기하는 능동 공격까지 막으려면 에이전트 주소를 https로 — README 보안 참고)

개인키 위치: Windows 자격 증명 관리자(keyring) — 없거나 못 쓰면 data/.api_key_rsa.pem (권한 600).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import time
from pathlib import Path

_SERVICE = "mume_meritz_api_rsa"
_USERNAME = "agent"
_FILE = Path(__file__).resolve().parent / "data" / ".api_key_rsa.pem"
_MAX_AGE_SEC = 600   # 브라우저가 암호화한 지 10분이 넘은 암호문은 받지 않음 (가로챈 암호문 재사용 방지)

_cached_key = None


def _load_or_create():
    """개인키를 읽거나 처음이면 만든다."""
    global _cached_key
    if _cached_key is not None:
        return _cached_key
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    pem = None
    try:
        import keyring
        pem = keyring.get_password(_SERVICE, _USERNAME)
    except Exception:
        pass
    if not pem and _FILE.exists():
        pem = _FILE.read_text()
    if pem:
        _cached_key = serialization.load_pem_private_key(pem.encode(), password=None)
        return _cached_key

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    try:
        import keyring
        keyring.set_password(_SERVICE, _USERNAME, pem)
        if keyring.get_password(_SERVICE, _USERNAME) != pem:
            raise RuntimeError("keyring 저장 확인 실패")
        logging.info("[api-key] 앱키 암호화용 서버 키를 자격 증명 관리자에 새로 만들었습니다.")
    except Exception as e:
        _FILE.parent.mkdir(parents=True, exist_ok=True)
        _FILE.write_text(pem)
        try:
            os.chmod(_FILE, 0o600)
        except OSError:
            pass
        logging.info(f"[api-key] keyring을 쓸 수 없어({type(e).__name__}) 서버 키를 {_FILE.name} 파일로 만들었습니다.")
    _cached_key = key
    return key


def public_key_info() -> dict:
    """{"spki": 공개키(SPKI DER, base64), "fingerprint": SHA-256 앞 16자리, "alg": "RSA-OAEP-256"}"""
    from cryptography.hazmat.primitives import serialization
    der = _load_or_create().public_key().public_bytes(serialization.Encoding.DER,
                                                      serialization.PublicFormat.SubjectPublicKeyInfo)
    return {"spki": base64.b64encode(der).decode(), "fingerprint": hashlib.sha256(der).hexdigest()[:16],
            "alg": "RSA-OAEP-256"}


def decrypt_credentials(ciphertext_b64: str, user: str, account_index: int) -> tuple[str, str]:
    """브라우저가 보낸 암호문을 풀어 (앱키, 시크릿)을 돌려준다.
    평문은 {"app_key", "app_secret", "user", "account", "ts"} — 요청한 사용자·계좌와 다르거나 10분이 지났으면 거부
    (다른 계좌로 보낸 암호문이나 예전 암호문을 다시 쓰지 못하게)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    try:
        plain = _load_or_create().decrypt(
            base64.b64decode(ciphertext_b64),
            padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        d = json.loads(plain.decode("utf-8"))
    except Exception:
        raise ValueError("암호문을 풀지 못했습니다 — 화면을 새로고침한 뒤 다시 입력해 주세요.") from None
    if d.get("user") != user or int(d.get("account", -1)) != int(account_index):
        raise ValueError("암호문의 사용자·계좌가 요청과 다릅니다.")
    if abs(time.time() - float(d.get("ts", 0)) / 1000.0) > _MAX_AGE_SEC:
        raise ValueError("입력한 지 오래된 요청입니다 — 다시 입력해 주세요.")
    key, secret = str(d.get("app_key") or "").strip(), str(d.get("app_secret") or "").strip()
    if not key or not secret:
        raise ValueError("앱키와 시크릿을 모두 입력해 주세요.")
    return key, secret
