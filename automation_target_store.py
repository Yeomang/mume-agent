# C:\mume_meritz\automation_target_store.py

"""
자동 실행 대상을 Supabase user_accounts 테이블에서 조회하는 유틸리티.

user_accounts.is_automation_target = true 이고 broker = '메리츠'인 계좌를 조회하여
아래처럼 변환된 형태로 반환한다. (이 에이전트는 메리츠 전용이므로 broker로 걸러내지
않으면 동일 user_name·account_index를 쓰는 타 증권사 계좌와 충돌할 수 있다.)

    {
      "최용준": [
        {"account": 1, "cycles": None},
        {"account": 2, "cycles": None},
        {"account": 5, "cycles": None}
      ],
      "홍길동": [
        {"account": 3, "cycles": None}
      ]
    }
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Tuple

# 모듈 레벨에서 auth_user_id 목록 캐시
_cached_auth_user_ids: List[str] = []
# user_name → auth_user_id 매핑 캐시
_cached_user_auth_map: Dict[str, str] = {}
# (user_name, account_index) → user_accounts.id 매핑 캐시
_cached_account_id_map: Dict[Tuple[str, int], int] = {}


def _load_from_supabase() -> Dict[str, List[int]] | None:
    """
    Supabase user_accounts 테이블에서 is_automation_target=true인 계좌를 조회.
    조회 실패 시 None을 반환.
    """
    global _cached_auth_user_ids, _cached_user_auth_map, _cached_account_id_map
    try:
        from supabase_client import get_supabase_client
        from config import Config

        sb = get_supabase_client()
        if sb is None:
            return None

        # 이 에이전트가 담당하는 계정 자동 판별
        owner_uid = Config.AGENT_AUTH_USER_ID  # .env 직접 설정 (우선)
        if not owner_uid and Config.HTS_AGENT_KEY:
            # agent_secret으로 agent_settings 역조회하여 auth_user_id 자동 감지
            try:
                agent_res = (
                    sb.table("agent_settings")
                    .select("auth_user_id")
                    .eq("agent_secret", Config.HTS_AGENT_KEY)
                    .limit(1)
                    .execute()
                )
                if agent_res.data:
                    owner_uid = agent_res.data[0].get("auth_user_id", "")
                    logging.info(f"[automation_target] agent_secret으로 계정 자동 감지: {owner_uid[:8]}...")
            except Exception as e:
                logging.warning(f"[automation_target] agent_settings 역조회 실패: {e}")

        def _query(columns):
            q = (
                sb.table("user_accounts")
                .select(columns)
                .eq("is_automation_target", True)
                .eq("broker", "메리츠")
            )
            if owner_uid:
                q = q.eq("auth_user_id", owner_uid)
            return q.execute()

        if owner_uid:
            logging.info(f"[automation_target] auth_user_id 필터 적용: {owner_uid[:8]}...")
        try:
            res = _query("id,auth_user_id,user_name,account_index,run_on")
        except Exception as e:
            # 콘솔 050 마이그레이션 전(run_on 칸 없음) — 예전처럼 전부 Windows가 실행
            logging.info(f"[automation_target] 실행 위치(run_on) 없이 조회: {e}")
            res = _query("id,auth_user_id,user_name,account_index")
        rows = res.data or []
        # 콘솔에서 실행 위치를 'Linux로 실행'으로 바꾼 계좌는 Linux 서버(meritz-agent)가 주문·반영 — 여기서는 건너뛴다
        linux = [f"{r.get('user_name')} {r.get('account_index')}번" for r in rows if r.get("run_on") == "linux"]
        if linux:
            logging.info(f"[automation_target] Linux로 실행되는 계좌라 건너뜀: {linux}")
        rows = [r for r in rows if r.get("run_on") != "linux"]
        if not rows:
            return None

        merged: Dict[str, List[int]] = {}
        auth_user_ids: set = set()
        for row in rows:
            name = (row.get("user_name") or "").strip()
            if not name:
                continue
            try:
                acc = int(row.get("account_index"))
            except (TypeError, ValueError):
                continue
            if name not in merged:
                merged[name] = []
            if acc not in merged[name]:
                merged[name].append(acc)
            uid = row.get("auth_user_id")
            if uid:
                auth_user_ids.add(str(uid))
                _cached_user_auth_map[name] = str(uid)
            acc_id = row.get("id")
            if acc_id is not None:
                _cached_account_id_map[(name, acc)] = int(acc_id)

        _cached_auth_user_ids = list(auth_user_ids)
        logging.info(f"[automation_target] auth_user_ids: {_cached_auth_user_ids}")
        return merged if merged else None
    except Exception as e:
        logging.warning(f"[automation_target] Supabase 조회 실패: {e}")
        return None


def linux_run_accounts() -> set | None:
    """콘솔에서 실행 위치를 'Linux로 실행'으로 바꾼 (사용자, 계좌순번) — 이 Windows 에이전트는 실행하지 않는다.
    마이그레이션 전이면 빈 집합, 조회 자체가 실패하면 None (호출부가 판단)."""
    try:
        from supabase_client import get_supabase_client
        from config import Config
        sb = get_supabase_client()
        if sb is None:
            return None
        q = sb.table("user_accounts").select("user_name,account_index,run_on").eq("run_on", "linux").eq("broker", "메리츠")
        if Config.AGENT_AUTH_USER_ID:
            q = q.eq("auth_user_id", Config.AGENT_AUTH_USER_ID)
        try:
            rows = q.execute().data or []
        except Exception as e:
            if "run_on" in str(e):
                return set()   # 050 마이그레이션 전
            raise
        return {((r.get("user_name") or "").strip(), int(r["account_index"])) for r in rows if r.get("account_index") is not None}
    except Exception as e:
        logging.warning(f"[automation_target] Linux 실행 계좌 조회 실패: {e}")
        return None


def drop_linux_accounts(user_accounts_json: str) -> tuple[str | None, list]:
    """콘솔 수동 실행의 대상(JSON {사용자: [{account, cycle}|계좌]})에서 Linux로 실행되는 계좌를 뺀다.
    반환: (남은 대상 JSON — 하나도 안 남으면 None, 뺀 계좌 목록). 조회가 실패하면 그대로 (콘솔이 이미 한 번 걸러 보냄)."""
    linux = linux_run_accounts()
    if not linux:
        return user_accounts_json, []
    sel = json.loads(user_accounts_json)
    kept, dropped = {}, []
    for user, items in sel.items():
        for it in items or []:
            acc = int(it.get("account", 0)) if isinstance(it, dict) else int(it)
            if (str(user).strip(), acc) in linux:
                dropped.append(f"{user} {acc}번")
            else:
                kept.setdefault(user, []).append(it)
    return (json.dumps(kept, ensure_ascii=False) if kept else None), sorted(set(dropped))


def get_auth_user_ids() -> List[str]:
    """자동 실행 대상에서 조회된 auth_user_id 목록을 반환."""
    if not _cached_auth_user_ids:
        _load_from_supabase()
    return _cached_auth_user_ids


def get_auth_user_id_for(user_name: str) -> str | None:
    """user_name에 대응하는 auth_user_id를 반환."""
    if not _cached_user_auth_map:
        _load_from_supabase()
    return _cached_user_auth_map.get(user_name)


def get_account_id_for(user_name: str, account_index: int) -> int | None:
    """(user_name, account_index)에 대응하는 user_accounts.id(PK)를 반환.

    account_daily_return 등 account_id FK를 쓰는 테이블에 upsert할 때 필요.
    """
    if not _cached_account_id_map:
        _load_from_supabase()
    return _cached_account_id_map.get((user_name, int(account_index)))


def load_automation_target(
    job: str | None = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Supabase user_accounts 테이블에서 자동 실행 대상을 normalized 형태로 반환.
    job 파라미터는 하위호환을 위해 유지하나 무시된다.

    반환 예:
    {
      "최용준": [{"account": 1, "cycles": None}, ...],
      ...
    }
    """
    targets = _load_from_supabase()
    if targets:
        logging.info("[automation_target] Supabase에서 대상 로드 완료")
        result: Dict[str, List[Dict[str, Any]]] = {}
        for name, accounts in targets.items():
            result[name] = [{"account": acc, "cycles": None} for acc in sorted(accounts)]
        return result

    logging.warning("[automation_target] Supabase에서 대상을 찾을 수 없음")
    return {}


