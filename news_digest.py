#!/usr/bin/env python3
"""매일 주요 뉴스를 수집 → AI로 요약 → 이메일 / 텔레그램 발송.

사용법:
    python news_digest.py              # 설정된 채널(이메일/텔레그램)로 모두 발송
    python news_digest.py --dry-run    # 발송 대신 digest.html 파일로 저장
    python news_digest.py --no-llm     # AI 호출 없이 헤드라인만 (비용 0원)

환경변수 (요약 엔진 — 아래 중 하나, 아무것도 없으면 헤드라인만 발송):
    LLM_PROVIDER        anthropic | gemini | none (생략 시 키가 있는 쪽을 자동 선택)
    ANTHROPIC_API_KEY   Claude API 키 (유료, 종량제)   CLAUDE_MODEL 기본 claude-sonnet-5-5
    GEMINI_API_KEY      Google Gemini API 키 (무료 티어는 프로젝트에 따라 불가)   GEMINI_MODEL 기본 gemini-3.8-flash
    OPENROUTER_API_KEY  OpenRouter 키 (무료 모델 사용 가능)   OPENROUTER_MODELS 쉼표로 지정(기본: 무료 모델 3종)
    ※ 키가 여러 개면 claude → gemini → openrouter 순으로 시도하고, 모두 실패하면 헤드라인만으로 대체해 발송합니다.

  [이메일] 아래가 모두 있으면 이메일 발송
    SMTP_HOST / SMTP_PORT  (기본 smtp.gmail.com / 465)
    SMTP_USER / SMTP_PASSWORD  SMTP 계정 (Gmail은 앱 비밀번호)
    MAIL_TO             수신자 (쉼표로 여러 명)
    MAIL_FROM           발신자 (기본 SMTP_USER)

  [텔레그램] 아래가 모두 있으면 텔레그램 발송
    TELEGRAM_BOT_TOKEN  @BotFather에서 받은 봇 토큰
    TELEGRAM_CHAT_ID    받을 채팅 ID (쉼표로 여러 개 가능)

  [GitHub 알림] GitHub Actions 안에서, 위 두 채널이 없으면 자동으로 사용 (입력할 키 없음)
    저장소에 이슈를 올리면 GitHub가 담당자(기본: 저장소 주인)에게 알림 메일을 보냄
    ISSUE_NOTIFY        true=다른 채널과 함께 사용 / false=끄기
    ISSUE_ASSIGNEES     알림받을 GitHub 사용자명 (쉼표로 여러 명, 저장소 접근 권한 필요)
"""
from __future__ import annotations

import argparse
import calendar
import email.utils
import html
import json
import os
import re
import smtplib
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

import feedparser

import daily_messages

KST = timezone(timedelta(hours=9))
CONFIG_PATH = Path(__file__).with_name("feeds.json")


# 독자가 중점적으로 보는 순서(세계 이슈 → 경제·증시 → 코인·금·환율 → 문화예술 → AI)이며, 값은 카테고리별 최대 항목 수
CATEGORY_LIMITS = {"세계 이슈": 7, "경제·증시": 7, "코인·금·환율": 6, "문화예술": 8, "AI": 9,
                   "정치·사회": 4, "IT·과학": 3, "스포츠": 2}
CATEGORIES = list(CATEGORY_LIMITS)
MIN_DOMESTIC_ART = 3          # 문화예술에 국내 소식이 최소 몇 건 들어가야 하는지
FEED_FAILURES: list[str] = []  # 이번 실행에서 읽지 못한 매체(발송 하단에 표시)
LAST_MODEL_USED = ""           # 이번 요약에 실제 쓰인 AI 모델 이름(발송 하단에 표시)

# 헤드라인 모드(AI 없음)에서 카테고리별로 '관련 기사'를 우선 고르기 위한 키워드. (한글, 영어) 순이며
# 핵심어(core)는 가중치 3, 보조어(other)는 1. 영어는 단어 경계로, 한글은 부분 일치로 찾는다.
def _kw(ko: tuple, en: tuple) -> re.Pattern:
    pattern = "|".join(re.escape(k) for k in ko)
    if en:
        pattern += ("|" if pattern else "") + r"\b(?:" + "|".join(en) + r")\b"
    return re.compile(pattern, re.I)


KEYWORDS = {
    "세계 이슈": (
        _kw(("전쟁", "휴전", "종전", "정전", "미사일", "공습", "폭격", "제재", "정상회담", "외교", "안보", "침공", "점령",
             "분쟁", "우크라이나", "러시아", "이란", "이스라엘", "가자", "하마스", "헤즈볼라", "북한", "대만", "나토",
             "유엔", "중동", "호르무즈", "쿠데타", "파병", "국방", "핵"),
            ("war", "ceasefire", "truce", "strikes?", "missiles?", "sanctions", "summit", r"diplomat\w*", "treaty",
             "troops", "invasion", "nato", "ukraine", "russia", "iran", "israel", "gaza", "hamas", "taiwan",
             "north korea", "kremlin", "putin", r"zelensk\w*", "netanyahu", "hormuz", "military", "nuclear")),
        _kw(("대통령", "총리", "선거", "정상", "협상", "대사", "중국", "미중", "한미", "한일", "한중", "美", "中", "日", "北"),
            ("president", "minister", "election", "talks", "border", "tensions", "china", "g7", "g20", "eu"))),
    "경제·증시": (
        _kw(("증시", "코스피", "코스닥", "주가", "주식", "환율", "금리", "나스닥", "다우", "연준", "국채", "시황", "증권",
             "채권", "달러", "원화", "유가", "인플레", "물가", "상장", "공모주", "배당", "시총", "금융시장"),
            ("stocks?", "wall street", "fed", "nasdaq", r"s&p", "dow", "yields?", "inflation", "earnings", "shares",
             "equities", "bonds?", r"interest rates?", "gdp", "recession", "ipo", "dollar", "oil")),
        _kw(("투자", "실적", "영업이익", "매출", "수출", "무역", "관세", "부동산", "집값", "대출", "고용", "경기", "성장률",
             "은행", "반도체", "펀드"),
            ("markets?", "investors?", "profit", "revenue", "tariffs?", "trade", "bank", "economy", "economic",
             "prices?", "rally", "selloff", "rates?"))),
    "코인·금·환율": (
        _kw(("비트코인", "이더리움", "코인", "가상자산", "암호화폐", "블록체인", "리플", "솔라나", "스테이블", "바이낸스",
             "업비트", "빗썸", "디파이", "토큰", "알트코인", "도지",
             "금값", "금 시세", "금시세", "금 가격", "국제 금", "금 선물", "금 현물", "골드바", "금괴",
             "원·달러", "원/달러", "원달러", "달러 환율", "외환시장", "외환", "달러인덱스", "달러 지수", "엔화", "위안화", "엔·달러"),
            ("bitcoin", "btc", "ethereum", "ether", "eth", "crypto", "cryptocurrency", "stablecoins?", "binance",
             "coinbase", "solana", "ripple", "xrp", "defi", "blockchain", "tokens?", "altcoins?", "dogecoin",
             "tether", "nfts?",
             "gold prices?", "gold futures", "bullion", "forex", "dollar index", "usd/krw", "exchange rates?",
             "currency", "currencies", "yen", "yuan")),
        _kw(("거래소", "ETF", "해킹", "NFT", "환율", "안전자산"), ("etf", "exchange", "wallet", "mining", "halving", "gold", "safe haven"))),
    "AI": (
        re.compile(r"(?<![A-Za-z])AI(?![A-Za-z])|인공지능|생성형|챗GPT|챗봇|거대언어모델|파운데이션 ?모델|오픈AI|앤트로픽|앤스로픽|"
                   r"클로드|제미나이|딥시크|라마|벤치마크|리더보드|파인튜닝|프롬프트|"
                   r"\b(?:openai|anthropic|claude|gemini|chatgpt|gpt-?\d\w*|llms?|deepseek|llama|mistral|qwen|grok|"
                   r"copilot|midjourney|sora|generative|chatbots?|benchmarks?|leaderboards?|fine-?tun\w*|"
                   r"large language models?|foundation models?|ai agents?|agentic|artificial intelligence|machine learning|"
                   r"neural networks?|deep learning|open-?weights?|multimodal)\b", re.I),
        re.compile(r"모델|에이전트|학습|추론|엔비디아|데이터센터|알고리즘|"
                   r"\b(?:models?|agents?|training|inference|gpus?|nvidia|algorithms?|prompts?|tokens?|robots?|"
                   r"copilots?|datasets?|parameters?|chips?)\b", re.I)),
    "IT·과학": (
        _kw(("인공지능", "반도체", "로봇", "우주", "위성", "발사체", "데이터센터", "해킹", "사이버", "스마트폰", "클라우드",
             "양자", "챗GPT", "생성형", "과학", "연구진", "엔비디아", "오픈AI"),
            ("artificial intelligence", "chips?", "semiconductors?", "robots?", "robotics", "satellites?", "rockets?", "nasa",
             r"data ?centers?", "cyber\\w*", "hack\\w*", "quantum", "openai", "nvidia", "software", "researchers?", "scientists?")),
        _kw(("AI", "기술", "개발", "출시", "공개", "스타트업", "플랫폼", "앱", "통신", "전자"),
            ("ai", "tech", "technology", "startups?", "app", "launch\\w*", "model", "platform"))),
    "문화예술": (
        _kw(("미술", "전시", "갤러리", "화랑", "화가", "조각", "설치미술", "회화", "비엔날레", "트리엔날레", "아트페어", "옥션",
             "경매", "컬렉", "큐레이", "미술관", "박물관", "사진전", "판화", "도예", "공예"),
            ("art", "arts", "artists?", "artworks?", "galler(?:y|ies)", "museums?", "exhibitions?", "biennale",
             "biennial", "auction", "curators?", r"sculpt\w*", r"paint\w*", "installation", "photography",
             "ceramics?", "collectors?", "frieze", "moma", "louvre", "tate", "guggenheim")),
        _kw(("아트", "작가", "건축", "디자인", "공연", "연극", "뮤지컬", "오페라", "무용", "발레", "국악", "클래식", "오케스트라",
             "영화제", "영화", "문학", "소설", "시집", "시인", "출판", "레지던시", "문화재", "유물", "개관", "거장", "음악회"),
            ("theatre", "theater", "opera", "ballet", "dance", "orchestra", "symphony", "film", "novel", "poet",
             "poetry", "literature", "book", "design", r"architect\w*", "heritage", "concert", "music"))),
}
# 키워드로 가려 뽑을 때 점수 0인 기사를 버릴지(True) 채워 넣을지(False)
STRICT_CATEGORIES = {"경제·증시", "코인·금·환율", "문화예술"}
AI_PRIMARY_SOURCES = {"OpenAI", "Anthropic", "Google DeepMind", "Google AI", "Mistral AI", "Hugging Face"}   # 모델 출시 등 1차 발표를 내는 곳


@dataclass
class Article:
    outlet: str      # 신문사
    region: str      # 국내 / 미국 / 영국 / 기타 해외
    category: str    # 피드에 지정된 카테고리 힌트 (종합이면 LLM이 분류)
    title: str
    link: str
    summary: str
    published: datetime | None


# ---------- 수집 ----------

def _entry_time(entry) -> datetime | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
    # feedparser가 못 읽는 형식(예: 2026-11-04T10:20:00+09:00, 'Wed,4 Nov 2026 ...')은 직접 해석
    for key in ("published", "updated"):
        raw = (entry.get(key) or "").strip()
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(raw)
            except (TypeError, ValueError):
                continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)  # 시간대 표기가 없으면 국내 피드가 대부분이라 KST로 간주
        return dt.astimezone(timezone.utc)
    return None


# 'AI × 교육·시험' 이슈(수능·국가시험 AI 부정행위/컨닝, 표절·대필, AI 탐지, 학교·대학의 AI 정책 등)는 독자가 놓치면 안 되는 주제라
# 기사 수 상한에 밀리지 않게 하고 'AI' 카테고리 힌트를 붙인다.
_AI_TERM = re.compile(r"(?<![A-Za-z])(?:AI|A\.I\.)(?![a-z])|인공지능|생성형|챗GPT|ChatGPT|챗봇|chatbot|\bLLM\b|제미나이|Gemini|클로드|Claude|코파일럿|Copilot", re.I)
_EDU_TERM = re.compile(r"컨닝|커닝|부정행위|수능|시험|입시|대입|표절|대필|과제|교육|학교|학생|대학|교사|교수|수업|교과서|응시|"
                       r"cheat|exam|plagiar|school|student|universit|teacher|classroom|campus|homework|essay|test-taker", re.I)
AI_EDU_EXTRA = 14   # 상한(max_total_articles)을 넘더라도 추가로 더 담는 'AI × 교육' 기사 수
_AI_EDU_REHINT_FROM = ("정치·사회", "IT·과학", "종합", "세계 이슈", "스포츠", "AI")   # 이 힌트 기사만 'AI'로 바꿈(미술·경제·코인은 그대로)


def is_ai_education(title: str, summary: str = "") -> bool:
    text = f"{title} {summary}"
    return bool(_AI_TERM.search(text) and _EDU_TERM.search(text))


def _norm_title(title: str) -> str:
    """'(종합)', '(종합2보)', '[속보]' 같은 접미사를 떼어 같은 사건의 속보/종합 기사를 중복으로 본다."""
    t = re.sub(r"\((?:종합|속보|\d보)[^)]*\)|\[(?:속보|단독|종합)\]", "", title)
    return re.sub(r"\s+", " ", t).strip()


_TRACKING_PARAM = re.compile(r"^(?:utm_.*|at_.*|fbclid|gclid|mod|ref|cmp|cid|ocid|ncid|campaign|share)$", re.I)


def canonical_url(url: str) -> str:
    """같은 기사인지 비교하기 위한 주소 정규화. 추적용 파라미터(utm_*, at_* 등)는 지우되, 기사 번호가 주소의
    질의부분에 있는 사이트(예: ...articleView.html?idxno=123)는 그 번호를 남긴다(예전엔 '?' 뒤를 통째로 지워 같은 기사로 오인됨)."""
    base, _, query = url.partition("?")
    if not query:
        return base
    pairs = [(k, v) for k, v in urllib.parse.parse_qsl(query.split("#")[0], keep_blank_values=True) if not _TRACKING_PARAM.match(k)]
    return base + ("?" + urllib.parse.urlencode(sorted(pairs)) if pairs else "")


DEDUPE_SKIP_TODAY = ""   # 'YYYY-MM-DD'면, 그 날짜(KST)에 올라온 브리핑 이슈는 중복 제거 기준에서 뺀다(AI 재시도 실행용)


def previous_digest_keys() -> set[str]:
    """가장 최근 브리핑 이슈에 이미 실린 기사 링크 (예약 실행에서 어제와 겹치는 기사를 빼는 데 사용)."""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and token):
        return set()
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/issues?state=all&per_page=5&sort=created&direction=desc",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "news-digest"})
        with urllib.request.urlopen(req, timeout=20) as r:
            issues = json.load(r)
    except Exception as err:  # 중복 제거는 부가 기능이므로 실패해도 계속
        print(f"[warn] 이전 브리핑을 불러오지 못해 중복 제거를 건너뜁니다: {err}", file=sys.stderr)
        return set()
    keys: set[str] = set()
    for it in issues:
        if "pull_request" in it or not str(it.get("title", "")).startswith("[뉴스 브리핑]"):
            continue
        if DEDUPE_SKIP_TODAY and _issue_kst_date(it) == DEDUPE_SKIP_TODAY:
            continue  # 오늘 아침에 올린 헤드라인 브리핑은 기준에서 제외 → 어제 브리핑과만 비교
        for url in re.findall(r"\]\((https?://[^)\s]+)\)", it.get("body") or ""):
            keys.add(canonical_url(url.replace("%29", ")")))
        break  # 가장 최근 브리핑 하나만
    return keys


