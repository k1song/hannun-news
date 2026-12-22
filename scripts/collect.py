"""매일 한 번 오늘의 이슈 10개를 모아 data/latest.json 으로 저장한다.

순서
1. 구글 뉴스 RSS(한국판)에서 헤드라인을 모은다.
2. Claude가 그중 가장 많이 다뤄진 이슈 10개를 고른다.
3. 이슈마다 Claude가 웹 검색으로 배경·쟁점·입장·여론·진행을 조사한다.
4. 조사 메모를 화면에 맞는 짧은 불릿 JSON으로 다시 쓴다.
5. 출처 기사에서 대표 사진 주소(og:image)를 찾는다.

실행
  python scripts/collect.py              # 전체 실행 (ANTHROPIC_API_KEY 필요)
  python scripts/collect.py --rss-only   # RSS 수집만 시험 (API 호출 없음)
  python scripts/collect.py --images-only  # 기존 latest.json 에 사진만 채우기 (API 호출 없음)
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
KST = timezone(timedelta(hours=9))

MODEL = os.environ.get("HANNUN_MODEL", "claude-opus-5-5")
ISSUE_COUNT = int(os.environ.get("HANNUN_ISSUES", "10"))
MIN_ISSUES = 5  # 이보다 적게 만들어지면 어제 데이터를 그대로 둔다
UA = "Mozilla/5.0 (compatible; hannun-news-digest/1.0)"

CATS = {
    "pol": "정치", "eco": "경제", "int": "국제", "soc": "사회",
    "tech": "IT·과학", "spo": "스포츠", "ent": "연예",
}

FEEDS = [
    ("주요", "https://news.google.com/rss?hl=ko&gl=KR&ceid=KR:ko"),
    ("국내", "https://news.google.com/rss/headlines/section/topic/NATION?hl=ko&gl=KR&ceid=KR:ko"),
    ("경제", "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=ko&gl=KR&ceid=KR:ko"),
    ("국제", "https://news.google.com/rss/headlines/section/topic/WORLD?hl=ko&gl=KR&ceid=KR:ko"),
    ("과학기술", "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=ko&gl=KR&ceid=KR:ko"),
    ("스포츠", "https://news.google.com/rss/headlines/section/topic/SPORTS?hl=ko&gl=KR&ceid=KR:ko"),
    ("연예", "https://news.google.com/rss/headlines/section/topic/ENTERTAINMENT?hl=ko&gl=KR&ceid=KR:ko"),
]


# ---------------------------------------------------------------- 1. RSS 수집

def http_get(url: str, timeout: float = 15, limit: int = 600_000) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(limit)
        charset = r.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


def fetch_headlines() -> list[dict]:
    seen, items = set(), []
    for section, url in FEEDS:
        try:
            root = ET.fromstring(http_get(url))
        except Exception as e:  # 한 섹션이 실패해도 나머지로 진행
            print(f"[RSS] {section} 실패: {e}", file=sys.stderr)
            continue
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            source = (it.findtext("source") or "").strip()
            if source and title.endswith(" - " + source):
                title = title[: -len(source) - 3]
            key = re.sub(r"\W", "", title)[:40]
            if not title or key in seen:
                continue
            seen.add(key)
            desc = it.findtext("description") or ""
            related = max(1, desc.count("<li"))  # 묶인 관련 기사 수 = 보도량 대용
            items.append({"section": section, "title": title, "source": source, "related": related,
                          "date": it.findtext("pubDate") or ""})
    items.sort(key=lambda x: (-x["related"], x["section"] != "주요"))
    return items[:180]


# ---------------------------------------------------------------- Claude 호출

_client = None


def client():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.Anthropic(max_retries=4)
    return _client


USAGE = {"input": 0, "output": 0, "cache_read": 0, "searches": 0}


def _track(msg):
    u = msg.usage
    USAGE["input"] += (u.input_tokens or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0)
    USAGE["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
    USAGE["output"] += u.output_tokens or 0
    stu = getattr(u, "server_tool_use", None)
    if stu is not None:
        USAGE["searches"] += getattr(stu, "web_search_requests", 0) or 0


def ask(*, system: str, messages: list, effort: str = "medium", schema: dict | None = None,
        tools: list | None = None, max_tokens: int = 32000):
    """스트리밍으로 한 번 요청하고 최종 메시지를 돌려준다. 거절되면 다른 모델로 넘기는 설정을 켠다."""
    kwargs = dict(
        model=MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=messages,
        output_config={"effort": effort, **({"format": {"type": "json_schema", "schema": schema}} if schema else {})},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if tools:
        kwargs["tools"] = tools
    with client().beta.messages.stream(**kwargs) as stream:
        msg = stream.get_final_message()
    _track(msg)
    if msg.stop_reason == "refusal":
        raise RuntimeError("요청이 거절됨")
    if msg.stop_reason == "max_tokens":
        raise RuntimeError("답이 길이 제한에 걸려 잘림")
    return msg


def text_of(msg) -> str:
    return "".join(b.text for b in msg.content if b.type == "text")


# ---------------------------------------------------------------- 2. 이슈 고르기

SELECT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["issues"],
    "properties": {
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "cat", "working_title", "why", "queries", "headline_ids", "related_ids"],
                "properties": {
                    "id": {"type": "string", "description": "영문 소문자 4~12자, 이슈를 나타내는 짧은 이름"},
                    "cat": {"type": "string", "enum": list(CATS)},
                    "working_title": {"type": "string"},
                    "why": {"type": "string", "description": "오늘 이 이슈를 고른 이유 한 문장"},
                    "queries": {"type": "array", "items": {"type": "string"}, "description": "조사용 한국어 검색어 2~3개"},
                    "headline_ids": {"type": "array", "items": {"type": "integer"}},
                    "related_ids": {"type": "array", "items": {"type": "string"},
                                    "description": "이 목록 안에서 직접 이어지는 다른 이슈의 id, 0~2개"},
                },
            },
        }
    },
}


def select_issues(headlines: list[dict], today: str) -> list[dict]:
    lines = "\n".join(
        f"[{i}] ({h['section']}, 관련기사 {h['related']}건) {h['title']} - {h['source']}"
        for i, h in enumerate(headlines)
    )
    system = (
        "당신은 한국 독자를 위한 뉴스 요약 서비스의 편집자입니다. "
        "바빠서 뉴스를 못 본 사람이 오늘 꼭 알아야 할 이슈를 고릅니다."
    )
    prompt = f"""오늘은 {today}(한국 시간)입니다. 아래는 오늘 한국 구글 뉴스에 올라온 헤드라인입니다.
