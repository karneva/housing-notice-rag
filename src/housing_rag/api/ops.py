"""공개 배포용 운영 장치: 하루 LLM 비용 상한, 인스턴스 사이에 나누는 호출 횟수 제한, 데이터 범위.

저장은 store.ops(OpsStore). 여기 있는 것은 정책이다. 저장소 호출은 동기라서 스레드에서 돌리고
ops_timeout_s로 묶는다(DB가 깨어나는 중이어도 요청이 오래 멈추지 않게).

하루 비용 상한 (DailyBudget)
- 날짜는 Asia/Seoul(UTC+9, 서머타임 없음) 기준. DAILY_LLM_BUDGET_USD(기본 3.00, 0·off = 끔).
- 새 요청이 LLM을 부르기 전에 오늘 합계를 읽는다. 합계 >= 상한이면 그 요청은 LLM을 부르지 않는다:
  조건 추출은 규칙 기반, 답변 생성·판정 검사는 건너뛰고 카드만으로 만든 대체 답변
  (reason=daily_budget). 응답에 llm_skipped와 화면 안내 문구가 실린다.
- DB 오류(읽기 실패·시간 초과)면 fail-closed: 그 요청은 LLM을 부르지 않는다(reason=
  budget_unavailable). 요청 자체는 실패시키지 않는다(카드는 그대로 나간다). 비용을 확인할 수 없을
  때 쓰지 않는 쪽을 고른다: 상한의 목적이 '모르는 사이에 돈이 나가지 않게'이기 때문이다.
- 요청이 끝나면 그 요청의 추정 비용(응답 usage와 같은 기록: 조건 추출·임베딩·답변·판정 검사)을
  더한다. 단가를 모르는 호출은 0으로 더한다(합계는 하한).
- 넘친 상태는 그날 동안 인스턴스 메모리에 남긴다(합계는 줄지 않으므로) → 넘친 뒤에는 DB를 읽지
  않는다. 상한 아래에서는 요청마다 읽는다(한 행 PK 조회).
- 소프트 상한이다: 동시에 시작한 요청들은 모두 같은 합계를 보고 통과하므로, 상한을 '동시 요청 수 ×
  요청 하나의 비용'만큼 넘을 수 있다. 응답 뒤에 도착한 사용량(llm_usage_late)은 그 호출이 끝난
  스레드에서 더한다(record_blocking). 서버리스 함수가 응답 뒤 멈추면 빠질 수 있다(합계는 하한).

호출 횟수 제한 (SharedRateLimiter)
- 1차: 인스턴스 메모리 슬라이딩 창(api.app.RateLimiter, 지금처럼). 2차: DB 고정 창(분 단위).
- 키는 HMAC-SHA256(그날 소금, 클라이언트 IP)의 앞 32자다. 원래 IP는 저장하지 않는다. IPv6는
  /64 대역으로 묶는다(한 회선이 주소를 바꿔 가며 피하지 못하게).
- DB 오류면 fail-open(메모리 제한만 적용): 횟수 제한은 남용 완화이고, 비용은 위의 상한이 막는다.
- 지난 창·지난 소금은 인스턴스마다 최대 cleanup_every_s에 한 번, 요청 처리 중에 지운다(주기
  작업이 없으므로 이것 때문에 Neon이 깨어 있지 않는다).

클라이언트 IP (client_ip)
- Vercel은 X-Forwarded-For를 덮어써서 위조를 막고, x-vercel-forwarded-for·x-real-ip에 같은 값을
  넣는다(https://vercel.com/docs/headers/request-headers, 2026-12-05 확인). 그래서 Vercel 안
  (trust_proxy_headers=True)에서만 x-vercel-forwarded-for → x-real-ip → x-forwarded-for 첫 값을
  쓰고, 그 밖에서는 소켓 주소만 쓴다(직접 붙는 클라이언트가 헤더로 키를 바꾸지 못하게).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any, Literal

from housing_rag.llm.usage import UsageRecord
from housing_rag.store.ops import OpsStore, windows_cutoff

logger = logging.getLogger("housing_rag.api.ops")

KST = timezone(timedelta(hours=9), "Asia/Seoul")
DAILY_BUDGET = "daily_budget"
BUDGET_UNAVAILABLE = "budget_unavailable"
LlmSkipReason = Literal["daily_budget", "budget_unavailable"]
LLM_SKIP_MESSAGES: dict[str, str] = {
    DAILY_BUDGET: "오늘 사용량 한도에 도달해 근거 카드만 보여 드립니다",
    BUDGET_UNAVAILABLE: "사용량을 확인하지 못해 지금은 근거 카드만 보여 드립니다",
}
DEFAULT_OPS_TIMEOUT_S = 3.0

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


async def _call(timeout_s: float, fn: Callable[..., Any], *args: Any) -> Any:
    """동기 저장소 호출을 스레드에서 돌린다. 시간 초과면 TimeoutError (스레드는 끝까지 돈다)."""
    return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout_s)


def _log_failure(event: str, exc: BaseException) -> None:
    # 메시지는 남기지 않는다 (DB 주소 등이 섞일 수 있다). 유형만.
    logger.warning("%s: %s", event, type(exc).__name__)


# ---------------------------------------------------------------------------
# 하루 비용 상한
# ---------------------------------------------------------------------------


def usage_cost(records: Sequence[UsageRecord]) -> tuple[float, int]:
    """요청 하나의 (추정 비용 USD, LLM 호출 수). 비용을 모르는 호출은 0으로 더한다(하한).
    임베딩 호출은 비용에는 넣고 LLM 호출 수에는 넣지 않는다."""
    cost = sum(r.cost_usd for r in records if r.cost_usd is not None)
    calls = sum(1 for r in records if r.operation != "embed")
    return round(cost, 6), calls


BudgetState = Literal["disabled", "under", "over", "unknown"]


class DailyBudget:
    """모든 인스턴스가 나누는 하루 LLM 비용 상한 (모듈 설명)."""

    def __init__(
        self,
        store: OpsStore,
        limit_usd: float,
        *,
        clock: Clock = utc_now,
        timeout_s: float = DEFAULT_OPS_TIMEOUT_S,
    ) -> None:
        self._store = store
        self.limit_usd = max(0.0, float(limit_usd))
        self._clock = clock
        self._timeout_s = timeout_s
        self._lock = threading.Lock()
        self._over_day: date | None = None
        self._state: BudgetState = "disabled" if not self.enabled else "unknown"
        self._state_day: date | None = None

    @property
    def enabled(self) -> bool:
        return self.limit_usd > 0

    def today(self) -> date:
        return self._clock().astimezone(KST).date()

    def _set(self, day: date, total: float) -> None:
        with self._lock:
            over = total >= self.limit_usd
            if over:
                self._over_day = day
            self._state, self._state_day = ("over" if over else "under"), day

    async def check(self) -> LlmSkipReason | None:
        """이번 요청이 LLM을 불러도 되는가. None = 허용, 아니면 건너뛸 사유 코드."""
        if not self.enabled:
            return None
        day = self.today()
        with self._lock:
            if self._over_day == day:
                return DAILY_BUDGET
        try:
            spent = await _call(self._timeout_s, self._store.spent_usd, day)
        except Exception as exc:  # fail-closed: 비용을 확인하지 못하면 LLM을 부르지 않는다
            _log_failure("llm budget check failed", exc)
            with self._lock:
                self._state, self._state_day = "unknown", day
            return BUDGET_UNAVAILABLE
        self._set(day, float(spent))
        return DAILY_BUDGET if float(spent) >= self.limit_usd else None

    async def record(self, records: Sequence[UsageRecord]) -> None:
        """요청 하나의 사용량을 그날 합계에 더한다. LLM을 부르지 않았으면 쓰지 않는다.
        실패는 로그만 남긴다(응답을 막지 않는다)."""
        if not self.enabled:
            return
        cost, calls = usage_cost(records)
        if cost <= 0 and calls == 0:
            return
        day = self.today()
        try:
            total = await _call(self._timeout_s, self._store.add_usage, day, cost, calls)
        except Exception as exc:
            _log_failure("llm budget record failed", exc)
            return
        self._set(day, float(total))

    def record_blocking(self, records: Sequence[UsageRecord]) -> None:
        """응답 뒤에 도착한 사용량용 동기판(호출이 끝난 스레드에서 부른다). 그 호출은 응답 때
        자리표시 기록으로 이미 한 번 셌으므로 비용만 더한다(호출 수는 더하지 않는다)."""
        if not self.enabled:
            return
        cost, _calls = usage_cost(records)
        calls = 0
        if cost <= 0:
            return
        day = self.today()
        try:
            total = self._store.add_usage(day, cost, calls)
        except Exception as exc:
            _log_failure("llm budget late record failed", exc)
            return
        self._set(day, float(total))

    def state(self) -> BudgetState:
        """/api/health용: 마지막으로 본 오늘 상태(금액 없음). DB에 묻지 않는다."""
        if not self.enabled:
            return "disabled"
        with self._lock:
            if self._state_day != self.today():
                return "unknown"
            return self._state


# ---------------------------------------------------------------------------
# 호출 횟수 제한 (인스턴스 사이 공유)
# ---------------------------------------------------------------------------


def normalize_ip(raw: str | None) -> str | None:
    """IP 문자열 → 키 문자열. IPv6는 /64 대역. IP가 아니면 None."""
    if not raw:
        return None
    try:
        ip = ipaddress.ip_address(raw.strip())
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(ip) >> 64 << 64, 64)))
    return str(ip)


VERCEL_IP_HEADERS = ("x-vercel-forwarded-for", "x-real-ip", "x-forwarded-for")


def client_ip(
    headers: Mapping[str, str], socket_host: str | None, *, trust_proxy_headers: bool
) -> str:
    """요청의 클라이언트 키 (모듈 설명 '클라이언트 IP'). 알 수 없으면 'unknown'."""
    if trust_proxy_headers:
        for name in VERCEL_IP_HEADERS:
            value = headers.get(name)
            if value:
                ip = normalize_ip(value.split(",")[0])
                if ip is not None:
                    return ip
    return normalize_ip(socket_host) or (socket_host or "unknown")


def hash_client(salt: bytes, client: str) -> str:
    return hmac.new(salt, client.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


class SharedRateLimiter:
    """DB 고정 창 제한 (모듈 설명). limits: 범위 → 창 하나에 허용하는 횟수."""

    def __init__(
        self,
        store: OpsStore,
        limits: Mapping[str, int],
        *,
        window_s: int = 60,
        clock: Clock = utc_now,
        timeout_s: float = DEFAULT_OPS_TIMEOUT_S,
        cleanup_every_s: float = 600.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self.limits = dict(limits)
        self.window_s = int(window_s)
        self._clock = clock
        self._timeout_s = timeout_s
        self._cleanup_every_s = cleanup_every_s
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._salt: tuple[date, bytes] | None = None
        self._last_cleanup: float | None = None

    def _window_start(self, now: datetime) -> datetime:
        epoch = int(now.timestamp())
        return datetime.fromtimestamp(epoch - epoch % self.window_s, UTC)

    def _salt_for(self, day: date) -> bytes:
        with self._lock:
            if self._salt is not None and self._salt[0] == day:
                return self._salt[1]
        salt = self._store.daily_salt(day)
        with self._lock:
            self._salt = (day, salt)
        return salt

    def _cleanup_due(self) -> bool:
        now = self._monotonic()
        with self._lock:
            if self._last_cleanup is not None and now - self._last_cleanup < self._cleanup_every_s:
                return False
            self._last_cleanup = now
            return True

    def _hit(self, scope: str, client: str, now: datetime) -> int:
        """스레드에서 돈다: 소금(하루 한 번) → 창 증가 → (가끔) 정리."""
        day = now.astimezone(UTC).date()
        key = hash_client(self._salt_for(day), client)
        hits = self._store.hit(scope, key, self._window_start(now))
        if self._cleanup_due():
            try:
                self._store.cleanup(windows_cutoff(now, self.window_s), day - timedelta(days=1))
            except Exception as exc:
                _log_failure("rate limit cleanup failed", exc)
        return hits

    async def check(self, scope: str, client: str) -> float | None:
        """허용이면 None, 거절이면 다음 창까지 남은 초. DB 오류면 허용(fail-open)."""
        limit = self.limits.get(scope)
        if limit is None:
            return None
        now = self._clock()
        try:
            hits = await _call(self._timeout_s, self._hit, scope, client, now)
        except Exception as exc:
            _log_failure("shared rate limit unavailable (memory limit only)", exc)
            return None
        if hits <= limit:
            return None
        window_end = self._window_start(now) + timedelta(seconds=self.window_s)
        return max(0.0, (window_end - now).total_seconds())


# ---------------------------------------------------------------------------
# 데이터 범위 (화면 안내)
# ---------------------------------------------------------------------------


class CoverageCache:
    """데이터 범위를 인스턴스 메모리에 ttl_s 동안 둔다. 실패는 error_ttl_s 동안 다시 묻지 않는다.

    cached()는 DB에 묻지 않는다(/api/health용: 헬스 체크가 Neon을 깨우지 않게).
    """

    def __init__(
        self,
        load: Callable[[], dict[str, Any]],
        *,
        ttl_s: float = 3600.0,
        error_ttl_s: float = 60.0,
        timeout_s: float = DEFAULT_OPS_TIMEOUT_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._load = load
        self._ttl_s = ttl_s
        self._error_ttl_s = error_ttl_s
        self._timeout_s = timeout_s
        self._monotonic = monotonic
        self._value: dict[str, Any] | None = None
        self._expires = 0.0

    def cached(self) -> dict[str, Any] | None:
        return None if self._value is None else dict(self._value)

    async def get(self) -> dict[str, Any] | None:
        # 잠그지 않는다: 만료 순간 동시에 들어온 요청 몇 개가 같은 질의를 더 할 뿐이다.
        if self._monotonic() < self._expires:
            return self.cached()
        try:
            value = await _call(self._timeout_s, self._load)
        except Exception as exc:
            _log_failure("data coverage unavailable", exc)
            self._expires = self._monotonic() + self._error_ttl_s
            return self.cached()  # 지난 값이 있으면 그대로 보인다
        self._value = dict(value)
        self._expires = self._monotonic() + self._ttl_s
        return self.cached()


# ---------------------------------------------------------------------------
# 묶음
# ---------------------------------------------------------------------------


@dataclass
class OpsServices:
    """create_app에 넘기는 운영 장치 묶음. 비어 있으면(기본) 비용 상한·DB 제한 없이 돈다."""

    store: OpsStore | None = None
    budget: DailyBudget | None = None
    shared_limiter: SharedRateLimiter | None = None
    coverage: CoverageCache | None = None
    feedback_per_minute: int = 20
    timeout_s: float = DEFAULT_OPS_TIMEOUT_S
    extra_health: dict[str, Any] = field(default_factory=dict)

    def health(self) -> dict[str, Any]:
        """금액 없이 상태만 (DB에 묻지 않는다)."""
        info: dict[str, Any] = {
            "daily_llm_budget": self.budget.state() if self.budget is not None else "disabled",
            "shared_rate_limit": self.shared_limiter is not None,
        }
        if self.coverage is not None:
            info["data_coverage"] = self.coverage.cached()
        return info