def _issue_kst_date(issue: dict) -> str:
    try:
        t = datetime.strptime(str(issue.get("created_at", "")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return f"{t.astimezone(KST):%Y-%m-%d}"
    except ValueError:
        return ""


def fetch_articles(config: dict, now: datetime | None = None) -> list[Article]:
    now = now or datetime.now(timezone.utc)
    default_age = config.get("max_age_hours", 26)
    per_feed_default = config.get("max_items_per_feed", 15)
    max_total = config.get("max_total_articles", 450)
    seen: set[str] = set()
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule":  # 수동 실행은 전체를 보여주고, 매일 자동 실행만 어제와 겹침을 제외
        seen |= previous_digest_keys()
    socket.setdefaulttimeout(20)  # 응답 없는 피드 하나가 전체를 막지 않도록
    FEED_FAILURES.clear()

    def _parse(feed: dict):
        outlet = feed.get("outlet") or feed.get("name", "")
        try:
            parsed = feedparser.parse(feed["url"], agent="news-digest/1.0")
        except Exception as e:  # 한 피드가 죽어도 전체는 계속
            print(f"[warn] {outlet}: {e}", file=sys.stderr)
            FEED_FAILURES.append(outlet)
            return None
        if parsed.get("bozo") and not parsed.entries:
            print(f"[warn] {outlet}: 피드를 읽지 못했습니다", file=sys.stderr)
            FEED_FAILURES.append(outlet)
            return None
        return parsed

    # 병렬로 내려받되 결과는 feeds.json 순서대로 처리 (Actions 실행 시간 절약)
    with ThreadPoolExecutor(max_workers=8) as pool:
        parsed_feeds = list(pool.map(_parse, config["feeds"]))

    per_feed_lists: list[list[Article]] = []
    for feed, parsed in zip(config["feeds"], parsed_feeds):
        items: list[Article] = []
        if parsed is not None:
            outlet = feed.get("outlet") or feed.get("name", "")
            per_feed = feed.get("max_items", per_feed_default)
            cutoff = now - timedelta(hours=feed.get("max_age_hours", default_age))  # 업데이트가 느린 미술 매체는 더 길게
            for entry in parsed.entries:
                title = (entry.get("title") or "").strip()
                link = entry.get("link") or ""
                if not title or not link:
                    continue
                entry_outlet = outlet
                if feed.get("google_news"):   # 구글 뉴스 검색 피드: 제목 끝 ' - 매체명'을 떼어 실제 매체로 표시
                    head, sep, tail = title.rpartition(" - ")
                    if sep and head and 0 < len(tail) <= 30:
                        title, entry_outlet = head.strip(), tail.strip()
                if _KANA.search(title):  # 일본어 기사(예: 조선일보 일본어판)는 한국어 브리핑에서 제외
                    continue
                published = _entry_time(entry)
                if published and published < cutoff:
                    continue
                key = canonical_url(link)
                tkey = _norm_title(title)
                if key in seen or tkey in seen:
                    continue
                seen.update({key, tkey})
                summary = "" if feed.get("google_news") else _excerpt(entry, feed.get("category", "종합"))  # 구글 뉴스 요약은 관련 기사 제목 나열이라 버림
                category = feed.get("category", "종합")
                if category in _AI_EDU_REHINT_FROM and is_ai_education(title, summary):
                    category = "AI"
                items.append(Article(
                    outlet=entry_outlet,
                    region=feed.get("region", ""),
                    category=category,
                    title=title,
                    link=link,
                    summary=summary,
                    published=published,
                ))
                if len(items) >= per_feed:
                    break
        per_feed_lists.append(items)

    # 상한을 넘으면 한 매체가 독식하지 않도록 피드별로 한 건씩 번갈아 채택
    articles: list[Article] = []
    for rank in range(max((len(x) for x in per_feed_lists), default=0)):
        for items in per_feed_lists:
            if rank < len(items) and len(articles) < max_total:
                articles.append(items[rank])
    # 'AI × 교육·시험' 기사는 상한에 밀려 빠지지 않게 추가로 더 담는다(수능 AI 컨닝처럼 화제인 주제를 놓치지 않기 위함)
    taken = {id(a) for a in articles}
    extra = 0
    for items in per_feed_lists:
        for a in items:
            if id(a) not in taken and a.category == "AI" and is_ai_education(a.title, a.summary) and extra < AI_EDU_EXTRA:
                articles.append(a)
                extra += 1
    return articles


def _strip_html(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", text)).strip()


ART_EXCERPT_CHARS = 320   # 문화예술 기사의 발췌 길이(일반은 200자). 짧으면 모델이 없는 내용을 기억으로 채우는 일이 실측으로 확인됨


LONG_EXCERPT_CATEGORIES = ("문화예술", "AI")   # 모델 이름·성능 수치처럼 틀리기 쉬운 내용은 발췌를 길게 줘서 모델이 기억으로 채우지 않게 함


def _excerpt(entry, category: str) -> str:
    """기사 발췌. 문화예술은 RSS 요약이 인용구 한 줄뿐인 경우가 많아, 본문(content)이 더 길면 그 앞부분을 쓴다."""
    raw = _strip_html(entry.get("summary", "") or "")
    if category in LONG_EXCERPT_CATEGORIES:
        content = entry.get("content") or []
        if content:
            alt = _strip_html(content[0].get("value", "") or "")
            if len(alt) > len(raw):
                raw = alt
    return _clip(_clean_summary(raw), ART_EXCERPT_CHARS if category in LONG_EXCERPT_CATEGORIES else 200)


def _clean_summary(text: str) -> str:
    """연합·뉴시스 등의 기사 앞머리 '(서울=연합뉴스) 홍길동 기자 =' 같은 바이라인을 제거하고 공백을 정리한다."""
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^[\(\[][^\)\]]{1,40}[\)\]]\s*", "", text)                       # (서울=연합뉴스) / [서울=뉴시스]
    text = re.sub(r"^(?:[가-힣A-Za-z· ]{2,25}\s)?[가-힣]{2,4}(?:\s[가-힣]{2,8})?\s?(?:기자|특파원)\s*=\s*", "", text)  # 홍길동 (미술전문) 기자 =
    return text.strip()


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n].rstrip() + "…"


# ---------- 날씨 · 오늘의 한마디 ----------

WEATHER_CITIES = (("서울", 37.5665, 126.9780), ("대구", 35.8714, 128.6014), ("LA", 34.0522, -118.2437))
WMO_TEXT = {0: "맑음", 1: "대체로 맑음", 2: "구름 조금", 3: "흐림", 45: "안개", 48: "안개", 51: "약한 이슬비", 53: "이슬비",
            55: "강한 이슬비", 56: "어는 이슬비", 57: "어는 이슬비", 61: "약한 비", 63: "비", 65: "강한 비", 66: "어는 비", 67: "어는 비",
            71: "약한 눈", 73: "눈", 75: "강한 눈", 77: "싸락눈", 80: "약한 소나기", 81: "소나기", 82: "강한 소나기",
            85: "눈 소나기", 86: "강한 눈 소나기", 95: "천둥번개", 96: "천둥번개·우박", 99: "천둥번개·우박"}


def _fmt_deg(x: float) -> str:
    return f"{round(x)}°"


def _signed(x: float) -> str:
    r = round(x)
    return f"+{r}°" if r > 0 else (f"{r}°".replace("-", "−") if r < 0 else "0°")


def parse_weather(city: str, data: dict) -> dict | None:
    """Open-Meteo 응답 → 한 도시의 날씨 요약. 현지 기준 '오늘' 항목을 찾아 어제(바로 앞)와 비교한다."""
    daily, cur = data["daily"], data.get("current") or {}
    today = str(cur.get("time", ""))[:10]
    times = daily["time"]
    if today not in times or times.index(today) == 0:
        return None
    i = times.index(today)

    def v(key: str, idx: int, default=0.0):
        arr = daily.get(key) or []
        x = arr[idx] if idx < len(arr) else None
        return default if x is None else x

    hi, lo, hi_y, lo_y = v("temperature_2m_max", i), v("temperature_2m_min", i), v("temperature_2m_max", i - 1), v("temperature_2m_min", i - 1)
    avg_diff = ((hi + lo) - (hi_y + lo_y)) / 2
    mood = "어제보다 따뜻함" if avg_diff >= 2 else ("어제보다 쌀쌀함" if avg_diff <= -2 else "어제와 비슷함")
    rain, snow, prob = v("precipitation_sum", i), v("snowfall_sum", i), v("precipitation_probability_max", i)
    if snow >= 0.1:
        precip = f"눈 예보(강수확률 {round(prob)}%, 적설 약 {snow:.1f}cm)"
    elif rain >= 0.5 or prob >= 40:
        precip = f"비 예보(강수확률 {round(prob)}%, 약 {rain:.1f}mm)"
    else:
        precip = f"강수 가능성 낮음({round(prob)}%)"
    out = {"city": city, "date": today, "sky": WMO_TEXT.get(int(v("weather_code", i, 0)), "—"),
           "now": _fmt_deg(cur["temperature_2m"]) if cur.get("temperature_2m") is not None else "",
           "lo": _fmt_deg(lo), "hi": _fmt_deg(hi), "mood": mood,
           "diff": f"최고 {_signed(hi - hi_y)}, 최저 {_signed(lo - lo_y)}", "precip": precip}
    if i + 1 < len(times):
        out["tomorrow"] = f"{WMO_TEXT.get(int(v('weather_code', i + 1, 0)), '—')} {_fmt_deg(v('temperature_2m_min', i + 1))}/{_fmt_deg(v('temperature_2m_max', i + 1))}"
    return out


# 미세먼지 등급(한국 환경부 기준, ㎍/㎥). 하루 평균 PM2.5·PM10 중 더 나쁜 쪽으로 등급을 정한다.
DUST_NAMES = ("좋음", "보통", "나쁨", "매우나쁨")
DUST_ICONS = ("😊", "🙂", "😷", "🚨")
PM25_BREAKS, PM10_BREAKS = (15, 35, 75), (30, 80, 150)


def dust_grade_index(pm25: float, pm10: float) -> int:
    def idx(v: float, breaks: tuple) -> int:
        return sum(1 for b in breaks if v > b)
    return max(idx(pm25, PM25_BREAKS), idx(pm10, PM10_BREAKS))


def parse_air(data: dict) -> dict | None:
    """Open-Meteo 대기질 응답(시간별 pm2_5·pm10) → 그 지역 '오늘' 하루 평균과 등급. 값이 없으면 None."""
    try:
        h = data["hourly"]
        times, pm25, pm10 = h["time"], h["pm2_5"], h["pm10"]
    except (KeyError, TypeError):
        return None
    if not times:
        return None
    day = str(times[0])[:10]
    a = [float(v) for t, v in zip(times, pm25) if str(t)[:10] == day and v is not None]
    b = [float(v) for t, v in zip(times, pm10) if str(t)[:10] == day and v is not None]
    if not a or not b:
        return None
    m25, m10 = round(sum(a) / len(a)), round(sum(b) / len(b))   # 화면에 보이는 반올림 값으로 등급을 정해 숫자와 등급이 어긋나지 않게 함
    return {"pm25": m25, "pm10": m10, "grade": DUST_NAMES[dust_grade_index(m25, m10)]}


def fetch_air(lat: float, lon: float) -> dict | None:
    url = ("https://air-quality-api.open-meteo.com/v1/air-quality?" + urllib.parse.urlencode({
        "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": 1, "hourly": "pm10,pm2_5"}))
    for attempt in range(2):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "news-digest/1.0"}), timeout=15) as r:
                return parse_air(json.load(r))
        except Exception as err:  # noqa: BLE001 - 미세먼지 실패는 날씨 카드에서 그 줄만 빠진다
            if attempt == 1:
                print(f"[warn] 미세먼지 가져오기 실패: {err}", file=sys.stderr)
            else:
                time.sleep(2)
    return None


def fetch_weather(cities=WEATHER_CITIES) -> list[dict]:
    """서울·대구·LA 날씨(Open-Meteo, 키 불필요·무료). 도시별로 실패하면 그 도시만 빠지고 전체는 계속된다."""
    out = []
    for name, lat, lon in cities:
        url = ("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
            "latitude": lat, "longitude": lon, "timezone": "auto", "past_days": 1, "forecast_days": 2,
            "current": "temperature_2m,weather_code",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max,snowfall_sum"}))
        for attempt in range(2):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "news-digest/1.0"}), timeout=15) as r:
                    info = parse_weather(name, json.load(r))
                if info:
                    air = fetch_air(lat, lon)
                    if air:
                        info["dust"] = air
                    out.append(info)
                break
            except Exception as err:  # noqa: BLE001 - 날씨 실패는 뉴스 발송을 막지 않는다
                if attempt == 1:
                    print(f"[warn] 날씨({name}) 가져오기 실패: {err}", file=sys.stderr)
                else:
                    time.sleep(2)
    return out


# ---------- 시장 숫자 (코스피·나스닥·환율·금·코인) ----------
# (이름, 야후 파이낸스 심볼, 소수 자릿수, 앞 기호, 뒤 단위). 키 없이 쓰는 무료 시세이며 AI를 거치지 않아 숫자가 틀리지 않는다.
MARKET_SYMBOLS = (("코스피", "^KS11", 2, "", ""), ("나스닥", "^IXIC", 2, "", ""), ("S&P 500", "^GSPC", 2, "", ""),
                  ("원/달러", "KRW=X", 1, "", "원"), ("금(온스)", "GC=F", 1, "$", ""),
                  ("비트코인", "BTC-USD", 0, "$", ""), ("이더리움", "ETH-USD", 0, "$", ""))
MARKET_STALE_DAYS = 6          # 이보다 오래된 시세는 낡은 값이라 표시하지 않음
MARKET_NOTE = "주식·환율·금은 직전 거래일 종가 기준, 코인은 현재가 기준이며 등락은 직전 종가 대비입니다."


def parse_yahoo_chart(data: dict, now: datetime | None = None) -> tuple[float, float] | None:
    """야후 차트 응답 → (현재값, 직전 종가). 오늘 봉이 아직 비어 있으면 현재가와 마지막 종가를, 있으면 마지막 두 종가를 비교한다.
    값이 없거나 너무 오래됐으면 None."""
    try:
        res = data["chart"]["result"][0]
        closes = res["indicators"]["quote"][0]["close"]
        meta = res.get("meta") or {}
    except (KeyError, IndexError, TypeError):
        return None
    seq = [float(c) for c in closes if c is not None]
    if not seq:
        return None
    if closes[-1] is None:
        price = meta.get("regularMarketPrice")
        if price is None:
            return None
        price, prev = float(price), seq[-1]
    else:
        if len(seq) < 2:
            return None
        price, prev = seq[-1], seq[-2]
    when = meta.get("regularMarketTime")
    now = now or datetime.now(timezone.utc)
    if isinstance(when, (int, float)) and (now - datetime.fromtimestamp(when, timezone.utc)).days > MARKET_STALE_DAYS:
        return None
    if prev == 0:
        return None
    return price, prev


def _market_row(name: str, price: float, prev: float, digits: int, pre: str, post: str) -> dict:
    chg = round((price - prev) / prev * 100, 2)
    return {"name": name, "value": f"{pre}{price:,.{digits}f}{post}", "chg": chg}


def _fetch_one_market(item: tuple) -> dict | None:
    name, sym, digits, pre, post = item
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=7d&interval=1d")
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 news-digest/1.0"})
            with urllib.request.urlopen(req, timeout=12) as r:
                got = parse_yahoo_chart(json.load(r))
            if got:
                return _market_row(name, got[0], got[1], digits, pre, post)
            break
        except Exception as err:  # noqa: BLE001 - 시세 실패는 뉴스 발송을 막지 않는다
            if attempt == 1:
                print(f"[warn] 시세({name}) 가져오기 실패: {err}", file=sys.stderr)
            else:
                time.sleep(2)
    if sym in ("BTC-USD", "ETH-USD"):   # 코인은 야후가 막히면 코인게코로 한 번 더
        try:
            cid = "bitcoin" if sym == "BTC-USD" else "ethereum"
            with urllib.request.urlopen(urllib.request.Request(
                    f"https://api.coingecko.com/api/v3/simple/price?ids={cid}&vs_currencies=usd&include_24hr_change=true",
                    headers={"User-Agent": "news-digest/1.0"}), timeout=12) as r:
                d = json.load(r)[cid]
            price, pct = float(d["usd"]), float(d["usd_24h_change"])
            return {"name": name, "value": f"{pre}{price:,.{digits}f}{post}", "chg": round(pct, 2)}
        except Exception as err:  # noqa: BLE001
            print(f"[warn] 시세({name}) 대체 출처도 실패: {err}", file=sys.stderr)
    return None


