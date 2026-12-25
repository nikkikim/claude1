import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pytest

import news_digest as nd

_REAL_REFINE = nd.refine_overviews
_REAL_WEATHER = nd.fetch_weather
_REAL_MARKETS = nd.fetch_markets


@pytest.fixture(autouse=True)
def _no_refine_by_default(monkeypatch):
    """대부분의 시험은 1차 요약만 본다. 2차(핵심 요약 재작성)는 전용 시험에서 _REAL_REFINE으로 따로 확인."""
    monkeypatch.setattr(nd, "refine_overviews", lambda digest, articles, provider: digest)
    monkeypatch.setattr(nd, "fetch_weather", lambda *a, **k: [])    # 시험 중 실제 날씨 서버에 접속하지 않음
    monkeypatch.setattr(nd, "fetch_markets", lambda *a, **k: [])    # 시험 중 실제 시세 서버에 접속하지 않음
    monkeypatch.setattr(nd, "SECOND_PASS_WAIT_SECONDS", 0)           # 2차 시도 전 대기를 실제로 하지 않음


def test_second_pass_when_all_ai_failed(monkeypatch, tmp_path):
    """(선택 기능: AI_SECOND_PASS_ROUNDS=1) 모든 모델이 일시 오류로 실패해도 같은 실행에서 한 번 더 시도해 성공하면 AI 요약이 나간다."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "SECOND_PASS_ROUNDS", 1)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "정치")])
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    good = {"headline": "두번째 성공", "sections": [{"topic": "정치", "overview": "핵심", "items": [
        {"title": "t", "summary": "s", "source": "A", "link": "https://ex.com/1"}]}]}
    calls = []

    def flaky(articles, provider):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("503 overloaded")
        return good
    monkeypatch.setattr(nd, "summarize", flaky)
    assert nd.main(["--dry-run"]) == 0
    assert len(calls) == 2 and "두번째 성공" in (tmp_path / "digest.html").read_text(encoding="utf-8")


def test_no_second_pass_when_quota_exhausted(monkeypatch, tmp_path):
    """한도 소진처럼 기다려도 풀리지 않는 실패는 재시도하지 않는다."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "정치")])
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    calls = []

    def over(*a, **k):
        calls.append(1)
        raise nd.QuotaExceeded("429")
    monkeypatch.setattr(nd, "summarize", over)
    assert nd.main(["--dry-run"]) == 0
    assert len(calls) == 1

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>새 기사</title><link>https://ex.com/a?utm_source=1</link>
<description>&lt;b&gt;본문&lt;/b&gt;</description><pubDate>Tue, 03 Nov 2026 01:00:00 GMT</pubDate></item>
<item><title>중복</title><link>https://ex.com/a?utm_source=2</link><pubDate>Tue, 03 Nov 2026 01:00:00 GMT</pubDate></item>
<item><title>오래된 기사</title><link>https://ex.com/old</link><pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>
</channel></rss>"""


def test_fetch_filters_old_and_dupes(tmp_path):
    f = tmp_path / "f.xml"
    f.write_text(RSS, encoding="utf-8")
    cfg = {"feeds": [{"name": "T", "url": str(f)}], "max_age_hours": 26}
    now = datetime(2026, 11, 3, 3, 0, tzinfo=timezone.utc)
    arts = nd.fetch_articles(cfg, now=now)
    assert [a.title for a in arts] == ["새 기사"]
    assert arts[0].summary == "본문"


def test_parse_json_handles_fences():
    assert nd.parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert nd.parse_json('설명 {"a": 1} 끝') == {"a": 1}


def test_render_escapes_html_and_unsafe_links():
    digest = {"headline": "<script>", "sections": [{"topic": "t", "items": [
        {"title": "<b>x</b>", "summary": "s", "source": "S", "link": "javascript:alert(1)"}]}]}
    out = nd.render_html(digest, datetime(2026, 11, 3))
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert "javascript:" not in out


def _big_digest(n=60):
    items = [{"title": f"제목{i} <&>", "summary": "요약 " * 40, "source": "S",
              "link": f"https://ex.com/{i}"} for i in range(n)]
    return {"headline": "h", "sections": [{"topic": "t", "items": items}]}


def test_telegram_messages_respect_limit_and_escape():
    msgs = nd.render_telegram(_big_digest(), datetime(2026, 11, 3))
    assert len(msgs) > 1
    assert all(len(m) <= 4096 for m in msgs)
    assert "&lt;&amp;&gt;" in msgs[0] and "<&>" not in msgs[0]


def test_telegram_unsafe_link_neutralised():
    d = {"headline": "h", "sections": [{"topic": "t", "items": [
        {"title": "x", "summary": "s", "source": "S", "link": "javascript:alert(1)"}]}]}
    assert "javascript:" not in nd.render_telegram(d, datetime(2026, 11, 3))[0]


def test_configured_channels(monkeypatch):
    for k in ("SMTP_USER", "SMTP_PASSWORD", "MAIL_TO", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(k, raising=False)
    assert nd.configured_channels() == []
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    assert nd.configured_channels() == ["telegram"]
    for k in ("SMTP_USER", "SMTP_PASSWORD", "MAIL_TO"):
        monkeypatch.setenv(k, "x")
    assert nd.configured_channels() == ["email", "telegram"]


def test_send_telegram_posts_to_each_chat(monkeypatch):
    sent = []

    class R:
        def __enter__(self): return self
        def __exit__(self, *a): pass

    monkeypatch.setattr(nd.urllib.request, "urlopen", lambda req, timeout=0: sent.append(req) or R())
    monkeypatch.setattr(nd.time, "sleep", lambda s: None)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1, 2")
    nd.send_telegram(["a", "b"])
    assert len(sent) == 4 and "botTOK/sendMessage" in sent[0].full_url


def _art(outlet, region, category):
    return nd.Article(outlet=outlet, region=region, category=category,
                      title="t", link="https://ex.com/" + outlet, summary="s", published=None)


def test_outlets_by_region_keeps_order_and_dedupes():
    arts = [_art("연합뉴스", "국내", "정치"), _art("BBC", "해외", "국제"),
            _art("연합뉴스", "국내", "경제"), _art("NYT", "해외", "국제")]
    assert nd.outlets_by_region(arts) == {"국내": ["연합뉴스"], "해외": ["BBC", "NYT"]}


def test_headlines_only_groups_by_category_in_fixed_order():
    arts = [_art("A", "국내", "정치·사회"), _art("B", "국내", "세계 이슈"), _art("C", "해외", "기타")]
    topics = [s["topic"] for s in nd.headlines_only(arts)["sections"]]
    assert topics == ["세계 이슈", "정치·사회", "기타"]


def test_render_html_lists_outlets():
    d = {"headline": "h", "sections": [], "outlets": {"국내": ["연합뉴스"], "해외": ["BBC", "NYT"]}}
    out = nd.render_html(d, datetime(2026, 11, 4))
    assert "참고한 신문사" in out and "BBC, NYT" in out and "2026년 11월 4일" in out


def test_pick_provider(monkeypatch):
    for k in ("LLM_PROVIDER", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert nd.pick_provider() == "none"
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    assert nd.pick_provider() == "gemini"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    assert nd.pick_provider() == "anthropic"
    monkeypatch.setenv("LLM_PROVIDER", "none")
    assert nd.pick_provider() == "none"


def test_gemini_call_sends_key_in_header_and_parses(monkeypatch):
    import io
    seen = {}
    body = {"candidates": [{"content": {"parts": [{"text": json.dumps(GOOD_DIGEST, ensure_ascii=False)}]}}]}

    class _Resp:
        def __enter__(self):
            return io.StringIO(json.dumps(body))

        def __exit__(self, *a):
            pass

    def fake_urlopen(req, timeout=0):
        seen["req"] = req
        return _Resp()

    monkeypatch.setattr(nd.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("GEMINI_API_KEY", "SECRETKEY")
    monkeypatch.setenv("GEMINI_MODEL", "m1")
    out = nd.summarize([_art("A", "국내", "정치")], "gemini")
    assert out["headline"] == "h" and out["sections"][0]["items"][0]["link"] == "https://ex.com/A"
    req = seen["req"]
    assert "SECRETKEY" not in req.full_url and "m1:generateContent" in req.full_url
    assert req.get_header("X-goog-api-key") == "SECRETKEY"


def test_main_falls_back_to_headlines_when_llm_fails(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "정치")])
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    def boom(*a, **k):
        raise RuntimeError("quota")
    monkeypatch.setattr(nd, "summarize", boom)
    assert nd.main(["--dry-run"]) == 0
    assert "헤드라인만" in (tmp_path / "digest.html").read_text(encoding="utf-8")
    assert "요약 실패" in capsys.readouterr().err


def test_fetch_caps_total_and_interleaves(tmp_path):
    def feed(name, n):
        items = "".join(f"<item><title>{name}{i}</title><link>https://ex.com/{name}{i}</link>"
                        f"<pubDate>Tue, 03 Nov 2026 01:00:00 GMT</pubDate></item>" for i in range(n))
        f = tmp_path / f"{name}.xml"
        f.write_text(f'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>{items}</channel></rss>',
                     encoding="utf-8")
        return {"outlet": name, "region": "국내", "category": "정치", "url": str(f)}
    cfg = {"feeds": [feed("A", 5), feed("B", 5)], "max_items_per_feed": 5,
           "max_total_articles": 4, "max_age_hours": 26}
    arts = nd.fetch_articles(cfg, now=datetime(2026, 11, 3, 3, 0, tzinfo=timezone.utc))
    assert [a.outlet for a in arts] == ["A", "B", "A", "B"]


def _gh_env(monkeypatch, **extra):
    for k in ("SMTP_USER", "SMTP_PASSWORD", "MAIL_TO", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
              "ISSUE_NOTIFY", "ISSUE_ASSIGNEES"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_TOKEN", "TOK")
    monkeypatch.setenv("GITHUB_REPOSITORY", "me/news")
    monkeypatch.setenv("GITHUB_REPOSITORY_OWNER", "me")
    for k, v in extra.items():
        monkeypatch.setenv(k, v)


def test_github_channel_auto_when_no_other_channel(monkeypatch):
    _gh_env(monkeypatch)
    assert nd.configured_channels() == ["github"]
    monkeypatch.setenv("ISSUE_NOTIFY", "false")
    assert nd.configured_channels() == []


def test_github_channel_not_auto_when_email_set_unless_forced(monkeypatch):
    _gh_env(monkeypatch, SMTP_USER="a", SMTP_PASSWORD="b", MAIL_TO="c")
    assert nd.configured_channels() == ["email"]
    monkeypatch.setenv("ISSUE_NOTIFY", "true")
    assert nd.configured_channels() == ["email", "github"]


def test_github_channel_off_outside_actions(monkeypatch):
    _gh_env(monkeypatch)
    monkeypatch.delenv("GITHUB_ACTIONS")
    assert nd.configured_channels() == []


def test_render_markdown_neutralises_mentions_and_markup():
    d = {"headline": "@elon says *hi*", "sections": [{"topic": "정치", "items": [
        {"title": "[x](http://evil) @bob #1", "summary": "<img src=x> a_b", "source": "S",
         "link": "https://ex.com/a(b)"}]}], "outlets": {"국내": ["연합뉴스"]}}
    md = nd.render_markdown(d, datetime(2026, 11, 4))
    assert "@bob" not in md and "@elon" not in md          # 멘션 무력화
    assert "[x](http://evil)" not in md                    # 제목 속 링크 문법 무력화
    assert "\\<img" in md and "\n<img" not in md and " <img" not in md   # < 앞에 \가 붙어 글자로만 표시됨
    assert "https://ex.com/a(b%29" in md                   # URL 속 ')' 가 링크를 깨지 않게 인코딩됨
    assert "참고한 신문사" in md and "### 정치" in md


def test_send_github_issue_payload_and_retry_without_assignee(monkeypatch):
    import io
    import urllib.error
    calls = []

    def fake_urlopen(req, timeout=0):
        payload = json.loads(req.data)
        calls.append(payload)
        if "assignees" in payload:
            raise urllib.error.HTTPError(req.full_url, 422, "bad", {}, io.BytesIO(b"invalid assignee"))

        class R:
            def __enter__(self): return self
            def __exit__(self, *a): pass
        return R()

    _gh_env(monkeypatch)
    monkeypatch.setattr(nd.urllib.request, "urlopen", fake_urlopen)
    nd.send_github_issue("제목", "본문")
    assert calls[0]["assignees"] == ["me"] and calls[0]["title"] == "제목"
    assert "assignees" not in calls[1]          # 422 → 담당자 없이 재시도


def _ov_digest():
    return {"headline": "h", "sections": [
        {"topic": "정치", "overview": "정치 <핵심> & 요약", "items": [
            {"title": "t1", "summary": "s1", "source": "S", "link": "https://ex.com/1"}]},
        {"topic": "경제", "items": [
            {"title": "t2", "summary": "s2", "source": "S", "link": "https://ex.com/2"}]},  # overview 없음
    ]}


def test_overview_block_is_at_top_in_every_format():
    d, day = _ov_digest(), datetime(2026, 11, 4)
    h = nd.render_html(d, day)
    assert "카테고리별 오늘의 핵심" in h and h.index("카테고리별 오늘의 핵심") < h.index("<h2")
    assert "정치 &lt;핵심&gt; &amp; 요약" in h and "<핵심>" not in h        # HTML 이스케이프
    t = nd.render_text(d)
    assert t.index("[카테고리별 오늘의 핵심]") < t.index("■ 정치")
    tg = nd.render_telegram(d, day)[0]
    assert tg.index("카테고리별 오늘의 핵심") < tg.index("■ 정치") and "&lt;핵심&gt;" in tg
    md = nd.render_markdown(d, day)
    assert md.index("카테고리별 오늘의 핵심") < md.index("### 정치") and "\\<핵심\\>" in md
    assert "경제 ·" not in t and "**경제** ·" not in md                      # overview 없는 카테고리는 생략


def test_no_overview_block_in_headlines_mode():
    d = nd.headlines_only([_art("A", "국내", "정치")])
    assert "카테고리별 오늘의 핵심" not in nd.render_html(d, datetime(2026, 11, 4))
    assert "카테고리별 오늘의 핵심" not in nd.render_markdown(d, datetime(2026, 11, 4))


def test_prompt_requires_overview_in_schema():
    assert '"overview"' in nd.SYSTEM_PROMPT and "overview를 반드시" in nd.SYSTEM_PROMPT


def _http_error(code, body):
    import io
    import urllib.error
    return urllib.error.HTTPError("http://x", code, "err", {}, io.BytesIO(body.encode()))


def _gemini_failing(monkeypatch, code, body):
    calls = []

    def fake_urlopen(req, timeout=0):
        calls.append(1)
        raise _http_error(code, body)

    monkeypatch.setattr(nd.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(nd.time, "sleep", lambda s: None)
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    return calls


def test_gemini_daily_quota_is_not_retried(monkeypatch):
    import pytest
    calls = _gemini_failing(monkeypatch, 429,
                            '{"error": {"message": "quota", "details": ["GenerateRequestsPerDayPerProjectPerModel-FreeTier"]}}')
    with pytest.raises(nd.QuotaExceeded):
        nd._call_gemini("s", "u")
    assert len(calls) == 1                     # 하루 한도는 기다려도 소용없으므로 즉시 포기


def test_gemini_minute_quota_is_retried_then_quota_error(monkeypatch):
    import pytest
    calls = _gemini_failing(monkeypatch, 429, '{"error": {"message": "Resource exhausted per minute"}}')
    with pytest.raises(nd.QuotaExceeded):
        nd._call_gemini("s", "u")
    assert len(calls) == 3                     # 분당 한도는 잠시 후 재시도


def test_gemini_free_tier_unavailable_is_detected(monkeypatch):
    import pytest
    _gemini_failing(monkeypatch, 403, '{"error": {"message": "The Gemini API free tier is not available for this project."}}')
    with pytest.raises(nd.FreeTierUnavailable):
        nd._call_gemini("s", "u")


def test_gemini_other_403_is_generic_error(monkeypatch):
    import pytest
    _gemini_failing(monkeypatch, 403, '{"error": {"message": "API key not valid"}}')
    with pytest.raises(RuntimeError) as ei:
        nd._call_gemini("s", "u")
    assert not isinstance(ei.value, (nd.QuotaExceeded, nd.FreeTierUnavailable))


def test_quota_exceeded_today_then_summary_returns_when_quota_refills(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "정치")])
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    for k in ("LLM_PROVIDER", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)

    # 1일차: 한도 초과 → 헤드라인만 + 이유 표시, 그래도 정상 종료(메일은 발송됨)
    def over(*a, **k):
        raise nd.QuotaExceeded("429")
    monkeypatch.setattr(nd, "summarize", over)
    assert nd.main(["--dry-run"]) == 0
    day1 = (tmp_path / "digest.html").read_text(encoding="utf-8")
    assert "한도·혼잡으로 응답하지 못해" in day1 and "카테고리별 오늘의 핵심" not in day1

    # 2일차: 한도가 다시 채워짐 → 별도 조치 없이 요약(핵심 블록 포함)이 돌아온다
    good = {"headline": "정상 요약", "sections": [{"topic": "정치", "overview": "핵심 흐름", "items": [
        {"title": "t", "summary": "s", "source": "A", "link": "https://ex.com/1"}]}]}
    monkeypatch.setattr(nd, "summarize", lambda articles, provider: good)
    assert nd.main(["--dry-run"]) == 0
    day2 = (tmp_path / "digest.html").read_text(encoding="utf-8")
    assert "정상 요약" in day2 and "카테고리별 오늘의 핵심" in day2 and "한도를 초과" not in day2


def test_free_tier_unavailable_note_in_digest(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "정치")])
    monkeypatch.setenv("GEMINI_API_KEY", "x")

    def nofree(*a, **k):
        raise nd.FreeTierUnavailable("403")
    monkeypatch.setattr(nd, "summarize", nofree)
    assert nd.main(["--dry-run"]) == 0
    assert "무료 티어를 쓸 수 없어" in (tmp_path / "digest.html").read_text(encoding="utf-8")


def _a(outlet, region, category, title, summary=""):
    return nd.Article(outlet=outlet, region=region, category=category, title=title,
                      link=f"https://ex.com/{outlet}/{abs(hash(title))}", summary=summary, published=None)


def _titles(digest, topic):
    return [it["title"] for sec in digest["sections"] if sec["topic"] == topic for it in sec["items"]]


def test_focus_categories_come_first_with_art_prioritised():
    assert nd.CATEGORIES[:4] == ["세계 이슈", "경제·증시", "코인·금·환율", "문화예술"]
    assert nd.CATEGORY_LIMITS["문화예술"] >= nd.CATEGORY_LIMITS["정치·사회"]


def test_art_headlines_drop_gossip_and_reserve_domestic_slots():
    arts = [_a("ARTnews", "미국", "문화예술", f"Museum exhibition of painter {i}") for i in range(6)]
    arts += [_a("Hyperallergic", "미국", "문화예술", f"Gallery auction curator {i}") for i in range(6)]
    arts += [_a("뉴시스", "국내", "문화예술", "서울시립미술관 기획전 개막")]
    arts += [_a("매일경제", "국내", "문화예술", "한국 현대미술 50년 전시")]
    arts += [_a("연합뉴스", "국내", "문화예술", "리센느 신곡 멜론 1위 직행")]   # 연예 가십
    titles = _titles(nd.headlines_only(arts), "문화예술")
    assert "서울시립미술관 기획전 개막" in titles and "한국 현대미술 50년 전시" in titles   # 국내 슬롯 확보
    assert "리센느 신곡 멜론 1위 직행" not in titles                                      # 가십 제외
    assert len(titles) <= nd.CATEGORY_LIMITS["문화예술"]
    assert sum(t.startswith("Museum") for t in titles) <= 3                              # 한 매체 독식 방지


def test_economy_headlines_keep_market_news_and_drop_unrelated():
    arts = [_a("연합뉴스", "국내", "경제·증시", "스마트팩토리 설비 확대"),
            _a("한국경제", "국내", "경제·증시", "코스피 급락…환율 1400원 돌파"),
            _a("Bloomberg", "미국", "경제·증시", "Stocks slide as Fed signals higher rates")]
    titles = _titles(nd.headlines_only(arts), "경제·증시")
    assert "스마트팩토리 설비 확대" not in titles and len(titles) == 2


def test_crypto_news_in_any_feed_moves_to_coin_and_general_feeds_get_classified():
    arts = [_a("NYT", "미국", "IT·과학", "Binance says hackers plotted $6.3 billion crypto heist"),
            _a("CBS News", "미국", "종합", "Ceasefire talks resume as Russia strikes Ukraine"),
            _a("Fox News", "미국", "종합", "Local school board votes on bus routes")]
    d = nd.headlines_only(arts)
    assert any("Binance" in t for t in _titles(d, "코인·금·환율"))
    assert any("Ceasefire" in t for t in _titles(d, "세계 이슈"))
    assert any("school board" in t for t in _titles(d, "정치·사회"))
    assert "종합" not in [sec["topic"] for sec in d["sections"]]


def test_entry_time_parses_formats_feedparser_misses():
    utc = nd.timezone.utc
    assert nd._entry_time({"published": "2026-11-04T10:20:00+09:00"}) == datetime(2026, 11, 4, 1, 20, tzinfo=utc)
    assert nd._entry_time({"published": "Wed,4 Nov 2026 07:18:49 +0900"}) == datetime(2026, 11, 3, 22, 18, 49, tzinfo=utc)
    assert nd._entry_time({"updated": "2026-11-04 08:15:00"}) == datetime(2026, 11, 3, 23, 15, tzinfo=utc)  # 표기 없으면 KST
    assert nd._entry_time({}) is None


def _rss_file(tmp_path, name, items):
    body = "".join(f"<item><title>{t}</title><link>{l}</link><pubDate>{d}</pubDate></item>" for t, l, d in items)
    f = tmp_path / f"{name}.xml"
    f.write_text(f'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>{body}</channel></rss>',
                 encoding="utf-8")
    return str(f)


NOW = datetime(2026, 11, 4, 3, 0, tzinfo=timezone.utc)
D_NEW, D_36H, D_OLD = ("Wed, 04 Nov 2026 01:00:00 GMT", "Mon, 02 Nov 2026 15:00:00 GMT", "Fri, 30 Oct 2026 00:00:00 GMT")


def test_per_feed_age_and_item_overrides(tmp_path):
    url = _rss_file(tmp_path, "art", [("new", "https://ex.com/1", D_NEW), ("old-ish", "https://ex.com/2", D_36H),
                                      ("ancient", "https://ex.com/3", D_OLD)])
    base = {"outlet": "ARTnews", "region": "미국", "category": "문화예술", "url": url}
    short = nd.fetch_articles({"feeds": [base], "max_age_hours": 26}, now=NOW)
    long_ = nd.fetch_articles({"feeds": [{**base, "max_age_hours": 48}], "max_age_hours": 26}, now=NOW)
    capped = nd.fetch_articles({"feeds": [{**base, "max_age_hours": 48, "max_items": 1}]}, now=NOW)
    assert [a.title for a in short] == ["new"]
    assert [a.title for a in long_] == ["new", "old-ish"]       # 미술 매체는 더 긴 기간 허용
    assert len(capped) == 1


def test_same_story_with_jonghap_suffix_is_deduplicated(tmp_path):
    url = _rss_file(tmp_path, "y", [("北 미사일 도발(종합2보)", "https://ex.com/a", D_NEW),
                                    ("北 미사일 도발(종합)", "https://ex.com/b", D_NEW),
                                    ("[속보] 北 미사일 도발", "https://ex.com/c", D_NEW)])
    arts = nd.fetch_articles({"feeds": [{"outlet": "연합", "region": "국내", "category": "세계 이슈", "url": url}]}, now=NOW)
    assert len(arts) == 1


def test_scheduled_run_skips_links_from_previous_digest_but_manual_run_does_not(tmp_path, monkeypatch):
    import io
    issues = [{"title": "[뉴스 브리핑] 11/03 x", "body": "- **[어제 기사](https://ex.com/a?utm_source=1)** 요약"},
              {"title": "[뉴스 브리핑] 11/02 y", "body": "[더 옛날](https://ex.com/z)"},   # 최신 1개만 사용
              ]

    class _Resp:
        def __enter__(self): return io.StringIO(json.dumps(issues))
        def __exit__(self, *a): pass

    monkeypatch.setattr(nd.urllib.request, "urlopen", lambda req, timeout=0: _Resp())
    monkeypatch.setenv("GITHUB_REPOSITORY", "me/news")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    url = _rss_file(tmp_path, "d", [("어제 기사", "https://ex.com/a?utm_source=2", D_NEW), ("오늘 기사", "https://ex.com/b", D_NEW),
                                    ("더 옛날 기사", "https://ex.com/z", D_NEW)])
    cfg = {"feeds": [{"outlet": "A", "region": "국내", "category": "세계 이슈", "url": url}]}
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    assert [a.title for a in nd.fetch_articles(cfg, now=NOW)] == ["오늘 기사", "더 옛날 기사"]
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")      # 수동 실행은 전체 표시
    assert len(nd.fetch_articles(cfg, now=NOW)) == 3


def test_previous_digest_failure_is_non_fatal(monkeypatch):
    def boom(req, timeout=0):
        raise OSError("network")
    monkeypatch.setattr(nd.urllib.request, "urlopen", boom)
    monkeypatch.setenv("GITHUB_REPOSITORY", "me/news")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    assert nd.previous_digest_keys() == set()


def test_prompt_states_reader_focus_and_limits():
    for needle in ("예술가", "세계 이슈", "코인·금·환율", "문화예술", "국내와 해외", "아이돌"):
        assert needle in nd.SYSTEM_PROMPT
    assert "문화예술 8개" in nd.SYSTEM_PROMPT and "세계 이슈 7개" in nd.SYSTEM_PROMPT


def test_clean_summary_strips_bylines_but_keeps_normal_text():
    assert nd._clean_summary("(서울=연합뉴스) 전명훈 기자 = 북한이 4일 미사일을") == "북한이 4일 미사일을"
    assert nd._clean_summary("[서울=뉴시스] 박현주 미술전문 기자 = 회화는 어떤 의미를") == "회화는 어떤 의미를"
    assert nd._clean_summary("[서울=뉴시스]이수지 기자 = 전통 재료와") == "전통 재료와"
    assert nd._clean_summary("[블록미디어 함지현 기자] 미국 중간선거에서") == "미국 중간선거에서"
    assert nd._clean_summary("(카이로=연합뉴스) 김상훈 특파원 = 이란이") == "이란이"
    assert nd._clean_summary("Israel's president begins   talks") == "Israel's president begins talks"
    assert nd._clean_summary("일반 문장입니다. 기자 = 이 아닌 경우") == "일반 문장입니다. 기자 = 이 아닌 경우"


def test_clip_adds_ellipsis_only_when_truncated():
    assert nd._clip("짧은 글", 120) == "짧은 글"
    assert nd._clip("a" * 130, 120) == "a" * 120 + "…"


def test_footer_does_not_claim_ai_summary_in_headlines_mode():
    day = datetime(2026, 11, 4)
    heads = nd.headlines_only([_art("A", "국내", "세계 이슈")])
    assert heads["ai"] is False
    for out in (nd.render_html(heads, day), nd.render_markdown(heads, day)):
        assert "AI 요약 없이" in out and "AI가 자동 요약한" not in out
    ai = {"headline": "h", "sections": []}
    assert "AI가 자동 요약한" in nd.render_html(ai, day) and "AI가 자동 요약한" in nd.render_markdown(ai, day)


GOOD_DIGEST = {"headline": "h", "sections": [{"topic": "세계 이슈", "overview": "핵심", "items": [
    {"title": "t", "summary": "s", "source": "A", "link": "https://ex.com/A"}]}]}


def _or_fake(monkeypatch, outcomes, seen=None, sleeps=None):
    """모델 이름별로 정해 둔 결과(예외·응답 dict, 또는 그 목록)를 돌려주는 가짜 urlopen."""
    import io
    sleeps = [] if sleeps is None else sleeps

    def fake(req, timeout=0):
        payload = json.loads(req.data)
        if seen is not None:
            seen.append((req, payload))
        out = outcomes[payload["model"]]
        if isinstance(out, list):            # 호출할 때마다 앞에서부터 하나씩 사용(마지막 값은 계속 반복)
            out = out.pop(0) if len(out) > 1 else out[0]
        if isinstance(out, Exception):
            raise out

        class _R:
            def __enter__(self): return io.StringIO(json.dumps(out))
            def __exit__(self, *a): pass
        return _R()

    monkeypatch.setattr(nd.urllib.request, "urlopen", fake)
    monkeypatch.setattr(nd.time, "sleep", lambda sec: sleeps.append(sec))    # 재시도 대기를 실제로 하지 않음
    monkeypatch.setenv("OPENROUTER_API_KEY", "SECRET-OR-KEY")


def _chat(text):
    return {"choices": [{"message": {"content": text}}]}


def test_openrouter_success_sends_key_only_in_header(monkeypatch):
    seen = []
    _or_fake(monkeypatch, {"m1": _chat(json.dumps(GOOD_DIGEST, ensure_ascii=False))}, seen)
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    out = nd.summarize([_art("A", "국내", "세계 이슈")], "openrouter")
    assert out["sections"][0]["overview"] == "핵심"
    req, payload = seen[0]
    assert req.full_url == "https://openrouter.ai/api/v1/chat/completions"
    assert req.get_header("Authorization") == "Bearer SECRET-OR-KEY"
    assert "SECRET-OR-KEY" not in req.full_url and "SECRET-OR-KEY" not in json.dumps(payload)
    assert payload["messages"][0]["role"] == "system" and payload["max_tokens"] == 12000


def test_openrouter_falls_through_models_on_429_bad_json_and_empty(monkeypatch):
    seen = []
    _or_fake(monkeypatch, {
        "m1": _http_error(429, "rate limited"),
        "m2": _chat("죄송합니다. 요약할 수 없습니다."),                # JSON이 아님
        "m3": _chat(""),                                           # 빈 응답
        "m4": {"error": {"message": "provider down"}},             # 200이지만 에러만 있음
        "m5": _chat("```json\n" + json.dumps(GOOD_DIGEST, ensure_ascii=False) + "\n```"),
    }, seen)
    monkeypatch.setenv("OPENROUTER_MODELS", "m1,m2,m3,m4,m5")
    out = nd._call_openrouter("s", "u")
    assert json.loads(out.strip("`").split("\n", 1)[1].rsplit("```", 1)[0])["headline"] == "h"
    assert [p["model"] for _, p in seen] == ["m1", "m1", "m2", "m3", "m4", "m5"]   # m1은 429라 1회 재시도 후 포기


def test_openrouter_auth_error_stops_immediately(monkeypatch):
    import pytest
    seen = []
    _or_fake(monkeypatch, {"m1": _http_error(401, "invalid key"), "m2": _chat("{}")}, seen)
    monkeypatch.setenv("OPENROUTER_MODELS", "m1,m2")
    with pytest.raises(RuntimeError, match="401"):
        nd._call_openrouter("s", "u")
    assert len(seen) == 1                                          # 키 오류는 다른 모델을 시도하지 않음


def test_openrouter_all_rate_limited_raises_quota(monkeypatch):
    import pytest
    _or_fake(monkeypatch, {"m1": _http_error(429, "x"), "m2": _http_error(429, "y")})
    monkeypatch.setenv("OPENROUTER_MODELS", "m1,m2")
    with pytest.raises(nd.QuotaExceeded):
        nd._call_openrouter("s", "u")


def test_openrouter_defaults_are_free_models():
    assert all(m.endswith(":free") or m == "openrouter/free" for m in nd.OPENROUTER_DEFAULT_MODELS)


def test_provider_chain_order_and_explicit(monkeypatch):
    for k in ("LLM_PROVIDER", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert nd.provider_chain() == []
    monkeypatch.setenv("OPENROUTER_API_KEY", "o")
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    assert nd.provider_chain() == ["gemini", "openrouter"]
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    assert nd.provider_chain() == ["anthropic", "gemini", "openrouter"]
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    assert nd.provider_chain() == ["openrouter"]
    monkeypatch.setenv("LLM_PROVIDER", "none")
    assert nd.provider_chain() == []


def test_main_falls_over_from_gemini_to_openrouter(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "세계 이슈")])
    for k in ("LLM_PROVIDER", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("OPENROUTER_API_KEY", "o")
    tried = []

    def fake_summarize(articles, provider):
        tried.append(provider)
        if provider == "gemini":
            raise nd.FreeTierUnavailable("403")      # 지금 실제 상황: 구글 무료 티어 불가
        return GOOD_DIGEST
    monkeypatch.setattr(nd, "summarize", fake_summarize)
    assert nd.main(["--dry-run"]) == 0
    html_out = (tmp_path / "digest.html").read_text(encoding="utf-8")
    assert tried == ["gemini", "openrouter"]
    assert "카테고리별 오늘의 핵심" in html_out and "헤드라인만" not in html_out
    assert "AI 요약 완료: openrouter" in capsys.readouterr().out


def test_main_all_providers_fail_uses_last_error_note(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "세계 이슈")])
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("OPENROUTER_API_KEY", "o")

    def fake_summarize(articles, provider):
        raise nd.FreeTierUnavailable("403") if provider == "gemini" else nd.QuotaExceeded("429")
    monkeypatch.setattr(nd, "summarize", fake_summarize)
    assert nd.main(["--dry-run"]) == 0
    assert "한도·혼잡으로 응답하지 못해" in (tmp_path / "digest.html").read_text(encoding="utf-8")


def test_parse_json_ignores_trailing_text_and_second_object():
    # 실제 실패 사례: 첫 JSON 뒤에 군더더기가 붙어 'Extra data' 오류가 났음
    assert nd.parse_json('{"a": 1}\n{"b": 2}') == {"a": 1}
    assert nd.parse_json('```json\n{"a": 1}\n```\n\n참고: {이것은} 설명입니다') == {"a": 1}
    assert nd.parse_json('여기 결과입니다.\n{"a": {"b": [1, 2]}} 이상입니다.') == {"a": {"b": [1, 2]}}
    import pytest
    with pytest.raises(ValueError):
        nd.parse_json("JSON 없음")
    with pytest.raises(ValueError):
        nd.parse_json("{깨진 json")


def test_openrouter_accepts_response_with_trailing_garbage(monkeypatch):
    text = json.dumps(GOOD_DIGEST, ensure_ascii=False) + "\n\n위 요약은 기사 목록만 사용했습니다. {끝}"
    _or_fake(monkeypatch, {"m1": _chat(text)})
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    assert nd.summarize([_art("A", "국내", "세계 이슈")], "openrouter")["headline"] == "h"


def test_openrouter_slow_model_is_abandoned_and_next_model_used(monkeypatch):
    import io
    import time as _time
    monkeypatch.setattr(nd, "OPENROUTER_REQUEST_SECONDS", 0.2)
    calls = []

    def fake(req, timeout=0):
        model = json.loads(req.data)["model"]
        calls.append(model)
        if model == "slow":
            _time.sleep(1.5)      # 응답이 오지 않는 모델

        class _R:
            def __enter__(self): return io.StringIO(json.dumps(_chat(json.dumps(GOOD_DIGEST, ensure_ascii=False))))
            def __exit__(self, *a): pass
        return _R()
    monkeypatch.setattr(nd.urllib.request, "urlopen", fake)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("OPENROUTER_MODELS", "slow,fast")
    t0 = _time.monotonic()
    out = nd._call_openrouter("s", "u")
    assert calls == ["slow", "fast"] and json.loads(out)["headline"] == "h"
    assert _time.monotonic() - t0 < 1.2          # 느린 모델을 끝까지 기다리지 않음


def test_openrouter_logs_every_failed_model_with_reason(monkeypatch, capsys):
    import pytest
    _or_fake(monkeypatch, {"m1": _http_error(429, "limit"), "m2": _chat("그냥 글입니다"), "m3": _chat("")})
    monkeypatch.setenv("OPENROUTER_MODELS", "m1,m2,m3")
    with pytest.raises(RuntimeError):
        nd._call_openrouter("s", "u")
    err = capsys.readouterr().err
    for needle in ("m1", "HTTP 429", "m2", "형식 오류", "그냥 글입니다", "m3", "빈 응답"):
        assert needle in err                      # 모델별 원인이 모두 로그에 남는다


def test_openrouter_retries_same_model_on_temporary_429_then_succeeds(monkeypatch, capsys):
    sleeps, seen = [], []
    good = _chat(json.dumps(GOOD_DIGEST, ensure_ascii=False))
    _or_fake(monkeypatch, {"m1": [_http_error(429, "Rate limit exceeded: free-models-per-min"), good], "m2": good}, seen, sleeps)
    monkeypatch.setenv("OPENROUTER_MODELS", "m1,m2")
    out = nd._call_openrouter("s", "u")
    assert json.loads(out)["headline"] == "h"
    assert [p["model"] for _, p in seen] == ["m1", "m1"]              # 같은 모델로 재시도해서 성공(m2는 쓰지 않음)
    assert sleeps == list(nd.OPENROUTER_RETRY_WAITS)                  # 20초 대기
    assert "모델 사용: m1" in capsys.readouterr().out


def test_openrouter_gives_up_on_model_after_retry_then_moves_on(monkeypatch):
    sleeps, seen = [], []
    good = _chat(json.dumps(GOOD_DIGEST, ensure_ascii=False))
    _or_fake(monkeypatch, {"m1": _http_error(429, "limit"), "m2": good}, seen, sleeps)
    monkeypatch.setenv("OPENROUTER_MODELS", "m1,m2")
    nd._call_openrouter("s", "u")
    assert [p["model"] for _, p in seen] == ["m1", "m1", "m2"]        # m1은 2번 시도 후 포기
    assert len(sleeps) == 1


def test_openrouter_requests_turn_reasoning_off(monkeypatch):
    seen = []
    good = _chat(json.dumps(GOOD_DIGEST, ensure_ascii=False))
    _or_fake(monkeypatch, {"m1": good}, seen)
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    nd._call_openrouter("s", "u")
    assert seen[0][1]["reasoning"] == {"effort": "none"}              # 추론에 토큰을 다 쓰고 빈 응답이 나오는 문제 방지


def test_openrouter_retries_without_reasoning_option_if_model_rejects_it(monkeypatch):
    seen = []
    good = _chat(json.dumps(GOOD_DIGEST, ensure_ascii=False))
    import io

    def fake(req, timeout=0):
        payload = json.loads(req.data)
        seen.append(payload)
        if "reasoning" in payload:
            raise _http_error(400, '{"error":{"message":"reasoning effort none is not supported for this model"}}')

        class _R:
            def __enter__(self): return io.StringIO(json.dumps(good))
            def __exit__(self, *a): pass
        return _R()
    monkeypatch.setattr(nd.urllib.request, "urlopen", fake)
    monkeypatch.setattr(nd.time, "sleep", lambda sec: None)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    nd._call_openrouter("s", "u")
    assert ["reasoning" in p for p in seen] == [True, False]          # 같은 모델에 옵션만 빼고 재요청해 성공
    assert seen[0]["model"] == seen[1]["model"] == "m1"


def test_default_openrouter_models_are_free_verified_ones_only():
    ms = nd.OPENROUTER_DEFAULT_MODELS
    assert ms[0] == "nvidia/nemotron-3.5-super-vl:free"               # 실측(2026-12-25)에서 가장 빠르고 정상이던 모델이 1순위
    assert all(m.endswith(":free") or m == "openrouter/free" for m in ms)             # 무료 모델만(자동 라우터는 마지막 보루로 허용)
    assert ms[-1] == "openrouter/free" and ms.count("openrouter/free") == 1
    # 품질 불량(중국어 혼입·허위 서술)·추론 폭주·접근 불가·추론을 끌 수 없는 모델은 기본 목록에서 제외
    for bad in ("dots-studio/dots-3-note-preview:free", "thinkingmachines/inkling-small:free",
                "liquid/lfm-2.5-2.6b:free", "recursive/flint-v1.0:free", "stealth/crouton-alpha"):
        assert bad not in ms

def test_openrouter_empty_response_log_has_diagnostics(monkeypatch, capsys):
    import pytest
    empty = {"model": "nvidia/real-model", "usage": {"completion_tokens": 12000},
             "choices": [{"finish_reason": "length", "message": {"role": "assistant", "content": None, "reasoning": "..."}}]}
    _or_fake(monkeypatch, {"m1": empty})
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    with pytest.raises(RuntimeError):
        nd._call_openrouter("s", "u")
    err = capsys.readouterr().err
    for needle in ("빈 응답", "finish=length", "nvidia/real-model", "reasoning"):
        assert needle in err


def test_auth_errors_are_not_retried(monkeypatch):
    import pytest
    sleeps, seen = [], []
    _or_fake(monkeypatch, {"m1": _http_error(401, "bad key")}, seen, sleeps)
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    with pytest.raises(RuntimeError, match="401"):
        nd._call_openrouter("s", "u")
    assert len(seen) == 1 and sleeps == []


# ---------- AI 결과 검증(validate_digest) ----------

def _arts(n, outlet="A"):
    return [nd.Article(outlet=outlet, region="국내", category="세계 이슈", title=f"t{i}",
                       link=f"https://news.example/{outlet}/{i}", summary="s", published=None) for i in range(n)]


def _item(i, outlet="A", link=None):
    return {"title": f"t{i}", "summary": "s", "source": outlet, "link": link or f"https://news.example/{outlet}/{i}"}


def test_validate_drops_links_not_in_collected_articles():
    d = {"sections": [{"topic": "세계 이슈", "items": [_item(0), _item(1, link="https://evil.example/phish"),
                                                       _item(2, link="https://news.example/A/999")]}]}
    out = nd.validate_digest(d, _arts(3))
    assert [i["link"] for i in out["sections"][0]["items"]] == ["https://news.example/A/0"]   # 지어낸 링크 2개 제거


def test_validate_tolerates_query_string_and_trailing_slash_differences():
    arts = [nd.Article("A", "국내", "경제·증시", "t", "https://news.example/a/1?utm_source=rss", "s", None)]
    d = {"sections": [{"topic": "경제·증시", "items": [_item(1, link="https://news.example/a/1/")]}]}
    assert len(nd.validate_digest(d, arts)["sections"][0]["items"]) == 1


def test_validate_keeps_a_link_only_in_the_first_category():
    d = {"sections": [{"topic": "코인·금·환율", "items": [_item(0)]}, {"topic": "IT·과학", "items": [_item(0), _item(1)]}]}
    out = nd.validate_digest(d, _arts(2))
    assert [(s["topic"], len(s["items"])) for s in out["sections"]] == [("코인·금·환율", 1), ("IT·과학", 1)]


def test_validate_enforces_category_limits_and_drops_empty_sections():
    cap = nd.CATEGORY_LIMITS["IT·과학"]
    d = {"sections": [{"topic": "IT·과학", "items": [_item(i) for i in range(cap + 3)]},
                      {"topic": "스포츠", "items": [_item(900)]}]}                      # 스포츠는 유효 항목이 없음
    out = nd.validate_digest(d, _arts(cap + 3))
    assert len(out["sections"]) == 1 and len(out["sections"][0]["items"]) == cap


def test_validate_rejects_too_thin_answer_for_a_large_collection():
    import pytest
    d = {"sections": [{"topic": "세계 이슈", "items": [_item(0), _item(1)]}]}
    with pytest.raises(ValueError, match="부실"):
        nd.validate_digest(d, _arts(450))                     # 기사 450건인데 2개만 담은 응답은 거절
    nd.validate_digest(d, _arts(5))                            # 기사가 적을 땐 적게 담아도 정상


def test_validate_survives_malformed_structures():
    d = {"sections": ["문자열", {"topic": "세계 이슈", "items": ["x", None, _item(0)]}, None]}
    assert len(nd.validate_digest(d, _arts(1))["sections"][0]["items"]) == 1


def test_openrouter_moves_to_next_model_when_answer_has_only_fake_links(monkeypatch):
    seen = []
    fake = {"headline": "h", "sections": [{"topic": "세계 이슈", "items": [
        {"title": "t", "summary": "s", "source": "A", "link": "https://hallucinated.example/x"}]}]}
    _or_fake(monkeypatch, {"m1": _chat(json.dumps(fake)), "m2": _chat(json.dumps(GOOD_DIGEST, ensure_ascii=False))}, seen)
    monkeypatch.setenv("OPENROUTER_MODELS", "m1,m2")
    out = nd.summarize([_art("A", "국내", "세계 이슈")], "openrouter")
    assert [p["model"] for _, p in seen] == ["m1", "m2"]      # 링크가 전부 가짜인 모델의 답은 버리고 다음 모델 사용
    assert out["sections"][0]["items"][0]["link"] == "https://ex.com/A"


def test_prompt_has_anti_hallucination_rules_and_low_temperature(monkeypatch):
    for needle in ("승패나 원인을 추정하지", "예정", "덧붙이지 마세요", "한 카테고리에만"):
        assert needle in nd.SYSTEM_PROMPT
    seen = []
    _or_fake(monkeypatch, {"m1": _chat(json.dumps(GOOD_DIGEST, ensure_ascii=False))}, seen)
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    nd._call_openrouter("s", "u")
    assert seen[0][1]["temperature"] <= 0.1


def test_feeds_json_is_well_formed():
    cfg = json.loads((Path(__file__).resolve().parent.parent / "feeds.json").read_text(encoding="utf-8"))
    cats = set(nd.CATEGORIES) | {"종합"}
    regions = {"국내", "미국", "영국", "기타 해외"}
    urls = [f["url"] for f in cfg["feeds"]]
    assert len(urls) == len(set(urls)), "중복된 피드 주소가 있습니다"
    for f in cfg["feeds"]:
        assert f["outlet"] and f["url"].startswith(("http://", "https://"))
        assert f["category"] in cats and f["region"] in regions, f
        assert 0 < f.get("max_items", 1) <= 50 and 0 < f.get("max_age_hours", 1) <= 480
    arts = {f["outlet"] for f in cfg["feeds"]}
    assert {"The Art Newspaper", "ARTnews", "Hyperallergic", "Artforum", "Artnet News"} <= arts   # 미술 핵심 매체 포함


# ---------- 빠진 카테고리 보충 / 출처 제한 / 미술 발췌 확대 ----------

def _cat_arts():
    out = []
    for cat, outlet in (("세계 이슈", "W"), ("정치·사회", "P"), ("IT·과학", "T"), ("스포츠", "S")):
        out += [nd.Article(outlet, "국내", cat, f"{outlet}제목{i}", f"https://news.example/{outlet}/{i}", "발췌", None) for i in range(3)]
    return out


def test_missing_categories_are_backfilled_with_headlines_in_canonical_order(monkeypatch):
    arts = _cat_arts()
    ai = {"headline": "h", "sections": [{"topic": "세계 이슈", "overview": "핵심", "items": [
        {"title": "AI요약", "summary": "s", "source": "W", "link": "https://news.example/W/0"}]}]}   # 나머지 카테고리 누락
    monkeypatch.setattr(nd, "MIN_AI_ITEMS", 1)
    out = nd.backfill_missing_categories(nd.validate_digest(ai, arts), arts)
    topics = [s["topic"] for s in out["sections"]]
    assert topics == ["세계 이슈", "정치·사회", "IT·과학", "스포츠"]                 # 정해진 순서
    filled = {s["topic"]: s for s in out["sections"]}
    assert filled["스포츠"]["overview"].startswith("AI 요약에서 빠져")             # 보충된 곳은 그렇다고 표시
    assert filled["세계 이슈"]["items"][0]["title"] == "AI요약"                    # 원래 AI 결과는 그대로
    links = [it["link"] for s in out["sections"] for it in s["items"]]
    assert len(links) == len(set(links))                                          # AI가 쓴 기사와 중복되지 않음


def test_backfill_does_nothing_when_all_categories_present():
    ai = {"sections": [{"topic": c, "items": []} for c in nd.CATEGORIES]}
    assert nd.backfill_missing_categories(ai, _cat_arts()) is ai


def test_summarize_returns_all_categories_even_if_model_omits_some(monkeypatch):
    arts = _cat_arts()
    ai = {"headline": "h", "sections": [{"topic": "세계 이슈", "overview": "핵심", "items": [
        {"title": "t", "summary": "s", "source": "W", "link": "https://news.example/W/0"}]}]}
    monkeypatch.setattr(nd, "MIN_AI_ITEMS", 1)
    monkeypatch.setattr(nd, "_call_gemini", lambda system, user: json.dumps(ai, ensure_ascii=False))
    out = nd.summarize(arts, "gemini")
    assert [s["topic"] for s in out["sections"]] == ["세계 이슈", "정치·사회", "IT·과학", "스포츠"]


def test_validate_limits_sources_to_three():
    d = {"sections": [{"topic": "세계 이슈", "items": [dict(_item(0), source="가, 나, 다, 라, 마")]}]}
    assert nd.validate_digest(d, _arts(1))["sections"][0]["items"][0]["source"] == "가, 나, 다"


def test_prompt_demands_every_category_and_no_outside_knowledge():
    for needle in ("빠짐없이", "생략하지 말고", "지식으로 보충하지"):
        assert needle in nd.SYSTEM_PROMPT


def test_art_articles_use_longer_body_excerpt_but_other_categories_do_not(tmp_path):
    long_body = "본문 " + "가나다라마바사 " * 80
    xml = ('<?xml version="1.0"?><rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>t</title>'
           f'<item><title>art</title><link>https://ex.com/a</link><description>짧은 인용구</description>'
           f'<content:encoded><![CDATA[<p>{long_body}</p>]]></content:encoded><pubDate>{D_NEW}</pubDate></item></channel></rss>')
    f = tmp_path / "f.xml"
    f.write_text(xml, encoding="utf-8")
    art = nd.fetch_articles({"feeds": [{"outlet": "ARTnews", "region": "미국", "category": "문화예술", "url": str(f)}]}, now=NOW)[0]
    other = nd.fetch_articles({"feeds": [{"outlet": "X", "region": "미국", "category": "경제·증시", "url": str(f)}]}, now=NOW)[0]
    assert len(art.summary) > 200 and len(art.summary) <= nd.ART_EXCERPT_CHARS + 1     # 미술: 본문 앞부분(최대 320자)
    assert other.summary == "짧은 인용구"                                               # 그 외: 기존대로 RSS 요약


# ---------- 마무리 보완: 깨진 글자·근거 없는 숫자·국내 미술·2차 핵심 요약·모델 안내·실행 정보 ----------

def _art2(outlet="A", region="국내", category="세계 이슈", title="t", summary="s", link=None):
    return nd.Article(outlet=outlet, region=region, category=category, title=title,
                      link=link or f"https://ex.com/{outlet}", summary=summary, published=None)


def _digest(items, topic="세계 이슈", overview="핵심 요약입니다 충분히 길게 씁니다", headline="h"):
    return {"headline": headline, "sections": [{"topic": topic, "overview": overview, "items": items}]}


def _it(link, title="제목", summary="요약", source="A"):
    return {"title": title, "summary": summary, "source": source, "link": link}


def test_garbled_detection_allows_parenthesized_original_names_and_single_hanja():
    assert nd._garbled("미국과 中国国家主席 회담")
    assert nd._garbled("ヤヨイ 쿠사마 전시")
    assert not nd._garbled("무라카미 다카시(村上隆) 개인전")
    assert not nd._garbled("美·中 정상회담, 北 미사일")


def test_validate_drops_garbled_item_and_rejects_when_many():
    arts = [_art2("A"), _art2("B"), _art2("C"), _art2("D")]
    items = [_it("https://ex.com/A"), _it("https://ex.com/B", title="中国国家主席 发表")]
    out = nd.validate_digest(_digest(items), arts[:2] and arts)
    assert [i["link"] for i in out["sections"][0]["items"]] == ["https://ex.com/A"]
    bad = [_it(f"https://ex.com/{x}", title="中国国家主席 发表") for x in "BCD"] + [_it("https://ex.com/A")]
    with pytest.raises(ValueError, match="한자·일본어"):
        nd.validate_digest(_digest(bad), arts)


def test_validate_blanks_overview_and_headline_with_invented_numbers():
    arts = [_art2("A", title="맨유 경기", summary="맨유가 경기를 치렀다")]
    items = [_it("https://ex.com/A", title="맨유 경기", summary="맨유가 경기를 치렀다")]
    out = nd.validate_digest(_digest(items, overview="맨유가 0-3으로 패했다", headline="맨유 0-3 패배"), arts)
    assert out["sections"][0]["overview"] == ""            # 근거 없는 점수 → 비움
    assert "0-3" not in out["headline"] and out["headline"]
    ok = nd.validate_digest(_digest(items, overview="맨유가 2026년 경기를 치렀다"), arts)
    assert ok["sections"][0]["overview"]                   # 연도는 허용


def test_validate_accepts_numbers_found_in_source_article():
    arts = [_art2("A", title="지수", summary="코스피 2,650선 마감")]
    items = [_it("https://ex.com/A", title="지수", summary="코스피 마감")]
    out = nd.validate_digest(_digest(items, topic="경제·증시", overview="코스피가 2650선에서 마감했다"), arts)
    assert out["sections"][0]["overview"]


def _art_dom(i, outlet="국내매체", category="문화예술", title=None):
    return _art2(outlet, "국내", category, title or f"전시 개최 미술관 {i}", "미술관 전시 작가", f"https://dom.example/{i}")


def test_ensure_domestic_art_adds_domestic_when_ai_picked_only_foreign():
    arts = [_art2("ARTnews", "미국", "문화예술", "Exhibition", "museum exhibition artist", "https://f.example/1")] + \
           [_art_dom(i, outlet=f"매체{i}") for i in range(5)]
    d = _digest([_it("https://f.example/1")], topic="문화예술")
    out = nd.ensure_domestic_art(d, arts)
    links = [i["link"] for i in out["sections"][0]["items"]]
    assert links[0] == "https://f.example/1"
    assert sum(1 for l in links if l.startswith("https://dom.example/")) == nd.MIN_DOMESTIC_ART


def test_ensure_domestic_art_noop_when_enough_and_trims_foreign_when_full():
    arts = [_art_dom(i, outlet=f"매체{i}") for i in range(5)]
    enough = _digest([_it(f"https://dom.example/{i}") for i in range(3)], topic="문화예술")
    assert nd.ensure_domestic_art(enough, arts) is enough
    foreign = [_art2(f"F{i}", "미국", "문화예술", f"f{i}", "x", f"https://f.example/{i}") for i in range(8)]
    full = _digest([_it(f"https://f.example/{i}") for i in range(8)], topic="문화예술")
    out = nd.ensure_domestic_art(full, foreign + arts)
    items = out["sections"][0]["items"]
    assert len(items) <= nd.CATEGORY_LIMITS["문화예술"]
    assert sum(1 for i in items if i["link"].startswith("https://dom.example/")) == 3


def test_ensure_domestic_art_creates_section_in_order():
    arts = [_art_dom(i, outlet=f"매체{i}") for i in range(4)] + [_art2("A")]
    d = _digest([_it("https://ex.com/A")])
    out = nd.ensure_domestic_art(d, arts)
    assert [s["topic"] for s in out["sections"]] == ["세계 이슈", "문화예술"]


def test_prompt_requires_domestic_art():
    assert "국내(한국) 매체의 국내 소식을 최소 3건" in nd.SYSTEM_PROMPT


def _refine_setup(monkeypatch, response):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    calls = []

    def fake(system, user, check=None, budget=None, request_seconds=None):
        calls.append((system, user, budget))
        if isinstance(response, Exception):
            raise response
        check(response)
        nd.LAST_MODEL_USED = "REFINE-MODEL"
        return response
    monkeypatch.setattr(nd, "_call_openrouter", fake)
    return calls


def test_refine_overviews_rewrites_from_final_items_only(monkeypatch):
    arts = [_art2("A", summary="s")]
    d = _digest([_it("https://ex.com/A", title="제목", summary="요약")])
    resp = json.dumps({"overviews": {"세계 이슈": "새로 쓴 핵심 요약입니다. 항목만 근거로 합니다."}}, ensure_ascii=False)
    calls = _refine_setup(monkeypatch, resp)
    nd.LAST_MODEL_USED = "FIRST-MODEL"
    out = _REAL_REFINE(d, arts, "openrouter")
    assert out["sections"][0]["overview"].startswith("새로 쓴")
    assert "제목 – 요약" in calls[0][1] and calls[0][2] == nd.REFINE_BUDGET_SECONDS
    assert nd.LAST_MODEL_USED == "FIRST-MODEL"            # 1차에 쓴 모델 이름이 유지됨


def test_refine_overviews_failure_keeps_first_pass(monkeypatch):
    arts = [_art2("A")]
    d = _digest([_it("https://ex.com/A")])
    _refine_setup(monkeypatch, RuntimeError("boom"))
    assert _REAL_REFINE(d, arts, "openrouter") == d


def test_refine_overviews_rejects_invented_numbers_and_skips_backfilled(monkeypatch):
    arts = [_art2("A"), _art2("B", category="스포츠")]
    d = {"headline": "h", "sections": [
        {"topic": "세계 이슈", "overview": "원래 요약입니다 충분히 길게", "items": [_it("https://ex.com/A", summary="요약")]},
        {"topic": "스포츠", "overview": "보충", "backfilled": True, "items": [_it("https://ex.com/B")]}]}
    resp = json.dumps({"overviews": {"세계 이슈": "맨유가 0-3으로 패배했다고 합니다 정말로요",
                                     "스포츠": "스포츠 새 요약인데 쓰이면 안 됩니다 절대"}}, ensure_ascii=False)
    _refine_setup(monkeypatch, resp)
    out = _REAL_REFINE(d, arts, "openrouter")
    assert out["sections"][0]["overview"] == "원래 요약입니다 충분히 길게"
    assert out["sections"][1]["overview"] == "보충"


def test_refine_skipped_when_run_is_already_long(monkeypatch):
    calls = _refine_setup(monkeypatch, "{}")
    monkeypatch.setattr(nd, "_RUN_START", nd.time.monotonic() - nd.REFINE_DEADLINE - 1)
    d = _digest([_it("https://ex.com/A")])
    assert _REAL_REFINE(d, [_art2("A")], "openrouter") is d and not calls


def test_summarize_runs_refine_and_records_model(monkeypatch):
    _or_fake(monkeypatch, {"m1": _chat(json.dumps(GOOD_DIGEST, ensure_ascii=False))})
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    monkeypatch.setattr(nd, "refine_overviews", lambda digest, a, p: {**digest, "refined": True})
    out = nd.summarize([_art("A", "국내", "세계 이슈")], "openrouter")
    assert out["refined"] and out["model"] == "m1"


def test_default_models_retry_nemotron_and_budget_fits_workflow():
    models = nd.OPENROUTER_DEFAULT_MODELS
    assert models[0] == models[1] and "nemotron-3.5-super-vl" in models[0] and len(models) == 5 and "gemma" in models[3] and "nemotron-3-ultra" not in "".join(models)   # 사라진 모델은 쓰지 않음
    assert nd.OPENROUTER_BUDGET_SECONDS + nd.OPENROUTER_REQUEST_SECONDS + \
        nd.REFINE_BUDGET_SECONDS + nd.REFINE_REQUEST_SECONDS + 150 < 20 * 60


def test_openrouter_404_moves_on_and_reports_model_unavailable(monkeypatch):
    seen = []
    _or_fake(monkeypatch, {"gone": _http_error(404, "No endpoints found for gone"),
                           "m2": _chat(json.dumps(GOOD_DIGEST, ensure_ascii=False))}, seen)
    monkeypatch.setenv("OPENROUTER_MODELS", "gone,m2")
    assert nd.summarize([_art("A", "국내", "세계 이슈")], "openrouter")["headline"] == "h"
    assert [p["model"] for _, p in seen][:2] == ["gone", "m2"]
    _or_fake(monkeypatch, {"gone": _http_error(404, "No endpoints found"), "gone2": _http_error(404, "x")})
    monkeypatch.setenv("OPENROUTER_MODELS", "gone,gone2")
    with pytest.raises(nd.ModelUnavailable, match="gone"):
        nd.summarize([_art("A", "국내", "세계 이슈")], "openrouter")


def test_main_model_unavailable_note_and_meta_line(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "세계 이슈")])
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "o")
    nd.FEED_FAILURES[:] = ["머니"]

    def fake_summarize(articles, provider):
        raise nd.ModelUnavailable("gone")
    monkeypatch.setattr(nd, "summarize", fake_summarize)
    assert nd.main(["--dry-run"]) == 0
    out = (tmp_path / "digest.html").read_text(encoding="utf-8")
    assert "OPENROUTER_MODELS" in out and "AI 요약 없음" in out and "읽지 못한 매체: 머니" in out
    nd.FEED_FAILURES.clear()


def test_meta_line_in_html_and_markdown():
    d = {"headline": "h", "sections": [], "model": "nvidia/nemotron-3-ultra-550b-a55b:free",
         "meta": {"articles": 400, "outlets": 90, "failed_feeds": ["A", "B"]}}
    day = datetime(2026, 11, 5)
    for out in (nd.render_html(d, day), nd.render_markdown(d, day)):
        assert "기사 400건" in out and "매체 90곳" in out and "nemotron-3-ultra-550b-a55b" in out
        assert ":free" not in out and "읽지 못한 매체: A, B" in out
    assert nd._meta_line({"headline": "h"}) == ""


def test_fetch_records_failed_feeds(tmp_path):
    good = tmp_path / "g.xml"
    good.write_text(RSS, encoding="utf-8")
    cfg = {"feeds": [{"outlet": "Good", "url": str(good)},
                     {"outlet": "Broken", "url": str(tmp_path / "missing.xml")}], "max_age_hours": 26}
    nd.fetch_articles(cfg, now=datetime(2026, 11, 3, 3, 0, tzinfo=timezone.utc))
    assert nd.FEED_FAILURES == ["Broken"]


def test_workflow_has_concurrency_and_feeds_drop_flaky_outlet():
    wf = (Path(__file__).resolve().parent.parent / ".github/workflows/daily-news.yml").read_text(encoding="utf-8")
    assert "concurrency:" in wf and "cancel-in-progress: false" in wf
    feeds = json.loads((Path(__file__).resolve().parent.parent / "feeds.json").read_text(encoding="utf-8"))
    assert "머니투데이" not in [f["outlet"] for f in feeds["feeds"]]


# ---------- 날씨 · 오늘의 한마디 · 점수 검증 ----------

SEOUL_RAW = {"current": {"time": "2026-11-04T14:45", "temperature_2m": 17.0, "weather_code": 2},
             "daily": {"time": ["2026-11-03", "2026-11-04", "2026-11-05"], "weather_code": [3, 3, 53],
                       "temperature_2m_max": [15.5, 17.0, 15.8], "temperature_2m_min": [5.4, 7.0, 9.4],
                       "precipitation_sum": [0.0, 0.0, 1.3], "precipitation_probability_max": [37, 0, 47],
                       "snowfall_sum": [0.0, 0.0, 0.0]}}


def test_parse_weather_compares_with_yesterday():
    w = nd.parse_weather("서울", SEOUL_RAW)
    assert w["sky"] == "흐림" and w["lo"] == "7°" and w["hi"] == "17°" and w["now"] == "17°"
    assert w["mood"] == "어제와 비슷함" and w["diff"] == "최고 +2°, 최저 +2°"   # 평균 +1.55° → 2° 미만이라 '비슷함'
    assert w["tomorrow"] == "이슬비 9°/16°"
    warm = {**SEOUL_RAW, "daily": {**SEOUL_RAW["daily"], "temperature_2m_max": [10.0, 17.0, 15.8], "temperature_2m_min": [2.0, 7.0, 9.4]}}
    assert nd.parse_weather("서울", warm)["mood"] == "어제보다 따뜻함"


def test_parse_weather_precip_snow_and_mood_variants():
    import copy
    raw = copy.deepcopy(SEOUL_RAW)
    raw["daily"]["precipitation_sum"][1] = 6.2
    raw["daily"]["precipitation_probability_max"][1] = 80
    assert "비 예보(강수확률 80%, 약 6.2mm)" == nd.parse_weather("서울", raw)["precip"]
    raw["daily"]["snowfall_sum"][1] = 2.5
    assert nd.parse_weather("서울", raw)["precip"].startswith("눈 예보")
    raw["daily"]["temperature_2m_max"][1] = 8.0
    raw["daily"]["temperature_2m_min"][1] = 1.0
    w = nd.parse_weather("서울", raw)
    assert w["mood"] == "어제보다 쌀쌀함" and "−" in w["diff"]
    raw["daily"]["time"] = ["2026-11-02", "2026-11-03", "2026-11-04"]
    assert nd.parse_weather("서울", {**raw, "current": {"time": "2026-11-09T01:00"}}) is None


def test_fetch_weather_survives_failures(monkeypatch):
    monkeypatch.setattr(nd.time, "sleep", lambda s: None)
    calls = []

    def boom(req, timeout=0):
        calls.append(1)
        raise OSError("down")
    monkeypatch.setattr(nd.urllib.request, "urlopen", boom)
    assert _REAL_WEATHER() == [] and len(calls) == 6        # 도시마다 2번 시도 후 포기, 예외 없음


def test_weather_and_message_render_everywhere():
    w = nd.parse_weather("서울", SEOUL_RAW)
    la = {**w, "city": "LA", "date": "2026-11-03"}
    d = {"headline": "h", "sections": [], "weather": [w, la], "message": {"ko": "오늘도 힘내요", "en": "Keep going <today>"}}
    day = datetime(2026, 11, 4)
    for out in (nd.render_html(d, day), nd.render_markdown(d, day), nd.render_text(d), "\n".join(nd.render_telegram(d, day))):
        assert "서울" in out and "LA" in out and "오늘도 힘내요" in out and "Keep going" in out
        assert "(현지 11/3일)" in out
    assert "&lt;today&gt;" in nd.render_html(d, day) and "<today>" not in nd.render_html(d, day)
    md = nd.render_markdown(d, day)
    assert md.index("오늘의 날씨") < md.index("오늘의 한마디")
    assert nd._weather_cards({}) == [] and "오늘의 날씨" not in nd.render_html({"headline": "h", "sections": []}, day)


def test_weather_is_placed_above_core_summary():
    d = {"headline": "h", "sections": [{"topic": "세계 이슈", "overview": "핵심입니다", "items": []}],
         "weather": [nd.parse_weather("서울", SEOUL_RAW)], "message": nd.daily_message(datetime(2026, 11, 4))}
    day = datetime(2026, 11, 4)
    for out in (nd.render_html(d, day), nd.render_markdown(d, day)):
        assert out.index("오늘의 날씨") < out.index("오늘의 한마디") < out.index("카테고리별 오늘의 핵심")


def test_daily_messages_pool_is_huge_and_never_repeats_for_decades():
    import math
    import daily_messages as dm
    assert dm.TOTAL >= 60000 and math.gcd(dm.STRIDE, dm.TOTAL) == 1      # 서로소 → TOTAL일 동안 반복 없음
    base = datetime(2026, 11, 4).toordinal()
    days = 365 * 100
    seen = {dm.message_for(base + i)["ko"] for i in range(days)}
    assert len(seen) == days                                                # 100년간 같은 문장 0번
    a, b = nd.daily_message(datetime(2026, 11, 4)), nd.daily_message(datetime(2026, 11, 5))
    assert a != b and set(a) == {"ko", "en"}


def test_daily_message_parts_are_clean_and_bilingual():
    import daily_messages as dm
    for part in (dm._A, dm._B, dm._C, dm.SINGLES):
        assert all(en.isascii() for _, en in part)
        assert all(bool(ko) == bool(en) for ko, en in part)                 # 한쪽만 비어 있는 조각 없음
    assert all(ko and en for ko, en in dm._A + dm._B)
    assert all(len(set(x)) == len(x) for x in (dm._A, dm._B, dm._C, dm.SINGLES))   # 조각이 겹치면 같은 문장이 반복됨
    for i in range(0, 4000, 7):
        m = dm.message_for(i)
        assert m["ko"].endswith(("요.", "요. ", "!", ".")) and m["en"].strip()
        assert "  " not in m["ko"] and "  " not in m["en"] and not m["ko"].endswith(" ")


def test_main_adds_weather_and_message(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "세계 이슈")])
    monkeypatch.setattr(nd, "fetch_weather", lambda: [nd.parse_weather("서울", SEOUL_RAW)])
    monkeypatch.setenv("LLM_PROVIDER", "none")
    assert nd.main(["--dry-run"]) == 0
    out = (tmp_path / "digest.html").read_text(encoding="utf-8")
    assert "오늘의 날씨" in out and "오늘의 한마디" in out


def test_validate_replaces_item_with_score_not_in_source():
    # 실제 사례: 원문은 '2-0으로 뒤지다 이긴' 경기인데 AI가 '0-3 패배'로 서술
    arts = [_art2("BBC", "영국", "스포츠", "A half-time speech - and a win to save Carrick's job?",
                  "At 2-0 down Carrick's position looked terminal - but will the win over Roma prove a turning point?",
                  "https://ex.com/mu")]
    bad = _it("https://ex.com/mu", title="맨유, 로마에 0-3 패배", summary="2-0 뒤진 뒤 승리", source="BBC")
    out = nd.validate_digest(_digest([bad], topic="스포츠"), arts)
    item = out["sections"][0]["items"][0]
    assert "0-3" not in item["title"] and item["title"].startswith("A half-time speech")
    good = _it("https://ex.com/mu", title="맨유, 2-0 열세 뒤 로마 격파", summary="2-0으로 뒤졌지만 승리", source="BBC")
    kept = nd.validate_digest(_digest([good], topic="스포츠"), arts)["sections"][0]["items"][0]
    assert kept["title"] == "맨유, 2-0 열세 뒤 로마 격파"


# ---------- 웹사이트(GitHub Pages) ----------

def _site_digest(headline="헤드라인 <b>"):
    return {"headline": headline, "ai": True, "sections": [{"topic": "세계 이슈", "overview": "핵심 요약입니다", "items": [
        {"title": "제목", "summary": "요약", "source": "A", "link": "https://ex.com/A"}]}],
        "weather": [], "message": {"ko": "한마디", "en": "A line"}, "meta": {"articles": 3, "outlets": 2, "failed_feeds": []}}


def test_main_archive_saves_json_but_not_in_dry_run(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "세계 이슈")])
    monkeypatch.setenv("LLM_PROVIDER", "none")
    assert nd.main(["--dry-run", "--archive", "arch"]) == 0
    assert not (tmp_path / "arch").exists()                      # 시험 실행은 보관하지 않음
    monkeypatch.setattr(nd, "send_github_issue", lambda *a: None)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    assert nd.main(["--archive", "arch"]) == 0
    files = list((tmp_path / "arch").glob("*.json"))
    assert len(files) == 1
    saved = json.loads(files[0].read_text(encoding="utf-8"))
    assert saved["sections"] and saved["message"]["ko"] and "meta" in saved


def test_build_site_writes_data_index_and_assets(tmp_path, monkeypatch):
    import build_site
    monkeypatch.setenv("GITHUB_REPOSITORY", "me/repo")
    monkeypatch.setenv("GITHUB_REF_NAME", "my-branch")
    src, out = tmp_path / "archive", tmp_path / "_site"
    src.mkdir()
    for day in ("2026-11-04", "2026-11-05", "2026-11-06"):
        (src / f"{day}.json").write_text(json.dumps(_site_digest(f"{day} 헤드라인"), ensure_ascii=False), encoding="utf-8")
    (src / "broken.json").write_text("{", encoding="utf-8")        # 이름이 날짜가 아닌 파일은 건너뜀
    (src / "2026-11-07.json").write_text("{깨짐", encoding="utf-8")  # 내용이 깨진 파일도 건너뜀
    assert build_site.build(src, out) == 3
    for name in ("index.html", "style.css", "app.js", "config.js"):
        assert (out / name).is_file()
    index = json.loads((out / "data" / "index.json").read_text(encoding="utf-8"))
    assert [x["d"] for x in index] == ["2026-11-06", "2026-11-05", "2026-11-04"]      # 최신순
    assert index[0]["h"] == "2026-11-06 헤드라인"
    day = json.loads((out / "data" / "2026-11-05.json").read_text(encoding="utf-8"))
    assert day["sections"][0]["items"][0]["link"] == "https://ex.com/A"
    cfg = (out / "config.js").read_text(encoding="utf-8")
    assert '"me/repo"' in cfg and '"my-branch"' in cfg and "daily-news.yml" in cfg
    html_ = (out / "index.html").read_text(encoding="utf-8")
    assert 'name="robots" content="noindex' in html_ and 'name="viewport"' in html_
    for ident in ("calGrid", "mailBtn", "mailDialog", "view"):                         # 화면 뼈대(달력·이메일 버튼)
        assert f'id="{ident}"' in html_


def test_build_site_empty_archive_and_rebuild_cleans_old_files(tmp_path):
    import build_site
    out = tmp_path / "_site"
    (out / "data").mkdir(parents=True)
    (out / "data" / "2000-01-01.json").write_text("{}", encoding="utf-8")                # 예전 잔여물
    assert build_site.build(tmp_path / "none", out) == 0
    assert json.loads((out / "data" / "index.json").read_text(encoding="utf-8")) == []
    assert not (out / "data" / "2000-01-01.json").exists()


def test_site_script_is_valid_and_never_uses_innerhtml():
    import shutil
    import subprocess
    root = Path(__file__).resolve().parent.parent / "site"
    js = (root / "app.js").read_text(encoding="utf-8")
    assert "innerHTML" not in js and "document.write" not in js and "eval(" not in js    # 기사 내용이 HTML로 해석되지 않게
    if shutil.which("node"):
        assert subprocess.run(["node", "--check", str(root / "app.js")], capture_output=True).returncode == 0


def test_resend_sends_archived_digest_without_fetching(monkeypatch, tmp_path):
    arch = tmp_path / "arch"
    arch.mkdir()
    (arch / "2026-11-03.json").write_text(json.dumps(_site_digest("옛날"), ensure_ascii=False), encoding="utf-8")
    (arch / "2026-11-04.json").write_text(json.dumps(_site_digest("최신"), ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: (_ for _ in ()).throw(AssertionError("수집하면 안 됨")))
    sent = []
    monkeypatch.setattr(nd, "send_github_issue", lambda title, body: sent.append((title, body)))
    for k in ("GITHUB_ACTIONS", "GITHUB_TOKEN", "GITHUB_REPOSITORY"):
        monkeypatch.setenv(k, "x")
    for k in ("SMTP_USER", "TELEGRAM_BOT_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    assert nd.main(["--resend", str(arch)]) == 0                          # 날짜를 안 주면 가장 최근
    assert "최신" in sent[-1][0] and sent[-1][0].startswith("[뉴스 브리핑·재발송] 11/04")
    assert nd.main(["--resend", str(arch), "--resend-date", "2026-11-03"]) == 0
    assert "옛날" in sent[-1][0] and len(sent) == 2                       # 여러 번 보낼 수 있음
    assert not sent[-1][0].startswith("[뉴스 브리핑]")                    # 다음 날 중복 제거 기준(정규 브리핑)과 구분
    for bad in ("2026-13-45x", "../etc/passwd", "2020-01-01"):
        assert nd.main(["--resend", str(arch), "--resend-date", bad]) == 1
    assert nd.main(["--resend", str(tmp_path / "empty")]) == 1
    monkeypatch.setenv("RESEND_DATE", "2026-11-03")
    assert nd.main(["--resend", str(arch)]) == 0 and "옛날" in sent[-1][0]


def test_archive_marks_sent_and_backup_run_skips_when_already_sent(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    fetches = []
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: fetches.append(1) or [_art("A", "국내", "세계 이슈")])
    monkeypatch.setenv("LLM_PROVIDER", "none")
    monkeypatch.setattr(nd, "send_github_issue", lambda *a: None)
    for k in ("GITHUB_ACTIONS", "GITHUB_TOKEN", "GITHUB_REPOSITORY"):
        monkeypatch.setenv(k, "x")
    today = nd.datetime.now(nd.KST).strftime("%Y-%m-%d")
    assert nd.main(["--archive", "arch", "--only-if-missing"]) == 0 and len(fetches) == 1     # 오늘 것이 없으면 정상 실행
    assert json.loads((tmp_path / "arch" / f"{today}.json").read_text(encoding="utf-8"))["sent"] is True
    assert nd.main(["--archive", "arch", "--only-if-missing"]) == 0 and len(fetches) == 1     # 이미 발송 → 건너뜀
    assert nd.main(["--archive", "arch"]) == 0 and len(fetches) == 2                          # 정규 실행은 항상 새로 발송


def test_failed_send_keeps_archive_unsent_so_backup_run_retries(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "세계 이슈")])
    monkeypatch.setenv("LLM_PROVIDER", "none")

    def boom(*a):
        raise RuntimeError("down")
    monkeypatch.setattr(nd, "send_github_issue", boom)
    for k in ("GITHUB_ACTIONS", "GITHUB_TOKEN", "GITHUB_REPOSITORY"):
        monkeypatch.setenv(k, "x")
    assert nd.main(["--archive", "arch"]) == 1
    saved = next((tmp_path / "arch").glob("*.json"))
    assert json.loads(saved.read_text(encoding="utf-8"))["sent"] is False        # 웹사이트에는 남지만 '미발송'으로 표시


def test_workflow_deploys_pages_with_minimal_permissions():
    wf = (Path(__file__).resolve().parent.parent / ".github/workflows/daily-news.yml").read_text(encoding="utf-8")
    for needle in ("actions/deploy-pages@v4", "actions/upload-pages-artifact@v3", "actions/configure-pages@v5",
                   "pages: write", "id-token: write", "--archive archive", "python build_site.py", "site_only",
                   "--resend archive", "resend_date", "--only-if-missing", 'cron: "30 22 * * *"', 'cron: "30 1 * * *"',
                   "daily-news-resend"):
        assert needle in wf
    top = wf.split("jobs:")[0]
    assert "contents: read" in top and "contents: write" not in top           # 쓰기 권한은 send 작업에만
    assert wf.count("contents: write") == 1


def test_issue_is_locked_after_creation_and_lock_failure_is_harmless(monkeypatch, capsys):
    import io
    import urllib.error
    calls = []

    class R:
        def __init__(self, data=b""): self.data = data
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self, *a): return self.data

    def fake(req, timeout=0):
        calls.append((req.get_method(), req.full_url))
        if req.get_method() == "POST":
            return R(b'{"number": 42}')
        if fake.fail:
            raise urllib.error.HTTPError(req.full_url, 403, "no", {}, io.BytesIO(b"forbidden"))
        return R()
    fake.fail = False
    _gh_env(monkeypatch)
    monkeypatch.setattr(nd.urllib.request, "urlopen", fake)
    nd.send_github_issue("t", "b")
    assert calls[-1] == ("PUT", "https://api.github.com/repos/me/news/issues/42/lock")
    assert "잠금 완료" in capsys.readouterr().out
    fake.fail = True
    nd.send_github_issue("t", "b")                          # 잠금이 실패해도 예외 없이 끝남(발송은 성공)
    assert "잠금 실패" in capsys.readouterr().err
    n = len(calls)
    monkeypatch.setenv("ISSUE_LOCK", "false")
    nd.send_github_issue("t", "b")
    assert len(calls) == n + 1                              # 끄면 POST만 하고 PUT 없음


# ---------- 6개월마다 하는 설정 알림 ----------

def test_interaction_limit_notice_window_and_cycle(monkeypatch):
    from datetime import date
    monkeypatch.delenv("INTERACTION_LIMIT_SET_ON", raising=False)          # 기본 기준일: 2026-11-05 → 만료 2027-05-05
    assert nd.interaction_limit_notice(date(2026, 11, 5)) is None
    assert nd.interaction_limit_notice(date(2027, 4, 20)) is None            # 15일 전: 아직 아님
    n = nd.interaction_limit_notice(date(2027, 4, 21))                       # 14일 전부터 알림
    assert n and "14일 뒤(2027년 5월 5일)" in n["lines"][0]
    text = " ".join(n["lines"])
    for needle in ("Settings", "Moderation options", "Interaction limits", "6 months", "INTERACTION_LIMIT_SET_ON", "2027-04-21", "off"):
        assert needle in text                                                # 구체적인 방법이 모두 들어 있음
    assert "끝났" in nd.interaction_limit_notice(date(2027, 6, 1))["lines"][0]    # 만료 후에도 날짜를 고칠 때까지 계속
    monkeypatch.setenv("INTERACTION_LIMIT_SET_ON", "2027-05-05")             # 갱신 후엔 사라지고 다음 주기는 6개월 뒤
    assert nd.interaction_limit_notice(date(2027, 6, 1)) is None
    assert nd.interaction_limit_notice(date(2027, 10, 22)) is not None
    monkeypatch.setenv("INTERACTION_LIMIT_SET_ON", "off")
    assert nd.interaction_limit_notice(date(2027, 6, 1)) is None
    monkeypatch.setenv("INTERACTION_LIMIT_SET_ON", "아무말")
    assert nd.interaction_limit_notice(date(2027, 6, 1)) is None             # 잘못된 값이어도 오류 없이 무시
    assert nd._add_months(date(2026, 8, 31), 6) == date(2027, 2, 28)         # 말일 보정


def test_notices_render_at_top_of_every_format():
    notice = {"title": "🔔 제목 <b>", "lines": ["설명입니다", "① 단계 하나"]}
    d = {"headline": "h", "sections": [], "notices": [notice], "weather": [nd.parse_weather("서울", SEOUL_RAW)]}
    day = datetime(2027, 4, 21)
    for out in (nd.render_html(d, day), nd.render_markdown(d, day), nd.render_text(d), "\n".join(nd.render_telegram(d, day))):
        assert "설명입니다" in out and "① 단계 하나" in out
        assert out.index("설명입니다") < out.index("서울")                  # 날씨보다 위
    assert "&lt;b&gt;" in nd.render_html(d, day) and "<b>" not in nd.render_html(d, day).split("🔔")[1].split("</div>")[0]
    assert "알림" not in nd.render_html({"headline": "h", "sections": []}, day)   # 알림이 없으면 아무것도 안 나옴


def test_main_includes_notice_when_due(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "세계 이슈")])
    monkeypatch.setenv("LLM_PROVIDER", "none")
    monkeypatch.setenv("INTERACTION_LIMIT_SET_ON", (nd.datetime.now(nd.KST).date() - nd.timedelta(days=175)).isoformat())
    assert nd.main(["--dry-run"]) == 0
    assert "이슈·댓글 제한" in (tmp_path / "digest.html").read_text(encoding="utf-8")
    monkeypatch.setenv("INTERACTION_LIMIT_SET_ON", "off")
    assert nd.main(["--dry-run"]) == 0
    assert "이슈·댓글 제한" not in (tmp_path / "digest.html").read_text(encoding="utf-8")


def test_workflow_passes_limit_and_lock_variables():
    wf = (Path(__file__).resolve().parent.parent / ".github/workflows/daily-news.yml").read_text(encoding="utf-8")
    assert "INTERACTION_LIMIT_SET_ON: ${{ vars.INTERACTION_LIMIT_SET_ON }}" in wf
    assert wf.count("ISSUE_LOCK: ${{ vars.ISSUE_LOCK }}") == 2          # 정규 발송과 재발송 모두


# ---------- 아침 브리핑이 헤드라인 모드였을 때 예비 시각에 AI 재시도 ----------

def _retry_env(monkeypatch, tmp_path, ai_saved):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    for k in ("LLM_PROVIDER", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    for k in ("GITHUB_ACTIONS", "GITHUB_TOKEN", "GITHUB_REPOSITORY"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setattr(nd, "fetch_weather", lambda *a, **k: [])
    today = nd.datetime.now(nd.KST).strftime("%Y-%m-%d")
    path = tmp_path / "arch" / f"{today}.json"
    path.parent.mkdir()
    path.write_text(json.dumps({**_site_digest("아침 헤드라인"), "ai": ai_saved, "sent": True}, ensure_ascii=False), encoding="utf-8")
    sent = []
    monkeypatch.setattr(nd, "send_github_issue", lambda title, body: sent.append(title))
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "세계 이슈")])
    return path, sent


def test_backup_run_retries_ai_when_morning_letter_was_headline_only(monkeypatch, tmp_path):
    path, sent = _retry_env(monkeypatch, tmp_path, ai_saved=False)
    monkeypatch.setattr(nd, "summarize", lambda articles, provider: {**GOOD_DIGEST, "ai": True, "model": "m"})
    assert nd.main(["--archive", "arch", "--only-if-missing"]) == 0 and sent == []        # --retry-ai가 없으면(08:30 예비) 건너뜀
    assert nd.main(["--archive", "arch", "--only-if-missing", "--retry-ai"]) == 0
    assert len(sent) == 1 and sent[0].startswith("[뉴스 브리핑]")              # 정규 제목 형식 → 내일 중복 제거 기준이 됨
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["ai"] is True and saved["sent"] is True and saved["headline"] == "h"   # 사이트에도 AI 버전으로 교체


def test_backup_retry_that_fails_again_sends_nothing_and_keeps_morning_letter(monkeypatch, tmp_path):
    path, sent = _retry_env(monkeypatch, tmp_path, ai_saved=False)

    def boom(articles, provider):
        raise nd.QuotaExceeded("429")
    monkeypatch.setattr(nd, "summarize", boom)
    assert nd.main(["--archive", "arch", "--only-if-missing", "--retry-ai"]) == 0
    assert sent == []
    assert json.loads(path.read_text(encoding="utf-8"))["headline"] == "아침 헤드라인"


def test_retry_waits_about_three_hours_between_attempts(monkeypatch, tmp_path):
    path, sent = _retry_env(monkeypatch, tmp_path, ai_saved=False)
    calls = []

    def boom(articles, provider):
        calls.append(1)
        raise RuntimeError("503")
    monkeypatch.setattr(nd, "summarize", boom)
    now = nd.datetime.now(nd.timezone.utc)
    base = json.loads(path.read_text(encoding="utf-8"))

    def put(**extra):
        path.write_text(json.dumps({**base, **extra}, ensure_ascii=False), encoding="utf-8")
    put(sent_at=(now - nd.timedelta(minutes=60)).isoformat())          # 1시간 전 발송 → 아직 이르다
    assert nd.main(["--archive", "arch", "--only-if-missing", "--retry-ai"]) == 0 and calls == []
    put(sent_at=(now - nd.timedelta(minutes=200)).isoformat())         # 3시간 넘게 지남 → 시도(실패해도 시각 기록)
    assert nd.main(["--archive", "arch", "--only-if-missing", "--retry-ai"]) == 0 and len(calls) == 1 and sent == []
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["headline"] == "아침 헤드라인" and saved.get("last_retry_at")
    assert nd.main(["--archive", "arch", "--only-if-missing", "--retry-ai"]) == 0 and len(calls) == 1   # 방금 시도했으니 또 건너뜀


def test_backup_run_skips_when_morning_letter_had_ai_or_no_ai_configured(monkeypatch, tmp_path):
    path, sent = _retry_env(monkeypatch, tmp_path, ai_saved=True)
    monkeypatch.setattr(nd, "summarize", lambda *a: (_ for _ in ()).throw(AssertionError("재시도하면 안 됨")))
    assert nd.main(["--archive", "arch", "--only-if-missing", "--retry-ai"]) == 0 and sent == []
    path.write_text(json.dumps({**_site_digest("x"), "ai": False, "sent": True}), encoding="utf-8")
    monkeypatch.delenv("OPENROUTER_API_KEY")                                  # AI 키가 아예 없으면 재시도해도 소용없음
    assert nd.main(["--archive", "arch", "--only-if-missing", "--retry-ai"]) == 0 and sent == []


def test_previous_digest_keys_can_skip_todays_issue(monkeypatch):
    import io
    today = nd.datetime.now(nd.KST)
    yesterday = today - nd.timedelta(days=1)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    issues = [
        {"title": "[뉴스 브리핑] 오늘", "created_at": today.astimezone(nd.timezone.utc).strftime(fmt), "body": "[a](https://ex.com/today)"},
        {"title": "[뉴스 브리핑] 어제", "created_at": yesterday.astimezone(nd.timezone.utc).strftime(fmt), "body": "[b](https://ex.com/yday)"},
    ]

    class R:
        def __enter__(self): return io.StringIO(json.dumps(issues))
        def __exit__(self, *a): pass
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(nd.urllib.request, "urlopen", lambda req, timeout=0: R())
    assert nd.previous_digest_keys() == {"https://ex.com/today"}
    monkeypatch.setattr(nd, "DEDUPE_SKIP_TODAY", today.strftime("%Y-%m-%d"))
    assert nd.previous_digest_keys() == {"https://ex.com/yday"}                   # 오늘 아침 브리핑은 제외하고 어제 것과만 비교


def test_fetch_drops_japanese_titles(tmp_path):
    rss = ("""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>生後6カ月で自分で食べる？</title><link>https://ex.com/jp</link><pubDate>Tue, 03 Nov 2026 01:00:00 GMT</pubDate></item>