'관련기사 n건'은 같은 사건을 다룬 기사 묶음의 크기로, 보도량을 뜻합니다.

이 헤드라인을 사건 단위로 묶고, 오늘 가장 많이 다뤄지고 사람들에게 영향이 큰 이슈 {ISSUE_COUNT}개를 중요한 순서대로 고르세요.

기준
- 같은 사건의 다른 기사는 하나의 이슈로 묶습니다.
- 보도량을 가장 중시하되, 한 분야만 몰리지 않게 정치·경제·국제·사회를 고루 섞고, 큰 스포츠·연예·IT 이슈가 있으면 포함합니다.
- 단순 사건 사고 한 건보다 배경과 쟁점이 있는 이슈를 우선합니다.
- 날씨, 운세, 광고성 기사, 주가 등락 단신은 제외합니다.
- id는 서로 달라야 합니다.

헤드라인
{lines}"""
    msg = ask(system=system, messages=[{"role": "user", "content": prompt}], schema=SELECT_SCHEMA, effort="medium")
    issues = json.loads(text_of(msg))["issues"]
    out, ids = [], set()
    for it in issues:
        iid = re.sub(r"[^a-z0-9]", "", it["id"].lower())[:12] or f"issue{len(out) + 1}"
        while iid in ids:
            iid += "x"
        ids.add(iid)
        it["id"] = iid
        it["headlines"] = [headlines[i]["title"] for i in it["headline_ids"] if 0 <= i < len(headlines)][:8]
        out.append(it)
    return out[:ISSUE_COUNT]


# ---------------------------------------------------------------- 3. 조사

RESEARCH_SYSTEM = (
    "당신은 한국 뉴스 리서처입니다. 웹 검색으로 사실을 확인하고, 확인된 내용만 메모합니다. "
    "추측이나 기억에 의존한 수치는 쓰지 않습니다. 한쪽의 주장과 확인된 사실을 구분해 적습니다."
)

WEB_SEARCH = {
    "type": "web_search_20260318",
    "name": "web_search",
    "max_uses": 6,
    "user_location": {"type": "approximate", "country": "KR", "timezone": "Asia/Seoul"},
}


def research(issue: dict, today: str) -> tuple[str, list[dict]]:
    heads = "\n".join(f"- {h}" for h in issue["headlines"]) or "- (없음)"
    prompt = f"""오늘은 {today}(한국 시간)입니다. 다음 이슈를 조사해 주세요.