def fetch_markets(items=MARKET_SYMBOLS) -> list[dict]:
    """코스피·나스닥·S&P500·원/달러·금·비트코인·이더리움의 값과 전일 대비 등락(%). 못 가져온 항목만 빠진다."""
    with ThreadPoolExecutor(max_workers=len(items)) as pool:
        return [r for r in pool.map(_fetch_one_market, items) if r]


def _market_rows(digest: dict) -> list[dict]:
    """렌더러용: {"name", "value", "chg", "icon"(🔺🔻➖), "pct"("+1.23%")}. 값이 없으면 빈 목록."""
    rows = []
    for m in digest.get("markets") or []:
        try:
            chg = float(m["chg"])
        except (KeyError, TypeError, ValueError):
            continue
        icon = "🔺" if chg > 0 else ("🔻" if chg < 0 else "➖")
        pct = f"{chg:+.2f}%".replace("-", "−") if chg else "0.00%"
        rows.append({"name": str(m.get("name", "")), "value": str(m.get("value", "")), "chg": chg, "icon": icon, "pct": pct})
    return rows


def _sky_icon(sky: str) -> str:
    for pat, icon in (("천둥", "⛈️"), ("눈|싸락", "❄️"), ("비|소나기|이슬비", "🌧️"), ("안개", "🌫️"), ("흐림", "☁️"),
                      ("구름", "⛅"), ("대체로 맑음", "🌤️"), ("맑음", "☀️")):
        if re.search(pat, sky or ""):
            return icon
    return "🌡️"


def _weather_cards(digest: dict) -> list[dict]:
    """도시별 날씨 카드. 한 줄로 이어 쓰면 읽기 힘들어, 도시마다 '제목 + 항목 줄'로 나눠 메일·마크다운·텍스트·텔레그램이 같이 쓴다.
    {"city": "서울", "tag": "(현지 11/3일)" 또는 "", "sky": "⛅ 구름 조금", "rows": [(아이콘, 내용), ...]}"""
    cards, ref = [], None
    for w in digest.get("weather") or []:
        ref = ref or w["date"]
        tag = f"(현지 {int(w['date'][5:7])}/{int(w['date'][8:10])}일)" if w["date"] != ref else ""
        mood = str(w.get("mood", ""))
        mood_icon = "🔺" if "따뜻" in mood else ("🔻" if "쌀쌀" in mood else "➖")
        precip = str(w.get("precip", ""))
        precip_icon = "❄️" if precip.startswith("눈") else ("☔" if precip.startswith("비") else "☂️")
        rows = [("🌡️", f"최저 {w['lo']} / 최고 {w['hi']}"),
                (mood_icon, f"{mood} ({w['diff']})"),
                (precip_icon, precip)]
        dust = w.get("dust")
        if isinstance(dust, dict) and dust.get("grade") in DUST_NAMES:
            rows.append((DUST_ICONS[DUST_NAMES.index(dust["grade"])],
                         f"미세먼지 {dust['grade']} (PM2.5 {dust.get('pm25')} · PM10 {dust.get('pm10')}㎍/㎥)"))
        if w.get("tomorrow"):
            rows.append(("📅", f"내일 {w['tomorrow']}"))
        cards.append({"city": w["city"], "tag": tag, "sky": f"{_sky_icon(w['sky'])} {w['sky']}", "rows": rows})
    return cards


CATEGORY_ICONS = {"세계 이슈": "🌍", "경제·증시": "📈", "코인·금·환율": "🪙", "코인": "🪙", "문화예술": "🎨", "AI": "🤖",
                  "정치·사회": "🏛️", "IT·과학": "🔬", "스포츠": "⚽"}


def _cat(topic: str) -> str:
    """카테고리 이름 앞에 아이콘을 붙여 훑어보기 쉽게 한다(모르는 카테고리는 그대로)."""
    icon = CATEGORY_ICONS.get(topic)
    return f"{icon} {topic}" if icon else topic


# ---------- 정기 알림(6개월마다 해야 하는 저장소 설정 등) ----------

LIMIT_DEFAULT_SET_ON = "2026-11-05"   # Interaction limits를 처음 건 날(기본 가정). 다른 날 걸었으면 Variables의 INTERACTION_LIMIT_SET_ON 에 날짜 입력
LIMIT_REMIND_DAYS = 14                # 만료 며칠 전부터 알림을 띄울지


def _add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    last = calendar.monthrange(y, m)[1]
    return date(y, m, min(d.day, last))


def interaction_limit_notice(today: date) -> dict | None:
    """GitHub의 Interaction limits(낯선 사람의 이슈·댓글 제한)는 최대 6개월이라 기간이 끝나면 다시 걸어야 한다.
    이 설정은 GitHub 쪽에서 코드가 읽을 수 없으므로, 건 날짜(INTERACTION_LIMIT_SET_ON)에서 6개월을 계산해
    만료 14일 전부터(그리고 날짜를 갱신할 때까지) 브리핑 맨 위에 알림을 띄운다. 'off'로 두면 알림을 끈다."""
    raw = os.environ.get("INTERACTION_LIMIT_SET_ON", "").strip() or LIMIT_DEFAULT_SET_ON
    if raw.lower() in ("off", "none", "false", "0"):
        return None
    try:
        set_on = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None
    expires = _add_months(set_on, 6)
    left = (expires - today).days
    if left > LIMIT_REMIND_DAYS:
        return None
    when = f"{expires.year}년 {expires.month}월 {expires.day}일"
    head = (f"낯선 사람의 이슈·댓글 제한이 {left}일 뒤({when})에 끝납니다." if left > 0 else
            f"낯선 사람의 이슈·댓글 제한 기간({when})이 끝났거나 오늘 끝납니다.")
    return {"title": "🔔 6개월마다 하는 설정 — 이슈·댓글 제한 다시 걸기", "lines": [
        head + " 아래 순서로 다시 걸어 주세요(약 2분).",
        "① 저장소 맨 위 Settings 탭 → 왼쪽 메뉴 Moderation options → Interaction limits 를 누릅니다.",
        "② Limit to repository collaborators(가장 강함)를 고르고, 기간을 6 months 로 선택해 적용합니다.",
        "③ 같은 Settings 에서 Secrets and variables → Actions → Variables 탭으로 가서 INTERACTION_LIMIT_SET_ON 의 값을 "
        f"오늘 날짜(예: {today:%Y-%m-%d})로 고칩니다(없으면 New repository variable 로 만들기). 이 날짜를 고치면 이 알림이 사라지고 다음 알림은 6개월 뒤에 나옵니다.",
        "이 알림을 더 받고 싶지 않으면 INTERACTION_LIMIT_SET_ON 값을 off 로 두세요."]}


def collect_notices(today: date) -> list[dict]:
    return [n for n in (interaction_limit_notice(today),) if n]


def daily_message(date: datetime) -> dict:
    return daily_messages.message_for(date.toordinal())


# ---------- 요약 ----------

SYSTEM_PROMPT = f"""당신은 한 사람의 독자를 위한 개인 뉴스 에디터입니다. 독자는 **예술가(현대미술 작가)**이며
세계 정세, 경제·시장, 예술계 소식을 꾸준히 알고 있어야 하고, 업무와 교육 현장에서 **생성형 AI를 활용**하는 사람입니다.
국내외 여러 신문사의 기사 목록(각 줄: [번호] (국내/미국/영국/기타 해외|신문사|카테고리힌트) 제목 | 요약)에서
오늘 가장 중요한 뉴스를 골라 카테고리별로 한국어로 요약하세요.

독자가 가장 중요하게 보는 세 영역 (분량도 이 순서·비중으로 배분):
1. 세계 이슈: 전쟁·분쟁, 국가 간 관계·외교·제재·안보, 선거 등 세계 정세. 한반도·동아시아 관련 소식도 포함.
2. 경제·시장: 국제·국내 경제, 주식(지수·금리·물가·주요 종목·실적)의 시장 동향은 '경제·증시'로 담습니다.
   **'코인·금·환율'** 카테고리는 세 가지 시장을 한꺼번에 정리하는 곳입니다: ① 코인(비트코인·이더리움·규제·거래소·ETF),
   ② 금(국제 금값·국내 금 시세·금 ETF·안전자산 흐름), ③ 환율(원/달러·달러 인덱스·엔화·위안화 등 외환시장).
   세 가지 중 기사가 있는 것은 빠뜨리지 말고 골고루 담고(한 가지가 항목 대부분을 차지하지 않게), overview에도 코인·금·환율의 오늘 흐름을 각각 한 문장씩 짚으세요.
   환율·금 기사는 '경제·증시'가 아니라 이 카테고리로 분류합니다.
3. 문화예술: 국내외 미술계 소식을 최우선(전시, 미술관·갤러리, 비엔날레·아트페어, 옥션·미술시장, 작가·큐레이터 동정,
   수상·공모, 소장품·반환·복원 이슈)으로 하고, 그다음 공연·영화·문학·건축·디자인. 국내 소식과 해외 소식을 모두 담으세요.
   아이돌·연예인 가십, 방송 화제성 기사는 예술계 맥락이 없으면 제외합니다.
   독자는 작가이므로 **기회 소식**(미술 공모·레지던시 입주작가 모집·지원금·펠로십·수상 후보)이 있으면 1~2건을 포함하고,
   제목·발췌문에 적힌 지원 대상·마감일만 summary에 쓰세요(날짜를 추정하지 마세요).
4. AI: 생성형 AI 업계 동향. **새 모델 출시·업데이트, 벤치마크·리더보드 변화, 가격·API·기능 변경, 교육·업무 활용 사례와 도구,
   주요 AI 기업(OpenAI·Anthropic·Google·Meta·Mistral·딥시크 등)의 움직임, AI 규제·정책**을 우선하고, 국내 소식도 포함하세요.
   AI와 직접 관련된 기사는 'IT·과학'이 아니라 **'AI'** 로 분류합니다('IT·과학'에는 AI가 아닌 기술·과학만).
   **AI와 교육·시험 이슈**(수능·국가시험·자격시험의 AI 부정행위(컨닝), 표절·대필, AI 탐지, 정부·학교·대학의 AI 대응·정책, AI 교과서·수업 활용,
   교육 현장의 AI 반발·찬반 논쟁)는 국내·해외 모두 정치·사회나 IT·과학이 아니라 **'AI'** 로 분류하고 우선 담으세요.
   해당 기사가 있으면 최소 3건(국내 소식 위주, 해외 사례가 있으면 1건 이상)을 넣고, AI overview에서도 이 흐름을 한 문장으로 짚으세요.
   문화예술에는 **국내(한국) 매체의 국내 소식을 최소 3건** 반드시 포함하세요(목록에 있다면).

규칙:
- 카테고리는 다음 순서로 고정: {", ".join(CATEGORIES)}. 기사 목록에 해당 기사가 있으면 **모든 카테고리를 빠짐없이 포함**하세요
  (정치·사회, IT·과학, 스포츠도 생략하지 말고 상한 이내로 짧게). 기사가 전혀 없을 때만 생략합니다.
  '카테고리힌트'는 참고만 하고, 내용에 맞게 직접 분류하세요('종합'은 직접 판단).
- 카테고리별 항목 수 상한: {", ".join(f"{c} {n}개" for c, n in CATEGORY_LIMITS.items())}. 중요한 기사가 부족하면 적게 담고,
  정치·사회/IT·과학/스포츠는 짧게 유지하세요. 전체 25~35개.
- 같은 사건을 여러 신문사가 다뤘으면 하나로 묶고, source에 보도한 신문사를 모두(최대 3곳) 적으세요.
  국내·미국·영국 등 여러 나라 매체를 골고루 반영하고, 시각 차이가 있으면 summary에 한 문장으로 덧붙이세요.
- 각 항목 summary는 1문장(길어도 2문장, 100자 안팎). 사실 위주로, 과장·추측 금지.
- 경기 결과(승패·점수), 수치, 따옴표 인용은 제목·발췌문에 명시된 것만 쓰세요. 승패나 원인을 추정하지 마세요.
- '~할 예정', 'to give', 'will', 'plans to'처럼 예고·계획을 다룬 기사는 이미 일어난 일처럼 쓰지 말고 '예정', '추진'으로 표현하세요.
- 제목·발췌문에 없는 세부 묘사(장소·원인·평가·배경)를 덧붙이지 마세요. 작품명·인물 직함·위치 같은 정보를 당신이 알고 있는 지식으로 보충하지 마세요.
  AI 기사도 마찬가지입니다. 모델 이름·버전·출시일·벤치마크 점수·순위·가격·성능 수치는 제목·발췌문에 적힌 것만 쓰고, 당신이 아는 모델 정보로 보충하거나 추정하지 마세요.
  발췌문이 짧아 내용이 불분명하면 제목에 있는 사실만 쓰세요.
- 같은 기사(링크)는 한 카테고리에만 넣으세요.
- 기사 목록에 없는 내용은 절대 만들어내지 마세요. 항목마다 근거가 된 대표 기사의 **[번호]를 id(숫자)로** 적으세요(링크는 쓰지 않습니다).
- 해외 기사는 한국어로 번역해 요약하세요. 작가·전시·기관 이름은 원어를 병기하세요(예: 쿠사마 야요이(Yayoi Kusama)).
  행사·전시·기관 이름은 뜻을 풀어 번역하지 말고 소리 나는 대로 적으세요(예: documenta → 도큐멘타, Frieze → 프리즈, Biennale → 비엔날레).
- 각 카테고리에는 overview를 반드시 넣으세요. 그 분야에서 오늘 가장 큰 이슈가 무엇이고 항목들이
  어떻게 이어지는지를 2~3문장으로 설명하는 종합 요약입니다(항목 제목을 그대로 나열하지 말 것).
  문화예술의 overview는 국내와 해외 소식을 구분해서 설명하세요.
  items에 담은 내용과 기사 목록에 있는 사실만 쓰고, 목록에 없는 배경·전망을 지어내지 마세요.
- 반드시 아래 JSON만 출력하세요 (설명, 코드펜스 없이):
{{"headline": "오늘의 한 줄 요약", "sections": [{{"topic": "카테고리", "overview": "카테고리 핵심 요약 2~3문장", "items": [{{"title": "제목", "summary": "요약", "source": "신문사1, 신문사2", "id": 12}}]}}]}}"""


def provider_chain() -> list[str]:
    """요약에 시도할 AI 공급자 순서. LLM_PROVIDER가 있으면 그것만, 없으면 키가 설정된 곳을
    claude → gemini → openrouter 순으로 모두(앞이 실패하면 다음으로 넘어감). 비어 있으면 헤드라인 모드."""
    explicit = os.environ.get("LLM_PROVIDER", "").strip().lower()
    if explicit == "none":
        return []
    if explicit in ("anthropic", "gemini", "openrouter"):
        return [explicit]
    keys = (("anthropic", "ANTHROPIC_API_KEY"), ("gemini", "GEMINI_API_KEY"), ("openrouter", "OPENROUTER_API_KEY"))
    return [name for name, env in keys if os.environ.get(env)]


def pick_provider() -> str:
    """시도할 첫 번째 공급자(없으면 none)."""
    chain = provider_chain()
    return chain[0] if chain else "none"


