import json
import os
import re
import secrets
from dataclasses import replace
from math import ceil
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

from fastapi import Request
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, HTMLResponse, RedirectResponse

from deploy.vm.runtime_config import activate_pending, write_config
from src.spl.web.charts import dial, sparkline
from src.spl.api.security import RateLimit, limited_body
from src.spl.ingestion.wire import Fault, epoch
from src.spl.registry.profiles import ProfileInput, current, new_profile, public
from src.spl.registry.users import COOKIE, LIFETIME, LOGIN_CSRF, csrf, login, logout, require_role, session
from src.spl.web import i18n
from src.spl.web.read_models import entries, explorer, last_signals, overview, reliability, review_detail

ROOT = Path(__file__).resolve().parent
TEMPLATES = Environment(loader=FileSystemLoader(ROOT / 'templates'), autoescape=select_autoescape(('html',)))
VIEWS = i18n.VIEWS[i18n.DEFAULT_LANG]


def _stage_runtime_profile(service, profile):
    """Stage an activation under the registry lock. Only publish after commit."""
    policy = getattr(service, 'policy', None)
    if not hasattr(policy, 'profile'):
        return None  # A non-runtime policy has no pinned configuration on disk.
    expected = policy.profile
    thresholds = replace(expected.thresholds, review_at=profile['review_threshold'])
    path = Path(os.environ.get('SPL_RUNTIME_CONFIG', '/runtime/config.json'))
    try:
        config = json.loads(path.read_text(encoding='utf-8'))
        if (config['profile_version'], config['policy_version'], config['review_at'], config['block_at']) != (
                expected.profile_version, expected.policy_version, expected.thresholds.review_at, thresholds.block_at):
            raise Fault(409, 'CONFIG_SYNC_REQUIRED')
        config.update(profile_version=profile['profile_version'], policy_version=profile['policy_version'],
                      review_at=profile['review_threshold'])
        write_config(path.with_suffix('.pending.json'), config)
    except (OSError, ValueError, KeyError, TypeError):
        raise Fault(409, 'CONFIG_SYNC_REQUIRED') from None
    updated = replace(
        expected, profile_version=profile['profile_version'],
        policy_version=profile['policy_version'], thresholds=thresholds)
    if hasattr(policy, 'replace_primary'):
        base = next(iter(policy.policies.values()))
        primary = policy.replace_primary(replace(base, profile=updated))
    else:
        primary = replace(policy, profile=updated)
    return path, primary


def _apply_runtime_profile(service, staged, active_version):
    path, policy = staged
    if policy.profile.profile_version != active_version:
        raise Fault(409, 'PROFILE_CHANGED')
    try:
        activate_pending(path, active_version)
        if json.loads(path.read_text(encoding='utf-8'))['profile_version'] != active_version:
            raise Fault(409, 'CONFIG_SYNC_REQUIRED')
    except (OSError, ValueError, KeyError, TypeError):
        raise Fault(409, 'CONFIG_SYNC_REQUIRED') from None
    service.policy = policy


def _countdown(remaining):
    minutes, seconds = divmod(max(0, ceil(remaining)), 60)
    return f'{minutes:02}:{seconds:02}'


TEMPLATES.filters.update(epoch=epoch, sparkline=sparkline, countdown=_countdown, digits=lambda n: f'{n:,}'.replace(',', ' '))


def render(page, user=None, status=200, lang=i18n.DEFAULT_LANG, **data):
    context = dict(page=page, views=i18n.VIEWS[lang], user=user, lang=lang, tr=i18n.tr(lang),
                   state_labels=i18n.STATE_LABELS[lang], operation_labels=i18n.OPERATION_LABELS[lang])
    context.update(data)
    return HTMLResponse(TEMPLATES.get_template('desk.html').render(**context), status_code=status)


