"""SOLAPI 문자·카카오 알림톡 발송 어댑터.

공식 Python SDK(solapi 5.0.3)와 같은 방식으로 호출합니다.
- 인증: `Authorization: HMAC-SHA256 ApiKey=…, Date=…, salt=…, signature=…`
  signature = HMAC-SHA256(API Secret, Date + salt)의 16진수 문자열
- 일괄 발송: POST https://api.solapi.com/messages/v4/send-many/detail
- 알림톡: 메시지에 kakaoOptions(pfId, templateId, variables{"#{변수}": 값})를 붙이고,
  disableSms=false로 두어 알림톡 실패 시 문자로 대체 발송
- 응답의 failedMessageList로 건별 실패를 돌려받음

결과의 ok는 SOLAPI가 접수했다는 뜻이며, 단말 도달 여부는 별도 조회나 웹훅으로 확인합니다.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .notify import OutgoingMessage, SendResult
from .store import normalize_phone

API_URL = "https://api.solapi.com/messages/v4/send-many/detail"
BATCH_SIZE = 500

# (url, headers, body) → (HTTP 상태, 응답 본문)
Post = Callable[[str, dict[str, str], bytes], tuple[int, str]]


def _default_post(url: str, headers: dict[str, str], body: bytes) -> tuple[int, str]:
    request = Request(url, data=body, headers=headers, method="POST")
    try:
        with urlopen(request, timeout=15) as resp:  # noqa: S310 - 고정된 https 주소
            return resp.status, resp.read().decode("utf-8")
    except HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def auth_header(api_key: str, api_secret: str, date: str, salt: str) -> str:
    signature = hmac.new(api_secret.encode(), (date + salt).encode(), hashlib.sha256).hexdigest()
    return f"HMAC-SHA256 ApiKey={api_key}, Date={date}, salt={salt}, signature={signature}"


class SolapiNotifier:
    channel = "solapi"

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        sender: str,
        pf_id: str = "",
        alimtalk_templates: dict[str, str] | None = None,
        post: Post | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        missing = [n for n, v in (("API 키", api_key), ("API 시크릿", api_secret), ("발신번호", sender)) if not v]
        if missing:
            raise ValueError(f"SOLAPI 설정이 빠졌습니다: {', '.join(missing)}")
        self.api_key = api_key
        self.api_secret = api_secret
        self.sender = normalize_phone(sender)
        self.pf_id = pf_id
        self.templates = dict(alimtalk_templates or {})
        if self.templates and not pf_id:
            raise ValueError("알림톡 템플릿을 쓰려면 카카오 채널 ID(ONSWIM_KAKAO_PF_ID)가 필요합니다.")
        self._post = post or _default_post
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def payload(self, message: OutgoingMessage, index: int) -> dict:
        body: dict = {
            "to": normalize_phone(message.to),
            "from": self.sender,
            "customFields": {"index": str(index), "kind": message.kind},
        }
        template_id = None if message.plain else self.templates.get(message.kind)
        if template_id:
            body["kakaoOptions"] = {
                "pfId": self.pf_id,
                "templateId": template_id,
                "variables": {f"#{{{k}}}": str(v) for k, v in message.variables.items()},
                "disableSms": False,
            }
        else:
            body["text"] = message.text  # 길이에 따라 SMS/LMS 자동 판별
        return body

    def send_many(self, messages: list[OutgoingMessage]) -> list[SendResult]:
        results: list[SendResult] = []
        for start in range(0, len(messages), BATCH_SIZE):
            results.extend(self._send_batch(messages[start : start + BATCH_SIZE], start))
        return results

    def _send_batch(self, messages: list[OutgoingMessage], offset: int) -> list[SendResult]:
        if not messages:
            return []
        body = json.dumps(
            {
                "messages": [self.payload(m, offset + i) for i, m in enumerate(messages)],
                "allowDuplicates": False,
                "agent": {"sdkVersion": "onswim/0.2", "osPlatform": "python"},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        date = self._clock().isoformat()
        headers = {
            "Authorization": auth_header(self.api_key, self.api_secret, date, uuid.uuid4().hex),
            "Content-Type": "application/json",
        }
        try:
            status, text = self._post(API_URL, headers, body)
        except (URLError, TimeoutError, OSError) as exc:
            return [SendResult(ok=False, channel=self.channel, error=f"연결 실패: {exc}") for _ in messages]

        if status >= 400:
            try:
                err = json.loads(text)
                reason = f"{err.get('errorCode', status)}: {err.get('errorMessage', '')}".strip()
            except ValueError:
                reason = f"HTTP {status}"
            return [SendResult(ok=False, channel=self.channel, error=reason) for _ in messages]

        try:
            data = json.loads(text)
        except ValueError:
            return [SendResult(ok=False, channel=self.channel, error="응답을 해석할 수 없습니다") for _ in messages]

        failed: dict[int, str] = {}
        for item in data.get("failedMessageList") or []:
            index = (item.get("customFields") or {}).get("index")
            reason = f"{item.get('statusCode', '')} {item.get('statusMessage', '')}".strip()
            if index is not None:
                failed[int(index)] = reason
            else:  # customFields가 없으면 번호로 맞춤
                for i, m in enumerate(messages):
                    if normalize_phone(m.to) == normalize_phone(item.get("to") or ""):
                        failed[offset + i] = reason
        group = (data.get("groupInfo") or {}).get("groupId")
        return [
            SendResult(ok=False, channel=self.channel, error=failed[offset + i])
            if offset + i in failed
            else SendResult(ok=True, channel=self.channel, message_id=group)
            for i in range(len(messages))
        ]