이슈: {issue['working_title']}
고른 이유: {issue['why']}
오늘의 관련 헤드라인:
{heads}
추천 검색어: {', '.join(issue['queries'])}

웹 검색으로 최신 보도와 배경 설명 기사를 찾아, 아래 항목별로 메모해 주세요. 각 항목은 사실 위주로 짧게 쓰고, 날짜·수치·이름을 정확히 적습니다.
1. 핵심: 무슨 일이 언제 있었는지
2. 배경: 왜 이 일이 생겼고 왜 지금 이슈가 됐는지
3. 쟁점: 무엇이 다툼의 대상인지
4. 입장: 정부·여당·야당·당사자·전문가 등 각 측이 무엇이라고 하는지 (주장은 주장이라고 표시)
5. 여론: 여론조사 기관·시점·수치. 조사가 없으면 '없음'
6. 최신 진행과 다음 일정
7. 일지: 주요 사건을 날짜순으로
확인하지 못한 항목은 '확인 안 됨'이라고 적습니다. 메모 끝에 참고한 기사 주소를 나열합니다."""
    messages = [{"role": "user", "content": prompt}]
    sources: dict[str, str] = {}
    notes = ""
    for _ in range(4):  # 서버 도구가 중간에 멈추면(pause_turn) 이어서 요청
        msg = ask(system=RESEARCH_SYSTEM, messages=messages, tools=[WEB_SEARCH], effort="medium")
        for b in msg.content:
            if b.type == "web_search_tool_result" and isinstance(b.content, list):
                for r in b.content:
                    url = getattr(r, "url", None)
                    if url and url not in sources:
                        sources[url] = getattr(r, "title", "") or ""
        notes += text_of(msg)
        if msg.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": msg.content})
    return notes, [{"url": u, "title": t} for u, t in sources.items()]


# ---------------------------------------------------------------- 4. 화면용으로 쓰기

POINT = {
    "type": "object", "additionalProperties": False, "required": ["t", "c"],
    "properties": {
        "t": {"type": "string", "description": "불릿 한 줄"},
        "c": {"type": "boolean", "description": "확인된 사실이 아니라 한쪽의 주장이면 true"},
    },
}
WRITE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "one", "short", "core", "bg", "issue", "sides", "poll_bars", "poll_pts", "now", "hist", "src"],
    "properties": {
        "title": {"type": "string"},
        "one": {"type": "string"},
        "short": {"type": "array", "items": {"type": "string"}},
        "core": {"type": "array", "items": {"type": "string"}},
        "bg": {"type": "array", "items": POINT},
        "issue": {"type": "array", "items": POINT},
        "sides": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["w", "t"],
            "properties": {"w": {"type": "string"}, "t": {"type": "string"}}}},
        "poll_bars": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["l", "s", "a_label", "a_pct", "b_label", "b_pct"],
            "properties": {"l": {"type": "string"}, "s": {"type": "string"},
                           "a_label": {"type": "string"}, "a_pct": {"type": "number"},
                           "b_label": {"type": "string"}, "b_pct": {"type": "number"}}}},
        "poll_pts": {"type": "array", "items": POINT},
        "now": {"type": "array", "items": POINT},
        "hist": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["d", "t", "next"],
            "properties": {"d": {"type": "string"}, "t": {"type": "string"}, "next": {"type": "boolean"}}}},
        "src": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "url"],
            "properties": {"name": {"type": "string"}, "url": {"type": "string"}}}},
    },
}

WRITE_SYSTEM = """당신은 바쁜 사람을 위한 뉴스 요약 서비스의 작가입니다. 독자는 이 이슈를 처음 듣는 사람입니다.
조사 메모만 근거로, 화면에 들어갈 짧은 글을 씁니다. 메모에 없는 사실, 수치, 인용은 만들지 않습니다.

