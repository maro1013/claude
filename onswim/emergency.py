"""응급 버튼: 위급 신호 체크리스트로 119 신고를 안내하고, 가까운 응급실과 가용 병상을 찾습니다.

질환을 판정하지 않습니다. 위급 신호(의식 저하·경련 등)가 하나라도 있으면 119 신고를,
없으면 일반 응급처치(질병관리청 온열질환 응급조치 안내의 일반 원칙)를 안내합니다.
화면은 언제나 119 신고를 먼저 보여줍니다. 증상은 안내에만 쓰고 저장하지 않습니다.

응급실 정보는 국립중앙의료원 전국 응급의료기관 정보 조회 서비스(공공데이터포털)를 씁니다.
- 위치 기반 조회 getEgytLcinfoInqire(WGS84_LON, WGS84_LAT)
- 실시간 가용병상 getEmrrmRltmUsefulSckbdInfoInqire(STAGE1 시도, STAGE2 시군구), hvec = 응급실 가용 병상
응답 필드 이름 일부는 공식 활용가이드로 확인하지 못해 후보 이름을 함께 읽고, 거리는 좌표로
직접 계산합니다. 운영 전 활용가이드로 다시 확인해야 합니다.
"""

from __future__ import annotations

import json
import math
import threading
import time as _time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Callable, Protocol
from urllib.parse import unquote, urlencode
from urllib.request import urlopen

# ---------------------------------------------------------------------------
# 증상 판단
# ---------------------------------------------------------------------------

RED_FLAGS: dict[str, str] = {
    "unconscious": "의식이 없거나 흐림, 말이 어눌하거나 엉뚱한 말을 함",
    "seizure": "경련(발작)을 일으킴",
    "hot_dry_skin": "피부가 뜨겁고 땀이 나지 않음",
    "high_temp": "체온이 40℃ 이상",
    "cannot_drink": "계속 토하거나 물을 마실 수 없음",
}

WATCH: dict[str, str] = {
    "dizzy": "어지러움",
    "headache": "두통",
    "nausea": "메스꺼움",
    "cramps": "근육 경련(쥐가 남)",
    "sweat_pale": "땀을 많이 흘리고 창백함",
    "weakness": "기운이 없고 몹시 피곤함",
}

SYMPTOMS: dict[str, str] = {**RED_FLAGS, **WATCH}

OUTCOMES: dict[str, str] = {
    "transported": "119 이송",
    "hospital": "병원 진료",
    "recovered": "현장에서 회복",
    "other": "기타",
}


@dataclass(frozen=True)
class Triage:
    level: str  # call119 | watch
    title: str
    steps: tuple[str, ...]

    @property
    def label(self) -> str:
        return "위급 신호 있음 · 119 신고 안내" if self.level == "call119" else "위급 신호 없음 · 휴식·관찰 안내"


def triage(symptoms: list[str]) -> Triage:
    unknown = [s for s in symptoms if s not in SYMPTOMS]
    if unknown:
        raise ValueError(f"알 수 없는 증상: {', '.join(unknown)}")
    if not symptoms:
        raise ValueError("증상을 하나 이상 고르세요.")
    if any(s in RED_FLAGS for s in symptoms):
        return Triage(
            level="call119",
            title="위급 신호가 있습니다 · 지금 119에 신고하세요",
            steps=(
                "119에 신고하고 현장 위치를 알립니다.",
                "그늘지고 시원한 곳으로 옮기고 옷을 느슨하게 합니다.",
                "몸에 시원한 물을 적시고 부채질해 체온을 내립니다.",
                "의식이 없으면 물이나 음료를 먹이지 않습니다.",
                "구급대가 올 때까지 곁을 떠나지 않습니다.",
            ),
        )
    return Triage(
        level="watch",
        title="위급 신호가 없습니다 · 쉬게 하고 지켜보세요",
        steps=(
            "시원한 곳에서 쉬게 하고 옷을 느슨하게 합니다.",
            "의식이 있으면 시원한 물이나 이온음료를 마시게 합니다.",
            "근육 경련은 그 부위를 천천히 주물러 줍니다.",
            "1시간이 지나도 나아지지 않거나 나빠지면 119에 신고하거나 병원에 갑니다.",
            "증상이 나아질 때까지 옥외작업에 다시 투입하지 않습니다.",
        ),
    )