def remember_lang(response, request, lang):
    """Явный ?lang= запоминается cookie, чтобы выбор не терялся на переходах."""
    if i18n.normalize(request.query_params.get('lang', '')):
        response.set_cookie(i18n.COOKIE, lang, max_age=31536000, secure=True, httponly=True, samesite='strict')
    return response


def secure(request):
    if request.url.scheme != 'https':
        raise Fault(403, 'HTTPS_REQUIRED')


async def form(request):
    if request.headers.get('content-type', '').split(';')[0] != 'application/x-www-form-urlencoded':
        raise Fault(422, 'FORM_REQUIRED')
    try:
        pairs = parse_qsl((await limited_body(request, 8192)).decode(), keep_blank_values=True,
                          max_num_fields=20, strict_parsing=True, errors='strict')
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError
        return values
    except ValueError:
        raise Fault(422, 'FORM_INVALID') from None


def install_web(app, service, action_limit):
    from src.spl.api.app import COMMANDS, Command, health, validate

    store, settings = service.store, service.settings
    login_limit = RateLimit(8, 60)

    def login_form(lang, status=200, error=None):
        token = secrets.token_urlsafe(32)
        response = render('login', status=status, lang=lang, login_csrf=token, error=error)
        response.set_cookie(LOGIN_CSRF, token, max_age=300, secure=True, httponly=True, samesite='strict')
        return response

    def identify(request):
        secure(request)
        return session(store, request.cookies.get(COOKIE), settings)

    @app.get('/assets/desk.css', include_in_schema=False)
    def styles():
        return FileResponse(ROOT / 'desk.css', media_type='text/css')

    @app.get('/assets/desk.js', include_in_schema=False)
    def script():
        return FileResponse(ROOT / 'desk.js', media_type='text/javascript')

    fonts = {font.name: font for font in (ROOT / 'fonts').glob('*.woff2')}

    @app.get('/assets/fonts/{name}', include_in_schema=False)
    def font(name: str):
        if name not in fonts:
            raise Fault(404, 'NOT_FOUND')
        return FileResponse(fonts[name], media_type='font/woff2')

    def review_page(user, connection, review_id=None, number=1, filter_value='', status=200, error=None,
                    lang=i18n.DEFAULT_LANG):
        rows, more = entries(connection, 'review', (number - 1) * 30, 'state', filter_value,
                             service_id=user['service_id'])
        selected = review_id if review_id is not None else (rows[0].key if rows else None)
        detail = review_detail(connection, store, selected, user['service_id']) if selected else None
        if review_id and detail is None:
            raise Fault(404, 'NOT_FOUND')
        if detail:
            review = detail['review']
            try:
                active_scope = public(current(store, connection, settings, review['scope']['profile_id']))
            except Fault:
                active_scope = None
            detail['can_command'] = (user['role'] == 'OPERATOR' and review['state'] == 'PENDING'
                                     and detail['remaining'] > 0 and detail['initial'] is not None
                                     and review['scope'] == active_scope)
        queue = [{'key': row.key, 'state': row.state, 'reason': row.reason, 'expires_at': row.body['expires_at'],
                  'operation_type': row.body['binding']['operation_type']} for row in rows]
        return render('reviews', user, status=status, lang=lang, rows=queue, more=more, number=number, detail=detail,
                      query=urlencode({'filter_value': filter_value}), filter_value=filter_value, error=error)

    @app.get('/', include_in_schema=False)
    def home(request: Request):
        secure(request)
        return RedirectResponse('/desk/overview', 303)

    @app.get('/login', include_in_schema=False)
    def login_page(request: Request):
        secure(request)
        lang = i18n.lang_from(request)
        return remember_lang(login_form(lang), request, lang)

    @app.post('/login', include_in_schema=False)
    async def submit_login(request: Request):
        secure(request)
        lang = i18n.lang_from(request)
        values = await form(request)
        try:
            csrf(request.cookies.get(LOGIN_CSRF, ''), values.get('csrf'))
            login_limit.hit()
            name = values.get('name', '')
            if not re.fullmatch(r'[A-Za-z0-9_.-]{3,64}', name):
                name = ''
            token = await run_in_threadpool(login, store, name, values.get('password', ''), settings.service_id,
                                            request.cookies.get(COOKIE))
        except Fault as error:
            return remember_lang(login_form(lang, error.status, error.code), request, lang)
        response = RedirectResponse('/desk/overview', 303)
        response.set_cookie(COOKIE, token, max_age=LIFETIME, secure=True, httponly=True, samesite='strict')
        response.delete_cookie(LOGIN_CSRF, secure=True, httponly=True, samesite='strict')
        return response

    @app.get('/desk/{page}', include_in_schema=False)
    def page_view(request: Request, page: str, page_number: int = 1, filter_value: str = '', hours: int = 24,
                  action: str = '', phase: str = '', identifier: str = '', sort: str = 'newest', lang: str = ''):
        try:
            user = identify(request)
        except Fault as error:
            if error.status == 401:
                return RedirectResponse('/login', 303)
            raise
        page_lang = i18n.lang_from(request, lang)
        if page not in VIEWS or not 1 <= page_number <= 500 or len(filter_value) > 40 or hours not in (24, 168):
            raise Fault(404, 'NOT_FOUND')
        if (action not in ('', 'ALLOW', 'REVIEW', 'BLOCK') or phase not in ('', 'before') or
                (identifier and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}', identifier)) or
                sort not in ('newest', 'oldest')):
            raise Fault(422, 'FILTER_INVALID')
        filters = {'filter_value': filter_value, 'hours': hours, 'action': action,
                   'phase': phase, 'identifier': identifier, 'sort': sort}
        data = {'number': page_number, 'query': urlencode(filters), **filters}
        with store.engine.connect() as connection:
            if page == 'overview':
                service_id = user['service_id']
                data['groups'], data['trend'] = overview(connection, hours, service_id)
                rows, _ = entries(connection, 'review', filter_value='PENDING', service_id=service_id)
                data['clock'] = dial(data['trend'])
                data['queue'] = rows[:6]
                data['nearest'] = review_detail(connection, store, rows[0].key, service_id) if rows else None
                data['profile'] = current(store, connection, settings)
                data['age'], _ = reliability(connection, service_id)
                data['hours'] = hours
            elif page == 'events':
                data['rows'], data['more'] = explorer(connection, (page_number - 1) * 30,
                                                     hours, filter_value, action, phase, identifier, sort,
                                                     user['service_id'])
            elif page == 'reviews':
                return remember_lang(review_page(user, connection, number=page_number,
                                                 filter_value=filter_value, lang=page_lang), request, page_lang)
            elif page == 'profile':
                data['profile'] = current(store, connection, settings)
                profiles = []
                for profile_id in sorted(getattr(service.policy, 'profile_ids', {settings.profile_id})):
                    try:
                        profiles.append(current(store, connection, settings, profile_id))
                    except Fault:
                        pass
                data['profiles'] = profiles
                runtime = getattr(service.policy, 'profile', None)
                data['block_at'] = runtime.thresholds.block_at if runtime else None
                data['rows'], data['more'] = entries(connection, 'profile', (page_number - 1) * 30,
                                                     'service_id', user['service_id'])
            else:
                data['age'], data['signals'] = reliability(connection, user['service_id'])
                data['measured'] = last_signals(connection, user['service_id'])
        if page in ('overview', 'health'):
            data['checks'] = health(service)
            data['maintenance'] = {True: 'OK', False: 'DEGRADED', None: 'Not measured'}[service.review_maintenance_ok]
        return remember_lang(render(page, user, lang=page_lang, **data), request, page_lang)

    @app.get('/desk/reviews/{review_id}', include_in_schema=False)
    def review_view(request: Request, review_id: str, page_number: int = 1, filter_value: str = '', lang: str = ''):
        user = identify(request)
        if not 1 <= page_number <= 500 or len(filter_value) > 40:
            raise Fault(404, 'NOT_FOUND')
        page_lang = i18n.lang_from(request, lang)
        with store.engine.connect() as connection:
            return remember_lang(review_page(user, connection, review_id, page_number, filter_value,
                                             lang=page_lang), request, page_lang)

    @app.get('/desk/events/{event_id}', include_in_schema=False)
    def event_view(request: Request, event_id: str, lang: str = ''):
        user = identify(request)
        page_lang = i18n.lang_from(request, lang)
        with store.engine.connect() as connection:
            event = service.require_record(connection, 'event', event_id)
            profile = service.require_record(connection, 'profile', event['profile_version'])
            if profile['service_id'] != user['service_id']:
                raise Fault(404, 'NOT_FOUND')
            decision = None
            results = []
            if event.get('decision_id'):
                reference = service.require_record(connection, 'decision_ref', event['decision_id'])
                decision = service.require_record(connection, 'attempt', reference['attempt_id'])
                results, _ = entries(connection, 'event', filter_field='decision_id', filter_value=event['decision_id'])
        return remember_lang(render('event', user, lang=page_lang, event_id=event_id, event=event,
                                    decision=decision, results=results), request, page_lang)

    @app.post('/desk/{action}', include_in_schema=False)
    async def submit(request: Request, action: str):
        secure(request)
        values = await form(request)
        action_limit.hit()

        def handle():
            user = identify(request)
            page_lang = i18n.lang_from(request)
            try:
                csrf(user['csrf'], values.get('csrf'))
                if action == 'logout':
                    with store.engine.begin() as connection:
                        logout(store, connection, request.cookies[COOKIE])
                    response = RedirectResponse('/login', 303)
                    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite='strict')
                    return response
                if values.get('confirm') != 'yes':
                    raise Fault(422, 'CONFIRM_REQUIRED')
                if action == 'reviews':
                    require_role(store, user, 'OPERATOR')
                    command = validate(Command, {'expected_version': int(values.get('version', '0')),
                                                 'outcome': values.get('outcome'), 'reason': values.get('reason')})
                    service.command(values.get('review_id', ''), command.expected_version, COMMANDS[command.outcome],
                                    user['name'], command.reason)
                    return RedirectResponse('/desk/reviews/' + values['review_id'], 303)
                elif action == 'profile':
                    require_role(store, user, 'ADMIN')
                    reason = values.get('reason')
                    if reason not in ('MAINTENANCE', 'POLICY_UPDATE', 'ACCESS_CHANGE'):
                        raise Fault(422, 'REASON_REQUIRED')
                    config = validate(ProfileInput, {'policy_version': values.get('policy_version'),
                                      'review_threshold': int(values.get('review_threshold', '-1')),
                                      'review_seconds': int(values.get('review_seconds', '0')),
                                      **{key: values.get(key, '').split() for key in ('tools', 'recipients')}})
                    with store.engine.begin() as connection:
                        store.lock(connection)
                        profile = new_profile(store, connection, settings, config, user['name'], reason,
                                              values.get('version'))
                        staged = _stage_runtime_profile(service, profile)
                    if staged:
                        with store.engine.begin() as connection:
                            store.lock(connection)
                            active = current(store, connection, settings)
                            _apply_runtime_profile(service, staged, active['profile_version'])
                else:
                    raise Fault(404, 'NOT_FOUND')
                return RedirectResponse('/desk/' + action, 303)
            except (Fault, ValueError) as error:
                if isinstance(error, Fault):
                    if action == 'reviews' and error.code == 'REVIEW_CONFLICT':
                        with store.engine.connect() as connection:
                            return review_page(user, connection, values.get('review_id'), status=409,
                                               error=error.code, lang=page_lang)
                    return render('error', user, status=error.status, error=error.code, lang=page_lang)
                return render('error', user, status=422, error='FORM_INVALID', lang=page_lang)

        return await run_in_threadpool(handle)
