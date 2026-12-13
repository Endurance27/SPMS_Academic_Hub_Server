"""JaaS token issuance, webhook authentication and meeting timeline reconstruction."""
import base64
import hashlib
import hmac
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from uuid import UUID

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from jose import jwk, jwt
from pydantic import ValidationError
from sqlalchemy import select

from app.core.config import settings
from app.models.attendance import JaaSEvent
from app.models.user import UserRole
from app.schemas.attendance import JaaSWebhook

EVENT_TYPES = {"ROOM_CREATED", "PARTICIPANT_JOINED", "PARTICIPANT_LEFT", "ROOM_DESTROYED"}


def signing_key():
    app_id = settings.jaas_app_id
    if not (app_id and settings.JAAS_API_KEY_ID.startswith(app_id + "/")
            and settings.JAAS_WEBHOOK_SECRET and settings.JAAS_PRIVATE_KEY_BASE64):
        raise HTTPException(503, "JaaS credentials or webhook secret missing or inconsistent")
    return _load_key(settings.JAAS_PRIVATE_KEY_BASE64.strip())


@lru_cache(maxsize=1)
def _load_key(encoded):
    # Avoid decoding and validating the same RSA key on every student join.
    try:
        pem = base64.b64decode(encoded, validate=True)
        key = serialization.load_pem_private_key(pem, password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError
        return jwk.construct(pem, "RS256")
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise HTTPException(503, "Invalid JaaS RSA private key") from None


def meeting_access(session, user, enrolled):
    host = user.id == session.lecturer_id
    if not host and (user.role != UserRole.STUDENT or user.id not in enrolled):
        raise HTTPException(403, "You are not registered for this lecture")
    app_id = settings.jaas_app_id
    now = datetime.now(timezone.utc)
    claims = {
        "iss": "chat", "aud": "jitsi", "sub": app_id,
        "room": session.jitsi_room_name,
        "iat": now, "nbf": now - timedelta(seconds=30), "exp": now + timedelta(minutes=5),
        "context": {
            "room": {"regex": False},
            "user": {"id": str(user.id), "name": user.name, "moderator": "true" if host else "false"},
        },
    }
    return {
        "app_id": app_id,
        "domain": "8x8.vc",
        "room_name": f"{app_id}/{session.jitsi_room_name}",
        "jwt": jwt.encode(claims, signing_key(), algorithm="RS256", headers={"kid": settings.JAAS_API_KEY_ID}),
        "is_host": host,
    }


def verify_webhook(body: bytes, signature: str) -> JaaSWebhook:
    """Authenticate exact bytes before decoding. Delivery time differs from event time."""
    if not settings.JAAS_WEBHOOK_SECRET or not settings.jaas_app_id:
        raise HTTPException(503, "JaaS webhooks are not configured")
    fields = defaultdict(list)
    for pair in signature.split(","):
        key, _, value = pair.strip().partition("=")
        fields[key].append(value)
    invalid = HTTPException(401, "Invalid or expired JaaS signature")
    if len(fields["t"]) != 1:
        raise invalid
    stamp = fields["t"][0]
    if not stamp.isascii() or not stamp.isdigit() or len(stamp) not in (10, 13):
        raise invalid
    seconds = int(stamp) / (1000 if len(stamp) == 13 else 1)
    if abs(time.time() - seconds) > 300:
        raise invalid
    digest = hmac.digest(settings.JAAS_WEBHOOK_SECRET.encode(), stamp.encode() + b"." + body, hashlib.sha256)
    expected = base64.b64encode(digest)
    if not any(hmac.compare_digest(expected, value.encode()) for value in fields["v1"]):
        raise invalid
    try:
        event = JaaSWebhook.model_validate_json(body)
    except ValidationError:
        raise HTTPException(400, "Malformed JaaS event") from None
    if event.appId != settings.jaas_app_id or not event.fqn.startswith(event.appId + "/"):
        raise HTTPException(403, "Unexpected JaaS application")
    return event


def event_row(event, session_id):
    user_id = jid = None
    if event.eventType.startswith("PARTICIPANT_"):
        try:
            user_id = UUID(str(event.data.get("id")))
        except ValueError:
            return None  # Unidentified guest or service participant.
        jid = event.data.get("participantJid")
        if not isinstance(jid, str) or not 0 < len(jid) <= 512:
            raise HTTPException(400, "Missing or invalid participant JID")
    return JaaSEvent(
        session_id=session_id, event_id=event.idempotencyKey, event_type=event.eventType,
        occurred_at=datetime.fromtimestamp(event.timestamp / 1000, timezone.utc),
        user_id=user_id, participant_jid=jid,
    )


async def events_for(db, session):
    result = await db.execute(select(JaaSEvent).where(JaaSEvent.session_id == session.id)
                              .order_by(JaaSEvent.occurred_at, JaaSEvent.event_type))
    return list(result.scalars())


def summarize(session, events, end, *, history=None):
    """Replay sorted events, counting the union of simultaneous device intervals."""
    created = next((e.occurred_at for e in events if e.event_type == "ROOM_CREATED"), session.opened_at)
    start = max(session.opened_at, created)
    # Keep connection intervals only for reports. Live polling needs just the union.
    devices = defaultdict(dict)
    since, joined = {}, {}
    durations = defaultdict(timedelta)
    for event in events:
        if event.occurred_at > end:
            break
        user = event.user_id
        if user is None:
            continue
        at = max(start, event.occurred_at)
        if event.event_type == "PARTICIPANT_JOINED":
            joined.setdefault(user, at)
            since.setdefault(user, at)
            if event.participant_jid in devices[user]:
                continue
            interval = None
            if history is not None:
                interval = {"joined_at": at, "left_at": None, "duration_seconds": (end - at).total_seconds()}
                history.setdefault(user, []).append(interval)
            devices[user][event.participant_jid] = interval
        elif event.participant_jid in devices[user]:
            interval = devices[user].pop(event.participant_jid)
            if interval is not None:
                interval["left_at"] = at
                interval["duration_seconds"] = (at - interval["joined_at"]).total_seconds()
            if not devices[user]:
                durations[user] += at - since.pop(user)
    for user, at in since.items():
        durations[user] += max(timedelta(), end - at)
    elapsed = end - start
    qualified = {
        user for user, duration in durations.items()
        if elapsed > timedelta() and duration * 100 >= elapsed * session.minimum_attendance_percent
    }
    return start, durations, joined, set(since), qualified
