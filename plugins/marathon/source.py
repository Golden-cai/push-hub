"""中国田协赛事日历数据源（runchina.org.cn 页面背后的公开接口）。

接口按比赛日期倒序返回，所以只需从第 1 页往后翻，翻到比赛日期早于今天即可停止。
注意：该接口只有赛事名称、日期、地点、项目、等级，没有报名起止时间。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

import httpx

LIST_URL = ("https://api-changzheng.chinaath.com/changzheng-content-center-api/"
            "api/homePage/official/searchCompetitionMls")
DETAIL_PAGE = "https://www.runchina.org.cn/race/v/detail/{race_id}"
HEADERS = {"Content-Type": "application/json", "User-Agent": "PushHub-marathon/0.1"}


class SourceError(Exception):
    pass


@dataclass
class Race:
    race_id: str
    name: str
    grade: str
    race_date: str          # YYYY-MM-DD
    province: str
    city: str
    items: list[str] = field(default_factory=list)

    @property
    def url(self) -> str:
        return DETAIL_PAGE.format(race_id=self.race_id)

    @property
    def place(self) -> str:
        if not self.city or self.city == self.province:
            return self.province or self.city
        return f"{self.province}{self.city}"


def normalize_date(value) -> str:
    s = str(value or "").strip().replace(".", "-").replace("/", "-")[:10]
    parts = s.split("-")
    if len(parts) != 3:
        raise SourceError(f"无法解析日期 {value!r}")
    y, m, d = parts
    return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"


def parse_items(raw) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if not raw:
        return []
    try:
        v = json.loads(raw)
        return [str(x) for x in v] if isinstance(v, list) else [str(v)]
    except ValueError:
        return [s.strip() for s in str(raw).replace("，", ",").split(",") if s.strip()]


def parse_race(raw: dict) -> Race:
    addr = [p for p in str(raw.get("raceAddress") or "").split("/")]
    return Race(
        race_id=str(raw["raceId"]),
        name=str(raw.get("raceName") or "").strip(),
        grade=str(raw.get("raceGrade") or "").strip(),
        race_date=normalize_date(raw.get("raceTime")),
        province=addr[0].strip() if addr else "",
        city=addr[1].strip() if len(addr) > 1 else "",
        items=parse_items(raw.get("raceItem")),
    )


def fetch_upcoming(today: str, page_size: int = 100, max_pages: int = 40,
                   client: httpx.Client | None = None) -> list[Race]:
    """抓取比赛日期 >= today 的全部赛事。"""
    own = client is None
    client = client or httpx.Client(timeout=30, headers=HEADERS)
    races: list[Race] = []
    try:
        for page in range(1, max_pages + 1):
            body = {"provinceId": "", "cityId": "", "districtId": "", "raceName": "",
                    "raceGrade": "", "raceStartTime": "", "pageNo": page, "pageSize": page_size}
            resp = None
            for attempt in range(3):
                try:
                    resp = client.post(LIST_URL, json=body)
                    resp.raise_for_status()
                    break
                except httpx.HTTPError:
                    if attempt == 2:
                        raise
                    time.sleep(2 * (attempt + 1))
            data = resp.json()
            if data.get("success") is not True or not isinstance(data.get("data"), dict):
                raise SourceError(f"接口返回异常: code={data.get('code')} msg={data.get('msg')}")
            rows = data["data"].get("results") or []
            reached_past = False
            for raw in rows:
                try:
                    r = parse_race(raw)
                except (SourceError, KeyError, ValueError):
                    continue
                if r.race_date >= today:
                    races.append(r)
                else:
                    reached_past = True
            page_count = int(data["data"].get("pageCount") or 0)
            if reached_past or not rows or page >= page_count:
                return races
        raise SourceError(f"翻了 {max_pages} 页仍未到达今天之前的赛事，已停止（接口排序可能变了）")
    finally:
        if own:
            client.close()
