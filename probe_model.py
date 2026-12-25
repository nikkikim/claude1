"""임시 진단: 무료 AI 모델 후보 하나로 실제 요약 한 묶음(문화예술·AI)을 만들어 보고 결과를 한 줄로 출력한다(확인 후 삭제)."""
import json, os, sys, time
import news_digest as nd

model = sys.argv[1]
os.environ["OPENROUTER_MODELS"] = model
nd.OPENROUTER_BUDGET_SECONDS = 240
nd.OPENROUTER_REQUEST_SECONDS = 200
articles = nd.fetch_articles(json.load(open("feeds.json", encoding="utf-8")))
idxs = [i for i, a in enumerate(articles) if nd._batch_of(a) == 2][:90]
t0 = time.monotonic()
try:
    digest, partial = nd._summarize_once(articles, idxs, "openrouter", nd.BATCHES[2])
    secs = {s["topic"]: len(s["items"]) for s in digest["sections"]}
    res = dict(ok=True, partial=partial, sections=secs, items=sum(secs.values()),
               sample=(digest["sections"][0]["items"][0]["title"][:50] if digest["sections"] and digest["sections"][0]["items"] else ""))
except Exception as err:  # noqa: BLE001
    res = dict(ok=False, err=str(err)[:240])
print("PROBE", json.dumps({"model": model, "secs": round(time.monotonic() - t0), **res}, ensure_ascii=False))
