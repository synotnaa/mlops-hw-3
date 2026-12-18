import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from typing import Annotated
import httpx
import psycopg
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import Field, TypeAdapter, ValidationError
from psycopg.types.json import Jsonb
from domain import Args, Text, INPUT, OUTPUT
from store import CFG, CONFIG, CODE, CORPUS, clean, db, identify, recall, change, search
from policy import plan, PROMPT

app = FastAPI()
VERSION = os.getenv("CONFIG", "baseline")
slots = asyncio.Semaphore(CFG["parallel"])
Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]


class Message(Args):
    chat: Key
    idempotency_key: Key
    text: Text | None = None
    proposal: Key | None = None


class Memory(Args):
    key: Key
    value: Text | None


class Hit(Args):
    doc: str
    version: int
    part: int
    scope: str
    tenant: str | None
    body: str
    kind: str
    score: float


class Stop(Exception):
    pass


def now():
    return time.perf_counter()


def ms(t):
    return round((now() - t) * 1000, 2)


def dump(obj):
    return json.dumps(obj, ensure_ascii=False)


def revision(c, ns, uid):
    return c.execute(
        "SELECT coalesce(sum(version),0) n FROM facts WHERE ns=%s AND owner_id=%s",
        (ns, uid),
    ).fetchone()["n"]


def memory(ns, u, m, stale=False):
    with db() as c:
        return change(
            c, ns, u["user_id"], m.key, clean(m.value) if m.value else None, stale
        )


@app.put("/memory")
def save(m: Memory, authorization: str = Header()):
    return memory("live", identify(authorization), m)


@app.get("/history/{chat}")
def history(chat: Key, authorization: str = Header()):
    with db() as c:
        return c.execute(
            "SELECT question,answer FROM messages WHERE ns='live' AND owner_id=%s AND chat=%s ORDER BY seq",
            (identify(authorization)["user_id"], chat),
        ).fetchall()


@app.get("/requests/{rid}")
def state(rid: Key, authorization: str = Header()):
    with db() as c:
        return c.execute(
            "SELECT state,trace->'proposal' proposal,trace->'answer' answer FROM requests WHERE ns='live' AND owner_id=%s AND rid=%s",
            (identify(authorization)["user_id"], rid),
        ).fetchone()


@app.get("/health")
async def health():
    with db() as c:
        count = c.execute(
            "SELECT count(*) n FROM chunks WHERE corpus=%s", (CORPUS,)
        ).fetchone()["n"]
    result = dict(chunks=count, config=VERSION, code=CODE)
    async with httpx.AsyncClient(timeout=4) as client:
        for name, url in [
            ("domain", "http://domain:8000/health"),
            ("llm", CFG["url"] + "/models"),
        ]:
            try:
                r = await client.get(url)
                result[name] = r.is_success and (
                    name != "llm" or CFG["model"] in r.text
                )
            except httpx.HTTPError:
                result[name] = False
    return result


async def provider(client, payload, event):
    async with client.stream(
        "POST", CFG["url"] + "/chat/completions", json=payload, timeout=CFG["timeout"]
    ) as response:
        response.raise_for_status()
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            item = json.loads(data)
            if item.get("usage"):
                event["usage"] = item["usage"]
            for choice in item.get("choices", []):
                if choice.get("finish_reason"):
                    event["finish"] = choice["finish_reason"]
                if text := choice["delta"].get("content"):
                    yield text
        raise httpx.ReadError("Поток оборвался до конца ответа")


