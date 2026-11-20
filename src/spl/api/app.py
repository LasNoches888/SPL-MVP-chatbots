import asyncio
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from src.spl.api.security import RateLimit, RateLimited, authenticate, limited_body, response_signature
from src.spl.ingestion.service import Ingestion
from src.spl.ingestion.wire import Ack, DecisionRequest, Delivery, Fault, Result, Scope, canonical, decode
from src.spl.persistence.store import Store
from src.spl.registry.config import Settings
from src.spl.registry.profiles import current
from src.spl.registry.users import COOKIE, csrf, require_role, session


class Command(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    expected_version: int = Field(ge=1)
    outcome: Literal['APPROVE', 'REJECT']
    reason: Literal['VERIFIED', 'RISK', 'UNVERIFIABLE', 'REQUEST_INVALID']


COMMANDS = {'APPROVE': 'APPROVED_PENDING_VALIDATION', 'REJECT': 'REJECTED'}


def schema(model):
    return {'requestBody': {'required': True, 'content': {'application/json': {
        'schema': {'$ref': '#/components/schemas/' + model.__name__}}}}}


def validate(model, body):
    try:
        return model.model_validate(body)
    except ValidationError:
        raise Fault(422, 'SCHEMA_INVALID') from None


def health(service):
    try:
        with service.store.engine.connect() as connection:
            service.store.lock(connection)
            profile = current(service.store, connection, service.settings)
            service.store.checked_head(connection)
    except Fault as error:
        return {'db': 'OK', 'audit': 'UNAVAILABLE' if error.code == 'AUDIT_INTEGRITY' else 'NOT_CHECKED',
                'registry': 'UNAVAILABLE' if error.code != 'AUDIT_INTEGRITY' else 'OK', 'policy': 'NOT_CHECKED'}
    except SQLAlchemyError:
        return {'db': 'UNAVAILABLE', 'audit': 'NOT_CHECKED', 'registry': 'NOT_CHECKED', 'policy': 'NOT_CHECKED'}
    return {'db': 'OK', 'audit': 'OK', 'registry': 'OK', 'policy': 'OK' if service.policy_ready(profile) else 'UNAVAILABLE'}


def create_app(settings=None, policy=None, *, close_policy=None):
    from src.spl.web.views import install_web

    settings = settings or Settings.load()
    store = Store(settings.database_url, settings.fingerprint_key, settings.audit_key)
    service = Ingestion(store, settings, policy)
    async def review_maintenance():
        while True:
            try:
                await run_in_threadpool(service.sweep_reviews)
                service.review_maintenance_ok = True
            except (Fault, SQLAlchemyError):
                service.review_maintenance_ok = False
            await asyncio.sleep(10)

    @asynccontextmanager
    async def lifespan(app):
        try:
            async with asyncio.TaskGroup() as tasks:
                maintenance = tasks.create_task(review_maintenance())
                try:
                    yield
                finally:
                    maintenance.cancel()
        finally:
            await run_in_threadpool(store.engine.dispose)
            if close_policy is not None:
                await run_in_threadpool(close_policy)

    service.review_maintenance_ok = None
    app = FastAPI(title='SPL role B API', version='1.0', docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
                  redirect_slashes=False)
    app.state.service = service
    ingress, requests, actions = RateLimit(480, 60), RateLimit(240, 60), RateLimit(30, 60)

    @app.middleware('http')
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Content-Security-Policy'] = "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
        if response.headers.get('content-type', '').startswith('text/html'):
            response.headers['Content-Security-Policy'] += "; script-src 'self'; font-src 'self'; connect-src 'self'"
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    @app.exception_handler(Fault)
    async def fault_response(request, error):
        headers = {'Retry-After': str(error.retry_after)} if isinstance(error, RateLimited) else None
        return JSONResponse({'code': error.code}, status_code=error.status, headers=headers)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request, error):
        return JSONResponse({'code': 'STORAGE_UNAVAILABLE'}, status_code=503)

    @app.exception_handler(RequestValidationError)
    async def request_error(request, error):
        return JSONResponse({'code': 'SCHEMA_INVALID'}, status_code=422)

    async def client_response(request, call, model=None, *arguments):
        ingress.hit()
        raw = await limited_body(request)
        nonce, timestamp = authenticate(request, raw, settings)
        if request.method == 'GET' and raw:
            raise Fault(400, 'BODY_UNSUPPORTED')
        remaining, reset = requests.hit()

        def handle():
            store.consume_nonce(nonce, timestamp)
            if model:
                body = decode(raw)
                return call(validate(model, body), body, *arguments)
            return call(*arguments)

        result = canonical(await run_in_threadpool(handle))
        return Response(result, media_type='application/json', headers={
            'RateLimit-Remaining': str(remaining), 'RateLimit-Reset': str(reset),
            'X-SPL-Response-Signature': response_signature(settings.client_key, nonce, result)})

    @app.get('/v1/profiles/{profile_id}', response_model=Scope)
    async def profile(request: Request, profile_id: str):
        return await client_response(request, service.profile, None, profile_id)

    @app.post('/v1/decisions', openapi_extra=schema(DecisionRequest))
    async def decisions(request: Request):
        return await client_response(request, service.decide, DecisionRequest)

    @app.get('/v1/reviews/{review_id}')
    async def review(request: Request, review_id: str):
        return await client_response(request, service.review, None, review_id)

    @app.post('/v1/reviews/{review_id}/commands', openapi_extra=schema(Command))
    async def review_command(request: Request, review_id: str):
        if request.url.scheme != 'https':
            raise Fault(403, 'HTTPS_REQUIRED')
        actions.hit()
        raw = await limited_body(request, 4096)

        def handle():
            user = session(store, request.cookies.get(COOKIE), settings)
            csrf(user['csrf'], request.headers.get('X-SPL-CSRF'))
            require_role(store, user, 'OPERATOR')
            command = validate(Command, decode(raw))
            changed = service.command(review_id, command.expected_version, COMMANDS[command.outcome], user['name'], command.reason)
            return {key: changed[key] for key in ('review_id', 'version', 'state')}

        return await run_in_threadpool(handle)

    @app.post('/v1/operations/{operation_id}/result', response_model=Ack, openapi_extra=schema(Result))
    async def result(request: Request, operation_id: str):
        return await client_response(request, service.deliver, Result, 'RESULT', operation_id)

    def deliver(model, body, kind):
        if (model.message_type == 'HEARTBEAT') != (kind == 'HEARTBEAT'):
            raise Fault(422, 'MESSAGE_TYPE')
        return service.deliver(model, body, kind)

    @app.post('/v1/events', response_model=Ack, openapi_extra=schema(Delivery))
    async def events(request: Request):
        return await client_response(request, deliver, Delivery, 'EVENT')

    @app.post('/v1/heartbeats', response_model=Ack, openapi_extra=schema(Delivery))
    async def heartbeat(request: Request):
        return await client_response(request, deliver, Delivery, 'HEARTBEAT')

    @app.get('/health/live')
    def live():
        return {'status': 'OK'}

    @app.get('/health/ready')
    def ready():
        checks = health(service)
        status = all(value == 'OK' for value in checks.values())
        return JSONResponse({'status': 'OK' if status else 'UNAVAILABLE', **checks}, status_code=200 if status else 503)

    install_web(app, service, actions)
    document = app.openapi()
    components = document.setdefault('components', {})
    registry = components.setdefault('schemas', {})
    for model in (DecisionRequest, Result, Delivery, Command):
        shape = model.model_json_schema(ref_template='#/components/schemas/{model}')
        registry.update(shape.pop('$defs', {}))
        registry[model.__name__] = shape
    registry['Decision'] = {'$ref': './role-c/decision.schema.json'}
    components['securitySchemes'] = {name: {'type': 'apiKey', 'in': 'header', 'name': name} for name in
        ('X-SPL-Key-Id', 'X-SPL-Timestamp', 'X-SPL-Nonce', 'X-SPL-Signature', 'X-SPL-CSRF')}
    components['securitySchemes']['BrowserSession'] = {'type': 'apiKey', 'in': 'cookie', 'name': COOKIE}
    for path, methods in document['paths'].items():
        if path.startswith('/v1/'):
            browser = path.endswith('/commands')
            for operation in methods.values():
                scheme = ('BrowserSession', 'X-SPL-CSRF') if browser else tuple(list(components['securitySchemes'])[:4])
                operation['security'] = [{name: [] for name in scheme}]
                if not browser:
                    operation['responses']['200']['headers'] = {
                        'X-SPL-Response-Signature': {'schema': {'type': 'string'}},
                        'RateLimit-Remaining': {'schema': {'type': 'integer', 'minimum': 0}},
                        'RateLimit-Reset': {'description': 'Seconds to reset', 'schema': {'type': 'integer', 'minimum': 1}},
                    }
                for status, description in {'400': 'Invalid encoding', '401': 'Authentication failed', '403': 'Forbidden',
                        '404': 'Not found', '409': 'Conflict', '413': 'Body too large', '422': 'Schema error',
                        '429': 'Rate limited', '503': 'Dependency unavailable'}.items():
                    operation['responses'][status] = {'description': description}
                operation['responses']['429']['headers'] = {
                    'Retry-After': {'description': 'Seconds to wait', 'schema': {'type': 'integer', 'minimum': 1}}}
    document['paths']['/v1/decisions']['post']['responses']['200']['content']['application/json']['schema'] = {
        '$ref': '#/components/schemas/Decision'}
    return app
