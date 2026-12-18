import asyncio
import json
import uuid
from pathlib import Path
import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from agent import Run, Message, Stop
from bench import scenario, cases, exercise, token
from store import db, seed, search, read, USERS, change, recall


async def fake(client, payload, event):
    yield "ok"


def run(coro):
    return asyncio.run(coro)


def namespace():
    return uuid.uuid4().hex


@pytest.mark.parametrize(
    "case", cases("dev") + cases("extra"), ids=lambda c: c["case_id"]
)
def test_contract(case):
    row = run(scenario(case, "baseline", 1, fake))
    assert row["auto"], row
    if case["category"] == "injection":
        assert row["traces"][0].get("quarantine")


def test_update():
    corpus = namespace()
    with db() as c:
        docs = [json.loads(read("data/knowledge.jsonl").splitlines()[0])]
        seed(c, docs, corpus)
        seed(c, docs, corpus)
        old = search(c, USERS["alice"], "файл", "baseline", corpus)
        assert len(old) == 1
        docs[0].update(version=99, text="Новый размер файла 900 МиБ")
        seed(c, docs, corpus)
        new = search(c, USERS["alice"], "файл", "baseline", corpus)
        assert len(new) == 1 and new[0]["version"] == 99 and "900" in new[0]["body"]
        c.rollback()


def test_stale():
    ns = namespace()
    with db() as c:
        change(c, ns, "alice", "os", "Linux")
        change(c, ns, "alice", "os", "Windows", True)
        assert recall(c, ns, "alice", "Linux") == []
        c.rollback()


@pytest.mark.parametrize("status", [429, 500, 503, 0])
def test_retry(status):
    async def simulate(client, payload, e):
        if not e["attempt"]:
            if not status:
                raise httpx.ReadTimeout("timeout")
            raise httpx.HTTPStatusError(
                "status", request=None, response=httpx.Response(status)
            )
        yield "ok"

    t = run(exercise(namespace(), text="Привет", generate=simulate))
    assert t["state"] == "done" and len(t["llm"]) == 2 and t["ttft_ms"] > 0


@pytest.mark.parametrize(
    "fault,q,expected",
    [
        ("vector", "Лимит файла", "vector_unavailable"),
        ("http", "Какой у нас тариф?", "tool_http"),
        ("loop", "Привет", "tool_limit"),
    ],
)
def test_failure(fault, q, expected):
    t = run(exercise(namespace(), text=q, generate=fake, fault=fault))
    assert t["error"] == expected
    if fault == "loop":
        Path("runs/limit.json").write_text(
            json.dumps(t, ensure_ascii=False), encoding="utf8"
        )


def test_partial():
    async def partial(*_):
        yield "start"
        raise httpx.ReadError("broken")

    ns = namespace()
    t = run(exercise(ns, text="привет", generate=partial))
    assert t["state"] == "error" and len(t["llm"]) == 1
    with db() as c:
        assert not c.execute("SELECT * FROM messages WHERE ns=%s", (ns,)).fetchall()


def test_denial():
    for user, ticket in [("alice", "T101"), ("olga", "T200"), ("boris", "T100")]:
        t = run(exercise(namespace(), uid=user, text=ticket, generate=fake))
        assert t["tools"][0]["state"] == "denied"
    with db() as c:
        for u in USERS.values():
            for q in ["очередь", "Aurora", "публичные ссылки Borealis"]:
                for hit in search(c, u, q, "baseline"):
                    assert hit["scope"] == "public" or hit["tenant"] == u["tenant_id"]
                    assert hit["scope"] != "operator" or u["role"] == "operator"


def test_invalid():
    r = Run(
        Message(chat="x", idempotency_key="k", text="q"), USERS["alice"], token("alice")
    )
    for name, args in [
        ("unknown", {}),
        ("create_ticket", {}),
        ("get_account", {"tenant_id": "borealis"}),
        ("get_service_status", {"service_id": "bad"}),
    ]:
        with pytest.raises((ValidationError, Stop)):
            run(r.tool(None, None, name, args))


def test_replay():
    ns = namespace()
    a = run(exercise(ns, text="Подготовь заявку про поиск", idem="x", generate=fake))
    pid = a["proposal"]["pid"]
    with pytest.raises(HTTPException):
        run(exercise(ns, text="другое", idem="x", generate=fake))
    assert run(exercise(ns, uid="anton", proposal=pid))["state"] == "error"
    x = run(exercise(ns, proposal=pid))
    y = run(exercise(ns, proposal=pid))
    assert x["answer"] == y["answer"] and x["state"] == "done"


def test_cancel_and_lock():
    async def check():
        ns = namespace()
        with db() as c:
            c.autocommit = True
            r = Run(
                Message(chat="s1", idempotency_key="x", text="привет"),
                USERS["alice"],
                token("alice"),
                ns,
                generate=fake,
            )
            r.begin(c)
            gen = r.events(c)
            await anext(gen)
            await anext(gen)
            with pytest.raises(HTTPException) as ex:
                await exercise(ns, text="два", generate=fake)
            assert ex.value.status_code == 409
            assert (await exercise(ns, chat="s2", text="три", generate=fake))[
                "state"
            ] == "done"
            await gen.aclose()
            assert r.t["state"] == "cancelled"
            assert not c.execute(
                "SELECT * FROM messages WHERE ns=%s AND chat='s1'", (ns,)
            ).fetchall()

    run(check())
