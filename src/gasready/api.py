"""FastAPI application factory."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader

from gasready import __version__
from gasready.audit import AuditMiddleware, AuditSink, JsonlAuditSink
from gasready.auth import ApiKeyRecord, Authenticator, AuthError, parse_api_keys
from gasready.config import Settings, load_settings
from gasready.engine import (
    AllProvidersFailed,
    EstimateResult,
    EstimationEngine,
    NoProvidersConfigured,
    ProviderResult,
    TxRequest,
    UnknownChain,
)
from gasready.gas_model import MODEL_VERSION, AccessListEntry
from gasready.risk import RiskAssessment, assess_estimate
from gasready.schemas import (
    BundlerOut,
    ChainOut,
    ErrorResponse,
    EstimateRequest,
    EstimateResponse,
    FlagOut,
    GasBreakdown,
    HealthResponse,
    ModelInfo,
    ProviderOut,
    StateDetail,
    UserOpEstimateRequest,
    UserOpEstimateResponse,
    UserOpGas,
)
from gasready.userop import UserOpResult, assess_userop, estimate_userop

API_KEY_HEADER = APIKeyHeader(name="X-API-Key", auto_error=False)

ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    400: {"model": ErrorResponse, "description": "Semantically invalid request"},
    401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
    404: {"model": ErrorResponse, "description": "Unknown chain"},
    422: {"model": ErrorResponse, "description": "Invalid input or transaction reverts"},
    429: {"model": ErrorResponse, "description": "Rate limit or monthly quota exceeded"},
    503: {"model": ErrorResponse, "description": "No provider could answer"},
}


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        error: str,
        detail: str,
        providers: list[ProviderResult] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.headers = headers or {}
        self.status = status
        self.error = error
        self.detail = detail
        self.providers = providers or []


def provider_out(p: ProviderResult) -> ProviderOut:
    return ProviderOut(
        name=p.provider,
        ok=p.ok,
        latency_ms=p.latency_ms,
        estimate=p.estimate,
        execution=p.execution,
        includes_state_gas=p.includes_state_gas,
        error_kind=p.error_kind,
        error=p.error,
    )


def flags_out(assessment: RiskAssessment) -> list[FlagOut]:
    return [FlagOut(**asdict(f)) for f in assessment.flags]


def to_response(
    request_id: str, res: EstimateResult, assessment: RiskAssessment
) -> EstimateResponse:
    return EstimateResponse(
        request_id=request_id,
        chain=res.chain.key,
        chain_id=res.chain.chain_id,
        gas=GasBreakdown(
            recommended=res.recommended,
            execution=res.execution_gas,
            state=res.state.state_gas,
            buffer=res.buffer,
            intrinsic=res.intrinsic,
        ),
        state_detail=StateDetail(
            new_accounts=res.state.new_accounts,
            code_bytes=res.state.code_bytes,
            storage_slots=res.state.storage_slots,
            reasons=list(res.state.reasons),
        ),
        confidence=assessment.confidence,
        risk_level=assessment.risk_level,
        flags=flags_out(assessment),
        providers=[provider_out(p) for p in res.providers],
        model=ModelInfo(
            version=MODEL_VERSION, fork=res.fork.name, provisional=res.fork.provisional
        ),
        notes=res.notes,
    )


def to_userop_response(
    request_id: str, res: UserOpResult, assessment: RiskAssessment
) -> UserOpEstimateResponse:
    rec = res.recommended
    return UserOpEstimateResponse(
        request_id=request_id,
        chain=res.chain.key,
        chain_id=res.chain.chain_id,
        entry_point=res.entry_point,
        deploys_account=res.deploys_account,
        gas=UserOpGas(
            pre_verification_gas=rec["preVerificationGas"],
            verification_gas_limit=rec["verificationGasLimit"],
            call_gas_limit=rec["callGasLimit"],
            paymaster_verification_gas_limit=rec.get("paymasterVerificationGasLimit"),
            paymaster_post_op_gas_limit=rec.get("paymasterPostOpGasLimit"),
            state_gas=res.state.state_gas,
            total=res.total,
        ),
        bundler_estimate=res.bundler_gas,
        state_detail=StateDetail(
            new_accounts=res.state.new_accounts,
            code_bytes=res.state.code_bytes,
            storage_slots=res.state.storage_slots,
            reasons=list(res.state.reasons),
        ),
        confidence=assessment.confidence,
        risk_level=assessment.risk_level,
        flags=flags_out(assessment),
        bundlers=[BundlerOut(**provider_out(b).model_dump(), gas=b.gas) for b in res.bundlers],
        model=ModelInfo(
            version=MODEL_VERSION, fork=res.fork.name, provisional=res.fork.provisional
        ),
        notes=res.notes,
    )


def to_tx(body: EstimateRequest) -> TxRequest:
    t = body.transaction
    data = bytes.fromhex(t.data[2:])
    if t.to is None and not data:
        raise ApiError(400, "empty_creation", "contract creation requires non-empty data")
    return TxRequest(
        sender=t.from_,
        to=t.to,
        value=t.value,
        data=data,
        gas=t.gas,
        access_list=tuple(AccessListEntry(a.address, tuple(a.storage_keys)) for a in t.access_list),
    )


def map_engine_error(exc: UnknownChain | NoProvidersConfigured | AllProvidersFailed) -> ApiError:
    if isinstance(exc, UnknownChain):
        return ApiError(404, "unknown_chain", f"chain {exc} is not supported")
    if isinstance(exc, NoProvidersConfigured):
        return ApiError(503, "no_providers", f"no providers configured for chain {exc}")
    if exc.all_reverted:
        return ApiError(
            422,
            "execution_reverted",
            "the transaction reverts on every provider; it cannot succeed as built",
            exc.results,
        )
    return ApiError(503, "providers_unavailable", "no provider returned an estimate", exc.results)


def require_api_key(
    request: Request, api_key: Annotated[str | None, Depends(API_KEY_HEADER)]
) -> ApiKeyRecord:
    """Authenticate + rate-limit + quota; stores the key id (never the key) on request.state."""
    auth: Authenticator = request.app.state.authenticator
    try:
        record = auth.check(api_key)
    except AuthError as exc:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        raise ApiError(exc.status, exc.error, exc.detail, headers=headers) from None
    request.state.key_id = record.key_id
    return record


ApiKey = Annotated[ApiKeyRecord, Depends(require_api_key)]


def create_app(
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    authenticator: Authenticator | None = None,
    audit_sink: AuditSink | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    auth = authenticator or Authenticator(parse_api_keys(settings.api_keys))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with httpx.AsyncClient(transport=transport) as http:
            app.state.engine = EstimationEngine(settings, http)
            yield

    app = FastAPI(
        title="GasReady API",
        version=__version__,
        description="Reliable, Glamsterdam-aware gas estimates: execution + state gas, "
        "risk flags, confidence and multi-provider comparison.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.authenticator = auth
    app.state.audit_sink = audit_sink or JsonlAuditSink(settings.audit_log_path)

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        request.state.request_id = uuid.uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    # Added last => outermost: sees the final status/body of every audited request.
    app.add_middleware(AuditMiddleware, sink=app.state.audit_sink)

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        body = ErrorResponse(
            request_id=request.state.request_id,
            error=exc.error,
            detail=exc.detail,
            providers=[provider_out(p) for p in exc.providers],
        )
        return JSONResponse(status_code=exc.status, content=body.model_dump(), headers=exc.headers)

    @app.get("/healthz", response_model=HealthResponse, summary="Liveness probe")
    async def healthz() -> HealthResponse:
        return HealthResponse(status="ok", version=__version__, model_version=MODEL_VERSION)

    @app.get("/v1/chains", response_model=list[ChainOut], summary="Supported chains")
    async def chains() -> list[ChainOut]:
        return [
            ChainOut(
                key=c.key,
                chain_id=c.chain_id,
                fork=c.fork,
                state_gas=c.fork_params.state_gas_enabled,
                provisional=c.fork_params.provisional,
                providers=len(c.providers),
                bundlers=len(c.bundlers),
            )
            for c in settings.chains.values()
        ]

    @app.post(
        "/v1/estimate",
        response_model=EstimateResponse,
        responses=ERROR_RESPONSES,
        summary="Estimate gas for a transaction (execution + state gas, risk flags)",
    )
    async def estimate(
        body: EstimateRequest,
        request: Request,
        _key: ApiKey,
    ) -> EstimateResponse:
        engine: EstimationEngine = request.app.state.engine
        tx = to_tx(body)
        try:
            res = await engine.estimate(body.chain, tx)
        except (UnknownChain, NoProvidersConfigured, AllProvidersFailed) as exc:
            raise map_engine_error(exc) from None
        assessment = assess_estimate(res, settings.divergence_threshold_bps)
        return to_response(request.state.request_id, res, assessment)

    @app.post(
        "/v1/estimate/userop",
        response_model=UserOpEstimateResponse,
        responses=ERROR_RESPONSES,
        summary="Estimate gas for an ERC-4337 UserOperation (state-gas aware)",
    )
    async def estimate_userop_route(
        body: UserOpEstimateRequest,
        request: Request,
        _key: ApiKey,
    ) -> UserOpEstimateResponse:
        engine: EstimationEngine = request.app.state.engine
        userop = body.user_operation.model_dump(exclude_none=True)
        try:
            res = await estimate_userop(
                engine,
                body.chain,
                userop,
                body.entry_point,
                account_code_bytes=body.hints.account_code_bytes,
                new_storage_slots=body.hints.new_storage_slots,
            )
        except (UnknownChain, NoProvidersConfigured, AllProvidersFailed) as exc:
            raise map_engine_error(exc) from None
        assessment = assess_userop(res, settings.divergence_threshold_bps)
        return to_userop_response(request.state.request_id, res, assessment)

    return app
