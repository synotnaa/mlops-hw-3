import os
import uuid
from typing import Literal, Annotated
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, StringConstraints
from psycopg.types.json import Jsonb
from store import db, identify, STATE

app = FastAPI()
Service = Literal["auth", "search", "upload"]
Text = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)
]


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Account(Args):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: int
    storage_limit_gib: int


class StatusArgs(Args):
    service_id: Service


class Status(StatusArgs):
    region: str
    status: str
    incident_id: str | None
    description: str


class TicketArgs(Args):
    ticket_id: Annotated[str, StringConstraints(pattern=r"^T[0-9a-f]{1,32}$")]


class Draft(StatusArgs):
    subject: Text
    description: Text
    priority: Literal["P1", "P2", "P3"] = "P3"


class Create(Draft):
    pid: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]


class Ticket(Draft, TicketArgs):
    status: str
    user_id: str
    tenant_id: str


class Query(Args):
    query: Text


INPUT = {
    "get_account": Args,
    "get_service_status": StatusArgs,
    "get_ticket": TicketArgs,
    "create_ticket": Create,
    "search_knowledge": Query,
}
OUTPUT = {
    "get_account": Account,
    "get_service_status": Status,
    "get_ticket": Ticket,
    "create_ticket": Ticket,
}


@app.get("/health")
def health():
    with db() as c:
        c.execute("SELECT 1 FROM tickets LIMIT 1")
    return {"ok": True}


@app.post("/{tool}")
def call(
    tool: str,
    body: dict,
    authorization: str = Header(),
    x_internal: str = Header(),
    x_space: str = Header(),
):
    if x_internal != os.environ["INTERNAL"]:
        raise HTTPException(403)
    u = identify(authorization)
    if tool not in OUTPUT:
        raise HTTPException(400)
    try:
        args = INPUT[tool].model_validate(body)
    except ValueError:
        raise HTTPException(422)
    tenant = u["tenant_id"]
    account = next(a for a in STATE["accounts"] if a["tenant_id"] == tenant)
    if tool == "get_account":
        return Account(**account)
    if tool == "get_service_status":
        return Status(
            **next(
                s
                for s in STATE["service_statuses"]
                if s["service_id"] == args.service_id
                and s["region"] == account["region"]
            )
        )
    with db() as c:
        if tool == "get_ticket":
            rows = c.execute(
                "SELECT body FROM tickets WHERE ns=%s AND body->>'ticket_id'=%s",
                (x_space, args.ticket_id),
            )
            for t in STATE["tickets"] + [r["body"] for r in rows]:
                if (
                    t["ticket_id"] == args.ticket_id
                    and t["tenant_id"] == tenant
                    and (t["user_id"] == u["user_id"] or u["role"] == "operator")
                ):
                    return Ticket(**t)
            raise HTTPException(404, "Эта заявка тебе недоступна")
        data = args.model_dump(exclude={"pid"})
        data.update(user_id=u["user_id"], tenant_id=tenant)
        ticket = dict(data, status="open", ticket_id="T" + uuid.uuid4().hex)
        c.execute(
            "INSERT INTO tickets VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
            (x_space, args.pid, Jsonb(ticket)),
        )
        old = c.execute(
            "SELECT body FROM tickets WHERE ns=%s AND pid=%s", (x_space, args.pid)
        ).fetchone()["body"]
        if any(old[k] != v for k, v in data.items()):
            raise HTTPException(409)
        return Ticket(**old)