문체
- '~습니다' 체로, 한 불릿은 한두 문장, 되도록 70자 안쪽으로 씁니다.
- 어려운 용어는 쉬운 말로 풀어 씁니다. (예: 전시작전통제권 → 전쟁 때 군대 지휘권)
- 기사 문장을 그대로 옮기지 말고 새로 씁니다. 직접 인용은 짧은 핵심 구절만 따옴표로 씁니다.
- 날짜는 '12월 22일'처럼, 오늘 기준 '어제', '지난주' 같은 상대 표현은 피합니다.

항목
- title: 이슈 제목, 30자 안쪽. 무엇이 문제인지 드러나게.
- one: 이슈를 한 문장으로, 60자 안쪽.
- short: 지식 그래프 가운데 원에 들어갈 두 줄 이름. 정확히 2개, 각 6자 안쪽. (예: ["대법원장", "탄핵"])
- core: 이 이슈를 처음 보는 사람이 꼭 알아야 할 5가지. 무슨 일 → 왜 → 쟁점 → 반응 → 다음 순서로.
- bg(배경), issue(쟁점), now(최신 진행과 다음 일정): 각 2~5개. 내용이 없으면 빈 배열.
- sides(입장): 누가(w) 무엇이라고 하는지(t), 2~5개. 양쪽 입장을 공정하게 담습니다.
- poll_bars: 메모에 실제 여론조사 수치가 있을 때만. a는 반대·부정 쪽, b는 찬성·긍정 쪽, l은 질문, s는 조사 기관과 시점. 없으면 빈 배열.
- poll_pts: 여론에 대한 보충 설명 0~3개.
- hist(일지): 날짜순 3~7개. d는 '12.10'처럼 짧게, 앞으로 예정된 일은 next=true.
- src: 아래 '확인된 기사 주소' 목록에 있는 주소만, 2~5개. name은 언론사 이름.
- c: 확인된 사실이 아니라 한쪽의 주장이나 의혹이면 true.
"""


def write_issue(issue: dict, notes: str, sources: list[dict], today: str) -> dict:
    src_list = "\n".join(f"- {s['url']} ({s['title']})" for s in sources[:40]) or "- (없음)"
    prompt = f"""오늘은 {today}입니다.

이슈: {issue['working_title']}

조사 메모
{notes}

