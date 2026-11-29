"""알림 문안과 발송.

문안은 카카오 알림톡 템플릿 문법(`#{변수}`)으로 한 곳에만 둡니다. 문자 발송도 같은
문안에 값을 넣어 보내므로, 알림톡에 등록한 템플릿과 실제 문자가 어긋나지 않습니다.
등록할 문안은 `python -m onswim templates`로 출력합니다.

MVP는 한국어 문안만 둡니다(다국어는 2단계).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from typing import Protocol

log = logging.getLogger("onswim.notify")

TEMPLATES: dict[str, dict[str, str]] = {
    "ko": {
        "caution": "[온쉼] #{현장} 체감 #{체감}℃, 예방조치 단계입니다. 물·그늘·휴식 공간을 점검하세요.",
        "early": (
            "[온쉼] #{현장} #{분}분 뒤 체감 #{기준}℃ 이상이 예상됩니다. "
            "지금 물을 드시고 쉴 그늘 위치를 확인하세요."
        ),
        "rest_band": (
            "[온쉼] #{현장} 체감 #{체감}℃, 휴식 의무 구간입니다. "
            "2시간마다 20분 이상 쉬고 물을 자주 드세요. 쉼 타이머를 시작합니다."
        ),
        "rest_due": "[온쉼] #{현장} 휴식 시간입니다. 그늘에서 20분 이상 쉬세요. (체감 #{체감}℃)",
        "stop": "[온쉼] #{현장} #{사유}: 옥외작업 중지 구간입니다. 실내나 그늘로 이동하세요.",
        "stop_end": "[온쉼] #{현장} 옥외작업 중지 구간이 끝났습니다. 반장 지시에 따라 작업을 재개하세요.",
        "band_exit": "[온쉼] #{현장} 체감 #{체감}℃로 내려가 휴식 의무 구간이 끝났습니다.",
        "measure_due": "[온쉼] #{현장} 체감온도 측정 시간입니다. 측정값을 입력해 주세요.",
        "emergency": (
            "[온쉼] #{현장} 온열질환 의심 환자 발생(#{시각}). 판단: #{판단}. 증상: #{증상}. "
            "기록자: #{기록자}. 현장을 바로 확인하세요."
        ),
        "test": "[온쉼] #{현장} 알림 수신 확인용 테스트 메시지입니다. #{이름} 님 번호가 맞게 등록됐습니다.",
    }
}

_VAR = re.compile(r"#\{([^}]+)\}")


def template(kind: str, language: str = "ko") -> str:
    return (TEMPLATES.get(language) or TEMPLATES["ko"]).get(kind) or TEMPLATES["ko"][kind]


def variables_of(kind: str, language: str = "ko") -> list[str]:
    return list(dict.fromkeys(_VAR.findall(template(kind, language))))


def render(kind: str, variables: dict[str, str], language: str = "ko") -> str:
    """템플릿의 `#{변수}`를 값으로 바꿉니다. 빠진 변수가 있으면 KeyError."""
    return _VAR.sub(lambda m: str(variables[m.group(1)]), template(kind, language))


@dataclass(frozen=True)
class OutgoingMessage:
    to: str
    text: str
    kind: str
    variables: dict[str, str] = field(default_factory=dict)
    plain: bool = False  # True면 알림톡 템플릿 대신 문자로만 보냄(문안을 바꾼 경우)


@dataclass(frozen=True)
class SendResult:
    ok: bool
    channel: str
    error: str | None = None
    message_id: str | None = None


class Notifier(Protocol):
    channel: str

    def send_many(self, messages: list[OutgoingMessage]) -> list[SendResult]:
        """`messages`와 같은 순서로 결과를 돌려줍니다. 접수 성공이 곧 도달은 아닙니다."""
        ...


class LogNotifier:
    """발송하지 않고 로그로만 남깁니다. 개발·시연용."""

    channel = "log"

    def send_many(self, messages: list[OutgoingMessage]) -> list[SendResult]:
        for m in messages:
            log.info("알림 → %s: %s", m.to, m.text)
        return [SendResult(ok=True, channel=self.channel) for _ in messages]


@dataclass
class RecordingNotifier:
    """보낸 메시지를 모아 두는 테스트용 발송기. `fail_to`의 번호는 실패로 처리합니다."""

    channel: str = "test"
    sent: list[OutgoingMessage] = field(default_factory=list)
    fail_to: set[str] = field(default_factory=set)
    calls: int = 0

    def send_many(self, messages: list[OutgoingMessage]) -> list[SendResult]:
        self.calls += 1
        results = []
        for m in messages:
            if m.to in self.fail_to:
                results.append(SendResult(ok=False, channel=self.channel, error="수신 거부"))
            else:
                self.sent.append(m)
                results.append(SendResult(ok=True, channel=self.channel))
        return results


@dataclass
class RedirectNotifier:
    """모든 메시지를 시험용 번호 하나로 돌려보냅니다. 파일럿 설정 점검용.

    문안 앞에 원래 수신자를 붙이므로 알림톡 템플릿과 달라져, 문자로만 보냅니다.
    """

    inner: Notifier
    to: str

    @property
    def channel(self) -> str:
        return f"{self.inner.channel}(시험)"

    def send_many(self, messages: list[OutgoingMessage]) -> list[SendResult]:
        from .store import mask_phone

        redirected = [
            replace(m, to=self.to, text=f"[시험 발송 · 원래 수신 {mask_phone(m.to)}] {m.text}", plain=True)
            for m in messages
        ]
        return self.inner.send_many(redirected)


def make_notifier(settings) -> Notifier:
    """설정에 맞는 발송기를 만듭니다."""
    notifier: Notifier
    if settings.notifier == "solapi":
        from .notify_solapi import SolapiNotifier

        notifier = SolapiNotifier(
            api_key=settings.solapi_api_key,
            api_secret=settings.solapi_api_secret,
            sender=settings.solapi_sender,
            pf_id=settings.kakao_pf_id,
            alimtalk_templates=settings.alimtalk_templates,
        )
    elif settings.notifier == "log":
        notifier = LogNotifier()
    else:
        raise ValueError(f"알 수 없는 발송기: {settings.notifier}")
    if settings.notify_redirect_to:
        notifier = RedirectNotifier(notifier, settings.notify_redirect_to)
    return notifier
