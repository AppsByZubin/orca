"""Daily broker access tokens (Zerodha Kite, Upstox).

`router` is what the UI's Tokens page uses, behind the dashboard login.
`push_router` is for scripts: one write-only route guarded by its own API key.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from orca.schemas.api import BrokerTokenIn, BrokerTokenOut, TokenPushIn, TokenPushOut
from orca.services import broker_tokens as svc
from orca.services.broker_tokens import Broker
from orca.web.security import require_push_key

router = APIRouter(prefix="/tokens", tags=["tokens"])
push_router = APIRouter(prefix="/tokens", tags=["tokens"], dependencies=[Depends(require_push_key)])


@push_router.post("/push", response_model=TokenPushOut)
def push_tokens(body: TokenPushIn) -> dict:
    """Push today's Zerodha and/or Upstox token without a dashboard login
    (header `X-API-Key: <ORCA_TOKEN_PUSH_KEY>`).

    Each token is checked with its broker; a rejected one is not saved. A broker
    left out of the body has its current token checked. The answer is 200 even
    when a token is bad - read the top-level `ok`, true only if both work."""
    if body.zerodha is None and body.upstox is None:
        raise HTTPException(400, "send a zerodha and/or upstox token")
    zerodha = svc.push_token("kite", body.zerodha)
    upstox = svc.push_token("upstox", body.upstox)
    return {"ok": zerodha["ok"] and upstox["ok"], "zerodha": zerodha, "upstox": upstox}


@router.get("", response_model=list[BrokerTokenOut])
def list_tokens() -> list[dict]:
    """Presence and expiry of each broker token. No broker calls - cheap to poll."""
    return svc.all_statuses()


@router.put("/{broker}", response_model=BrokerTokenOut)
def save_token(broker: Broker, body: BrokerTokenIn, verify: bool = True) -> dict:
    """Store today's token. With verify (default) the broker is asked first, and
    a token it rejects is not saved; if it cannot be reached the token is saved
    with verified=null."""
    try:
        return svc.save_token(broker, body.access_token, verify=verify)
    except svc.TokenRejected as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{broker}/verify", response_model=BrokerTokenOut)
def verify_token(broker: Broker) -> dict:
    """Ask the broker whether the current token still works."""
    return svc.verify_saved(broker)


@router.delete("/{broker}", response_model=BrokerTokenOut)
def delete_token(broker: Broker) -> dict:
    return svc.delete_token(broker)
