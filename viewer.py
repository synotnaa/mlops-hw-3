import os
import html
import json
from fastapi import FastAPI, Depends, HTTPException
from fastapi.security import HTTPBasic
from fastapi.responses import HTMLResponse
from store import db

app = FastAPI()


@app.get("/", response_class=HTMLResponse)
def traces(rid: str = "", login=Depends(HTTPBasic())):
    if login.username != "admin" or login.password != os.environ["TRACE_KEY"]:
        raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})
    with db() as c:
        if rid:
            row = c.execute(
                "SELECT trace FROM requests WHERE rid=%s", (rid,)
            ).fetchone()
            return (
                '<meta charset=utf-8><a href="/">Назад</a><pre style="white-space:pre-wrap">'
                + html.escape(json.dumps(row, ensure_ascii=False, indent=2))
                + "</pre>"
            )
        rows = c.execute(
            "SELECT started,rid,state,trace->>'ms' ms, trace->>'version' v FROM requests ORDER BY started DESC LIMIT 100"
        )
        states = {"done": "готово", "running": "в работе", "cancelled": "отменён", "error": "ошибка"}
        return "<h1>Последние запросы в NimbusDesk</h1><p>Нажми на номер запроса, чтобы посмотреть его шаги</p>" + "".join(
            f'<p>{r["started"]} <a href="/?rid={r["rid"]}">{r["rid"]}</a> {r["v"] or ""} {states[r["state"]]} {r["ms"] + " мс" if r["ms"] else ""}</p>'
            for r in rows
        )