def sms_119_body(site_name: str, address: str, lat: float, lon: float, symptoms: list[str]) -> str:
    """119 문자 신고에 넣을 위치·증상 문안. 보내기는 사람이 직접 누릅니다."""
    labels = ", ".join(SYMPTOMS[s] for s in symptoms) if symptoms else "온열질환 의심"
    return (
        f"온열질환 의심 환자 발생. 위치: {site_name} {address} "
        f"(위도 {lat:.5f}, 경도 {lon:.5f}). 증상: {labels}."
    )


# ---------------------------------------------------------------------------
# 응급실 찾기
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EmergencyRoom:
    hpid: str
    name: str
    address: str
    phone: str | None
    lat: float
    lon: float
    distance_km: float
    beds: int | None  # 응급실 가용 병상. None이면 정보 없음
    beds_updated: str | None = None

    @property
    def has_beds(self) -> bool:
        return self.beds is not None and self.beds > 0


class ErProvider(Protocol):
    name: str

    def nearby(self, lat: float, lon: float, limit: int = 5) -> list[EmergencyRoom]: ...


class ErError(RuntimeError):
    pass


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def recommend(rooms: list[EmergencyRoom]) -> EmergencyRoom | None:
    """가용 병상이 있는 가장 가까운 곳, 없으면 가장 가까운 곳."""
    with_beds = [r for r in rooms if r.has_beds]
    pool = with_beds or rooms
    return min(pool, key=lambda r: r.distance_km) if pool else None


class DemoErProvider:
    """시연용 가상 응급실. 실제 병원이 아닙니다."""

    name = "demo"

    def nearby(self, lat: float, lon: float, limit: int = 5) -> list[EmergencyRoom]:
        spots = [
            ("demo-a", "데모 응급의료센터 A (가상)", 0.018, 0.012, 0),
            ("demo-b", "데모 지역응급의료센터 B (가상)", -0.025, 0.031, 4),
            ("demo-c", "데모 응급실 C (가상)", 0.041, -0.036, 2),
        ]
        rooms = [
            EmergencyRoom(
                hpid=hpid,
                name=name,
                address="데모 주소",
                phone=None,
                lat=lat + dlat,
                lon=lon + dlon,
                distance_km=distance_km(lat, lon, lat + dlat, lon + dlon),
                beds=beds,
                beds_updated=None,
            )
            for hpid, name, dlat, dlon, beds in spots
        ]
        return sorted(rooms, key=lambda r: r.distance_km)[:limit]


Fetch = Callable[[str], str]

NEMC_BASE = "https://apis.data.go.kr/B552657/ErmctInfoInqireService"


def _fetch(url: str) -> str:
    with urlopen(url, timeout=8) as resp:  # noqa: S310 - 고정된 https 주소
        return resp.read().decode("utf-8")


def parse_items(body: str) -> list[dict[str, str]]:
    """공공데이터포털 응답(XML 또는 JSON)에서 item 목록을 꺼냅니다."""
    text = body.strip()
    if text.startswith("{"):
        data = json.loads(text)
        response = data.get("response", {})
        code = str(response.get("header", {}).get("resultCode", ""))
        if code not in ("00", "0000"):
            raise ErError(f"응급의료기관 API 오류 {code}: {response.get('header', {}).get('resultMsg')}")
        items = (response.get("body") or {}).get("items") or {}
        item = items.get("item", []) if isinstance(items, dict) else []
        rows = item if isinstance(item, list) else [item]
        return [{k: "" if v is None else str(v) for k, v in row.items()} for row in rows]
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ErError(f"응급의료기관 API 응답을 해석할 수 없습니다: {text[:120]!r}") from exc
    code = root.findtext(".//header/resultCode") or root.findtext(".//returnReasonCode") or ""
    if code not in ("00", "0000"):
        message = root.findtext(".//header/resultMsg") or root.findtext(".//returnAuthMsg") or ""
        raise ErError(f"응급의료기관 API 오류 {code}: {message}")
    return [{child.tag: (child.text or "").strip() for child in item} for item in root.iter("item")]


