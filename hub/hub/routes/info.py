"""GET /v1/info (unsigned).

M40: ``GET /v1/info?role=1`` adds ``role`` (active or standby) and ``epoch`` to the signed answer.
Without the query the answer stays exactly as before, because older nodes refuse unknown fields.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.responses import Response
from suckerpot_netproto import ProtoError, models
from suckerpot_netproto.enums import INFO_ROLE_QUERY, PROTOCOL

from ..auth import MAX_BODY_DEFAULT, MAX_BODY_OBSERVATIONS, bind_unsigned, reply
from ..context import get_ctx
from .enrol import current_difficulty

router = APIRouter()


@router.get("/info")
async def info(request: Request) -> Response:
    ctx = get_ctx(request)
    bind_unsigned(request)
    probe = request.url.query == INFO_ROLE_QUERY
    limiter = ctx.address_limiter
    wait = limiter.check_role_probe(request) if probe else limiter.check_unsigned(request)
    if wait:
        raise ProtoError("rate_limited", str(wait))
    difficulty = current_difficulty(ctx, request)
    s = ctx.settings
    body = models.InfoResponse(
        protocols=[PROTOCOL],
        hub_key=ctx.hub_key,
        pow=models.PowInfo(algorithm="sha256-leading-zero-bits", difficulty=difficulty),
        limits=models.Limits(
            max_observations_bytes=MAX_BODY_OBSERVATIONS,
            max_body_bytes=MAX_BODY_DEFAULT,
            max_sources=models.MAX_SOURCES,
            max_payloads=models.MAX_PAYLOADS,
            max_c2=models.MAX_C2,
            max_files=models.MAX_FILES,
            max_reveals=models.MAX_REVEALS,
            max_rechecks=models.MAX_RECHECKS,
        ),
        thresholds=models.Thresholds(min_nodes=s.min_nodes, min_age_days=s.node_min_age_days),
        today=ctx.today().isoformat(),
    )
    payload = body.model_dump(mode="json", exclude={"role", "epoch"})
    if probe:
        async with ctx.sessionmaker() as session:
            state = await ctx.role_state(session)
        payload.update(role=state.role, epoch=state.epoch)
    return reply(request, ctx, 200, payload)