확인된 기사 주소
{src_list}"""
    msg = ask(system=WRITE_SYSTEM, messages=[{"role": "user", "content": prompt}], schema=WRITE_SCHEMA, effort="medium")
    w = json.loads(text_of(msg))

    allowed = {s["url"] for s in sources}
    src = [[s["name"].strip() or urllib.parse.urlparse(s["url"]).netloc, s["url"]]
           for s in w["src"] if s["url"] in allowed][:5]
    if not src:  # 목록에서 고르지 못했으면 검색 결과 앞쪽을 쓴다
        src = [[urllib.parse.urlparse(s["url"]).netloc.replace("www.", ""), s["url"]] for s in sources[:3]]

    def pts(arr, n=5):
        return [{"t": p["t"].strip(), **({"c": 1} if p.get("c") else {})} for p in arr if p["t"].strip()][:n]

    bars = []
    for b in w["poll_bars"][:3]:
        a, bb = float(b["a_pct"]), float(b["b_pct"])
        if 0 <= a <= 100 and 0 <= bb <= 100 and a + bb <= 100.5:
            bars.append({"l": b["l"], "s": b["s"], "a": [b["a_label"], round(a, 1)], "b": [b["b_label"], round(bb, 1)]})

    n = {
        "bg": pts(w["bg"]),
        "issue": pts(w["issue"]),
        "sides": [{"w": s["w"].strip(), "t": s["t"].strip()} for s in w["sides"] if s["t"].strip()][:5],
        "now": pts(w["now"]),
        "hist": [{"d": h["d"], "t": h["t"], **({"next": 1} if h["next"] else {})} for h in w["hist"]][:7],
    }
    if bars or w["poll_pts"]:
        n["poll"] = {"bars": bars, "pts": pts(w["poll_pts"], 3)}
    n = {k: v for k, v in n.items() if v}

    short = [s.strip() for s in w["short"] if s.strip()][:2] or [issue["working_title"][:6]]
    return {
        "id": issue["id"],
        "cat": issue["cat"],
        "short": short,
        "title": w["title"].strip(),
        "one": w["one"].strip(),
        "core": [c.strip() for c in w["core"] if c.strip()][:5],
        "n": n,
        "rel": issue.get("related_ids", []),
        "src": src,
        "image": None,
    }


# ---------------------------------------------------------------- 5. 대표 사진

OG_RE = [
    re.compile(r'<meta[^>]+property=["\']og:image(?::secure_url)?["\'][^>]+content=["\']([^"\']+)', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', re.I),
    re.compile(r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)', re.I),
]
BAD_IMG = re.compile(r"(logo|favicon|default|noimage|no_image|blank|sns_|og_basic|share)", re.I)


def find_image(src: list[list[str]]) -> dict | None:
    for name, url in src:
        try:
            page = http_get(url, timeout=10, limit=300_000)
        except Exception:
            continue
        for rx in OG_RE:
            m = rx.search(page)
            if not m:
                continue
            img = urllib.parse.urljoin(url, html.unescape(m.group(1)).strip())
            if img.startswith("http") and not BAD_IMG.search(img):
                return {"url": img, "credit": name, "link": url}
    return None


def fill_images(issues: list[dict]) -> None:
    with ThreadPoolExecutor(max_workers=5) as ex:
        for issue, img in zip(issues, ex.map(lambda i: find_image(i["src"]), issues)):
            issue["image"] = img


# ---------------------------------------------------------------- 저장

def save(issues: list[dict], today: str) -> None:
    ids = {i["id"] for i in issues}
    for x, i in enumerate(issues):
        i["rank"] = x + 1
        i["rel"] = [r for r in i.get("rel", []) if r in ids and r != i["id"]][:2]
    doc = {"date": today, "generated_at": datetime.now(KST).isoformat(timespec="seconds"), "model": MODEL, "issues": issues}
    text = json.dumps(doc, ensure_ascii=False, indent=1)
    (DATA / "archive").mkdir(parents=True, exist_ok=True)
    (DATA / "archive" / f"{today}.json").write_text(text, encoding="utf-8")
    (DATA / "latest.json").write_text(text, encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rss-only", action="store_true")
    ap.add_argument("--images-only", action="store_true")
    args = ap.parse_args()
    today = datetime.now(KST).strftime("%Y-%m-%d")

    if args.images_only:
        doc = json.loads((DATA / "latest.json").read_text(encoding="utf-8"))
        fill_images(doc["issues"])
        (DATA / "latest.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        got = sum(1 for i in doc["issues"] if i.get("image"))
        print(f"사진을 찾은 이슈: {got}/{len(doc['issues'])}")
        return 0

    headlines = fetch_headlines()
    print(f"헤드라인 {len(headlines)}건 수집")
    if args.rss_only:
        for h in headlines[:25]:
            print(f"  ({h['section']}, {h['related']}건) {h['title']} - {h['source']}")
        return 0 if headlines else 1
    if len(headlines) < 20:
        print("헤드라인이 너무 적어 중단합니다.", file=sys.stderr)
        return 1

    picked = select_issues(headlines, today)
    print("오늘의 이슈:", ", ".join(i["working_title"] for i in picked))

    def build(issue):
        try:
            notes, sources = research(issue, today)
            return write_issue(issue, notes, sources, today)
        except Exception as e:
            print(f"[실패] {issue['working_title']}: {e}", file=sys.stderr)
            return None

    with ThreadPoolExecutor(max_workers=3) as ex:
        issues = [i for i in ex.map(build, picked) if i]

    if len(issues) < MIN_ISSUES:
        print(f"이슈가 {len(issues)}개밖에 만들어지지 않아 어제 데이터를 유지합니다.", file=sys.stderr)
        return 1

    fill_images(issues)
    save(issues, today)

    cost = (USAGE["input"] * 4 + USAGE["cache_read"] * 0.2 + USAGE["output"] * 20) / 1e6 + USAGE["searches"] * 0.01
    print(f"완료: 이슈 {len(issues)}개, 사진 {sum(1 for i in issues if i['image'])}개")
    print(f"사용량: 입력 {USAGE['input']:,} / 캐시 {USAGE['cache_read']:,} / 출력 {USAGE['output']:,} 토큰, "
          f"검색 {USAGE['searches']}회, 추정 비용 약 ${cost:.2f} ({MODEL} 기준 단가)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
