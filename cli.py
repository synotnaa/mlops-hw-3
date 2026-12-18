import argparse
import os
import uuid
import json
import httpx

parser = argparse.ArgumentParser()
parser.add_argument(
    "action", choices=["ask", "confirm", "remember", "forget", "history", "health"]
)
parser.add_argument("args", nargs="*")
parser.add_argument("--user", default="alice")
parser.add_argument("--chat", default="demo")
parser.add_argument("--key", default=uuid.uuid4().hex)
a = parser.parse_args()
with httpx.Client(
    base_url="http://localhost:8000",
    timeout=130,
    headers={"Authorization": "Bearer " + os.environ[a.user.upper()]},
) as c:
    if a.action in ("ask", "confirm"):
        field = "text" if a.action == "ask" else "proposal"
        with c.stream(
            "POST",
            "/chat",
            json={"chat": a.chat, "idempotency_key": a.key, field: " ".join(a.args)},
        ) as r:
            if not r.is_success:
                r.read()
                detail = r.json().get("detail")
                raise SystemExit(detail if isinstance(detail, str) else "Проверь параметры запроса")
            for line in r.iter_lines():
                e = json.loads(line)
                if e["event"] == "start":
                    print("Номер запроса rid", e["rid"])
                    if e["replay"]:
                        print("Этот запрос уже прошёл, вот сохранённый ответ")
                elif e["event"] == "text":
                    print(e["text"], end="", flush=True)
                elif e["event"] == "error":
                    print("\nЗапрос не прошёл, причина", e["error"])
                else:
                    print()
                    if e.get("proposal"):
                        print("Номер для подтверждения pid", e["proposal"]["pid"])
    else:
        if a.action in ("history", "health"):
            r = c.get("/history/" + a.chat if a.action == "history" else "/health")
        else:
            r = c.put(
                "/memory",
                json={
                    "key": a.args[0],
                    "value": " ".join(a.args[1:]) if a.action == "remember" else None,
                },
            )
        r.raise_for_status()
        data = r.json()
        if a.action == "health":
            print("Версия", data["config"], "· Сборка", data["code"])
            print("Фрагментов в индексе", data["chunks"])
            print("Сервис domain", "доступен" if data["domain"] else "недоступен")
            print("Модель llm", "доступна" if data["llm"] else "недоступна")
        elif a.action == "history":
            if not data:
                print("В этом чате пока нет сообщений")
            for turn in data:
                print("Ты\n" + turn["question"])
                print("Агент\n" + turn["answer"] + "\n")
        else:
            print("Факт удалён" if data["deleted"] else "Факт сохранён", data["k"])