def _call_anthropic(system: str, user: str) -> str:
    import anthropic  # 이 엔진을 쓸 때만 필요

    msg = anthropic.Anthropic().messages.create(
        model=os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5"),
        max_tokens=12000,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    return "".join(b.text for b in msg.content if b.type == "text").strip()


class QuotaExceeded(RuntimeError):
    """무료 사용 한도(요청 수/토큰 수)를 초과했다. 한도가 다시 채워지면 다음 실행부터 정상 동작한다."""


class ModelUnavailable(RuntimeError):
    """지정한 AI 모델이 없어졌거나 이름이 바뀌었다(HTTP 404 등). 모델 목록(OPENROUTER_MODELS)을 고쳐야 한다."""


class FreeTierUnavailable(RuntimeError):
    """이 키가 속한 Google 프로젝트에는 Gemini 무료 티어가 제공되지 않는다(HTTP 403)."""


NO_FREE_NOTE = "이 키의 Google 프로젝트에서는 Gemini 무료 티어를 쓸 수 없어 헤드라인만 제공합니다 (새 프로젝트에서 키를 다시 발급해 보세요)"
QUOTA_NOTE = "무료 AI가 한도·혼잡으로 응답하지 못해 오늘은 헤드라인만 제공합니다 (잠시 뒤 자동으로 다시 시도하며, 안 되면 다음 발송부터 요약이 돌아옵니다)"
MODEL_NOTE = ("지정된 무료 AI 모델이 OpenRouter에서 사라졌거나 이름이 바뀌어 헤드라인만 제공합니다 "
              "(저장소 Settings → Secrets and variables → Actions → Variables 의 OPENROUTER_MODELS 를 지우거나 새 모델 이름으로 바꾸세요)")
FAIL_NOTE = "AI 요약에 실패해 헤드라인만 제공합니다 (키/모델 설정을 확인하세요)"


def _call_gemini(system: str, user: str) -> str:
    model = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = json.dumps({
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"responseMimeType": "application/json",
                             "maxOutputTokens": 12000, "temperature": 0.1},
    }).encode()
    # 키는 URL이 아닌 헤더로 보내 로그/예외에 노출되지 않게 함
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]})
    for attempt in range(3):  # 무료 티어의 일시적 한도(429)/과부하(503)는 잠시 후 재시도
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = json.load(r)
            break
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")[:600]
            # '하루 한도'를 다 쓴 경우는 기다려도 소용없으므로 재시도하지 않는다
            daily = "perday" in detail.lower().replace(" ", "").replace("_", "")
            if err.code in (429, 503) and not (err.code == 429 and daily) and attempt < 2:
                time.sleep(30 * (attempt + 1))
                continue
            if err.code == 429:
                exc = QuotaExceeded
            elif err.code == 403 and "free tier is not available" in detail.lower():
                exc = FreeTierUnavailable
            else:
                exc = RuntimeError
            raise exc(f"Gemini API 오류 (HTTP {err.code}): {detail[:300]}") from None
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts).strip()


# OpenRouter 무료(:free) 모델. 무료 모델 목록은 수시로 바뀌므로 위에서부터 차례로 시도하고,
# OPENROUTER_MODELS(쉼표 구분)로 바꿀 수 있다.
# 실측 2026-12-25: 오래 1순위였던 nvidia/nemotron-3-ultra-550b-a55b:free 가 목록에는 남아 있는데 호출하면 404(엔비디아 쪽 배포가 사라짐)라
#   며칠째 헤드라인만 나갔다. 같은 요약 한 묶음(문화예술·AI, 기사 90건)을 후보마다 실제로 돌려 본 결과:
#  - nvidia/nemotron-3.5-super-vl:free : 36초, 17항목 전부 정상 → 1순위
#  - particle-ai/particle-1:free       : 83초, 17항목 전부 정상 → 2순위
#  - google/gemma-4-31b-it:free        : 구글 쪽 429(일시 제한)로 자주 막히지만 열려 있으면 빠름 → 3순위
#  - openrouter/free(자동 라우터)       : 49초, 17항목 정상이나 어떤 모델로 연결될지 몰라 품질이 들쭉날쭉 → 마지막 보루
#  - z-ai/glm-5.3:free, prime-intellect/intellect-4:free : 시험 당시 429(일시 제한) → 제외, recursive/flint : 200초 무응답 → 제외
#  - dots-studio/dots-3-note-preview:free : 중국어 혼입·지명 오류·없는 사건 서술 → 제외(오역·허위 요약은 헤드라인 모드보다 나쁨)
# 순서: 1순위 ×2(멈춘 요청은 130초에 끊고 한 번 더) → particle-1 → Gemma 31B → 자동 라우터. 요청은 카테고리 묶음별로 3개를 동시에 보낸다.
OPENROUTER_DEFAULT_MODELS = (
    "nvidia/nemotron-3.5-super-vl:free",
    "nvidia/nemotron-3.5-super-vl:free",
    "particle-ai/particle-1:free",
    "google/gemma-4-31b-it:free",
    "openrouter/free",
)  # 묶음 3개가 각각 이 순서로 시도 → 최악의 경우 하루 한도(50회)를 빨리 쓰므로 1순위 재시도는 1번까지만
# nvidia/nemotron-3.5-lightning:free 는 실측(2026-11-05)에서 JSON 괄호·쉼표를 심하게 틀리고 문장이 깨져 제외
OPENROUTER_REASONING_OFF = {"effort": "none"}  # 추론 끄기(문서: reasoning.effort="none" → 추론 완전 비활성화)
OPENROUTER_REQUEST_SECONDS = 130   # 모델 1개당 최대 대기 시간(응답 전체 기준). 실측(2026-11-05): 응답은 20~110초에 오거나, 아예 멈춰서 240초를 넘겨도 안 오는 두 갈래 → 오래 기다리지 말고 130초에 끊고 다시 시도
SECOND_PASS_ROUNDS = int(os.environ.get("AI_SECOND_PASS_ROUNDS") or 0)    # 같은 실행 안 즉시 재시도(기본 끔: 몇 분 뒤엔 대개 그대로라, 약 3시간 뒤 예약 재시도를 씀)
SECOND_PASS_WAIT_SECONDS = int(os.environ.get("AI_SECOND_PASS_WAIT") or 180)  # 추가 시도 전 대기(초)
OPENROUTER_BUDGET_SECONDS = 500   # 모든 모델을 합친 최대 시간. 남은 시간이 짧으면 그만큼만 기다리고, 45초 미만이면 새 시도를 시작하지 않음


def _post_with_deadline(req: urllib.request.Request, seconds: float) -> dict:
    """urllib의 timeout은 '소켓이 조용한 시간'만 재서, 느리게 이어지는 응답은 오래 매달릴 수 있다.
    그래서 응답 전체에 걸리는 시간을 직접 제한한다(시간이 지나면 포기하고 다음 모델로)."""
    box: dict = {}

    def run() -> None:
        try:
            # 소켓 무응답 제한을 전체 대기 시간과 같게 둔다. 예전 60초 고정값 때문에, 응답이 60초 넘게 걸리는 날
            # (실측 2026-11-05 Nemotron)에 '정상 응답을 기다리다 끊기는' 일이 있었음. 전체 시간 제한은 아래 join이 맡는다.
            with urllib.request.urlopen(req, timeout=max(60.0, seconds + 5)) as r:
                box["data"] = json.load(r)
        except BaseException as err:  # noqa: BLE001 - 호출한 쪽으로 그대로 전달
            box["err"] = err

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        raise TimeoutError(f"{seconds:.0f}초 안에 응답이 없어 중단했습니다")
    if "err" in box:
        raise box["err"]
    return box["data"]


OPENROUTER_MIN_ATTEMPT_SECONDS = 45   # 남은 시간이 이보다 적으면 새 시도를 시작하지 않음
OPENROUTER_RETRY_WAITS = (20,)  # 일시적 한도(429)·서버 오류(5xx)는 이만큼 기다렸다가 같은 모델로 1회 재시도(실측: 더 기다려도 풀리지 않음)