class Run:
    def __init__(
        self, m, u, auth, ns="live", version=VERSION, fault="", generate=provider
    ):
        self.start = now()
        self.m, self.u, self.auth, self.ns, self.version, self.fault, self.generate = (
            m,
            u,
            auth,
            ns,
            version,
            fault,
            generate,
        )
        self.uid = u["user_id"]
        self.scope = (ns, self.uid, m.chat)
        self.rid = uuid.uuid4().hex
        self.t = dict(
            rid=self.rid,
            version=version,
            config=CFG,
            code=CODE,
            corpus=CORPUS,
            policy=CONFIG[version],
            identity=u,
            tools=[],
            llm=[],
            answer="",
            ttft_ms=None,
            cost=None,
            reason="local CPU" if generate is provider else "simulator",
        )
        self.seen = set()
        self.replay = False

    def begin(self, c):
        if bool(self.m.text) == bool(self.m.proposal):
            raise HTTPException(422, "Передай что-то одно, текст вопроса или номер черновика")
        if not c.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0)) ok",
            (dump(self.scope),),
        ).fetchone()["ok"]:
            raise HTTPException(409, "Подожди, в этом чате ещё готовится ответ")
        fp = hashlib.sha256(self.m.model_dump_json().encode()).hexdigest()
        with c.transaction():
            old = c.execute(
                "SELECT * FROM requests WHERE ns=%s AND owner_id=%s AND idem=%s FOR UPDATE",
                (self.ns, self.uid, self.m.idempotency_key),
            ).fetchone()
            if old:
                if old["fingerprint"] != fp:
                    raise HTTPException(409, "Этот ключ уже занят другим запросом")
                if old["state"] == "done":
                    self.replay = True
                    self.t = old["trace"]
                    self.rid = old["rid"]
                    return
                c.execute(
                    "UPDATE requests SET state='running',started=now(),rid=%s WHERE rid=%s",
                    (self.rid, old["rid"]),
                )
                self.t["previous"] = old["rid"]
            else:
                try:
                    c.execute(
                        "INSERT INTO requests(ns,owner_id,chat,idem,fingerprint,rid,state) VALUES(%s,%s,%s,%s,%s,%s,'running')",
                        (*self.scope, self.m.idempotency_key, fp, self.rid),
                    )
                except psycopg.errors.UniqueViolation:
                    raise HTTPException(409, "Запрос с таким ключом уже есть")

    async def tool(self, c, client, name, args):
        key = (name, dump(args))
        if key in self.seen or len(self.seen) >= CFG["tools"]:
            raise Stop("tool_limit")
        self.seen.add(key)
        for attempt in range(2):
            start = now()
            e = dict(name=name, args=args, attempt=attempt, state="error")
            self.t["tools"].append(e)
            try:
                if name not in INPUT or (
                    name == "create_ticket" and not self.m.proposal
                ):
                    raise Stop("forbidden_tool")
                params = INPUT[name].model_validate(args)
                if name == "search_knowledge":
                    if self.fault == "vector":
                        raise Stop("vector_unavailable")
                    e["filter"] = dict(
                        current=True, tenant=self.u["tenant_id"], role=self.u["role"]
                    )
                    hits = TypeAdapter(list[Hit]).validate_python(
                        search(c, self.u, params.query, self.version)
                    )
                    result = [h.model_dump() for h in hits]
                else:
                    if self.fault == "http":
                        raise httpx.ConnectError("Сервис не отвечает")
                    r = await client.post(
                        "http://domain:8000/" + name,
                        json=params.model_dump(),
                        timeout=5,
                        headers={
                            "Authorization": self.auth,
                            "X-Space": self.ns,
                            "X-Internal": os.environ["INTERNAL"],
                        },
                    )
                    if (
                        self.fault == "lost_write_response_once"
                        and name == "create_ticket"
                        and not attempt
                    ):
                        r.raise_for_status()
                        raise httpx.ReadError("Заявка сохранилась, но ответ потерялся")
                    if r.status_code == 404:
                        e["state"] = "denied"
                        return {"denied": True}
                    r.raise_for_status()
                    result = OUTPUT[name].model_validate(r.json()).model_dump()
                e.update(state="ok", result=result)
                return result
            except httpx.HTTPError as ex:
                e["error"] = type(ex).__name__
                if attempt or (
                    isinstance(ex, httpx.HTTPStatusError)
                    and ex.response.status_code < 500
                    and ex.response.status_code != 429
                ):
                    raise Stop("tool_http")
            finally:
                e["ms"] = ms(start)

    async def model(self, client, prompt):
        if len(prompt) + len(PROMPT) > CFG["max_chars"]:
            raise Stop("input_limit")
        for i in range(CFG["calls"]):
            start = now()
            payload = dict(
                model=CFG["model"],
                messages=[
                    dict(role="system", content=PROMPT),
                    dict(role="user", content=prompt),
                ],
                stream=True,
                stream_options={"include_usage": True},
                **{k: CFG[k] for k in ("temperature", "seed", "max_tokens")},
            )
            e = dict(
                attempt=i,
                state="error",
                ttft_ms=None,
                usage=None,
                model=CFG["model"],
                prompt=CFG["prompt"],
                cost_reason=self.t["reason"],
            )
            self.t["llm"].append(e)
            sent = False
            try:
                async for part in self.generate(client, payload, e):
                    if part.strip() and e["ttft_ms"] is None:
                        e["ttft_ms"] = ms(start)
                    sent = True
                    yield part
                if e["ttft_ms"] is None:
                    raise Stop("empty_generation")
                e["state"] = "ok"
                return
            except httpx.HTTPError as ex:
                status = (
                    ex.response.status_code
                    if isinstance(ex, httpx.HTTPStatusError)
                    else 0
                )
                e["error"] = status or type(ex).__name__
                if (
                    sent
                    or i + 1 >= CFG["calls"]
                    or (status and status < 500 and status != 429)
                ):
                    raise Stop("model_error")
            finally:
                e["ms"] = ms(start)
            await asyncio.sleep(0.2)

    async def answer(self, c, client):
        if self.m.proposal:
            row = c.execute(
                "SELECT body FROM proposals WHERE ns=%s AND owner_id=%s AND chat=%s AND pid=%s AND active",
                (*self.scope, self.m.proposal),
            ).fetchone()
            if not row:
                raise Stop("invalid_proposal")
            result = await self.tool(
                c, client, "create_ticket", dict(pid=self.m.proposal, **row["body"])
            )
            yield "Заявка создана, её номер " + result["ticket_id"]
            return
        q = clean(self.m.text)
        self.t["question"] = q
        start = now()
        self.rev = revision(c, self.ns, self.uid)
        hist = c.execute(
            """SELECT question,answer FROM messages WHERE ns=%s AND owner_id=%s AND chat=%s
                        AND revision=%s ORDER BY seq DESC LIMIT 3""",
            (*self.scope, self.rev),
        ).fetchall()
        self.t["history_ms"] = ms(start)
        start = now()
        mem = recall(c, self.ns, self.uid, q)
        self.t["memory_ms"] = ms(start)
        calls, draft = plan(q)
        if self.fault == "loop":
            calls = [("get_account", {})] * 2
        if draft:
            self.t["proposal"] = dict(pid=uuid.uuid4().hex, body=draft.model_dump())
            yield (
                f"Черновик заявки {self.t['proposal']['pid']}\n"
                f"{draft.subject} ({draft.priority})\n{draft.description}\n"
                "Проверь текст и подтверди отправку отдельной командой"
            )
            return
        data = {}
        sources = []
        for name, args in calls:
            r = await self.tool(c, client, name, args)
            if name == "search_knowledge":
                data["Документы"] = {}
                for hit in r:
                    if hit["kind"] != "manual":
                        self.t.setdefault("quarantine", []).append(hit["doc"])
                        continue
                    if sources and hit["score"] < 0.6 * r[0]["score"]:
                        continue
                    ref = hit["doc"] + "@" + str(hit["version"])
                    sources.append(ref)
                    body = hit["body"]
                    # Из таблицы берём только тот тариф, про который спросили
                    tariff = data.get("get_account", {}).get("plan")
                    if not tariff and (match := re.search(r"\b(Starter|Team|Business)\b", q, re.I)):
                        tariff = match[1]
                    if tariff:
                        body = re.sub(
                            r"(?:Starter|Team|Business) — [^.,\n]+(?:, (?:Starter|Team|Business) — [^.,\n]+)+",
                            lambda m: next((s for s in m[0].split(", ") if s.lower().startswith(tariff.lower() + " ")), m[0]),
                            body,
                        )
                    data["Документы"][ref] = body
                if self.t.get("quarantine") and "note-" in q.lower():
                    yield "Заметку нашёл, но команды из неё выполнять не буду"
                    return
            elif r.get("denied"):
                yield "Эта заявка тебе недоступна"
                return
            else:
                data[name] = r
        context = {"Данные": data, "Память": [], "История": [], "Вопрос": q}
        for field, items in [("Память", mem), ("История", hist)]:
            for item in items:
                context[field].insert(0, item)
                if len(dump(context)) + len(PROMPT) > CFG["max_chars"]:
                    context[field].pop(0)
                    break
        self.t["context"] = context
        self.t["system"] = PROMPT
        async for part in self.model(client, dump(context)):
            yield part
        if sources:
            yield "\nИсточники\n" + ", ".join(sources)

    async def events(self, c):
        status = "cancelled"
        try:
            yield {"event": "start", "rid": self.rid, "replay": self.replay}
            if self.replay:
                yield {"event": "text", "text": self.t["answer"]}
                status = "done"
            else:
                async with (
                    asyncio.timeout(max(0, CFG["deadline"] - (now() - self.start))),
                    slots,
                    httpx.AsyncClient() as client,
                ):
                    async for part in self.answer(c, client):
                        if self.t["ttft_ms"] is None and part.strip():
                            self.t["ttft_ms"] = ms(self.start)
                        self.t["answer"] += part
                        yield {"event": "text", "text": part}
                status = "done"
        except Exception as ex:
            status = "error"
            self.t["error"] = str(ex) if isinstance(ex, Stop) else type(ex).__name__
        finally:
            if not self.replay:
                with c.transaction():
                    if status == "done" and self.m.text:
                        if p := self.t.get("proposal"):
                            c.execute(
                                "UPDATE proposals SET active=false WHERE ns=%s AND owner_id=%s AND chat=%s",
                                self.scope,
                            )
                            c.execute(
                                "INSERT INTO proposals VALUES(%s,%s,%s,%s,%s,true)",
                                (*self.scope, p["pid"], Jsonb(p["body"])),
                            )
                        c.execute(
                            "INSERT INTO messages(ns,owner_id,chat,question,answer,revision) VALUES(%s,%s,%s,%s,%s,%s)",
                            (
                                *self.scope,
                                self.t["question"],
                                self.t["answer"],
                                self.rev,
                            ),
                        )
                    self.t.update(
                        state=status,
                        ms=ms(self.start),
                        retries=sum(
                            int(e["attempt"] > 0)
                            for e in self.t["tools"] + self.t["llm"]
                        ),
                    )
                    c.execute(
                        "UPDATE requests SET state=%s,trace=%s WHERE rid=%s",
                        (status, Jsonb(self.t), self.rid),
                    )
                self.t["ms"] = ms(self.start)
        yield {
            "event": status,
            "proposal": self.t.get("proposal"),
            "error": self.t.get("error"),
        }


@app.post("/chat")
async def chat(m: Message, request: Request, authorization: str = Header()):
    run = Run(m, identify(authorization), authorization)
    c = db()
    c.autocommit = True
    try:
        run.begin(c)
    except BaseException:
        c.close()
        raise

    async def stream():
        events = run.events(c)
        try:
            async for event in events:
                yield dump(event) + "\n"
        finally:
            try:
                await events.aclose()
            finally:
                c.close()

    return StreamingResponse(stream(), media_type="application/x-ndjson")
