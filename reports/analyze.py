"""Сверяем ответы с таблицей оценок и заново считаем результаты"""
import csv
import hashlib
import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def read_rows(path):
    return [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines()]


def quantiles(values):
    seq = sorted(x for x in values if x is not None)
    if not seq:
        return None
    return [round(seq[math.ceil(p*len(seq))-1], 2) for p in (0.5, 0.95)]


def answers(row):
    return "\n".join(t["answer"] for t in row["traces"] if t["llm"])


def digest(row):
    return hashlib.sha256(answers(row).encode()).hexdigest()[:16]


def report(rows, scores):
    traces = [t for r in rows for t in r["traces"] if not t["replay"]]
    llm = [e for t in traces for e in t["llm"]]
    tools = [e for t in traces for e in t["tools"]]
    recall = [x for r in rows for x in r["recall"]]
    tokens = sum(e["usage"]["total_tokens"] for e in llm if e["usage"])
    finished = []
    for r in rows:
        key = (r["version"], r["case"], str(r["attempt"]))
        s = scores[key]
        assert s["digest"] == digest(r), key
        finished.append(bool(r["auto"] and int(s["complete"]) and int(s["grounded"])))
    ids = [r["case"] for r in rows]
    print(rows[0]["version"], "· Прошли полностью",sum(finished),"из",len(rows))
    print("Прошли автоматические проверки",sum(r["auto"] for r in rows))
    print("Все нужные статьи в первой тройке",sum(recall),"из",len(recall))
    for k in ("complete","grounded"):
        label = "Полные ответы" if k=="complete" else "Ответы с опорой на данные"
        print(label,sum(int(scores[r["version"],r["case"],str(r["attempt"])][k]) for r in rows))
    for cat in ("eval-","extra-","memory","tools"):
        group = [ok for i,ok in zip(ids,finished) if i.startswith(cat) or categories[i]==cat]
        print("Прошли в группе",cat.rstrip("-"),sum(group),"из",len(group))
    print("Запросов",len(traces),"· Вызовов модели",len(llm),"· Токенов",tokens,"· Вызовов без данных о токенах",
          sum(not e["usage"] for e in llm))
    print("Токены на запрос и на успешный сценарий",
          round(tokens/len(traces),1),round(tokens/max(1,sum(finished)),1))
    print("Ошибок",sum(t["state"]=="error" for t in traces),
          "· Отмен",sum(t["state"]=="cancelled" for t in traces),
          "· Остановок по лимиту",sum("limit" in t.get("error","") for t in traces),
          "· Запросов с повтором",sum(t["retries"]>0 for t in traces))
    print("Время в мс (p50 и p95)")
    print("До первого текста", quantiles(t["ttft_ms"] for t in traces))
    print("До конца ответа", quantiles(t["ms"] for t in traces))
    print("До первого текста модели", quantiles(e["ttft_ms"] for e in llm))
    print("Весь вызов модели", quantiles(e["ms"] for e in llm))
    print("Вызов инструмента", quantiles(e["ms"] for e in tools))
    print("Только поиск", quantiles(e["ms"] for e in tools if e["name"]=="search_knowledge"))
    print("Без времени модели", quantiles(t["ms"]-sum(e["ms"] for e in t["llm"]) for t in traces))
    for a in (1,2):
        print("Проход",a,"· Успешных сценариев",sum(ok for ok,r in zip(finished,rows) if r["attempt"]==a))
    print("Ответ поменялся при повторе",[i for i in sorted(set(ids)) if
        len({answers(r) for r in rows if r["case"]==i})>1])


if __name__=="__main__":
    categories = {r["case_id"]:r["category"] for name in ("eval","extra")
                  for r in read_rows(ROOT.parent/"data"/f"cases_{name}.jsonl")}
    with (ROOT/"scores.csv").open(encoding="utf-8",newline="") as f:
        scores = {(s["version"],s["case"],s["attempt"]):s for s in csv.DictReader(f)}
    for path in sorted((ROOT/"raw").glob("eval-*.jsonl")):
        rows=read_rows(path)
        assert len(rows)==72 and set((r["case"],r["attempt"]) for r in rows)=={
            (k,a) for k in categories for a in (1,2)}
        report(rows,scores)
    for path in sorted((ROOT/"raw").glob("load-*.json")):
        obj=json.loads(path.read_text(encoding="utf-8"))
        rows=obj["rows"]
        assert len(rows)==30
        print("Клиентов",obj["summary"]["n"],"· Успешных запросов",sum(r["ok"] for r in rows),"из",len(rows))
        print("До первого текста и до конца ответа в мс (p50 и p95)",
              quantiles(r["ttft"] for r in rows),quantiles(r["ms"] for r in rows))
        print("Запросов в секунду", round(len(rows)/obj["summary"]["seconds"],3),"· Токенов",
              sum(e["usage"]["total_tokens"] for r in rows for e in r.get("llm",[]) if e["usage"]))