def load_automation_target_with_meta(
    job: str | None = None,
    include_cycles: bool = True,
) -> Tuple[Dict[str, Any], str | None]:
    """
    자동 실행 대상을 raw 형식으로 반환. (각 모듈 __main__ 테스트용)
    Supabase에서 조회하며, updated_at은 None으로 반환.
    """
    targets = _load_from_supabase()
    if targets:
        return targets, None
    return {}, None


def resolve_first_user_account(
    override_user: str | None = None,
    override_account: int | None = None,
    default_account: int = 1,
) -> Tuple[str, int]:
    """
    각 모듈의 `__main__` 테스트 블록에서 사용자/계좌를 결정하기 위한 헬퍼.

    동작:
    - `override_user` / `override_account` 가 주어지면 해당 값을 우선 사용.
    - 지정되지 않은 값은 Supabase `automation_target` 에서 첫 번째 사용자와
      해당 사용자의 첫 번째 계좌(account_index)로 자동 보정.
    - 저장된 대상이 없고 override도 없으면 `RuntimeError` 를 발생시켜
      웹UI 설정이 누락됐음을 즉시 알림.

    Returns:
        (selected_user, account_index) 튜플.
    """
    user = override_user
    account = override_account

    if user is None or account is None:
        targets = _load_from_supabase() or {}

        if user is None:
            if not targets:
                raise RuntimeError(
                    "저장된 사용자/계좌 설정이 없습니다. "
                    "웹UI에서 먼저 자동 실행 대상을 설정하거나, "
                    "override_user/override_account 인자를 직접 지정해주세요."
                )
            user = next(iter(targets.keys()))

        if account is None:
            accounts = targets.get(user, []) or []
            first = accounts[0] if accounts else None
            if isinstance(first, dict):
                account = int(first.get("account", default_account))
            elif isinstance(first, int):
                account = first
            else:
                account = default_account

    return user, int(account)
