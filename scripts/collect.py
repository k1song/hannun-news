"""한눈 갱신을 돕는 도구. 유료 API는 쓰지 않는다.

요약은 Claude 앱(Claude Code)이 RUN.md 절차대로 직접 쓰고, 이 스크립트는 기계적인 일만 한다.

  python scripts/collect.py headlines   # 구글 뉴스 한국판 헤드라인을 보도량 순으로 출력
  python scripts/collect.py images      # data/latest.json 각 이슈의 출처 기사에서 대표 사진 주소 찾기
  python scripts/collect.py check       # data/latest.json 형식 검사·정리 후 날짜별 사본 저장
"""

from __future__ import annotations

import html
import json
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
LATEST = DATA / "latest.json"
KST = timezone(timedelta(hours=9))
UA = "Mozilla/5.0 (compatible; hannun-news-digest/1.0)"

CATS = {"pol", "eco", "int", "soc", "tech", "spo", "ent"}
SECTIONS = ["bg", "issue", "sides", "poll", "now", "hist"]

FEEDS = [
    ("주요", "https://news.google.com/rss?hl=ko&gl=KR&ceid=KR:ko"),
    ("국내", "https://news.google.com/rss/headlines/section/topic/NATION?hl=ko&gl=KR&ceid=KR:ko"),
    ("경제", "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=ko&gl=KR&ceid=KR:ko"),
    ("국제", "https://news.google.com/rss/headlines/section/topic/WORLD?hl=ko&gl=KR&ceid=KR:ko"),
    ("과학기술", "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=ko&gl=KR&ceid=KR:ko"),
    ("스포츠", "https://news.google.com/rss/headlines/section/topic/SPORTS?hl=ko&gl=KR&ceid=KR:ko"),
    ("연예", "https://news.google.com/rss/headlines/section/topic/ENTERTAINMENT?hl=ko&gl=KR&ceid=KR:ko"),
]


def http_get(url: str, timeout: float = 15, limit: int = 600_000) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(limit)
        charset = r.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


# ---------------------------------------------------------------- 헤드라인

def headlines() -> int:
    seen, items = set(), []
    for section, url in FEEDS:
        try:
            root = ET.fromstring(http_get(url))
        except Exception as e:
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
            related = max(1, (it.findtext("description") or "").count("<li"))
            items.append((section, related, title, source))
    items.sort(key=lambda x: (-x[1], x[0] != "주요"))
    print(f"# {datetime.now(KST):%Y-%m-%d %H:%M} 기준 헤드라인 {len(items)}건 (관련기사 수 = 보도량)")
    for section, related, title, source in items[:150]:
        print(f"({section}, {related}건) {title} - {source}")
    return 0 if items else 1


# ---------------------------------------------------------------- 대표 사진

OG_RE = [
    re.compile(r'<meta[^>]+property=["\']og:image(?::secure_url)?["\'][^>]+content=["\']([^"\']+)', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', re.I),
    re.compile(r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)', re.I),
]
BAD_IMG = re.compile(r"(logo|favicon|default|noimage|no_image|blank|sns_|og_basic|share)", re.I)


def find_image(src: list) -> dict | None:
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


def images() -> int:
    doc = json.loads(LATEST.read_text(encoding="utf-8"))
    todo = [i for i in doc["issues"] if not (i.get("image") or {}).get("url")]
    with ThreadPoolExecutor(max_workers=5) as ex:
        for issue, img in zip(todo, ex.map(lambda i: find_image(i.get("src", [])), todo)):
            issue["image"] = img
    LATEST.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    got = sum(1 for i in doc["issues"] if i.get("image"))
    print(f"사진을 찾은 이슈: {got}/{len(doc['issues'])}")
    return 0


# ---------------------------------------------------------------- 검사

def check() -> int:
    doc = json.loads(LATEST.read_text(encoding="utf-8"))
    errs, warns = [], []
    issues = doc.get("issues", [])
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(doc.get("date", ""))):
        errs.append("date 는 2026-12-22 형식이어야 합니다")
    if len(issues) < 5:
        errs.append(f"이슈가 {len(issues)}개뿐입니다 (최소 5개)")

    ids = set()
    for x, i in enumerate(issues):
        tag = f"{x + 1}번 이슈({i.get('id', '?')})"
        i["rank"] = x + 1
        iid = str(i.get("id", ""))
        if not re.fullmatch(r"[a-z0-9]{2,16}", iid):
            errs.append(f"{tag}: id 는 영문 소문자·숫자 2~16자")
        if iid in ids:
            errs.append(f"{tag}: id 가 겹칩니다")
        ids.add(iid)
        if i.get("cat") not in CATS:
            errs.append(f"{tag}: cat 은 {sorted(CATS)} 중 하나")
        for k in ("title", "one"):
            if not str(i.get(k, "")).strip():
                errs.append(f"{tag}: {k} 가 비었습니다")
        short = [s for s in i.get("short", []) if str(s).strip()]
        if not 1 <= len(short) <= 2:
            errs.append(f"{tag}: short 는 1~2개")
        i["short"] = short[:2]
        core = [c for c in i.get("core", []) if str(c).strip()]
        if len(core) < 3:
            errs.append(f"{tag}: core 불릿이 3개 미만")
        i["core"] = core[:5]
        n = i.get("n", {}) or {}
        for k in list(n):
            if k not in SECTIONS:
                warns.append(f"{tag}: 모르는 항목 n.{k} 삭제")
                n.pop(k)
        for k in ("bg", "issue", "sides", "now"):
            if k in n:
                n[k] = [p for p in n[k] if (p if isinstance(p, str) else p.get("t", "")).strip()][:5]
        if "hist" in n:
            n["hist"] = n["hist"][:7]
        if "poll" in n:
            bars = []
            for b in n["poll"].get("bars", [])[:3]:
                try:
                    a, bb = float(b["a"][1]), float(b["b"][1])
                    if 0 <= a and 0 <= bb and a + bb <= 100.5:
                        bars.append(b)
                    else:
                        warns.append(f"{tag}: 합이 100을 넘는 여론 막대 삭제")
                except Exception:
                    warns.append(f"{tag}: 형식이 틀린 여론 막대 삭제")
            n["poll"] = {"bars": bars, "pts": n["poll"].get("pts", [])[:3]}
        i["n"] = {k: v for k, v in n.items() if v and (k != "poll" or v["bars"] or v["pts"])}
        src = [s for s in i.get("src", []) if isinstance(s, list) and len(s) == 2 and str(s[1]).startswith("http")]
        if not src:
            errs.append(f"{tag}: 출처(src)가 없습니다")
        i["src"] = src[:5]
        i.setdefault("image", None)

    for i in issues:
        i["rel"] = [r for r in i.get("rel", []) if r in ids and r != i.get("id")][:2]

    doc.pop("sample", None)
    doc["generated_at"] = datetime.now(KST).isoformat(timespec="seconds")
    for w in warns:
        print("[정리]", w)
    if errs:
        for e in errs:
            print("[오류]", e)
        return 1
    text = json.dumps(doc, ensure_ascii=False, indent=1)
    LATEST.write_text(text, encoding="utf-8")
    (DATA / "archive").mkdir(parents=True, exist_ok=True)
    (DATA / "archive" / f"{doc['date']}.json").write_text(text, encoding="utf-8")
    print(f"검사 통과: 이슈 {len(issues)}개, 사진 {sum(1 for i in issues if i.get('image'))}개")
    return 0


if __name__ == "__main__":
    cmds = {"headlines": headlines, "images": images, "check": check}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        print(__doc__)
        sys.exit(2)
    sys.exit(cmds[sys.argv[1]]())