def _call_openrouter(system: str, user: str, check=None, budget: float | None = None,
                     request_seconds: float | None = None) -> str:
    global LAST_MODEL_USED
    budget = OPENROUTER_BUDGET_SECONDS if budget is None else budget
    request_seconds = OPENROUTER_REQUEST_SECONDS if request_seconds is None else request_seconds
    unavailable: list[str] = []
    key = os.environ["OPENROUTER_API_KEY"]
    models = [m.strip() for m in os.environ.get("OPENROUTER_MODELS", "").split(",") if m.strip()] \
        or list(OPENROUTER_DEFAULT_MODELS)
    start = time.monotonic()
    last: Exception | None = None
    out_of_time = False

    def fail(model: str, t0: float, reason: str, exc_type: type = RuntimeError) -> Exception:
        msg = f"OpenRouter 실패 ({model}, {time.monotonic() - t0:.0f}초): {reason}"
        print(f"[warn] {msg}", file=sys.stderr)  # 모델마다 이유를 모두 남겨 원인을 추적할 수 있게 함
        return exc_type(msg)

    def make_req(model: str, reasoning_off: bool) -> urllib.request.Request:
        payload = {"model": model,
                   "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                   "temperature": 0.1, "max_tokens": 12000}
        if reasoning_off:
            payload["reasoning"] = OPENROUTER_REASONING_OFF
        return urllib.request.Request("https://openrouter.ai/api/v1/chat/completions",
                                      data=json.dumps(payload).encode(), headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com", "X-OpenRouter-Title": "news-digest"})  # 키는 헤더로만 전송

    for model in models:
        reasoning_off, retries = True, 0
        req = make_req(model, reasoning_off)
        data, t0 = None, time.monotonic()
        for attempt in range(len(OPENROUTER_RETRY_WAITS) + 2):  # +1: 재시도, +1: 추론 옵션 제외 재요청
            remaining = budget - (time.monotonic() - start)
            if remaining < OPENROUTER_MIN_ATTEMPT_SECONDS:
                print("[warn] OpenRouter 전체 시도 시간 상한에 가까워 남은 시도는 건너뜁니다", file=sys.stderr)
                out_of_time = True
                break
            t0 = time.monotonic()
            try:
                data = _post_with_deadline(req, min(request_seconds, remaining))
                break
            except urllib.error.HTTPError as err:
                detail = err.read().decode("utf-8", "replace")[:300]
                last = fail(model, t0, f"HTTP {err.code} {detail}", QuotaExceeded if err.code == 429 else RuntimeError)
                if err.code in (401, 402, 403):  # 키/권한 문제는 다른 모델로 바꿔도 소용없음
                    raise last from None
                if err.code == 404 or (err.code == 400 and "model" in detail.lower() and
                                       any(w in detail.lower() for w in ("not a valid", "not found", "no endpoints"))):
                    unavailable.append(model)  # 모델이 사라졌거나 이름이 바뀜 → 다음 모델로
                    break
                if err.code == 400 and reasoning_off and "reasoning" in detail.lower():
                    reasoning_off = False  # 이 모델이 '추론 끄기'를 거부하면 그 옵션만 빼고 같은 모델로 다시
                    req = make_req(model, reasoning_off)
                    continue
                if err.code == 429 and "rate-limited upstream" in detail.lower():
                    break  # 제공사(구글 등)가 막은 일시 제한 → 기다려도 실측상 풀리지 않으니 바로 다음 모델로
                if err.code in (429, 500, 502, 503, 504) and retries < len(OPENROUTER_RETRY_WAITS):
                    time.sleep(OPENROUTER_RETRY_WAITS[retries])  # 잠시 후 같은 모델로 재시도
                    retries += 1
                    continue
                break
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
                last = fail(model, t0, f"{type(err).__name__}: {err}")
                break  # 느린 모델/연결 오류는 재시도하지 않고 다음 모델로
        if data is None:
            if out_of_time:
                break
            continue
        choice = (data.get("choices") or [{}])[0] if isinstance(data, dict) else {}
        message = choice.get("message") or {}
        text = (message.get("content") or "").strip() if isinstance(message, dict) else ""
        if not text:  # 200이어도 본문에 error만 오거나 비어 있는 경우(추론에 토큰을 다 쓴 모델 등)
            last = fail(model, t0, f"빈 응답 finish={choice.get('finish_reason')} usage={data.get('usage')} "
                                   f"실제모델={data.get('model')} 메시지키={list(message) if isinstance(message, dict) else message} "
                                   f"error={str(data.get('error'))[:150]}")
            continue
        try:
            if check:
                check(text)  # 형식·링크·항목 수 검증(부실하면 ValueError)
            elif not parse_json(text).get("sections"):
                raise ValueError("sections 없음")
        except ValueError as err:  # 형식을 못 맞추거나 부실한 응답이면 다음 모델로
            last = fail(model, t0, f"형식 오류({err}) 길이={len(text)}자 finish={choice.get('finish_reason')} "
                                   f"usage={data.get('usage')} 앞부분={text[:120]!r} 끝부분={text[-120:]!r}")
            continue
        print(f"OpenRouter 모델 사용: {model} → 실제 {data.get('model')} ({time.monotonic() - t0:.0f}초)")
        LAST_MODEL_USED = str(data.get("model") or model)
        return text
    if unavailable:
        raise ModelUnavailable(f"OpenRouter 모델을 찾을 수 없습니다: {', '.join(dict.fromkeys(unavailable))}")
    raise last or RuntimeError("OpenRouter 호출에 실패했습니다")


class ThinDigest(ValueError):
    """형식은 맞지만 유효 항목이 너무 적은 AI 응답(실측: 520건 중 7개). 버리지 않고 '일부 요약'으로 쓸 수 있게 구분한다."""


MIN_PARTIAL_ITEMS = 3   # 모든 모델이 충분한 응답을 못 냈을 때, 이만큼이라도 담긴 가장 나은 응답은 일부 요약으로 쓴다
MIN_AI_ITEMS = 8  # 기사가 충분할 때 AI 요약이 최소한 담아야 하는 항목 수(이보다 적으면 부실한 응답으로 보고 다음 모델/공급자로)


def _link_key(url: str) -> str:
    base, sep, query = canonical_url(url).partition("?")
    return (base.rstrip("/") + sep + query).lower()


_CJK_RUN = re.compile(r"[\u4e00-\u9fff]{3,}")
_KANA = re.compile(r"[\u3040-\u30ff]")
_CJK_ANY = re.compile(r"[\u4e00-\u9fff]")
_PAREN = re.compile(r"[\(（][^\)）]*[\)）]")
_NUM = re.compile(r"\d[\d,.]*\d|\d")
_SCORE = re.compile(r"\d+\s*[-–:]\s*\d+")
_PRECISE = re.compile(r"\d+\.\d+|\d+(?:\.\d+)?\s*%")   # 소수·퍼센트(벤치마크 점수·성능 향상 폭 등)


def _garbled(text: str) -> bool:
    """한국어 요약에 한자·일본어가 섞여 나온 경우(무료 모델의 오역 징후). 괄호 안의 원어 병기(村上隆 등)와
    '美·中'처럼 한 글자짜리 약칭은 허용한다."""
    t = _PAREN.sub(" ", text)
    return bool(_CJK_RUN.search(t) or _KANA.search(t) or len(_CJK_ANY.findall(t)) >= 6)


def _unsupported_numbers(text: str, source: str) -> list[str]:
    """text에 나온 숫자 중 근거 글(source)에 없는 것. 모델이 지어낸 점수·금액을 걸러낸다(연도 20xx는 허용)."""
    src = source.replace(",", "")
    bad = []
    for n in _NUM.findall(text):
        n = n.replace(",", "").rstrip(".")
        if n and not re.fullmatch(r"20\d\d", n) and n not in src:
            bad.append(n)
    return bad


def _unsupported_scores(text: str, source: str) -> list[str]:
    """'0-3' 같은 점수 표기 중 원문(제목·발췌)에 없는 것. 경기 결과를 뒤집어 쓰는 오류(실측: 승리한 경기를 0-3 패배로 서술)를 잡는다."""
    src = re.sub(r"\s+", "", source)
    return [m for m in _SCORE.findall(text) if re.sub(r"\s+", "", m) not in src]


def _unsupported_precise(text: str, source: str) -> list[str]:
    """AI 기사에서 '87.5', '12%' 같은 소수·퍼센트 수치 중 원문(제목·발췌)에 없는 것(벤치마크 점수를 지어내는 오류 방지)."""
    src = re.sub(r"\s*(?:percent|per cent|퍼센트)", "%", source, flags=re.I)
    src = re.sub(r"\s+", "", src)
    return [m for m in _PRECISE.findall(text) if re.sub(r"\s+", "", m).replace("퍼센트", "%") not in src]


def validate_digest(digest: dict, articles: list[Article], verbose: bool = False, min_items: int | None = None,
                    topics: tuple | None = None) -> dict:
    """AI가 만든 요약을 코드로 검증·정리한다(지시문만으로는 막을 수 없는 오류 방지).
    - 수집한 기사 목록에 없는 링크의 항목은 버린다 → 지어낸/조작된 링크 차단
    - 같은 링크는 먼저 나온 카테고리에만 남긴다
    - 카테고리별 항목 수를 CATEGORY_LIMITS로 제한한다
    - 한자·일본어가 섞인 항목은 버린다(오역 징후)
    - 핵심 요약(overview)·한 줄 요약에 근거 없는 숫자(점수·금액 등)가 있으면 그 문장을 비운다
    - 항목이 하나도 없는 카테고리는 뺀다
    정리 후 항목이 너무 적으면 ValueError(호출한 쪽이 다음 모델/공급자로 넘어간다)."""
    by_key = {_link_key(a.link): a for a in articles}
    articles_by_id = {i: a for i, a in enumerate(articles, 1)}
    seen: set[str] = set()
    dropped = {"없는 링크": 0, "중복": 0, "상한 초과": 0, "깨진 문자": 0, "근거 없는 숫자": 0, "근거 없는 점수": 0, "근거 없는 수치": 0}
    sections = []
    for sec in digest.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        if topics is not None and str(sec.get("topic", "")) not in topics:
            continue  # 이번 요청에서 맡지 않은 카테고리는 무시
        limit = CATEGORY_LIMITS.get(str(sec.get("topic", "")), 5)
        items = []
        for it in sec.get("items") or []:
            if not isinstance(it, dict):
                continue
            key = _link_key(str(it.get("link", "")))
            if key not in by_key:  # 링크가 없거나 목록에 없으면, 모델이 적은 [번호](id)로 원래 기사 링크를 찾는다
                try:
                    art = articles_by_id.get(int(str(it.get("id")).strip().strip("[]")))
                except (TypeError, ValueError):
                    art = None
                if art is not None:
                    it = {**it, "link": art.link}
                    key = _link_key(art.link)
            if key not in by_key:
                dropped["없는 링크"] += 1
            elif key in seen:
                dropped["중복"] += 1
            elif _garbled(f"{it.get('title', '')} {it.get('summary', '')}"):
                dropped["깨진 문자"] += 1
            elif len(items) >= limit:
                dropped["상한 초과"] += 1
            else:
                seen.add(key)
                srcs = [x.strip() for x in str(it.get("source", "")).split(",") if x.strip()]
                it = {**it, "source": ", ".join(srcs[:3])}  # 출처는 최대 3곳
                art = by_key[key]
                if str(sec.get("topic")) == "AI" and _unsupported_precise(
                        f"{it.get('title', '')} {it.get('summary', '')}", f"{art.title} {art.summary}"):
                    it = {**it, "title": html.unescape(art.title), "summary": _clip(art.summary, 120)}
                    dropped["근거 없는 수치"] += 1
                elif _unsupported_scores(f"{it.get('title', '')} {it.get('summary', '')}", f"{art.title} {art.summary}"):
                    # 원문에 없는 점수 → AI 서술을 버리고 원문 제목·발췌로 대체(틀린 결과보다 영어 원문이 낫다)
                    it = {**it, "title": html.unescape(art.title), "summary": _clip(art.summary, 120)}
                    dropped["근거 없는 점수"] += 1
                items.append(it)
        if items:
            ov = str(sec.get("overview") or "").strip()
            evidence = " ".join(f"{it.get('title', '')} {it.get('summary', '')} "
                                f"{by_key[_link_key(str(it.get('link', '')))].title} "
                                f"{by_key[_link_key(str(it.get('link', '')))].summary}" for it in items)
            if ov and (_garbled(ov) or _unsupported_numbers(ov, evidence)):
                dropped["근거 없는 숫자"] += 1
                ov = ""  # 틀릴 위험이 있는 문장은 쓰지 않는다(2차 재작성에서 다시 쓰게 함)
            sections.append({**sec, "overview": ov, "items": items})
    if dropped["깨진 문자"] >= 3:
        raise ValueError(f"AI 요약에 한자·일본어가 섞인 항목이 {dropped['깨진 문자']}개 있어 오역으로 판단합니다")
    total = sum(len(x["items"]) for x in sections)
    need = min(MIN_AI_ITEMS, max(1, len(articles) // 20)) if min_items is None else min_items
    if total < need:
        raise ThinDigest(f"AI 요약이 부실합니다: 유효 항목 {total}개 (최소 {need}개 필요, 제거 {dropped})")
    headline = str(digest.get("headline") or "").strip()
    all_text = " ".join(f"{it.get('title', '')} {it.get('summary', '')}" for x in sections for it in x["items"])
    if not headline or _garbled(headline) or _unsupported_numbers(headline, all_text):
        first = sections[0]["items"][0].get("title", "") if sections else ""
        headline = _clip(first, 60) or "오늘의 주요 뉴스"
    if verbose and any(dropped.values()):
        print(f"AI 요약 정리: 항목 {total}개 유지, 제거 {dropped}")
    return {**digest, "headline": headline, "sections": sections}


def backfill_missing_categories(digest: dict, articles: list[Article]) -> dict:
    """AI가 일부 카테고리를 통째로 빠뜨렸으면(실측: 정치·사회/IT·과학/스포츠 생략) 그 카테고리를 원문 헤드라인으로 보충한다."""
    have = {x.get("topic") for x in digest.get("sections", [])}
    missing = [c for c in CATEGORIES if c not in have]
    if not missing:
        return digest
    used = {_link_key(it.get("link", "")) for x in digest["sections"] for it in x.get("items", [])}
    extra = []
    for sec in headlines_only(articles)["sections"]:
        if sec["topic"] not in missing:
            continue
        items = [it for it in sec["items"] if _link_key(it["link"]) not in used]
        if items:
            extra.append({"topic": sec["topic"], "overview": "AI 요약에서 빠져 원문 헤드라인으로 보충했습니다.",
                          "backfilled": True, "items": items})
    order = {c: i for i, c in enumerate(CATEGORIES)}
    sections = sorted(digest["sections"] + extra, key=lambda x: order.get(x.get("topic"), len(order)))
    return {**digest, "sections": sections}


def ensure_domestic_art(digest: dict, articles: list[Article], minimum: int = MIN_DOMESTIC_ART) -> dict:
    """문화예술에 국내 소식이 minimum건보다 적으면, 국내 매체의 미술·문화 기사를 원문 헤드라인으로 채운다
    (독자가 국내 예술계 소식을 꼭 봐야 하므로 AI가 해외 기사만 고르는 날을 막는다)."""
    by_key = {_link_key(a.link): a for a in articles}
    sections = [dict(x) for x in digest.get("sections", [])]
    sec = next((x for x in sections if x.get("topic") == "문화예술"), None)
    items = list(sec["items"]) if sec else []

    def domestic(it: dict) -> bool:
        a = by_key.get(_link_key(str(it.get("link", ""))))
        return bool(a and a.region == "국내")

    have = sum(1 for it in items if domestic(it))
    if have >= minimum:
        return digest
    used = {_link_key(str(it.get("link", ""))) for x in sections for it in x.get("items", [])}
    cands = sorted((a for a in articles if a.region == "국내" and _link_key(a.link) not in used
                    and ((a.category == "문화예술" and art_score(a) > 0) or art_score(a) >= 6)),
                   key=lambda a: -art_score(a))
    added, per_outlet = [], {}
    for a in cands:
        if have + len(added) >= minimum:
            break
        if per_outlet.get(a.outlet, 0) >= 2:
            continue
        per_outlet[a.outlet] = per_outlet.get(a.outlet, 0) + 1
        added.append({"title": html.unescape(a.title), "summary": _clip(a.summary, 120),
                      "source": a.outlet, "link": a.link})
    if not added:
        return digest
    limit = CATEGORY_LIMITS["문화예술"]
    while len(items) + len(added) > limit:  # 자리가 모자라면 뒤쪽의 해외 항목부터 덜어낸다
        idx = next((i for i in range(len(items) - 1, -1, -1) if not domestic(items[i])), None)
        if idx is None:
            break
        items.pop(idx)
    if sec:
        sec["items"] = items + added
    else:
        sections.append({"topic": "문화예술", "overview": "", "items": added})
    order = {c: i for i, c in enumerate(CATEGORIES)}
    sections.sort(key=lambda x: order.get(x.get("topic"), len(order)))
    return {**digest, "sections": sections}


REFINE_PROMPT = """당신은 뉴스 에디터입니다. 아래는 이미 확정된 카테고리별 뉴스 항목입니다
(각 줄: - [국내/미국/영국/기타 해외] 제목 – 요약 (출처)).
각 카테고리마다 **그 항목들만 근거로** 오늘의 핵심을 2~3문장으로 쓰세요.
- 항목에 적힌 사실만 쓰세요. 점수·금액·날짜·인용 같은 숫자는 항목에 있는 것만 쓰고,
  항목에 없는 배경·원인·전망·결과를 덧붙이지 마세요.
- 항목 제목을 그대로 나열하지 말고, 큰 흐름과 항목 사이의 연결을 설명하세요.
- 문화예술은 [국내] 소식과 해외 소식을 나누어 설명하세요.
- 한국어로만 쓰세요(한자·일본어 금지). 외국 이름은 한글로 쓰세요.
- 입력된 카테고리를 모두 포함하고, 카테고리 이름은 그대로 쓰세요.
- 반드시 아래 JSON만 출력하세요 (설명, 코드펜스 없이):
{"overviews": {"카테고리 이름": "핵심 요약 2~3문장"}}"""
REFINE_BUDGET_SECONDS = 90
REFINE_REQUEST_SECONDS = 90
REFINE_DEADLINE = 600   # 실행 시작 후 이 시간(초)이 지났으면 2차 작업은 건너뛴다(워크플로 제한 대비)
_RUN_START = time.monotonic()


def refine_overviews(digest: dict, articles: list[Article], provider: str) -> dict:
    """2차 작업: 항목이 확정된 뒤, 그 항목들만 보고 카테고리별 '오늘의 핵심'을 다시 쓰게 한다.
    1차 응답의 핵심 요약은 항목에 없는 사실이 섞이는 일이 실측으로 확인되어(없는 경기 결과 등) 따로 한 번 더 쓰게 한다.
    실패하면 1차 결과를 그대로 쓴다(최선 노력)."""
    targets = [x for x in digest.get("sections", []) if not x.get("backfilled") and x.get("items")]
    if not targets or time.monotonic() - _RUN_START > REFINE_DEADLINE:
        return digest
    by_key = {_link_key(a.link): a for a in articles}
    blocks = []
    for sec in targets:
        lines = [f"## {sec['topic']}"]
        for it in sec["items"]:
            a = by_key.get(_link_key(str(it.get("link", ""))))
            lines.append(f"- [{a.region if a else ''}] {it.get('title', '')} – {it.get('summary', '')} ({it.get('source', '')})")
        blocks.append("\n".join(lines))
    user = "\n\n".join(blocks)
    topics = [x["topic"] for x in targets]

    def check(text: str) -> dict:
        ov = parse_json(text).get("overviews")
        if not isinstance(ov, dict):
            raise ValueError("overviews 없음")
        good = {str(t).strip(): v.strip() for t, v in ov.items() if isinstance(v, str) and len(v.strip()) >= 20}
        missing = [t for t in topics if t not in good]
        if len(missing) > len(topics) // 3:
            raise ValueError(f"핵심 요약이 빠진 카테고리가 많습니다: {missing}")
        return good

    global LAST_MODEL_USED
    keep_model = LAST_MODEL_USED
    try:
        if provider == "openrouter":
            text = _call_openrouter(REFINE_PROMPT, user, check, budget=REFINE_BUDGET_SECONDS,
                                    request_seconds=REFINE_REQUEST_SECONDS)
        else:
            text = {"anthropic": _call_anthropic, "gemini": _call_gemini}[provider](REFINE_PROMPT, user)
        good = check(text)
    except Exception as err:  # noqa: BLE001 - 2차 작업 실패는 치명적이지 않다
        print(f"[warn] 핵심 요약 재작성 실패, 1차 결과를 그대로 씁니다: {err}", file=sys.stderr)
        return digest
    finally:
        LAST_MODEL_USED = keep_model
    sections, changed = [], 0
    for sec in digest["sections"]:
        new = good.get(sec.get("topic", ""))
        if new and not sec.get("backfilled"):
            evidence = " ".join(f"{it.get('title', '')} {it.get('summary', '')}" for it in sec["items"])
            if _garbled(new) or _unsupported_numbers(new, evidence):
                print(f"[warn] {sec['topic']}: 재작성한 핵심 요약에 근거 없는 내용이 있어 쓰지 않습니다", file=sys.stderr)
            else:
                sec = {**sec, "overview": new}
                changed += 1
        sections.append(sec)
    print(f"핵심 요약 재작성: {changed}/{len(targets)}개 카테고리 반영")
    return {**digest, "sections": sections}


WEEKLY_PROMPT = """당신은 한 사람의 독자를 위한 개인 뉴스 에디터입니다. 아래는 지난 7일간 보낸 일일 브리핑의 카테고리별 '오늘의 핵심'입니다
(각 줄: - 날짜: 그날의 핵심). 카테고리마다 **이번 한 주의 큰 흐름**을 2문장 이내(150자 안팎)로 정리하세요.
- 아래 글에 있는 사실만 쓰세요. 새로운 사실·숫자·원인·전망을 덧붙이지 마세요.
- 날짜별 내용을 나열하지 말고, 주 초와 주 후반의 '변화'나 이어지는 흐름이 보이면 짚어 주세요.
- 한국어로만 쓰세요(한자·일본어 금지). 입력된 카테고리 이름을 그대로 쓰세요.
- headline에는 이번 주 전체를 한 줄(40자 안팎)로 쓰세요.
- 반드시 아래 JSON만 출력하세요 (설명, 코드펜스 없이):
{"headline": "이번 주 한 줄", "weekly": {"카테고리 이름": "이번 주 흐름 1~2문장"}}"""
WEEKLY_MIN_TOPICS = 5   # 이 수보다 적은 카테고리만 쓸 만하면 이번 주 요약은 싣지 않는다
_LEGACY_TOPIC = {"코인": "코인·금·환율"}


def week_inputs(archive_dir: str, today: date, digest: dict) -> dict[str, list[tuple[str, str]]]:
    """카테고리 → [(날짜 표시, 그날의 핵심)] : 지난 6일 보관본 + 오늘 브리핑. AI가 빠뜨려 헤드라인으로 채운 칸은 제외한다."""
    out: dict[str, list[tuple[str, str]]] = {}

    def add(day: date, sections) -> None:
        label = f"{day.month}/{day.day}({'월화수목금토일'[day.weekday()]})"
        for sec in sections or []:
            ov = str(sec.get("overview") or "").strip()
            if not ov or sec.get("backfilled"):
                continue
            topic = _LEGACY_TOPIC.get(sec.get("topic", ""), sec.get("topic", ""))
            out.setdefault(topic, []).append((label, ov[:500]))

    for back in range(6, 0, -1):
        day = today - timedelta(days=back)
        path = Path(archive_dir) / f"{day:%Y-%m-%d}.json"
        try:
            add(day, json.loads(path.read_text(encoding="utf-8")).get("sections"))
        except (OSError, ValueError, AttributeError):
            continue
    add(today, digest.get("sections"))
    return out


def summarize_week(archive_dir: str, today: date, digest: dict, provider: str) -> dict | None:
    """일요일 편지용 '이번 주 흐름'. 한 주의 일일 핵심 요약을 AI가 한 번 더 묶어 카테고리별 1~2문장으로 쓴다.
    실패·근거 없는 내용이면 None(편지는 그대로 나간다)."""
    data = week_inputs(archive_dir, today, digest)
    topics = [t for t in CATEGORIES if len(data.get(t, [])) >= 2]
    if len(topics) < WEEKLY_MIN_TOPICS or time.monotonic() - _RUN_START > REFINE_DEADLINE:
        return None
    user = "\n\n".join(f"## {t}\n" + "\n".join(f"- {d}: {o}" for d, o in data[t]) for t in topics)

    def check(text: str) -> dict:
        obj = parse_json(text)
        wk = obj.get("weekly")
        if not isinstance(wk, dict):
            raise ValueError("weekly 없음")
        good = {}
        for t in topics:
            v = wk.get(t)
            if isinstance(v, str) and 20 <= len(v.strip()) <= 320:
                v = v.strip()
                evidence = " ".join(o for _, o in data[t])
                if not _garbled(v) and not _unsupported_numbers(v, evidence):
                    good[t] = v
        if len(good) < WEEKLY_MIN_TOPICS:
            raise ValueError(f"쓸 만한 주간 요약이 적습니다({len(good)}개)")
        head = str(obj.get("headline") or "").strip()
        return {"headline": head if 5 <= len(head) <= 100 and not _garbled(head) else "", "good": good}

    global LAST_MODEL_USED
    keep_model = LAST_MODEL_USED
    try:
        if provider == "openrouter":
            text = _call_openrouter(WEEKLY_PROMPT, user, check, budget=REFINE_BUDGET_SECONDS, request_seconds=REFINE_REQUEST_SECONDS)
        else:
            text = {"anthropic": _call_anthropic, "gemini": _call_gemini}[provider](WEEKLY_PROMPT, user)
        res = check(text)
    except Exception as err:  # noqa: BLE001 - 주간 요약 실패는 치명적이지 않다
        print(f"[warn] 이번 주 흐름 요약 실패, 이번 편지에는 싣지 않습니다: {err}", file=sys.stderr)
        return None
    finally:
        LAST_MODEL_USED = keep_model
    first = today - timedelta(days=6)
    print(f"이번 주 흐름 요약: {len(res['good'])}/{len(topics)}개 카테고리")
    return {"range": f"{first.month}/{first.day}~{today.month}/{today.day}", "headline": res["headline"],
            "items": [{"topic": t, "text": res["good"][t]} for t in topics if t in res["good"]]}


def _weekly_block(digest: dict) -> dict | None:
    w = digest.get("weekly")
    if not isinstance(w, dict) or not isinstance(w.get("items"), list) or not w["items"]:
        return None
    return {"range": str(w.get("range", "")), "headline": str(w.get("headline", "")),
            "items": [(str(i.get("topic", "")), str(i.get("text", ""))) for i in w["items"] if i.get("text")]}


BATCHES = (("세계 이슈", "정치·사회", "스포츠"), ("경제·증시", "코인·금·환율", "IT·과학"), ("문화예술", "AI"))
BATCH_MIN_ARTICLES = 150   # 기사가 이 수 이상이면 요청을 카테고리 묶음별로 쪼개서 동시에 보낸다(무료 모델이 큰 요청 하나에 멈추는 일이 실측으로 잦았음)


def _batch_of(article: Article) -> int:
    for i, group in enumerate(BATCHES):
        if article.category in group:
            return i
    return 0   # 종합 등 분류 힌트가 없는 기사는 첫 묶음(세계·정치·스포츠)에서 모델이 직접 분류


def _summarize_once(articles: list[Article], idxs: list[int], provider: str, topics: tuple | None,
                    followup: bool = False) -> tuple[dict, bool]:
    """기사 idxs(전체 목록에서의 0부터 번호)만 모델에 보내 요약을 받는다. (검증된 digest, 일부 요약 여부)를 돌려준다."""
    global LAST_MODEL_USED
    lines = [f"[{i + 1}] ({articles[i].region}|{articles[i].outlet}|{articles[i].category}) {articles[i].title} | {articles[i].summary}"
             for i in idxs]   # 번호는 전체 목록 기준 그대로(id → 원래 기사 링크 복원에 사용). 링크는 보내지 않는다
    user = "\n".join(lines)
    if topics is not None:
        user = (f"【이번 요청】 다음 카테고리만 작성하세요: {', '.join(topics)} (그 밖의 카테고리는 쓰지 마세요). "
                f"아래 기사 목록으로만 작성하고, headline은 이 카테고리 중심으로 쓰세요.\n\n" + user)
        need = max(1, min(5, len(idxs) // 30))
    else:
        need = None
    best: dict = {"n": 0, "digest": None}

    def check(text: str) -> dict:
        parsed = parse_json(text)
        try:
            return validate_digest(parsed, articles, min_items=need, topics=topics)
        except ThinDigest:
            try:
                thin = validate_digest(parsed, articles, min_items=1, topics=topics)
                n = sum(len(x["items"]) for x in thin["sections"])
                if n > best["n"]:
                    best.update(n=n, digest=thin)
            except ValueError:
                pass
            raise

    try:
        if provider == "openrouter":  # 무료 모델은 품질 편차가 커서, 검증에 실패하면 다음 모델로 넘어가도록 검사 함수를 넘김
            text = _call_openrouter(SYSTEM_PROMPT, user, check)
        else:
            text = {"anthropic": _call_anthropic, "gemini": _call_gemini}[provider](SYSTEM_PROMPT, user)
            LAST_MODEL_USED = {"anthropic": os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5"),
                               "gemini": os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")}[provider]
        digest = validate_digest(parse_json(text), articles, verbose=True, min_items=need, topics=topics)
        partial = False
        # 모델이 맡은 카테고리 중 일부(주로 목록의 마지막)를 빼먹는 일이 실측으로 잦음 → 빠진 카테고리만 따로, 작은 요청으로 한 번 더 받는다
        have = {x["topic"] for x in digest["sections"]}
        hinted = {t: sum(1 for i in idxs if articles[i].category == t) for t in (topics or ())}
        missing = tuple(t for t in (topics or ()) if t not in have and hinted.get(t, 0) >= 3)
        if missing and not followup:
            print(f"[info] 모델이 빠뜨린 카테고리를 따로 요청합니다: {', '.join(missing)}")
            try:
                extra, extra_partial = _summarize_once(
                    articles, [i for i in idxs if articles[i].category in missing], provider, missing, followup=True)
                digest = {**digest, "sections": digest["sections"] + extra["sections"]}
                partial = extra_partial
            except Exception as err2:  # noqa: BLE001 - 실패하면 그 카테고리는 원문 헤드라인으로 보충
                print(f"[warn] 빠진 카테고리 재요청 실패: {err2}", file=sys.stderr)
                partial = True
        return digest, partial
    except Exception as err:  # noqa: BLE001
        if best["digest"] is None or best["n"] < MIN_PARTIAL_ITEMS and best["n"] < (need or MIN_PARTIAL_ITEMS):
            raise
        print(f"[warn] 충분한 AI 요약을 받지 못해, 가장 나은 응답({best['n']}개 항목)을 쓰고 나머지는 원문 헤드라인으로 보충합니다: {err}",
              file=sys.stderr)
        LAST_MODEL_USED = LAST_MODEL_USED or "OpenRouter 무료 모델"
        return best["digest"], True


def _merge_batches(parts: list[tuple[dict, bool] | None]) -> tuple[dict, bool]:
    """묶음별 결과를 카테고리 순서로 합친다. 실패한 묶음(None)이 있으면 일부 요약으로 표시(빠진 카테고리는 이후 헤드라인으로 보충)."""
    sections, seen, headline, partial = [], set(), "", False
    for part in parts:
        if part is None:
            partial = True
            continue
        digest, was_partial = part
        partial = partial or was_partial
        headline = headline or str(digest.get("headline") or "")
        for sec in digest.get("sections", []):
            items = []
            for it in sec.get("items", []):
                key = _link_key(str(it.get("link", "")))
                if key not in seen:
                    seen.add(key)
                    items.append(it)
            if items:
                sections.append({**sec, "items": items})
    order = {c: i for i, c in enumerate(CATEGORIES)}
    sections.sort(key=lambda x: order.get(x.get("topic"), len(order)))
    return {"headline": headline, "sections": sections}, partial


def summarize(articles: list[Article], provider: str) -> dict:
    global LAST_MODEL_USED
    LAST_MODEL_USED = ""
    if len(articles) >= BATCH_MIN_ARTICLES:
        groups: list[list[int]] = [[] for _ in BATCHES]
        for i, a in enumerate(articles):
            groups[_batch_of(a)].append(i)
        jobs = [(g, t) for g, t in zip(groups, BATCHES) if g]
        results: list = [None] * len(jobs)
        errors: list[Exception] = []

        def run(k: int) -> None:
            idxs, topics = jobs[k]
            try:
                results[k] = _summarize_once(articles, idxs, provider, topics)
            except Exception as err:  # noqa: BLE001 - 한 묶음의 실패가 나머지를 막지 않는다
                errors.append(err)
                print(f"[warn] 요약 묶음 {k + 1}/{len(jobs)}({', '.join(topics)}) 실패: {err}", file=sys.stderr)

        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:   # 동시에 보내 전체 시간을 줄인다
            list(pool.map(run, range(len(jobs))))
        if all(r is None for r in results):
            raise errors[-1] if errors else RuntimeError("AI 요약에 실패했습니다")
        digest, partial = _merge_batches(results)
        total = sum(len(x["items"]) for x in digest["sections"])
        if total < min(MIN_AI_ITEMS, max(1, len(articles) // 20)):
            raise errors[-1] if errors else ThinDigest("AI 요약이 부실합니다")
    else:
        digest, partial = _summarize_once(articles, list(range(len(articles))), provider, None)
    digest = backfill_missing_categories(digest, articles)
    # 핵심 5개 카테고리가 AI 요약에서 통째로 빠져 헤드라인으로 보충됐다면(재요청이 '성공'했지만 내용이 비는 경우 포함) 일부 요약으로 표시해
    # 예약 재시도·'일부만 AI 요약' 표시가 동작하게 한다. 정치·사회/IT·과학/스포츠는 기사가 적어 자주 빠지므로 제외.
    if any(x.get("backfilled") and x.get("topic") in CATEGORIES[:5] for x in digest.get("sections", [])):
        partial = True
    digest = ensure_domestic_art(digest, articles)
    if not partial:  # 일부 요약일 땐 추가 AI 호출(핵심 요약 재작성)을 하지 않는다
        digest = refine_overviews(digest, articles, provider)
    out = {**digest, "model": LAST_MODEL_USED or provider}
    if partial:
        out["partial"] = True
    return out


def _repair_json(text: str, start: int) -> dict | None:
    """끝부분이 깨진 JSON(실측: 항목 수십 개를 정상으로 쓰다가 마지막 카테고리에서 괄호가 틀림)에서 쓸 수 있는 앞부분을 살린다.
    가장 뒤쪽의 '}' 위치부터 거꾸로 잘라 열린 괄호를 닫아 보면서, 처음으로 읽히는 객체를 돌려준다."""
    cand: list[tuple[int, str]] = []
    stack: list[str] = []
    in_str = esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if not stack or ("{" if ch == "}" else "[") != stack[-1]:
                break  # 괄호가 어긋난 지점 — 여기부터는 믿지 않는다
            stack.pop()
            if ch == "}":
                cand.append((i + 1, "".join("}" if c == "{" else "]" for c in reversed(stack))))
    for end, closing in reversed(cand[-600:]):
        try:
            obj = json.loads(text[start:end] + closing)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("sections"):
            return obj
    return None


def parse_json(text: str) -> dict:
    """응답에서 첫 번째 JSON 객체를 읽는다. 앞의 설명이나 ```json 코드펜스, 뒤에 붙은 군더더기(두 번째 객체·설명)는 무시.
    중간에 깨진 JSON이면 쓸 수 있는 앞부분만 살려서 돌려준다."""
    start = text.find("{")
    if start == -1:
        raise ValueError(f"JSON을 찾을 수 없습니다: {text[:200]}")
    try:
        obj, _ = json.JSONDecoder().raw_decode(text, start)
    except json.JSONDecodeError as err:
        obj = _repair_json(text, start)
        if obj is None:
            raise ValueError(f"JSON을 읽을 수 없습니다: {err}") from None
        print(f"[warn] 깨진 JSON의 앞부분만 살려서 사용합니다 ({err})", file=sys.stderr)
    if not isinstance(obj, dict):
        raise ValueError("JSON 객체가 아닙니다")
    return obj


def topic_score(cat: str, a: Article) -> int:
    """해당 카테고리와 얼마나 관련 있는 기사인지 점수 (0이면 무관)."""
    core, other = KEYWORDS[cat]
    text = f"{a.title} {a.summary}"
    score = 3 * len({m.lower() for m in core.findall(text)}) + len({m.lower() for m in other.findall(text)})
    if cat == "AI" and a.outlet in AI_PRIMARY_SOURCES:
        score += 4   # AI 기업의 공식 발표(새 모델·기능)를 헤드라인 모드에서도 앞에 둠
    return score


def art_score(a: Article) -> int:
    return topic_score("문화예술", a)


def _reclassify(a: Article) -> Article:
    """헤드라인 모드 전용: 피드 카테고리가 부정확한 기사를 키워드로 바로잡는다.
    - 어느 피드에 있든 코인·금·환율 핵심어가 있으면 '코인·금·환율'
    - '종합' 피드 기사는 가장 관련 높은 카테고리로, 해당 없으면 '정치·사회'"""
    if a.category != "코인·금·환율" and topic_score("코인·금·환율", a) >= 3:
        return replace(a, category="코인·금·환율")
    if a.category in ("IT·과학", "종합") and topic_score("AI", a) >= 3:  # AI 핵심어가 있는 일반 IT 기사는 AI로
        return replace(a, category="AI")
    if a.category == "종합":
        best, score = "정치·사회", 2
        for cat in ("세계 이슈", "경제·증시", "문화예술", "AI"):
            sc = topic_score(cat, a)
            if sc > score:
                best, score = cat, sc
        return replace(a, category=best)
    return a


def _pick_scored(items: list[Article], cat: str, limit: int) -> list[Article]:
    """키워드 점수 순으로 고르되 한 신문사가 3건을 넘지 않게 한다. 문화예술은 국내 소식을 먼저 최대 3건 확보."""
    strict = cat in STRICT_CATEGORIES
    ranked = [a for a in sorted(items, key=lambda x: -topic_score(cat, x)) if topic_score(cat, a) > 0 or not strict]
    picked: list[Article] = []
    per_outlet: dict[str, int] = {}

    def take(a: Article) -> None:
        picked.append(a)
        per_outlet[a.outlet] = per_outlet.get(a.outlet, 0) + 1

    if cat == "문화예술":
        for a in [x for x in ranked if x.region == "국내"][:3]:
            take(a)
    for a in ranked:
        if len(picked) >= limit:
            break
        if a not in picked and per_outlet.get(a.outlet, 0) < 3:
            take(a)
    # 정렬은 '점수 순'이 아니라 읽기 좋게 원래 수집 순서(신문사 섞임)로 되돌림
    order = {id(a): i for i, a in enumerate(items)}
    return sorted(picked, key=lambda a: order[id(a)])


def headlines_only(articles: list[Article], headline: str = "AI 요약 없이 헤드라인만 제공합니다") -> dict:
    """AI 없이(비용 0원) 카테고리별 헤드라인만 묶는 모드. 카테고리별 비중은 CATEGORY_LIMITS를 따르고,
    세계 이슈·경제·코인·금·환율·문화예술은 키워드로 관련 기사를 우선 고른다."""
    by_cat: dict[str, list[Article]] = {}
    for a in map(_reclassify, articles):
        by_cat.setdefault(a.category, []).append(a)
    sections = []
    for cat in CATEGORIES + [c for c in by_cat if c not in CATEGORIES]:
        items = by_cat.get(cat)
        if not items:
            continue
        limit = CATEGORY_LIMITS.get(cat, 4)
        if cat in KEYWORDS:
            picked = _pick_scored(items, cat, limit)
        else:  # 정치·사회, IT·과학, 스포츠: 신문사가 고르게 섞이도록 번갈아 채택
            picked, queues = [], {}
            for a in items:
                queues.setdefault(a.outlet, []).append(a)
            lists = list(queues.values())
            for rank in range(max(len(x) for x in lists)):
                for lst in lists:
                    if rank < len(lst) and len(picked) < limit:
                        picked.append(lst[rank])
        if picked:
            sections.append({"topic": cat, "items": [
                {"title": html.unescape(a.title), "summary": _clip(a.summary, 120), "source": a.outlet, "link": a.link}
                for a in picked]})
    return {"headline": headline, "sections": sections, "ai": False}


def outlets_by_region(articles: list[Article]) -> dict[str, list[str]]:
    """실제로 기사를 가져온 신문사 목록 (지역별, 입력 순서 유지)."""
    out: dict[str, list[str]] = {}
    for a in articles:
        names = out.setdefault(a.region or "기타", [])
        if a.outlet not in names:
            names.append(a.outlet)
    return out


# ---------- 렌더링 ----------

def _safe_url(url: str) -> str:
    return url if url.startswith(("http://", "https://")) else "#"


def _footer(digest: dict) -> str:
    if digest.get("ai", True):
        return "AI가 자동 요약한 내용이므로 중요한 사항은 원문을 확인하세요."
    return "AI 요약 없이 각 신문사의 제목과 발췌문을 모은 목록입니다. 자세한 내용은 원문을 확인하세요."


def _meta_line(digest: dict) -> str:
    """발송 하단의 실행 정보(몇 건·어느 모델·읽지 못한 매체). 문제가 생겼을 때 원인을 바로 알 수 있게 한다."""
    meta = digest.get("meta") or {}
    if not meta:
        return ""
    parts = [f"기사 {meta.get('articles', 0)}건", f"매체 {meta.get('outlets', 0)}곳"]
    if digest.get("ai", True):
        filled = [str(x.get("topic", "")) for x in digest.get("sections", []) if x.get("backfilled")]
        if digest.get("partial"):
            parts.append("AI 요약 일부(나머지는 원문 헤드라인으로 보충)")
        elif filled:
            parts.append("원문 헤드라인으로 보충한 카테고리: " + ", ".join(filled))
        parts.append("요약 모델: " + (str(digest.get("model") or "").replace(":free", "") or "알 수 없음"))
    else:
        parts.append("AI 요약 없음")
    failed = meta.get("failed_feeds") or []
    if failed:
        parts.append("읽지 못한 매체: " + ", ".join(failed))
    return " · ".join(parts)


def _message_line(digest: dict) -> tuple[str, str]:
    m = digest.get("message") or {}
    return (m.get("ko", ""), m.get("en", ""))


def _overviews(digest: dict) -> list[tuple[str, str]]:
    """카테고리별 핵심 요약(overview) 목록. AI 요약이 없는 헤드라인 모드에서는 비어 있다."""
    return [(s.get("topic", ""), s["overview"].strip())
            for s in digest.get("sections", []) if (s.get("overview") or "").strip() and not s.get("backfilled")]   # 헤드라인으로 보충한 칸의 안내문구는 '핵심'이 아니므로 제외


def render_html(digest: dict, date: datetime) -> str:
    e = html.escape
    parts = [
        '<div style="max-width:640px;margin:0 auto;font-family:-apple-system,'
        "'Apple SD Gothic Neo','Malgun Gothic',sans-serif;color:#222;background:#fff;font-size:15px;line-height:1.6\">",
        f'<h1 style="font-size:20px;margin:0 0 4px">📰 {date.year}년 {date.month}월 {date.day}일 뉴스 브리핑</h1>',
        f'<p style="margin:0 0 20px;color:#555">{e(digest.get("headline", ""))}</p>',
    ]
    for n in digest.get("notices") or []:
        parts.append('<div style="background:#fff3cd;border:1px solid #f0d78c;border-radius:8px;padding:12px 16px;margin:0 0 8px">'
                     f'<div style="font-weight:700;margin-bottom:4px">{e(n.get("title", ""))}</div>')
        parts.extend(f'<p style="margin:4px 0;font-size:14px">{e(x)}</p>' for x in n.get("lines", []))
        parts.append("</div>")
    cards = _weather_cards(digest)
    if cards:
        parts.append('<div style="background:#eef6ff;color:#222;border-radius:8px;padding:12px 16px 4px;margin:0 0 8px">'
                     '<div style="font-weight:700;font-size:15px;margin-bottom:6px">🌤 오늘의 날씨</div>')
        for i, c in enumerate(cards):
            border = "border-top:1px solid #cfe0f5;" if i else ""
            rows = "".join(f'<div style="margin:2px 0">{e(icon)}&nbsp; {e(text)}</div>' for icon, text in c["rows"])
            tag = f' <span style="font-weight:400;font-size:12px;color:#667">{e(c["tag"])}</span>' if c["tag"] else ""
            parts.append(f'<div style="{border}padding:8px 0 10px;font-size:14px;line-height:1.55">'
                         f'<div style="font-size:16px;margin-bottom:3px"><b>{e(c["city"])}</b>{tag} &nbsp;{e(c["sky"])}</div>'
                         f"{rows}</div>")
        parts.append("</div>")
    mrows = _market_rows(digest)
    if mrows:
        parts.append('<div style="background:#f1f8f3;color:#222;border-radius:8px;padding:12px 16px 10px;margin:0 0 8px">'
                     '<div style="font-weight:700;font-size:15px;margin-bottom:6px">📊 오늘의 시장 숫자</div>'
                     '<table style="width:100%;border-collapse:collapse;font-size:14px">')
        for r in mrows:
            color = "#e5484d" if r["chg"] > 0 else ("#3b82f6" if r["chg"] < 0 else "#667")
            parts.append(f'<tr><td style="padding:3px 0">{e(r["name"])}</td>'
                         f'<td style="padding:3px 0;text-align:right;font-weight:700">{e(r["value"])}</td>'
                         f'<td style="padding:3px 0 3px 12px;text-align:right;color:{color};white-space:nowrap">{e(r["icon"])} {e(r["pct"])}</td></tr>')
        parts.append(f'</table><div style="font-size:12px;color:#667;margin-top:6px">{e(MARKET_NOTE)}</div></div>')
    ko, en = _message_line(digest)
    if ko:
        parts.append('<div style="background:#fff8e6;border-radius:8px;padding:12px 16px;margin:0 0 8px">'
                     '<div style="font-weight:700;margin-bottom:4px">☀️ 오늘의 한마디</div>'
                     f'<p style="margin:4px 0;font-size:15px">{e(ko)}</p>'
                     f'<p style="margin:4px 0;font-size:14px;color:#555">{e(en)}</p></div>')
    overviews = _overviews(digest)
    if overviews:  # 최상단: 카테고리별 오늘의 핵심
        parts.append('<div style="background:#f4f6fa;border-radius:8px;padding:14px 16px 6px;margin:0 0 8px;color:#222">'
                     '<div style="font-weight:700;font-size:15px;margin-bottom:6px">📌 카테고리별 오늘의 핵심</div>')
        parts.extend(f'<div style="margin:0 0 12px;font-size:14px;line-height:1.6"><div style="font-weight:700;margin-bottom:1px">{e(_cat(t))}</div>{e(o)}</div>'
                     for t, o in overviews)
        parts.append("</div>")
    wk = _weekly_block(digest)
    if wk:
        parts.append('<div style="background:#f6f0ff;color:#222;border-radius:8px;padding:14px 16px 6px;margin:0 0 8px">'
                     f'<div style="font-weight:700;font-size:15px;margin-bottom:6px">📆 이번 주 흐름 ({e(wk["range"])})</div>'
                     + (f'<div style="font-size:14px;margin-bottom:10px"><b>{e(wk["headline"])}</b></div>' if wk["headline"] else ""))
        parts.extend(f'<div style="margin:0 0 12px;font-size:14px;line-height:1.6"><div style="font-weight:700;margin-bottom:1px">{e(_cat(t))}</div>{e(x)}</div>'
                     for t, x in wk["items"])
        parts.append("</div>")
    for sec in digest.get("sections", []):
        parts.append(
            f'<h2 style="font-size:16px;border-bottom:2px solid #222;padding-bottom:4px;'
            f'margin:36px 0 10px">{e(_cat(sec.get("topic", "")))}</h2>'
        )
        for it in sec.get("items", []):
            parts.append(
                '<div style="margin:0 0 16px">'
                f'<a href="{e(_safe_url(it.get("link", "")))}" style="color:#0b57d0;font-size:15px;'
                f'font-weight:600;text-decoration:none">{e(it.get("title", ""))}</a>'
                f'<div style="font-size:14px;color:#333;margin-top:2px">{e(it.get("summary", ""))}</div>'
                f'<div style="font-size:12px;color:#888;margin-top:2px">{e(it.get("source", ""))}</div>'
                "</div>"
            )
    outlets = digest.get("outlets") or {}
    if outlets:
        parts.append('<div style="font-size:12px;color:#666;margin-top:28px;border-top:1px solid #ddd;padding-top:10px">'
                     "<b>참고한 신문사</b><br>")
        parts.extend(f"{e(region)}: {e(', '.join(names))}<br>" for region, names in outlets.items())
        parts.append("</div>")
    meta = _meta_line(digest)
    parts.append(
        '<p style="font-size:11px;color:#aaa;margin-top:16px">'
        f"{e(_footer(digest))}" + (f"<br>{e(meta)}" if meta else "") + "</p></div>"
    )
    return "".join(parts)


def render_text(digest: dict) -> str:
    out = [digest.get("headline", ""), ""]
    for n in digest.get("notices") or []:
        out.append(f"[{n.get('title', '')}]")
        out.extend(f"- {x}" for x in n.get("lines", []))
        out.append("")
    cards = _weather_cards(digest)
    if cards:
        out.append("[오늘의 날씨]")
        for c in cards:
            out.append(f"■ {c['city']}{(' ' + c['tag']) if c['tag'] else ''} — {c['sky']}")
            out.extend(f"   {icon} {text}" for icon, text in c["rows"])
            out.append("")
    mrows = _market_rows(digest)
    if mrows:
        out.append("[오늘의 시장 숫자]")
        out.extend(f"- {r['name']}: {r['value']} ({r['icon']} {r['pct']})" for r in mrows)
        out.extend([MARKET_NOTE, ""])
    ko, en = _message_line(digest)
    if ko:
        out.extend(["[오늘의 한마디]", ko, en, ""])
    overviews = _overviews(digest)
    if overviews:
        out.append("[카테고리별 오늘의 핵심]")
        out.extend(f"- {t}: {o}" for t, o in overviews)
        out.append("")
    wk = _weekly_block(digest)
    if wk:
        out.append(f"[이번 주 흐름 ({wk['range']})]")
        if wk["headline"]:
            out.append(wk["headline"])
        out.extend(f"- {t}: {x}" for t, x in wk["items"])
        out.append("")
    for sec in digest.get("sections", []):
        out.append(f"■ {sec.get('topic', '')}")
        for it in sec.get("items", []):
            out.append(f"- {it.get('title', '')}\n  {it.get('summary', '')}\n  {it.get('link', '')}")
        out.append("")
    return "\n".join(out)


# ---------- 발송 ----------

def send_email(subject: str, html_body: str, text_body: str) -> None:
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASSWORD"]
    to = [x.strip() for x in os.environ["MAIL_TO"].split(",") if x.strip()]

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("MAIL_FROM", user)
    msg["To"] = ", ".join(to)
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx) as s:
            s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port) as s:
            s.starttls(context=ctx)
            s.login(user, password)
            s.send_message(msg)


TELEGRAM_LIMIT = 4000  # API 한도는 4096자, 여유를 둠


def render_telegram(digest: dict, date: datetime) -> list[str]:
    """텔레그램 HTML 형식(<b>, <a>만 지원) 메시지 목록. 4096자 한도에 맞춰 분할."""
    e = html.escape
    blocks = [f"📰 <b>{date.year}년 {date.month}월 {date.day}일 뉴스 브리핑</b>\n{e(digest.get('headline', ''))}"]
    for n in digest.get("notices") or []:
        blocks.append(f"<b>{e(n.get('title', ''))}</b>\n" + "\n".join(e(x) for x in n.get("lines", [])))
    cards = _weather_cards(digest)
    if cards:
        blocks.append("🌤 <b>오늘의 날씨</b>\n" + "\n\n".join(
            f"<b>{e(c['city'])}</b>{(' ' + e(c['tag'])) if c['tag'] else ''} {e(c['sky'])}\n" + "\n".join(f"{icon} {e(text)}" for icon, text in c["rows"])
            for c in cards))
    mrows = _market_rows(digest)
    if mrows:
        blocks.append("📊 <b>오늘의 시장 숫자</b>\n" + "\n".join(
            f"{e(r['name'])}  <b>{e(r['value'])}</b>  {e(r['icon'])} {e(r['pct'])}" for r in mrows) + f"\n<i>{e(MARKET_NOTE)}</i>")
    ko, en = _message_line(digest)
    if ko:
        blocks.append(f"☀️ <b>오늘의 한마디</b>\n{e(ko)}\n<i>{e(en)}</i>")
    overviews = _overviews(digest)
    if overviews:
        blocks.append("📌 <b>카테고리별 오늘의 핵심</b>\n\n" + "\n\n".join(
            f"<b>{e(_cat(t))}</b>\n{e(o)}" for t, o in overviews))
    wk = _weekly_block(digest)
    if wk:
        blocks.append(f"📆 <b>이번 주 흐름 ({e(wk['range'])})</b>\n" + (f"<b>{e(wk['headline'])}</b>\n\n" if wk["headline"] else "")
                      + "\n\n".join(f"<b>{e(_cat(t))}</b>\n{e(x)}" for t, x in wk["items"]))
    for sec in digest.get("sections", []):
        blocks.append(f"\n<b>■ {e(_cat(sec.get('topic', '')))}</b>")
        for it in sec.get("items", []):
            link = _safe_url(it.get("link", ""))
            blocks.append(
                f'• <a href="{e(link)}">{e(it.get("title", ""))}</a>\n'
                f'{e(it.get("summary", ""))} <i>({e(it.get("source", ""))})</i>'
            )
    messages: list[str] = []
    cur = ""
    for b in blocks:
        b = b[:TELEGRAM_LIMIT]
        if cur and len(cur) + len(b) + 2 > TELEGRAM_LIMIT:
            messages.append(cur)
            cur = b
        else:
            cur = f"{cur}\n\n{b}" if cur else b
    if cur:
        messages.append(cur)
    return messages


def send_telegram(messages: list[str]) -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_ids = [x.strip() for x in os.environ["TELEGRAM_CHAT_ID"].split(",") if x.strip()]
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for chat_id in chat_ids:
        for text in messages:
            data = urllib.parse.urlencode({
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            }).encode()
            try:
                with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30):
                    pass
            except urllib.error.HTTPError as err:
                # 토큰이 URL에 들어 있으므로 예외 메시지를 그대로 노출하지 않음
                detail = err.read().decode("utf-8", "replace")[:300]
                raise RuntimeError(f"텔레그램 전송 실패 (HTTP {err.code}): {detail}") from None
            time.sleep(0.5)  # 연속 전송 제한 회피


ISSUE_BODY_LIMIT = 60000  # GitHub 이슈 본문 한도는 65,536자


def _md(text: str) -> str:
    """마크다운 특수문자를 무력화하고, @멘션이 엉뚱한 사람에게 알림을 보내지 않게 한다."""
    import re
    text = text.replace("@", "@​")
    return re.sub(r"([\\`*_\[\]<>|~#])", r"\\\1", text)


BLANK_LINE = "&nbsp;"   # 마크다운은 빈 줄을 여러 개 써도 하나로 합쳐지므로, 보이는 빈 줄은 이 문자로 만든다


def render_markdown(digest: dict, date: datetime) -> str:
    """GitHub 이슈 본문(마크다운). 이슈가 올라오면 GitHub가 알림 메일을 보내준다."""
    out = [f"**{_md(digest.get('headline', ''))}**", ""]
    for n in digest.get("notices") or []:
        out.append(f"> **{_md(n.get('title', ''))}**  ")
        out.extend(f"> {_md(x)}  " for x in n.get("lines", []))
        out.append("")
    cards = _weather_cards(digest)
    if cards:
        out.append("## 🌤 오늘의 날씨")
        for c in cards:   # 도시 이름은 카테고리 이름과 같은 크기의 제목(###), 아래에 하늘 상태와 항목별 줄
            icon0, _, sky = c["sky"].partition(" ")
            tag = f" {_md(c['tag'])}" if c["tag"] else ""
            out.extend([f"### {icon0} {_md(c['city'])}{tag}", "", f"**{_md(sky)}**  "])
            out.extend(f"{icon} {_md(text)}  " for icon, text in c["rows"])
            out.append("")
    mrows = _market_rows(digest)
    if mrows:   # 표로 보여 줘 숫자가 줄 맞춰 읽힘
        out.extend(["## 📊 오늘의 시장 숫자", "", "| 지표 | 값 | 전일 대비 |", "|:--|--:|--:|"])
        out.extend(f"| {_md(r['name'])} | **{_md(r['value'])}** | {r['icon']} {r['pct']} |" for r in mrows)
        out.extend(["", f"_{_md(MARKET_NOTE)}_", ""])
    ko, en = _message_line(digest)
    if ko:
        out.extend(["## ☀️ 오늘의 한마디", f"> {_md(ko)}  ", f"> _{_md(en)}_", ""])
    overviews = _overviews(digest)
    wk = _weekly_block(digest)
    if overviews or wk:
        if overviews:
            out.append("## 📌 카테고리별 오늘의 핵심")
            for i, (t, o) in enumerate(overviews):   # 카테고리 이름을 윗줄에 따로 두고 본문은 아랫줄 → 길어도 구분됨
                if i:
                    out.extend([BLANK_LINE, ""])     # 카테고리 사이에 눈에 보이는 빈 줄 한 줄
                out.extend([f"**{_md(_cat(t))}**  ", _md(o), ""])
        if wk:   # 일요일 편지에만: 지난 한 주의 흐름
            out.extend([f"## 📆 이번 주 흐름 ({wk['range']})", ""])
            if wk["headline"]:
                out.extend([f"**{_md(wk['headline'])}**", ""])
            for i, (t, x) in enumerate(wk["items"]):
                if i:
                    out.extend([BLANK_LINE, ""])
                out.extend([f"**{_md(_cat(t))}**  ", _md(x), ""])
        out.extend(["---", ""])
    for n, sec in enumerate(digest.get("sections", [])):
        if n:
            out.extend([BLANK_LINE, ""])         # 카테고리 사이에 눈에 보이는 빈 줄 한 줄
        out.append(f"### {_md(_cat(sec.get('topic', '')))}")
        out.append("")
        for it in sec.get("items", []):   # 항목 사이를 한 줄 비워 느슨한 목록으로(간격 확보), 출처는 따로 줄
            url = _safe_url(it.get("link", "")).replace(")", "%29").replace(" ", "%20")
            out.append(f"- **[{_md(it.get('title', ''))}]({url})**  \n"
                       f"  {_md(it.get('summary', ''))}  \n"
                       f"  _{_md(it.get('source', ''))}_")
            out.append("")
    outlets = digest.get("outlets") or {}
    if outlets:
        out.append("---")
        out.append("**참고한 신문사**  ")
        out.extend(f"{_md(region)}: {_md(', '.join(names))}  " for region, names in outlets.items())
    out.append("")
    out.append(f"_{_md(_footer(digest))}_")
    meta = _meta_line(digest)
    if meta:
        out.append(f"  \n_{_md(meta)}_")
    return "\n".join(out)[:ISSUE_BODY_LIMIT]


def send_github_issue(title: str, body: str) -> None:
    """저장소에 이슈를 하나 만든다. 이슈 담당자(기본: 저장소 주인)에게 GitHub가 메일로 알려준다.
    GitHub Actions에서는 별도의 키 없이 자동 제공되는 GITHUB_TOKEN으로 동작한다.
    만든 이슈는 댓글을 잠가(저장소 협력자만 댓글 가능) 낯선 사람의 댓글 알림을 막는다. 끄려면 ISSUE_LOCK=false."""
    repo = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GITHUB_TOKEN"]
    who = os.environ.get("ISSUE_ASSIGNEES") or os.environ.get("GITHUB_REPOSITORY_OWNER", "")
    assignees = [x.strip() for x in who.split(",") if x.strip()]
    headers = {"Authorization": f"Bearer {token}",
               "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28",
               "Content-Type": "application/json",
               "User-Agent": "news-digest"}

    def post(payload: dict) -> int | None:
        req = urllib.request.Request(f"https://api.github.com/repos/{repo}/issues",
                                     data=json.dumps(payload).encode(), method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=30) as r:
            try:
                return int(json.load(r).get("number"))
            except Exception:  # noqa: BLE001 - 번호를 못 읽으면 잠금만 건너뜀
                return None

    def lock(number: int | None) -> None:
        if number is None or os.environ.get("ISSUE_LOCK", "").strip().lower() in ("0", "false", "no"):
            return
        try:  # 잠금 실패는 발송 성공에 영향을 주지 않는다
            req = urllib.request.Request(f"https://api.github.com/repos/{repo}/issues/{number}/lock",
                                         data=b"{}", method="PUT", headers=headers)
            with urllib.request.urlopen(req, timeout=30):
                pass
            print(f"이슈 #{number} 댓글 잠금 완료")
        except Exception as err:  # noqa: BLE001
            print(f"[warn] 이슈 #{number} 댓글 잠금 실패(무시): {err}", file=sys.stderr)

    payload = {"title": title, "body": body}
    if assignees:
        payload["assignees"] = assignees
    try:
        lock(post(payload))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")[:300]
        if err.code == 422 and assignees:  # 담당자로 지정할 수 없는 계정(조직 등)이면 담당자 없이 재시도
            payload.pop("assignees")
            try:
                lock(post(payload))
                return
            except urllib.error.HTTPError as err2:
                err, detail = err2, err2.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"GitHub 이슈 생성 실패 (HTTP {err.code}): {detail}") from None


def configured_channels() -> list[str]:
    channels = []
    if all(os.environ.get(k) for k in ("SMTP_USER", "SMTP_PASSWORD", "MAIL_TO")):
        channels.append("email")
    if all(os.environ.get(k) for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")):
        channels.append("telegram")
    # GitHub 알림: Actions 안에서만 가능. 이메일/텔레그램이 하나도 없으면 자동으로 켜지고,
    # 다른 채널과 함께 쓰려면 ISSUE_NOTIFY=true, 끄려면 ISSUE_NOTIFY=false
    in_actions = all(os.environ.get(k) for k in ("GITHUB_ACTIONS", "GITHUB_TOKEN", "GITHUB_REPOSITORY"))
    flag = os.environ.get("ISSUE_NOTIFY", "").strip().lower()
    if in_actions and (flag in ("1", "true", "yes") or (not channels and flag not in ("0", "false", "no"))):
        channels.append("github")
    return channels


# ---------- main ----------

def _deliver(channels: list[str], subject: str, digest: dict, date: datetime) -> list[str]:
    """채널마다 발송을 시도하고(하나가 실패해도 나머지는 계속), 성공한 채널 이름 목록을 돌려준다."""
    ok = []
    for ch in channels:
        try:
            if ch == "email":
                send_email(subject, render_html(digest, date), render_text(digest))
            elif ch == "telegram":
                send_telegram(render_telegram(digest, date))
            else:
                send_github_issue(subject, render_markdown(digest, date))
            print(f"발송 완료: {ch}")
            ok.append(ch)
        except Exception as err:  # noqa: BLE001
            print(f"[error] {ch} 발송 실패: {err}", file=sys.stderr)
    return ok


NO_CHANNEL_MSG = ("발송 채널이 설정되지 않았습니다. GitHub Actions에서 실행하면 GitHub 알림이 자동으로 쓰이고, "
                  "로컬에서는 이메일(SMTP_*, MAIL_TO) 또는 텔레그램(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID) 환경변수를 설정하세요.")


def _save_archive(path: Path, digest: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(digest, ensure_ascii=False, indent=1), encoding="utf-8")


def resend_archived(archive_dir: str, date_str: str = "") -> int:
    """보관된 브리핑을 다시 발송한다(수집·AI 없이, 몇 번이든 가능). date_str가 비어 있거나 'latest'면 가장 최근 것."""
    src = Path(archive_dir)
    date_str = (date_str or "").strip()
    if date_str in ("", "latest"):
        files = sorted(src.glob("*.json"))
        if not files:
            print("보관된 브리핑이 없어 재발송할 수 없습니다.", file=sys.stderr)
            return 1
        path = files[-1]
    else:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
            print(f"날짜 형식이 올바르지 않습니다: {date_str!r} (예: 2026-11-04)", file=sys.stderr)
            return 1
        path = src / f"{date_str}.json"
        if not path.exists():
            print(f"{date_str} 브리핑이 보관돼 있지 않습니다.", file=sys.stderr)
            return 1
    digest = json.loads(path.read_text(encoding="utf-8"))
    date = datetime.strptime(path.stem, "%Y-%m-%d")
    channels = configured_channels()
    if not channels:
        print(NO_CHANNEL_MSG, file=sys.stderr)
        return 2
    # 제목 머리를 '[뉴스 브리핑]'과 다르게 해서, 다음 날 중복 제거 기준(가장 최근 정규 브리핑)을 건드리지 않게 한다
    subject = f"[뉴스 브리핑·재발송] {date:%m/%d} {digest.get('headline', '')}"[:120]
    ok = _deliver(channels, subject, digest, date)
    print(f"재발송 {'완료' if ok else '실패'}: {path.name}")
    return 0 if ok else 1


RETRY_MIN_MINUTES = 170   # AI 재시도 사이 최소 간격(약 3시간). 무료 한도·상류 혼잡이 풀릴 시간을 주고 요청 낭비를 막음


def _retry_wait_minutes(saved: dict) -> int:
    """마지막 발송·재시도로부터 아직 기다려야 하는 분(0이면 지금 시도해도 됨). 시각 기록이 없으면 0."""
    ref = saved.get("last_retry_at") or saved.get("sent_at")
    if not ref:
        return 0
    try:
        t = datetime.fromisoformat(str(ref))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
    except ValueError:
        return 0
    elapsed = (datetime.now(timezone.utc) - t).total_seconds() / 60
    return max(0, int(RETRY_MIN_MINUTES - elapsed))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="발송 대신 digest.html로 저장")
    ap.add_argument("--no-llm", action="store_true", help="Claude 없이 헤드라인만")
    ap.add_argument("--config", default=str(CONFIG_PATH))
    ap.add_argument("--archive", metavar="DIR", help="오늘의 브리핑을 DIR/YYYY-MM-DD.json 으로 보관(웹사이트용). --dry-run과는 함께 쓰지 않음")
    ap.add_argument("--only-if-missing", action="store_true",
                    help="--archive와 함께: 오늘 브리핑이 이미 발송·보관돼 있으면 아무것도 하지 않음(예비 예약 실행용)")
    ap.add_argument("--retry-ai", action="store_true",
                    help="--only-if-missing과 함께: 오늘 브리핑이 AI 요약 없이(또는 일부만) 나갔다면 AI 요약을 한 번 더 시도(예비 실행용)")
    ap.add_argument("--resend", metavar="DIR", help="DIR에 보관된 브리핑을 다시 발송(수집·AI 없음)")
    ap.add_argument("--resend-date", default=os.environ.get("RESEND_DATE", ""), help="재발송할 날짜 YYYY-MM-DD (기본: 가장 최근)")
    args = ap.parse_args(argv)

    if args.resend:
        return resend_archived(args.resend, args.resend_date)

    today_path = Path(args.archive) / f"{datetime.now(KST):%Y-%m-%d}.json" if args.archive else None
    global DEDUPE_SKIP_TODAY
    DEDUPE_SKIP_TODAY = ""   # main을 여러 번 부르는 시험·재실행에서 이전 값이 남지 않게 매번 초기화
    retry_ai = False
    saved: dict = {}
    if args.only_if_missing and today_path and today_path.exists():
        try:
            saved = json.loads(today_path.read_text(encoding="utf-8"))
            if saved.get("sent"):
                if (saved.get("ai") is False or saved.get("partial")) and args.retry_ai and provider_chain() and not args.no_llm:
                    wait = _retry_wait_minutes(saved)
                    if wait > 0:  # 직전 발송·시도 후 3시간이 안 지났으면 무료 한도를 아끼려고 이번엔 건너뜀(다음 예약 시각에 다시)
                        print(f"마지막 시도 후 {RETRY_MIN_MINUTES - wait}분밖에 안 지나 이번 AI 재시도는 건너뜁니다.")
                        return 0
                    # 아침 브리핑이 AI 요약 없이(한도 초과 등) 나갔다면 예비 시각에 AI 요약을 한 번 더 시도한다
                    retry_ai = True
                    print("아침 브리핑이 헤드라인 모드였습니다. AI 요약을 다시 시도합니다.")
                else:
                    print(f"오늘({today_path.stem}) 브리핑이 이미 발송돼 예비 실행은 건너뜁니다.")
                    return 0
        except (OSError, ValueError):
            pass  # 깨진 보관 파일이면 새로 만든다
    if retry_ai:
        DEDUPE_SKIP_TODAY = f"{datetime.now(KST):%Y-%m-%d}"

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    articles = fetch_articles(config)
    print(f"수집된 기사: {len(articles)}건")
    if not articles:
        print("기사가 없어 발송하지 않습니다.", file=sys.stderr)
        return 1

    used_provider = ""
    chain = [] if args.no_llm else provider_chain()
    if not chain:
        digest = headlines_only(articles)
    else:
        digest, last_err = None, None
        used_provider = ""
        for round_no in range(1 + SECOND_PASS_ROUNDS):
            if round_no:  # 무료 모델의 '일시 과부하(503)·상류 제한(429)'은 몇 분 뒤 풀리는 경우가 많아, 같은 실행 안에서 한 번 더 시도
                print(f"[warn] AI 요약 전부 실패 → {SECOND_PASS_WAIT_SECONDS}초 뒤 한 번 더 시도합니다", file=sys.stderr)
                time.sleep(SECOND_PASS_WAIT_SECONDS)
            for provider in chain:  # 앞 공급자가 실패하면(한도·키·무료 티어 불가 등) 다음 공급자로
                try:
                    digest = summarize(articles, provider)
                    used_provider = provider
                    print(f"AI 요약 완료: {provider}")
                    break
                except Exception as err:
                    last_err = err
                    print(f"[warn] {provider} 요약 실패: {err}", file=sys.stderr)
            if digest is not None or isinstance(last_err, (QuotaExceeded, FreeTierUnavailable, ModelUnavailable)):
                break  # 성공했거나, 기다려도 풀리지 않는 실패(한도 소진·키·모델 없음)면 중단
        if digest is None:  # 모두 실패해도 오늘 메일은 보낸다
            print("[warn] 모든 AI 공급자가 실패해 헤드라인만 발송합니다", file=sys.stderr)
            if isinstance(last_err, ModelUnavailable):
                note = MODEL_NOTE
            elif isinstance(last_err, QuotaExceeded) or type(last_err).__name__ == "RateLimitError":
                note = QUOTA_NOTE
            elif isinstance(last_err, FreeTierUnavailable):
                note = NO_FREE_NOTE
            else:
                note = FAIL_NOTE
            digest = headlines_only(articles, headline=note)

    digest["outlets"] = outlets_by_region(articles)
    now = datetime.now(KST)
    digest["weather"] = fetch_weather()
    if used_provider and args.archive and now.weekday() == 6 and digest.get("ai") is not False and not digest.get("partial"):
        try:   # 일요일 편지에는 지난 한 주의 흐름을 한 번 더 묶어서 싣는다(실패해도 편지는 그대로)
            weekly = summarize_week(args.archive, now.date(), digest, used_provider)
            if weekly:
                digest["weekly"] = weekly
        except Exception as err:  # noqa: BLE001
            print(f"[warn] 이번 주 흐름을 만들지 못했습니다: {err}", file=sys.stderr)
    try:
        digest["markets"] = fetch_markets()
    except Exception as err:  # noqa: BLE001 - 시세 전체가 실패해도 편지는 그대로 보낸다
        print(f"[warn] 시장 숫자를 가져오지 못했습니다: {err}", file=sys.stderr)
        digest["markets"] = []
    digest["message"] = daily_message(now)
    digest["notices"] = collect_notices(now.date())
    digest["meta"] = {"articles": len(articles), "outlets": sum(len(v) for v in digest["outlets"].values()),
                      "failed_feeds": list(dict.fromkeys(FEED_FAILURES))}
    if retry_ai and (digest.get("ai") is False or digest.get("partial")):  # 다시 해도 온전한 AI 요약이 안 되면 중복 메일 없이 아침 브리핑을 그대로 둔다
        print("AI 요약 재시도도 실패해 아침 브리핑을 그대로 둡니다(추가 발송 없음). 약 3시간 뒤 다음 예약에서 다시 시도합니다.")
        if today_path and saved:
            try:  # 시도 시각을 남겨 다음 시도와 3시간 이상 벌어지게 함
                _save_archive(today_path, {**saved, "last_retry_at": datetime.now(timezone.utc).isoformat()})
            except OSError:
                pass
        return 0
    subject = f"[뉴스 브리핑] {now:%m/%d} {digest.get('headline', '')}"[:120]

    if args.dry_run:
        Path("digest.html").write_text(render_html(digest, now), encoding="utf-8")
        print("digest.html 저장 완료 (발송하지 않음)")
        for i, m in enumerate(render_telegram(digest, now), 1):
            print(f"--- 텔레그램 메시지 {i} ({len(m)}자) ---\n{m}")
        return 0

    if today_path:  # 발송 전에 먼저 보관(발송이 실패해도 웹사이트에는 남도록). 발송에 성공하면 sent=True로 다시 저장
        _save_archive(today_path, {**digest, "sent": False})
        print(f"보관 완료: {today_path}")

    channels = configured_channels()
    if not channels:
        print(NO_CHANNEL_MSG, file=sys.stderr)
        return 2
    ok = _deliver(channels, subject, digest, now)
    if today_path and ok:
        _save_archive(today_path, {**digest, "sent": True, "sent_at": datetime.now(timezone.utc).isoformat()})
    return 0 if len(ok) == len(channels) else 1


if __name__ == "__main__":
    sys.exit(main())
