"""알림 발송.

MVP는 한국어 문안만 둡니다(다국어는 2단계). 실제 카카오 알림톡·문자 발송은
`Notifier`를 구현한 발송 대행사 어댑터로 붙이며, 알림톡은 템플릿 사전 승인이 필요합니다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Protocol

log = logging.getLogger("onswim.notify")

MESSAGES: dict[str, dict[str, str]] = {
    "ko": {
        "caution": "[온쉼] {site} 체감 {at:.0f}℃, 예방조치 단계입니다. 물·그늘·휴식 공간을 점검하세요.",
        "early": (
            "[온쉼] {site} {minutes}분 뒤 체감 {threshold:g}℃ 이상이 예상됩니다. "
            "지금 물을 드시고 쉴 그늘 위치를 확인하세요."
        ),
        "rest_band": (
            "[온쉼] {site} 체감 {at:.0f}℃, 휴식 의무 구간입니다. "
            "2시간마다 20분 이상 쉬고 물을 자주 드세요. 쉼 타이머를 시작합니다."
        ),
        "rest_due": "[온쉼] {site} 휴식 시간입니다. 그늘에서 20분 이상 쉬세요. (체감 {at:.0f}℃)",
        "stop": "[온쉼] {site} {reason}: 옥외작업 중지 구간입니다. 실내나 그늘로 이동하세요.",
        "stop_end": "[온쉼] {site} 옥외작업 중지 구간이 끝났습니다. 반장 지시에 따라 작업을 재개하세요.",
        "band_exit": "[온쉼] {site} 체감 {at:.0f}℃로 내려가 휴식 의무 구간이 끝났습니다.",
        "measure_due": "[온쉼] {site} 체감온도 측정 시간입니다. 측정값을 입력해 주세요.",
    }
}


def render(kind: str, language: str = "ko", **values) -> str:
    templates = MESSAGES.get(language) or MESSAGES["ko"]
    template = templates.get(kind) or MESSAGES["ko"][kind]
    return template.format(**values)


@dataclass(frozen=True)
class SendResult:
    ok: bool
    channel: str
    error: str | None = None


class Notifier(Protocol):
    channel: str

    def send(self, phone: str, text: str) -> SendResult: ...


class LogNotifier:
    """발송하지 않고 로그로만 남깁니다. 개발·시연용."""

    channel = "log"

    def send(self, phone: str, text: str) -> SendResult:
        log.info("알림 → %s: %s", phone, text)
        return SendResult(ok=True, channel=self.channel)


@dataclass
class RecordingNotifier:
    """보낸 메시지를 모아 두는 테스트용 발송기."""

    channel: str = "test"
    sent: list[tuple[str, str]] = field(default_factory=list)

    def send(self, phone: str, text: str) -> SendResult:
        self.sent.append((phone, text))
        return SendResult(ok=True, channel=self.channel)