def _first(row: dict[str, str], *names: str) -> str:
    for name in names:
        value = row.get(name)
        if value:
            return value
    return ""


class NemcProvider:
    name = "nemc"

    def __init__(self, service_key: str, fetch: Fetch | None = None, cache_ttl: float = 300.0):
        if not service_key:
            raise ErError("공공데이터포털 서비스키가 없습니다. ONSWIM_DATA_GO_KR_KEY를 설정하세요.")
        self._key = unquote(service_key) if "%" in service_key else service_key
        self._fetch = fetch or _fetch
        self._ttl = cache_ttl
        self._cache: dict[str, tuple[float, list[EmergencyRoom]]] = {}
        self._lock = threading.Lock()

    def _items(self, operation: str, params: dict) -> list[dict[str, str]]:
        query = urlencode({"serviceKey": self._key, "pageNo": 1, **params})
        return parse_items(self._fetch(f"{NEMC_BASE}/{operation}?{query}"))

    def nearby(self, lat: float, lon: float, limit: int = 5) -> list[EmergencyRoom]:
        cache_key = f"{lat:.4f},{lon:.4f},{limit}"
        with self._lock:
            hit = self._cache.get(cache_key)
            if hit and _time.monotonic() - hit[0] < self._ttl:
                return hit[1]

        rows = self._items("getEgytLcinfoInqire", {"WGS84_LON": lon, "WGS84_LAT": lat, "numOfRows": 20})
        candidates = []
        for row in rows:
            try:
                rlat = float(_first(row, "latitude", "wgs84Lat"))
                rlon = float(_first(row, "longitude", "wgs84Lon"))
            except ValueError:
                continue
            candidates.append((row, rlat, rlon, distance_km(lat, lon, rlat, rlon)))
        candidates.sort(key=lambda c: c[3])
        candidates = candidates[: max(limit * 2, limit)]

        beds = self._beds({_region(_first(row, "dutyAddr")) for row, *_ in candidates})
        rooms = []
        for row, rlat, rlon, dist in candidates:
            hpid = _first(row, "hpid")
            bed, updated = beds.get(hpid, (None, None))
            rooms.append(
                EmergencyRoom(
                    hpid=hpid,
                    name=_first(row, "dutyName"),
                    address=_first(row, "dutyAddr"),
                    phone=_first(row, "dutyTel3", "dutyTel1") or None,
                    lat=rlat,
                    lon=rlon,
                    distance_km=dist,
                    beds=bed,
                    beds_updated=updated,
                )
            )
        rooms = rooms[:limit]
        with self._lock:
            self._cache[cache_key] = (_time.monotonic(), rooms)
        return rooms

    def _beds(self, regions: set[tuple[str, str] | None]) -> dict[str, tuple[int | None, str | None]]:
        result: dict[str, tuple[int | None, str | None]] = {}
        for region in regions:
            if region is None:
                continue
            stage1, stage2 = region
            try:
                rows = self._items(
                    "getEmrrmRltmUsefulSckbdInfoInqire", {"STAGE1": stage1, "STAGE2": stage2, "numOfRows": 100}
                )
            except (ErError, OSError, ValueError):
                continue  # 병상 정보가 없어도 위치 목록은 보여줍니다
            for row in rows:
                try:
                    bed: int | None = int(float(row.get("hvec", "")))
                except ValueError:
                    bed = None
                result[_first(row, "hpid")] = (bed, _first(row, "hvidate") or None)
        return result


def _region(address: str) -> tuple[str, str] | None:
    parts = address.split()
    return (parts[0], parts[1]) if len(parts) >= 2 else None


def make_er_provider(kind: str, service_key: str = "") -> ErProvider:
    if kind == "demo":
        return DemoErProvider()
    if kind == "nemc":
        return NemcProvider(service_key)
    raise ErError(f"알 수 없는 응급실 정보 공급자: {kind}")