<item><title>한국어 기사</title><link>https://ex.com/ko</link><pubDate>Tue, 03 Nov 2026 01:00:00 GMT</pubDate></item>
</channel></rss>""")
    f = tmp_path / "f.xml"
    f.write_text(rss, encoding="utf-8")
    arts = nd.fetch_articles({"feeds": [{"outlet": "T", "url": str(f)}], "max_age_hours": 48},
                             now=datetime(2026, 11, 3, 3, 0, tzinfo=timezone.utc))
    assert [a.title for a in arts] == ["한국어 기사"]


# ---------- AI 카테고리 ----------

def test_ai_category_is_configured_between_art_and_politics():
    assert nd.CATEGORIES[:5] == ["세계 이슈", "경제·증시", "코인·금·환율", "문화예술", "AI"]
    assert nd.CATEGORY_LIMITS["AI"] >= 6 and "AI" in nd.KEYWORDS
    assert "생성형 AI를 활용" in nd.SYSTEM_PROMPT and "벤치마크" in nd.SYSTEM_PROMPT and "'AI'" in nd.SYSTEM_PROMPT
    assert "벤치마크 점수" in nd.SYSTEM_PROMPT                               # 모델 정보를 지어내지 말라는 지시
    feeds = json.loads((Path(__file__).resolve().parent.parent / "feeds.json").read_text(encoding="utf-8"))["feeds"]
    ai = [f for f in feeds if f["category"] == "AI"]
    assert len(ai) >= 15 and {"OpenAI", "Anthropic", "Google DeepMind", "AI타임스", "EdSurge"} <= {f["outlet"] for f in ai}
    first_general = next(i for i, f in enumerate(feeds) if f["category"] == "IT·과학")
    assert all(feeds.index(f) < first_general for f in ai)                  # AI 전문 피드가 일반 IT 피드보다 먼저(같은 기사는 AI로 분류되게)


def test_ai_keyword_scoring_avoids_false_positives():
    def sc(title, summary=""):
        return nd.topic_score("AI", nd.Article("X", "미국", "IT·과학", title, "https://e/x", summary, None))
    assert sc("OpenAI releases GPT-5 benchmark results") >= 6
    assert sc("생성형AI 교육 활용 사례") >= 3 and sc("AI가 바꾸는 교실") >= 3
    assert sc("He said the train was late again", "maintain the plan") == 0     # said/again/maintain 속 'ai'에 반응하지 않음
    assert sc("Painting exhibition opens at the gallery") == 0


def test_headline_mode_moves_general_ai_articles_into_ai_and_prefers_primary_sources():
    arts = [nd.Article("The Verge", "미국", "IT·과학", "Anthropic launches new Claude model with benchmark gains", "https://e/1", "", None),
            nd.Article("The Verge", "미국", "IT·과학", "AMD earnings beat expectations", "https://e/2", "", None),
            nd.Article("Wired AI", "미국", "AI", "Some AI chatbot story about chatbots and models", "https://e/3", "", None),
            nd.Article("OpenAI", "미국", "AI", "Heimstaden changes real estate management", "https://e/4", "", None)]
    d = nd.headlines_only(arts)
    topics = {s["topic"]: [i["link"] for i in s["items"]] for s in d["sections"]}
    assert "https://e/1" in topics["AI"] and "https://e/2" not in topics.get("AI", [])    # AI 핵심어가 있는 IT 기사만 AI로
    assert topics["AI"].index("https://e/4") >= 0                                          # 공식 발표는 키워드가 없어도 포함
    assert [s["topic"] for s in d["sections"]].index("AI") < [s["topic"] for s in d["sections"]].index("IT·과학")


def test_ai_items_with_invented_percentages_fall_back_to_source_text():
    arts = [_art2("TechCrunch AI", "미국", "AI", "New model tops leaderboard", "The model scores 87.5 on a coding test, up 12 percent.", "https://ex.com/m")]
    bad = _it("https://ex.com/m", title="새 모델이 리더보드 1위", summary="코딩 점수 91.2점, 15% 향상", source="TechCrunch AI")
    out = nd.validate_digest(_digest([bad], topic="AI"), arts)["sections"][0]["items"][0]
    assert out["title"] == "New model tops leaderboard"                                     # 근거 없는 수치 → 원문으로 대체
    good = _it("https://ex.com/m", title="새 모델이 리더보드 1위", summary="코딩 점수 87.5, 12% 향상", source="TechCrunch AI")
    assert nd.validate_digest(_digest([good], topic="AI"), arts)["sections"][0]["items"][0]["title"] == "새 모델이 리더보드 1위"
    econ = nd.validate_digest(_digest([_it("https://ex.com/m", summary="점수 91.2")], topic="경제·증시"), arts)
    assert econ["sections"][0]["items"][0]["summary"] == "점수 91.2"                        # 다른 카테고리는 이 검사를 하지 않음


def test_canonical_url_keeps_article_ids_but_drops_tracking():
    c = nd.canonical_url
    assert c("https://a.com/n?idxno=1&utm_source=x") == "https://a.com/n?idxno=1"
    assert c("https://a.com/n?idxno=1") != c("https://a.com/n?idxno=2")                     # 질의에 기사 번호가 있는 사이트
    assert c("https://a.com/n?utm_medium=rss&at_campaign=z") == "https://a.com/n"
    assert nd._link_key("https://A.com/n/?idxno=1&mod=rss") == "https://a.com/n?idxno=1"


def test_ai_excerpt_is_long_like_art():
    long_text = "가" * 600
    e = type("E", (dict,), {})(summary=long_text)
    assert len(nd._excerpt(e, "AI")) > 300 and len(nd._excerpt(e, "세계 이슈")) <= 201


# ---------- 2026-11-05 실측 실패 원인 대응 ----------

def test_upstream_429_moves_to_next_model_immediately_without_waiting(monkeypatch):
    sleeps, seen = [], []
    good = _chat(json.dumps(GOOD_DIGEST, ensure_ascii=False))
    _or_fake(monkeypatch, {"g": _http_error(429, "g is temporarily rate-limited upstream. Please retry shortly"), "n": good}, seen, sleeps)
    monkeypatch.setenv("OPENROUTER_MODELS", "g,n")
    assert json.loads(nd._call_openrouter("s", "u"))["headline"] == "h"
    assert [p["model"] for _, p in seen] == ["g", "n"] and sleeps == []      # 기다리지 않고 바로 다음 모델


def test_openrouter_attempt_is_capped_by_remaining_budget(monkeypatch):
    seen = []
    clock = {"t": 0.0}
    monkeypatch.setattr(nd.time, "monotonic", lambda: clock["t"])

    def fake_post(req, seconds):
        seen.append(round(seconds))
        clock["t"] += seconds                      # 매번 주어진 시간을 다 쓰고 시간 초과
        raise TimeoutError("느림")
    monkeypatch.setattr(nd, "_post_with_deadline", fake_post)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("OPENROUTER_MODELS", "a,b,c,d")
    import pytest
    with pytest.raises(RuntimeError):
        nd._call_openrouter("s", "u", budget=300, request_seconds=200)
    assert seen == [200, 100]                      # 둘째 시도는 남은 100초만, 남은 시간이 45초 미만이 되면 중단
    assert sum(seen) <= 300


def test_thin_ai_answer_is_salvaged_as_partial_with_headline_backfill(monkeypatch):
    # 실측: 520건 중 7개 항목만 담은 짧은 응답이 와서 전부 버려지고 헤드라인 모드가 됐음 → 일부 요약으로 살린다
    arts = [_art2(f"O{i}", "국내", cat, f"{cat} 기사 {i} 전시 미술관", "미술관 전시 작가", f"https://ex.com/{cat}{i}")
            for i in range(46) for cat in ("세계 이슈", "경제·증시", "문화예술")]   # 138건(묶음 요약 기준 150건 미만) → 최소 6개 필요
    items = [_it(f"https://ex.com/세계 이슈{i}", title=f"세계 {i}", summary="요약") for i in range(4)]
    thin = {"headline": "일부만", "sections": [{"topic": "세계 이슈", "overview": "", "items": items}]}
    _or_fake(monkeypatch, {"m1": _chat(json.dumps(thin, ensure_ascii=False))})
    monkeypatch.setenv("OPENROUTER_MODELS", "m1,m1")
    out = nd.summarize(arts, "openrouter")
    assert out["partial"] is True and out["headline"] == "일부만"
    topics = [s["topic"] for s in out["sections"]]
    assert topics[0] == "세계 이슈" and "경제·증시" in topics and "문화예술" in topics     # 나머지는 원문 헤드라인으로 보충
    assert [s for s in out["sections"] if s["topic"] == "경제·증시"][0].get("backfilled")
    assert "AI 요약 일부" in nd._meta_line({**out, "meta": {"articles": 90, "outlets": 3, "failed_feeds": []}})


def test_too_thin_answer_is_not_salvaged(monkeypatch):
    import pytest
    arts = [_art2(f"O{i}", "국내", "세계 이슈", f"기사 {i}", "s", f"https://ex.com/{i}") for i in range(200)]
    two = {"headline": "h", "sections": [{"topic": "세계 이슈", "overview": "", "items": [_it("https://ex.com/1"), _it("https://ex.com/2")]}]}
    _or_fake(monkeypatch, {"m1": _chat(json.dumps(two))})
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    with pytest.raises(RuntimeError):
        nd.summarize(arts, "openrouter")                                  # 2개뿐이면 일부 요약으로도 쓰지 않음(헤드라인 모드로)


def test_backup_retry_also_applies_to_partial_morning_letter(monkeypatch, tmp_path):
    path, sent = _retry_env(monkeypatch, tmp_path, ai_saved=True)
    path.write_text(json.dumps({**_site_digest("일부"), "ai": True, "partial": True, "sent": True}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(nd, "summarize", lambda articles, provider: {**GOOD_DIGEST, "ai": True, "model": "m"})
    assert nd.main(["--archive", "arch", "--only-if-missing", "--retry-ai"]) == 0
    assert len(sent) == 1 and json.loads(path.read_text(encoding="utf-8")).get("partial") is None
    monkeypatch.setattr(nd, "summarize", lambda articles, provider: {**GOOD_DIGEST, "ai": True, "partial": True})
    path.write_text(json.dumps({**_site_digest("일부"), "ai": True, "partial": True, "sent": True}), encoding="utf-8")
    assert nd.main(["--archive", "arch", "--only-if-missing", "--retry-ai"]) == 0 and len(sent) == 1   # 또 일부면 추가 발송 없음


def test_workflow_runs_all_schedules_as_only_if_missing_and_retry_only_at_backup():
    wf = (Path(__file__).resolve().parent.parent / ".github/workflows/daily-news.yml").read_text(encoding="utf-8")
    assert "github.event_name == 'schedule' && '--only-if-missing'" in wf
    assert "'--retry-ai'" in wf and all(f'"{c}"' in wf.split("--retry-ai")[0].split("fromJSON")[-1] for c in ("30 1 * * *", "30 4 * * *", "30 7 * * *"))
    assert all(f'cron: "{c}"' in wf for c in ("10 21 * * *", "30 22 * * *", "30 23 * * *", "30 1 * * *", "30 4 * * *", "30 7 * * *"))


# ---------- 2026-11-05 실측: 응답이 60초 넘게 걸림 / 끝부분만 깨진 JSON ----------

def test_parse_json_salvages_front_part_of_json_broken_at_the_end():
    good_items = ",".join(f'{{"title": "t{i}", "summary": "s", "source": "A", "link": "https://ex.com/{i}"}}' for i in range(5))
    broken = ('앞설명 {"headline": "h", "sections": [{"topic": "세계 이슈", "overview": "o", "items": [' + good_items + ']},'
              ' {"topic": "스포츠", "overview": "나달", "items": [{"title": "x" "link": "https://ex.com/9"}], "overview": 3 "items": []}]}')
    out = nd.parse_json(broken)
    assert out["headline"] == "h" and len(out["sections"][0]["items"]) == 5          # 정상이던 앞부분은 그대로
    assert [s["topic"] for s in out["sections"]] == ["세계 이슈"]                       # 깨진 마지막 카테고리는 빠짐
    import pytest
    with pytest.raises(ValueError):
        nd.parse_json('{"headline": "h", "sections": ')                                # 살릴 게 없으면 오류
    assert nd.parse_json('{"a": 1}\n{깨짐') == {"a": 1}                                # 첫 객체가 멀쩡하면 기존처럼


def test_repaired_json_goes_through_normal_validation_and_backfill(monkeypatch):
    arts = [_art2(f"O{i}", "국내", cat, f"{cat} {i}", "s", f"https://ex.com/{cat}{i}")
            for i in range(50) for cat in ("세계 이슈", "경제·증시")]
    items = ",".join(f'{{"title": "세계 {i}", "summary": "요약", "source": "A", "link": "https://ex.com/세계 이슈{i}"}}' for i in range(9))
    text = '{"headline": "복구", "sections": [{"topic": "세계 이슈", "overview": "", "items": [' + items + ']}, {"topic": "경제·증시", "items": [{"title" "깨짐"}]}]}'
    _or_fake(monkeypatch, {"m1": _chat(text)})
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    out = nd.summarize(arts, "openrouter")
    assert out["headline"] == "복구" and len([s for s in out["sections"] if s["topic"] == "세계 이슈"][0]["items"]) == 7   # 상한 7
    assert [s for s in out["sections"] if s["topic"] == "경제·증시"][0].get("backfilled")                    # 깨진 카테고리는 헤드라인으로 보충


def test_openrouter_socket_timeout_follows_request_deadline(monkeypatch):
    seen = {}

    class R:
        def __enter__(self): return __import__("io").StringIO("{}")
        def __exit__(self, *a): pass

    def fake_urlopen(req, timeout=0):
        seen["timeout"] = timeout
        return R()
    monkeypatch.setattr(nd.urllib.request, "urlopen", fake_urlopen)
    nd._post_with_deadline(nd.urllib.request.Request("http://x"), 200)
    assert seen["timeout"] >= 200                  # 예전엔 60초 고정이라 60초 넘게 걸리는 정상 응답이 끊겼음


# ---------- 입력 줄이기: 링크 대신 [번호](id) ----------

def test_prompt_sends_no_links_and_model_returns_ids(monkeypatch):
    seen = []
    arts = [_art2(f"O{i}", "국내", "세계 이슈", f"기사 {i}", "요약", f"https://ex.com/long/path/{i}") for i in range(30)]
    digest = {"headline": "h", "sections": [{"topic": "세계 이슈", "overview": "", "items": [
        {"title": f"제목{i}", "summary": "요약", "source": "O", "id": i} for i in (1, 5, 9, 12, 20, 25, 30)]}]}
    _or_fake(monkeypatch, {"m1": _chat(json.dumps(digest, ensure_ascii=False))}, seen)
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    out = nd.summarize(arts, "openrouter")
    user_msg = seen[0][1]["messages"][1]["content"]
    assert "https://ex.com" not in user_msg and "[1] (국내|O0|세계 이슈) 기사 0 | 요약" in user_msg      # 링크 없이 번호만
    links = [it["link"] for it in out["sections"][0]["items"]]
    assert links[0] == "https://ex.com/long/path/0" and links[-1] == "https://ex.com/long/path/29"   # id → 원래 기사 링크
    assert "id(숫자)" in nd.SYSTEM_PROMPT and '"id": 12' in nd.SYSTEM_PROMPT


def test_validate_accepts_id_or_link_and_drops_bad_ids():
    arts = [_art2("A", link="https://ex.com/A"), _art2("B", link="https://ex.com/B")]
    items = [{"title": "a", "summary": "s", "source": "A", "id": 1},
             {"title": "b", "summary": "s", "source": "B", "id": "[2]"},          # 대괄호가 붙어도 읽음
             {"title": "x", "summary": "s", "source": "A", "id": 99},              # 없는 번호는 버림
             {"title": "y", "summary": "s", "source": "A", "link": "https://ex.com/A", "id": 2}]   # 링크가 맞으면 링크 우선(중복이라 버려짐)
    out = nd.validate_digest(_digest(items), arts)
    assert [i["link"] for i in out["sections"][0]["items"]] == ["https://ex.com/A", "https://ex.com/B"]


# ---------- 묶음 요약(카테고리 묶음별로 쪼개 동시에 요청) ----------

def _batch_fake(monkeypatch, fail_topics=()):
    """요청 본문에서 '이번 요청' 카테고리와 기사 번호를 읽어, 그 카테고리마다 기사 5개씩 담은 답을 돌려주는 가짜 서버."""
    import io
    import re as _re
    calls = []

    def fake(req, timeout=0):
        payload = json.loads(req.data)
        user = payload["messages"][1]["content"]
        calls.append(user)
        m = _re.search(r"다음 카테고리만 작성하세요: (.+?) \(", user)
        topics = [x.strip() for x in m.group(1).split(",")] if m else []
        if any(tp in fail_topics for tp in topics):
            out = {"choices": [{"message": {"content": "죄송합니다 JSON이 아닙니다"}}]}
        else:
            rows = _re.findall(r"\[(\d+)\] \([^|]*\|[^|]*\|([^)]*)\)", user)
            sections = []
            for tp in topics:
                ids = [int(n) for n, c in rows if c == tp][:5]
                sections.append({"topic": tp, "overview": "", "items": [
                    {"title": f"{tp} 요약 {n}", "summary": "요약", "source": "O", "id": n} for n in ids]})
            out = {"choices": [{"message": {"content": json.dumps(
                {"headline": f"헤드라인:{topics[0]}" if topics else "h", "sections": sections}, ensure_ascii=False)}}]}

        class R:
            def __enter__(self): return io.StringIO(json.dumps(out))
            def __exit__(self, *a): pass
        return R()
    monkeypatch.setattr(nd.urllib.request, "urlopen", fake)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    monkeypatch.setattr(nd.time, "sleep", lambda s: None)
    return calls


def _many_articles():
    cats = ("세계 이슈", "정치·사회", "경제·증시", "코인·금·환율", "문화예술", "AI", "IT·과학", "스포츠")
    return [_art2(f"O{i}", "국내", cat, f"{cat} 기사 {i}", "미술관 전시 작가", f"https://ex.com/{cat}/{i}")
            for i in range(25) for cat in cats]          # 200건


def test_large_collection_is_split_into_three_parallel_requests_and_merged_in_order(monkeypatch):
    calls = _batch_fake(monkeypatch)
    out = nd.summarize(_many_articles(), "openrouter")
    assert len(calls) == 3                                                         # 요청 3개로 분할
    assert all("https://ex.com" not in c for c in calls)                           # 링크는 보내지 않음
    assert sum(1 for c in calls if "세계 이슈, 정치·사회, 스포츠" in c) == 1
    topics = [s["topic"] for s in out["sections"]]
    assert topics == sorted(topics, key=nd.CATEGORIES.index) and set(topics) == set(nd.CATEGORIES)   # 정해진 순서로 합쳐짐
    assert not out.get("partial") and out["headline"].startswith("헤드라인:세계 이슈")              # 헤드라인은 첫 묶음 것
    links = [i["link"] for s in out["sections"] for i in s["items"]]
    assert len(links) == len(set(links)) and all(l.startswith("https://ex.com/") for l in links)   # id → 원래 링크, 중복 없음


def test_one_failed_batch_becomes_partial_with_headline_backfill(monkeypatch):
    _batch_fake(monkeypatch, fail_topics=("경제·증시",))
    out = nd.summarize(_many_articles(), "openrouter")
    assert out["partial"] is True
    by_topic = {s["topic"]: s for s in out["sections"]}
    assert by_topic["경제·증시"].get("backfilled") and by_topic["코인·금·환율"].get("backfilled")            # 실패한 묶음은 원문 헤드라인으로
    assert not by_topic["세계 이슈"].get("backfilled") and not by_topic["AI"].get("backfilled")      # 나머지는 AI 요약


def test_all_batches_failing_raises_so_main_falls_back_to_headline_mode(monkeypatch):
    import pytest
    _batch_fake(monkeypatch, fail_topics=("세계 이슈", "경제·증시", "문화예술"))
    with pytest.raises(RuntimeError):
        nd.summarize(_many_articles(), "openrouter")


def test_missing_categories_in_a_batch_are_requested_again_separately(monkeypatch):
    # 실측: 모델이 묶음의 마지막 카테고리(코인·AI·IT)를 빼먹음 → 그 카테고리만 따로 작은 요청으로 다시 받는다
    import io
    import re as _re
    calls = []

    def fake(req, timeout=0):
        user = json.loads(req.data)["messages"][1]["content"]
        calls.append(user)
        m = _re.search(r"다음 카테고리만 작성하세요: (.+?) \(", user)
        topics = [x.strip() for x in m.group(1).split(",")]
        rows = _re.findall(r"\[(\d+)\] \([^|]*\|[^|]*\|([^)]*)\)", user)
        if tuple(topics) in nd.BATCHES:
            topics = topics[:1]                      # 첫(묶음) 요청에서는 첫 카테고리만 쓰고 나머지를 빼먹음(빠진 카테고리 재요청은 정상 응답)
        sections = [{"topic": tp, "overview": "", "items": [
            {"title": f"{tp} {n}", "summary": "요약", "source": "O", "id": n} for n, c in rows if c == tp][:5]} for tp in topics]
        out = {"choices": [{"message": {"content": json.dumps({"headline": "h", "sections": sections}, ensure_ascii=False)}}]}

        class R:
            def __enter__(self): return io.StringIO(json.dumps(out))
            def __exit__(self, *a): pass
        return R()
    monkeypatch.setattr(nd.urllib.request, "urlopen", fake)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    out = nd.summarize(_many_articles(), "openrouter")
    topics = {s["topic"]: s for s in out["sections"]}
    for cat in ("코인·금·환율", "AI", "IT·과학"):                                          # 빼먹었던 카테고리가 AI 요약으로 채워짐
        assert cat in topics and not topics[cat].get("backfilled"), cat
        assert all("요약" in i["summary"] for i in topics[cat]["items"])
    assert len(calls) == 3 + 3 and not out.get("partial")                          # 묶음 3 + 빠진 카테고리 재요청 3(정치·사회+스포츠, 코인+IT, AI)
    assert "documenta → 도큐멘타" in nd.SYSTEM_PROMPT


# ---------- 2026-11-20: 'AI × 교육·시험(수능 AI 컨닝 등)' 주제 보강 + 메일 가독성 ----------

def test_is_ai_education_detects_cheating_and_school_topics_only():
    assert nd.is_ai_education("수능 'AI 커닝' 추적…빅테크 협조로 부정행위 가린다")
    assert nd.is_ai_education("After A.I. Cheating Scandal, South Korea Adopts New Restrictions")
    assert nd.is_ai_education("Teachers fear AI cheating", "") and nd.is_ai_education("대학가 생성형 AI 표절 비상")
    assert not nd.is_ai_education("엔비디아, 새 AI 칩 공개")                 # AI지만 교육·시험 아님
    assert not nd.is_ai_education("수능 한파 예보, 수험생 건강 관리")         # 수능이지만 AI 아님
    assert not nd.is_ai_education("The AIR show opens", "school bus")        # 'AIR' 같은 단어는 AI로 보지 않음


def test_ai_education_articles_get_ai_hint_and_survive_the_total_cap(tmp_path):
    rss = ('<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>%s</channel></rss>')
    def item(t, n):
        return (f"<item><title>{t}</title><link>https://ex.com/{n}</link>"
                "<pubDate>Tue, 03 Nov 2026 01:00:00 GMT</pubDate></item>")
    soc = tmp_path / "soc.xml"
    soc.write_text(rss % "".join(item(f"일반 사회 기사 {i}", i) for i in range(6)), encoding="utf-8")
    edu = tmp_path / "edu.xml"
    edu.write_text(rss % item("수능 AI 부정행위 108건 적발", 100), encoding="utf-8")
    cfg = {"feeds": [{"outlet": "사회", "region": "국내", "category": "정치·사회", "url": str(soc)},
                     {"outlet": "교육", "region": "국내", "category": "정치·사회", "url": str(edu)}],
           "max_total_articles": 1, "max_age_hours": 26, "max_items_per_feed": 10}
    arts = nd.fetch_articles(cfg, now=datetime(2026, 11, 3, 3, 0, tzinfo=timezone.utc))
    hit = [a for a in arts if "부정행위" in a.title]
    assert len(hit) == 1 and hit[0].category == "AI"            # 힌트가 정치·사회 → AI, 상한(1건)을 넘어도 빠지지 않음
    assert len(arts) == 2                                       # 일반 기사 1건 + 상한 밖으로 추가된 주제 기사 1건


def test_google_news_feed_splits_outlet_from_title(tmp_path):
    f = tmp_path / "gn.xml"
    f.write_text('<?xml version="1.0"?><rss version="2.0"><channel><title>gn</title>'
                 "<item><title>'AI 커닝' 세무사 수석 고소 - 연합인포맥스</title><link>https://news.google.com/rss/articles/x</link>"
                 "<description>&lt;a&gt;관련 기사 제목들&lt;/a&gt;</description><pubDate>Tue, 03 Nov 2026 01:00:00 GMT</pubDate></item></channel></rss>",
                 encoding="utf-8")
    cfg = {"feeds": [{"outlet": "구글뉴스", "region": "국내", "category": "AI", "google_news": True, "url": str(f)}], "max_age_hours": 26}
    a = nd.fetch_articles(cfg, now=datetime(2026, 11, 3, 3, 0, tzinfo=timezone.utc))[0]
    assert a.outlet == "연합인포맥스" and a.title == "'AI 커닝' 세무사 수석 고소" and a.summary == "" and a.category == "AI"


def test_prompt_asks_for_ai_education_topic_in_ai_category():
    assert "AI와 교육·시험 이슈" in nd.SYSTEM_PROMPT and "컨닝" in nd.SYSTEM_PROMPT and nd.CATEGORY_LIMITS["AI"] >= 9


def test_weather_is_split_into_city_cards_not_one_run_on_line():
    d = {"headline": "h", "sections": [], "weather": [nd.parse_weather("서울", SEOUL_RAW)]}
    day = datetime(2026, 11, 4)
    cards = nd._weather_cards(d)
    assert len(cards) == 1 and len(cards[0]["rows"]) >= 3 and cards[0]["sky"].split()[0]    # 아이콘 + 하늘 상태
    md = nd.render_markdown(d, day)
    assert any(ln.startswith("### ") and "서울" in ln for ln in md.splitlines())      # 도시 이름은 카테고리 제목(###)과 같은 크기
    block = [ln for ln in md.splitlines() if ("최저" in ln or "어제" in ln or "강수" in ln)]
    assert len(block) >= 3 and all(len(ln) < 60 for ln in block)               # 한 줄에 몰아 쓰지 않고 줄마다 한 항목
    assert "최저" not in nd.render_markdown({"headline": "h", "sections": []}, day)
    h = nd.render_html(d, day)
    assert h.count("<div style=\"margin:2px 0\">") >= 3 and "·  어제" not in h


def test_markdown_puts_a_visible_blank_line_between_categories():
    d = {"headline": "h", "sections": [
        {"topic": "세계 이슈", "overview": "가", "items": [{"title": "t1", "summary": "s", "source": "A", "link": "https://ex.com/1"}]},
        {"topic": "경제·증시", "overview": "나", "items": [{"title": "t2", "summary": "s", "source": "A", "link": "https://ex.com/2"}]}]}
    md = nd.render_markdown(d, datetime(2026, 11, 20))
    lines = md.splitlines()
    second = lines.index("### 📈 경제·증시")
    assert lines[second - 3:second] == ["", "&nbsp;", ""] and lines.count("&nbsp;") == 2     # 핵심 요약 사이 1 + 본문 카테고리 사이 1
    assert lines.index("### 🌍 세계 이슈") < second and "&nbsp;" not in lines[:lines.index("**🌍 세계 이슈**  ")]


def test_workflow_deploy_retries_and_never_fails_the_run_for_a_transient_pages_error():
    wf = (Path(__file__).resolve().parent.parent / ".github/workflows/daily-news.yml").read_text(encoding="utf-8")
    deploy = wf.split("  deploy:")[1]
    assert deploy.count("uses: actions/deploy-pages@v4") == 3 and deploy.count("continue-on-error: true") == 3   # 3번 시도, 모두 실패해도 실행은 성공 처리
    assert "::warning::" in deploy and "steps.deploy1.outputs.page_url" in deploy


def test_weather_first_row_shows_only_daily_low_and_high_not_current_temp():
    w = nd.parse_weather("서울", SEOUL_RAW)
    assert w.get("now")                                                       # 데이터에는 지금 기온이 있어도
    row = nd._weather_cards({"weather": [w]})[0]["rows"][0][1]
    assert row == f"최저 {w['lo']} / 최고 {w['hi']}" and "지금" not in row    # 메일의 첫 줄에는 하루 최저·최고만


# ---------- 2026-11-25: '코인' 카테고리를 '코인·금·환율'로 확대 ----------

def test_market_category_covers_coin_gold_and_fx():
    cat = "코인·금·환율"
    assert nd.CATEGORIES[:4] == ["세계 이슈", "경제·증시", cat, "문화예술"] and nd.CATEGORY_LIMITS[cat] >= 6
    for needle in ("금값", "환율", "코인"):
        assert needle in nd.SYSTEM_PROMPT.split(cat, 1)[1][:700]               # 프롬프트가 세 시장을 모두 설명
    arts = [_a("조선비즈", "국내", "경제·증시", "원·달러 환율, 0.5원 오른 1342.9원"),
            _a("연합뉴스", "국내", "경제·증시", "국제 금값 3620달러선 약세…금 시세 하락"),
            _a("Reuters", "미국", "경제·증시", "Gold prices slip as dollar index climbs"),
            _a("한국경제", "국내", "경제·증시", "코스피 급락…환율 1400원 돌파"),          # 증시 중심 기사는 경제·증시에 남는다
            _a("블록미디어", "국내", cat, "비트코인 6만 달러선 회복")]
    d = nd.headlines_only(arts)
    mk = _titles(d, cat)
    assert any("환율, 0.5원" in t for t in mk) and any("금값" in t for t in mk) and any("Gold prices" in t for t in mk)
    assert any("비트코인" in t for t in mk) and not any("코스피" in t for t in mk)
    assert any("코스피" in t for t in _titles(d, "경제·증시"))


def test_market_category_feeds_and_site_color_exist_for_new_and_old_names():
    import json as _json
    root = Path(__file__).resolve().parent.parent
    feeds = _json.loads((root / "feeds.json").read_text(encoding="utf-8"))["feeds"]
    assert not [f for f in feeds if f["category"] == "코인"]                  # 예전 이름이 남아 별도 카테고리가 생기면 안 됨
    mk = [f for f in feeds if f["category"] == "코인·금·환율"]
    assert len(mk) >= 10 and sum(1 for f in mk if f.get("google_news")) >= 4
    app = (root / "site/app.js").read_text(encoding="utf-8")
    assert '"코인·금·환율"' in app and '"코인"' in app                         # 옛 보관 파일('코인')도 색이 나옴
    assert nd._cat("코인") == "🪙 코인" and nd._cat("코인·금·환율") == "🪙 코인·금·환율"


def test_core_category_missing_from_ai_answer_marks_digest_partial_so_retry_happens(monkeypatch):
    """실측(2026-11-28): 코인·금·환율이 AI 요약에서 빠져 헤드라인으로 보충됐는데 partial 표시가 없어 오후 재시도가 건너뛰어짐."""
    arts = _many_articles()

    def fake_once(articles, idxs, provider, topics, followup=False):
        secs = [{"topic": t, "overview": "o", "items": [_it(articles[i].link) for i in idxs if articles[i].category == t][:3]}
                for t in topics if t != SKIP[0]]
        return {"headline": "h", "sections": secs}, False               # 예외 없이 '성공'했지만 한 카테고리가 비어 있음
    monkeypatch.setattr(nd, "_summarize_once", fake_once)
    SKIP = ["코인·금·환율"]
    out = nd.summarize(arts, "openrouter")
    coin = [s for s in out["sections"] if s["topic"] == "코인·금·환율"][0]
    assert coin.get("backfilled") and out.get("partial") is True        # 핵심 카테고리 보충 → 일부 요약 표시
    SKIP[0] = "스포츠"
    out2 = nd.summarize(arts, "openrouter")
    assert any(s["topic"] == "스포츠" and s.get("backfilled") for s in out2["sections"]) and not out2.get("partial")   # 사소한 카테고리는 제외


# ---------- 2026-12-05: 사이트 검색 ----------

def test_site_builds_search_index_and_search_ui(tmp_path):
    import json as _json
    import build_site
    arc = tmp_path / "archive"
    arc.mkdir()
    for day, title in (("2026-12-04", "수능 AI 컨닝 적발"), ("2026-12-05", "비트코인 급락")):
        (arc / f"{day}.json").write_text(_json.dumps({"headline": "h", "sections": [
            {"topic": "AI", "items": [{"title": title, "summary": "요약 <b>", "source": "A, B", "link": "https://ex.com/" + day}]}]},
            ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "_site"
    assert build_site.build(arc, out) == 2
    rows = _json.loads((out / "data" / "search.json").read_text(encoding="utf-8"))
    assert rows[0] == ["2026-12-05", "AI", "비트코인 급락", "요약 <b>", "A, B", "https://ex.com/2026-12-05"]    # 최신순
    assert len(rows) == 2 and rows[1][2] == "수능 AI 컨닝 적발"
    html_ = (out / "index.html").read_text(encoding="utf-8")
    js = (out / "app.js").read_text(encoding="utf-8")
    assert 'id="searchBtn"' in html_ and 'id="searchDialog"' in html_ and 'id="searchInput"' in html_
    assert "data/search.json" in js and "innerHTML" not in js                    # 기사 글이 HTML로 해석되지 않음(textContent·mark 요소만 사용)


# ---------- 2026-12-05: 시장 숫자(코스피·나스닥·환율·금·코인) ----------

def _yahoo(closes, price=None, when=None):
    return {"chart": {"result": [{"meta": {"regularMarketPrice": price, "regularMarketTime": when or int(datetime.now(timezone.utc).timestamp())},
                                  "indicators": {"quote": [{"close": closes}]}}]}}


def test_parse_yahoo_chart_handles_open_bar_closed_bar_stale_and_empty():
    assert nd.parse_yahoo_chart(_yahoo([100.0, 110.0, None], price=105.0)) == (105.0, 110.0)        # 오늘 봉이 비어 있으면 현재가 vs 마지막 종가
    assert nd.parse_yahoo_chart(_yahoo([100.0, 110.0, 120.0], price=120.0)) == (120.0, 110.0)       # 오늘 봉이 있으면 마지막 두 종가
    assert nd.parse_yahoo_chart(_yahoo([None, None], price=1.0)) is None and nd.parse_yahoo_chart({}) is None
    assert nd.parse_yahoo_chart(_yahoo([120.0], price=120.0)) is None                               # 비교할 직전 종가가 없음
    old = int(datetime.now(timezone.utc).timestamp()) - 10 * 86400
    assert nd.parse_yahoo_chart(_yahoo([100.0, 110.0, None], price=105.0, when=old)) is None         # 낡은 시세는 버림


def _fake_markets_urlopen(monkeypatch, fail=(), coingecko=True):
    import io as _io

    def fake(req, timeout=0):
        url = req.full_url if hasattr(req, "full_url") else req
        if "coingecko" in url:
            if not coingecko:
                raise OSError("down")
            cid = "bitcoin" if "bitcoin" in url else "ethereum"
            body = {cid: {"usd": 50000.0, "usd_24h_change": -3.456}}
        else:
            sym = urllib_unquote(url.split("/chart/")[1].split("?")[0])
            if sym in fail:
                raise OSError("blocked")
            body = _yahoo([100.0, 110.0, None], price=104.5)

        class R:
            def __enter__(self): return _io.StringIO(json.dumps(body))
            def __exit__(self, *a): pass
        return R()
    monkeypatch.setattr(nd.urllib.request, "urlopen", fake)
    monkeypatch.setattr(nd.time, "sleep", lambda s: None)


def urllib_unquote(s):
    import urllib.parse as _p
    return _p.unquote(s)


def test_fetch_markets_collects_values_and_skips_only_failed_items(monkeypatch):
    _fake_markets_urlopen(monkeypatch, fail=("^IXIC", "GC=F"), coingecko=False)
    rows = {r["name"]: r for r in _REAL_MARKETS()}
    assert set(rows) == {"코스피", "S&P 500", "원/달러", "비트코인", "이더리움"}               # 나스닥·금만 빠지고 나머지는 그대로
    assert rows["코스피"] == {"name": "코스피", "value": "104.50", "chg": -5.0}
    assert rows["원/달러"]["value"] == "104.5원" and rows["비트코인"]["value"] == "$104"
    _fake_markets_urlopen(monkeypatch, fail=("BTC-USD",), coingecko=True)
    btc = {r["name"]: r for r in _REAL_MARKETS()}["비트코인"]
    assert btc == {"name": "비트코인", "value": "$50,000", "chg": -3.46}                         # 야후가 막히면 코인게코 대체


def test_market_numbers_render_in_every_format_between_weather_and_message():
    d = {"headline": "h", "sections": [], "weather": [nd.parse_weather("서울", SEOUL_RAW)],
         "message": {"ko": "힘내요", "en": "Go"},
         "markets": [{"name": "코스피", "value": "5,241.55", "chg": -5.01}, {"name": "금(온스)", "value": "$3,820.1", "chg": 1.3},
                     {"name": "원/달러", "value": "1,316.4원", "chg": 0}]}
    day = datetime(2026, 12, 5)
    rows = nd._market_rows(d)
    assert [r["icon"] for r in rows] == ["🔻", "🔺", "➖"] and rows[0]["pct"] == "−5.01%" and rows[1]["pct"] == "+1.30%" and rows[2]["pct"] == "0.00%"
    md, h, tx, tg = nd.render_markdown(d, day), nd.render_html(d, day), nd.render_text(d), "\n".join(nd.render_telegram(d, day))
    for out in (md, h, tx, tg):
        assert "오늘의 시장 숫자" in out and "5,241.55" in out and "3,820.1" in out
        assert out.index("오늘의 날씨") < out.index("오늘의 시장 숫자") < out.index("오늘의 한마디")
    assert "| 코스피 | **5,241.55** | 🔻 −5.01% |" in md and "<table" in h
    empty = {"headline": "h", "sections": [], "markets": []}
    assert nd._market_rows(empty) == [] and "시장 숫자" not in nd.render_markdown(empty, day) and "시장 숫자" not in nd.render_html(empty, day)
    assert nd._market_rows({"markets": [{"name": "x", "value": "1", "chg": "n/a"}]}) == []             # 깨진 값은 건너뜀


def test_main_saves_markets_and_survives_total_failure(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "세계 이슈")])
    monkeypatch.setenv("LLM_PROVIDER", "none")
    monkeypatch.setattr(nd, "fetch_markets", lambda *a, **k: [{"name": "코스피", "value": "1", "chg": 1.0}])
    assert nd.main(["--dry-run"]) == 0 and "오늘의 시장 숫자" in (tmp_path / "digest.html").read_text(encoding="utf-8")

    def boom(*a, **k):
        raise RuntimeError("all down")
    monkeypatch.setattr(nd, "fetch_markets", boom)
    assert nd.main(["--dry-run"]) == 0 and "오늘의 시장 숫자" not in (tmp_path / "digest.html").read_text(encoding="utf-8")


def test_site_shows_market_cards():
    root = Path(__file__).resolve().parent.parent
    js = (root / "site/app.js").read_text(encoding="utf-8")
    assert "renderMarkets" in js and "d.markets" in js and "innerHTML" not in js
    assert ".mgrid" in (root / "site/style.css").read_text(encoding="utf-8")


def test_site_has_saved_articles_feature_without_html_injection():
    root = Path(__file__).resolve().parent.parent
    html_ = (root / "site/index.html").read_text(encoding="utf-8")
    js = (root / "site/app.js").read_text(encoding="utf-8")
    css = (root / "site/style.css").read_text(encoding="utf-8")
    for needle in ('id="savedBtn"', 'id="savedDialog"', 'id="savedList"', 'id="savedCopy"', 'id="savedClear"'):
        assert needle in html_
    assert "starButton" in js and "saved_items_v1" in js and "innerHTML" not in js        # 기사 글은 textContent로만
    assert js.count("starButton(") >= 3                                                    # 정의 + 기사 카드 + 검색 결과
    assert ".star" in css and ".star.on" in css


# ---------- 2026-12-05: 일요일 '이번 주 흐름' ----------

def _week_archive(tmp_path):
    arc = tmp_path / "archive"
    arc.mkdir()
    topics = ("세계 이슈", "경제·증시", "코인", "문화예술", "AI", "정치·사회")
    for d in (1, 2, 4, 5):    # 12/3은 빠진 날
        secs = [{"topic": t, "overview": f"{t} {d}일 핵심 흐름은 2%포인트 변화입니다", "items": []} for t in topics]
        secs.append({"topic": "스포츠", "overview": "AI 요약에서 빠져 원문 헤드라인으로 보충했습니다.", "backfilled": True, "items": []})
        (arc / f"2026-12-0{d}.json").write_text(json.dumps({"sections": secs}, ensure_ascii=False), encoding="utf-8")
    return arc


def _week_today():
    return {"sections": [{"topic": t, "overview": f"{t} 오늘 핵심은 2%포인트 변화입니다", "items": []}
                         for t in ("세계 이슈", "경제·증시", "코인·금·환율", "문화예술", "AI", "정치·사회")]}


def test_week_inputs_merge_legacy_topic_skip_backfilled_and_missing_days(tmp_path):
    arc = _week_archive(tmp_path)
    data = nd.week_inputs(str(arc), nd.date(2026, 12, 6), _week_today())
    assert [d for d, _ in data["세계 이슈"]] == ["12/1(화)", "12/2(수)", "12/4(금)", "12/5(토)", "12/6(일)"]     # 빠진 날 건너뜀, 오늘 포함
    assert len(data["코인·금·환율"]) == 5 and "코인" not in data                                               # 예전 이름 '코인'을 합침
    assert "스포츠" not in data                                                                                 # 헤드라인으로 채운 칸은 제외


def _weekly_reply(topics, text_for=lambda t: f"{t}은 한 주 동안 2%포인트 변화가 이어졌습니다", head="이번 주는 변화가 컸던 한 주"):
    return _chat(json.dumps({"headline": head, "weekly": {t: text_for(t) for t in topics}}, ensure_ascii=False))


def test_summarize_week_returns_validated_items_and_range(monkeypatch, tmp_path):
    arc = _week_archive(tmp_path)
    seen = []
    cats = ("세계 이슈", "경제·증시", "코인·금·환율", "문화예술", "AI", "정치·사회")
    _or_fake(monkeypatch, {"m1": _weekly_reply(cats)}, seen)
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    out = nd.summarize_week(str(arc), nd.date(2026, 12, 6), _week_today(), "openrouter")
    assert out["range"] == "11/30~12/6" and out["headline"] == "이번 주는 변화가 컸던 한 주"
    assert [i["topic"] for i in out["items"]] == list(cats)
    user = seen[0][1]["messages"][1]["content"]
    assert "## 세계 이슈" in user and "12/1(화)" in user and "12/6(일)" in user                   # 한 주의 날짜별 핵심을 근거로 보냄


def test_summarize_week_drops_unsupported_numbers_and_skips_when_too_thin_or_failed(monkeypatch, tmp_path):
    arc = _week_archive(tmp_path)
    cats = ("세계 이슈", "경제·증시", "코인·금·환율", "문화예술", "AI", "정치·사회")
    monkeypatch.setenv("OPENROUTER_MODELS", "m1")
    bad = lambda t: f"{t}에서 1234억 달러 규모 변화가 있었습니다" if t == "AI" else f"{t}은 한 주 동안 2%포인트 변화가 이어졌습니다"
    _or_fake(monkeypatch, {"m1": _weekly_reply(cats, bad)})
    out = nd.summarize_week(str(arc), nd.date(2026, 12, 6), _week_today(), "openrouter")
    assert out and "AI" not in [i["topic"] for i in out["items"]] and len(out["items"]) == 5                   # 근거 없는 숫자가 든 칸만 뺌
    _or_fake(monkeypatch, {"m1": _weekly_reply(cats[:3])})
    assert nd.summarize_week(str(arc), nd.date(2026, 12, 6), _week_today(), "openrouter") is None            # 쓸 만한 칸이 5개 미만이면 싣지 않음
    _or_fake(monkeypatch, {"m1": RuntimeError("down")})
    assert nd.summarize_week(str(arc), nd.date(2026, 12, 6), _week_today(), "openrouter") is None            # 실패해도 예외 없이 None
    assert nd.summarize_week(str(tmp_path / "none"), nd.date(2026, 12, 6), _week_today(), "openrouter") is None   # 지난 보관본이 없으면 생략


def test_weekly_block_renders_everywhere_and_only_when_present():
    wk = {"range": "11/30~12/6", "headline": "변화가 큰 한 주", "items": [{"topic": "세계 이슈", "text": "주 초 긴장이 주 후반 협상으로 이어졌습니다"}]}
    d = {"headline": "h", "sections": [{"topic": "세계 이슈", "overview": "오늘 핵심입니다", "items": []}], "weekly": wk}
    day = datetime(2026, 12, 6)
    for out in (nd.render_markdown(d, day), nd.render_html(d, day), nd.render_text(d), "\n".join(nd.render_telegram(d, day))):
        assert "이번 주 흐름" in out and "11/30~12/6" in out and "변화가 큰 한 주" in out and "주 초 긴장이" in out
        assert out.index("오늘의 핵심") < out.index("이번 주 흐름")
    plain = {**d}
    plain.pop("weekly")
    for out in (nd.render_markdown(plain, day), nd.render_html(plain, day), nd.render_text(plain)):
        assert "이번 주 흐름" not in out
    assert nd._weekly_block({"weekly": {"items": []}}) is None and nd._weekly_block({"weekly": "x"}) is None


def test_main_adds_weekly_only_on_sunday_and_survives_failure(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(nd, "fetch_articles", lambda cfg: [_art("A", "국내", "세계 이슈")])
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setenv("GITHUB_ACTIONS", "x")
    monkeypatch.setattr(nd, "send_github_issue", lambda title, body: None)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    good = {"headline": "정상 요약", "model": "m", "sections": [{"topic": "세계 이슈", "overview": "핵심", "items": [
        {"title": "t", "summary": "s", "source": "A", "link": "https://ex.com/1"}]}]}
    monkeypatch.setattr(nd, "summarize", lambda articles, provider: json.loads(json.dumps(good)))   # 매번 새 사본(main이 digest에 키를 덧붙이므로)
    calls = []
    monkeypatch.setattr(nd, "summarize_week", lambda arc, today, digest, prov: calls.append((arc, today, prov)) or {"range": "r", "headline": "", "items": [{"topic": "세계 이슈", "text": "주간"}]})

    def at(y, m, d):
        class FixedDT(nd.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(y, m, d, 8, 0, tzinfo=tz or nd.timezone.utc)
        monkeypatch.setattr(nd, "datetime", FixedDT)

    at(2026, 12, 6)                                                     # 일요일
    assert nd.main(["--archive", "arch"]) == 0
    assert len(calls) == 1 and calls[0][1] == nd.date(2026, 12, 6) and calls[0][2] == "gemini"
    assert json.loads((tmp_path / "arch" / "2026-12-06.json").read_text(encoding="utf-8"))["weekly"]["items"][0]["text"] == "주간"
    at(2026, 12, 7)                                                     # 월요일
    assert nd.main(["--archive", "arch"]) == 0 and len(calls) == 1
    assert "weekly" not in json.loads((tmp_path / "arch" / "2026-12-07.json").read_text(encoding="utf-8"))

    def boom(*a):
        raise RuntimeError("weekly broke")
    monkeypatch.setattr(nd, "summarize_week", boom)
    at(2026, 12, 13)                                                    # 다음 일요일: 주간 요약이 터져도 편지는 정상 발송
    assert nd.main(["--archive", "arch"]) == 0
    assert "weekly" not in json.loads((tmp_path / "arch" / "2026-12-13.json").read_text(encoding="utf-8"))


def test_site_renders_weekly_panel():
    root = Path(__file__).resolve().parent.parent
    js = (root / "site/app.js").read_text(encoding="utf-8")
    assert "d.weekly" in js and "이번 주 흐름" in js and "innerHTML" not in js and ".weekly" in (root / "site/style.css").read_text(encoding="utf-8")


# ---------- 2026-12-05: 미세먼지 ----------

def test_dust_grade_uses_korean_breaks_and_worse_of_two():
    g = nd.dust_grade_index
    assert [g(10, 20), g(15, 30)] == [0, 0]                      # 좋음 상한: PM2.5 15, PM10 30
    assert [g(16, 20), g(10, 31)] == [1, 1]                      # 보통
    assert [g(36, 20), g(10, 81)] == [2, 2]                      # 나쁨
    assert [g(76, 20), g(10, 151)] == [3, 3]                     # 매우나쁨
    assert g(10, 100) == 2 and g(40, 20) == 2                    # 둘 중 더 나쁜 쪽


def test_parse_air_takes_local_day_mean_and_grades_by_rounded_values():
    times = [f"2026-12-05T{h:02d}:00" for h in range(24)] + ["2026-12-06T00:00"]
    air = {"hourly": {"time": times, "pm2_5": [35.4] * 24 + [999.0], "pm10": [37.0] * 24 + [999.0]}}
    assert nd.parse_air(air) == {"pm25": 35, "pm10": 37, "grade": "보통"}            # 35.4 → 35 로 보여 주므로 '보통'(다음 날 값은 제외)
    air["hourly"]["pm2_5"] = [None] * 25
    assert nd.parse_air(air) is None and nd.parse_air({}) is None and nd.parse_air({"hourly": {"time": []}}) is None


def test_weather_card_gets_dust_row_and_fetch_weather_adds_it(monkeypatch):
    w = {**nd.parse_weather("서울", SEOUL_RAW), "dust": {"pm25": 40, "pm10": 55, "grade": "나쁨"}}
    rows = nd._weather_cards({"weather": [w]})[0]["rows"]
    assert ("😷", "미세먼지 나쁨 (PM2.5 40 · PM10 55㎍/㎥)") in rows
    assert rows.index(("😷", "미세먼지 나쁨 (PM2.5 40 · PM10 55㎍/㎥)")) < len(rows) - 1          # 내일 줄 앞에 위치
    plain = nd._weather_cards({"weather": [nd.parse_weather("서울", SEOUL_RAW)]})[0]["rows"]
    assert not any("미세먼지" in t for _, t in plain)                                            # 데이터가 없으면 줄 자체가 없음
    monkeypatch.setattr(nd, "fetch_air", lambda lat, lon: {"pm25": 10, "pm10": 20, "grade": "좋음"})
    import io as _io

    def fake(req, timeout=0):
        class R:
            def __enter__(self): return _io.StringIO(json.dumps(SEOUL_RAW))
            def __exit__(self, *a): pass
        return R()
    monkeypatch.setattr(nd.urllib.request, "urlopen", fake)
    got = _REAL_WEATHER()
    assert got and all(x.get("dust", {}).get("grade") == "좋음" for x in got)


def test_art_opportunities_feeds_and_prompt_for_an_artist_reader():
    root = Path(__file__).resolve().parent.parent
    feeds = json.loads((root / "feeds.json").read_text(encoding="utf-8"))["feeds"]
    opp = [f for f in feeds if f["category"] == "문화예술" and f.get("google_news")]
    assert len(opp) >= 3 and any(f["region"] == "국내" for f in opp) and any("open+call" in f["url"] or "open%20call" in f["url"] for f in opp)
    assert all(f.get("max_age_hours", 0) >= 96 for f in opp)                       # 공모 소식은 하루짜리가 아니라 며칠 유효
    assert "기회 소식" in nd.SYSTEM_PROMPT and "레지던시" in nd.SYSTEM_PROMPT and "마감일" in nd.SYSTEM_PROMPT


# ---------- 2026-12-12: 점검에서 찾은 이상 징후 ----------

def test_backfilled_placeholder_is_not_shown_as_core_summary_but_noted_in_footer():
    d = {"headline": "h", "ai": True, "model": "m", "meta": {"articles": 9, "outlets": 3, "failed_feeds": []},
         "sections": [{"topic": "세계 이슈", "overview": "진짜 핵심입니다", "items": []},
                      {"topic": "스포츠", "overview": "AI 요약에서 빠져 원문 헤드라인으로 보충했습니다.", "backfilled": True,
                       "items": [{"title": "t", "summary": "s", "source": "A", "link": "https://ex.com/1"}]}]}
    day = datetime(2026, 12, 12)
    assert nd._overviews(d) == [("세계 이슈", "진짜 핵심입니다")]
    for out in (nd.render_markdown(d, day), nd.render_html(d, day)):
        assert out.count("AI 요약에서 빠져") == 0                                   # 안내문구가 핵심 요약에 끼지 않음
        assert "원문 헤드라인으로 보충한 카테고리: 스포츠" in out                     # 대신 하단에 어떤 칸이 보충됐는지 표시
    assert "원문 헤드라인으로 보충한 카테고리" not in nd._meta_line({**d, "partial": True})    # 일부 요약이면 기존 문구가 대신 나옴


def test_feeds_do_not_contain_urls_known_to_fail_every_day():
    root = Path(__file__).resolve().parent.parent
    feeds = json.loads((root / "feeds.json").read_text(encoding="utf-8"))["feeds"]
    urls = [f["url"] for f in feeds]
    assert "https://hyperallergic.com/feed/" not in urls and "https://hyperallergic.com/latest/rss/" in urls    # 404 → 새 주소
    assert not [f for f in feeds if f["outlet"] == "토큰포스트"]                                                  # 403(자동 접속 차단)이라 제거
    assert len(urls) == len(set(urls))                                                                         # 같은 주소가 두 번 들어 있지 않음
