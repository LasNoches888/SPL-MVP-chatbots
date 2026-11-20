from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, case, func, or_, select

from policy.decision import QWEN_ON_SECRET_POLICY
from src.spl.ingestion.wire import epoch
from src.spl.persistence.store import audit, records


def entries(connection, kind, offset=0, filter_field=None, filter_value=None, *, service_id=None):
    query = select(records.c.key, records.c.body, records.c.created_at).where(records.c.kind == kind)
    if kind == 'review':
        state = records.c.body['state'].as_string()
        expires = records.c.body['expires_at'].as_string().cast(records.c.created_at.type)
        open_states = ('PENDING', 'APPROVED_PENDING_VALIDATION')
        effective = case((and_(state.in_(open_states), expires <= func.now()), 'EXPIRED'), else_=state)
        reference, attempt = records.alias('review_reference'), records.alias('review_attempt')
        query = query.add_columns(effective.label('state'), attempt.c.body['reasons'][0].as_string().label('reason'),
                                  attempt.c.body['risk_score'].as_integer().label('risk_score'))
        query = query.select_from(records.outerjoin(reference, and_(
            reference.c.kind == 'decision_ref', reference.c.key == records.c.body['decision_id'].as_string(),
        )).outerjoin(attempt, and_(
            attempt.c.kind == 'attempt', attempt.c.key == reference.c.body['attempt_id'].as_string(),
            attempt.c.body['service_id'].as_string() == records.c.body['scope']['service_id'].as_string(),
        )))
        if service_id is not None:
            query = query.where(records.c.body['scope']['service_id'].as_string() == service_id)
        if filter_value:
            query = query.where(effective == filter_value)
        query = query.order_by(case((effective.in_(open_states), 0), else_=1), expires)
    elif filter_field and filter_value:
        query = query.where(records.c.body[filter_field].as_string() == filter_value)
    rows = list(connection.execute(query.order_by(records.c.created_at.desc(), records.c.key).offset(offset).limit(31)))
    return rows[:30], len(rows) > 30


def _service_events(service_id):
    profile = records.alias('event_profile')
    return records.c.body['profile_version'].as_string().in_(select(profile.c.key).where(
        profile.c.kind == 'profile', profile.c.body['service_id'].as_string() == service_id))


def explorer(connection, offset, hours, kind, action, phase, identifier, sort, service_id):
    reference, attempt = records.alias('reference'), records.alias('attempt')
    decision_id = records.c.body['decision_id'].as_string()
    action_field = attempt.c.body['action'].as_string()
    results = records.alias('results')
    ack = select(results.c.body).where(results.c.kind == 'event',
        results.c.body['kind'].as_string() == 'RESULT',
        results.c.body['decision_id'].as_string() == decision_id,
    ).order_by(results.c.created_at.desc(), results.c.key.desc()).limit(1).scalar_subquery()
    operation = records.alias('event_operation')
    key = func.concat(records.c.body['operation_id'].as_string(), ':',
                      records.c.body['operation_revision'].as_string())
    query = select(records.c.key, records.c.body, records.c.created_at, action_field.label('action'),
                   operation.c.body['operation_type'].as_string().label('operation_type'),
                   attempt.c.body['risk_score'].as_integer().label('risk_score'), ack.label('ack')).select_from(
        records.outerjoin(reference, and_(reference.c.kind == 'decision_ref', reference.c.key == decision_id))
        .outerjoin(attempt, and_(attempt.c.kind == 'attempt', attempt.c.key == reference.c.body['attempt_id'].as_string()))
        .outerjoin(operation, and_(operation.c.kind == 'operation', operation.c.key == key))
    ).where(records.c.kind == 'event', _service_events(service_id),
            records.c.created_at >= datetime.now(UTC) - timedelta(hours=hours))
    for column, value in ((records.c.body['kind'].as_string(), kind), (action_field, action),
                          (records.c.body['phase'].as_string(), phase)):
        if value:
            query = query.where(column == value)
    if identifier:
        query = query.where(or_(records.c.key == identifier, decision_id == identifier,
                                records.c.body['operation_id'].as_string() == identifier,
                                records.c.body['correlation_id'].as_string() == identifier))
    ordering = records.c.created_at.asc() if sort == 'oldest' else records.c.created_at.desc()
    rows = connection.execute(query.order_by(ordering, records.c.key).offset(offset).limit(31)).all()
    return rows[:30], len(rows) > 30


def review_detail(connection, store, review_id, service_id):
    row = store.get(connection, 'review', review_id)
    if not row or row.body['scope']['service_id'] != service_id:
        return None
    review = row.body

    def decision(decision_id):
        reference = store.get(connection, 'decision_ref', decision_id) if decision_id else None
        attempt = store.get(connection, 'attempt', reference.body['attempt_id']) if reference else None
        return attempt.body if attempt and attempt.body.get('service_id') == service_id else None

    initial = decision(review['decision_id'])
    event = None
    if initial:
        event = connection.execute(select(records.c.body, records.c.created_at).where(
            records.c.kind == 'event', records.c.body['kind'].as_string() == 'DECISION_REQUEST',
            records.c.body['decision_id'].as_string() == initial['decision_id'],
        ).order_by(records.c.created_at, records.c.key).limit(1)).first()
    final = decision(review.get('final_decision_id'))
    ack = None
    if final:
        ack = connection.execute(select(records.c.body).where(
            records.c.kind == 'event', records.c.body['kind'].as_string() == 'RESULT',
            records.c.body['decision_id'].as_string() == final['decision_id'],
        ).order_by(records.c.created_at.desc(), records.c.key.desc()).limit(1)).scalar()
    history = connection.execute(select(audit.c.body).where(
        audit.c.body['ref'].as_string() == review_id,
        audit.c.body['event'].as_string().in_((
            'REVIEW_APPROVED_PENDING_VALIDATION', 'REVIEW_REJECTED', 'REVIEW_EXPIRED',
            'REVIEW_CANCELLED', 'REVIEW_RESOLVED',
        )),
    ).order_by(audit.c.sequence)).scalars().all()
    remaining = max(0, epoch(review['expires_at']) - datetime.now(UTC).timestamp())
    safe_review = {key: review[key] for key in ('review_id', 'scope', 'expires_at', 'state', 'version')}
    safe_review['binding'] = {key: review['binding'][key] for key in
                              ('operation_id', 'operation_revision', 'operation_type')}
    safe_initial = {key: initial[key] for key in
                    ('issued_at', 'reasons', 'risk_score', 'model_versions', 'detector_signals')} if initial else None
    signals = {s['detector']: s for s in initial['detector_signals']} if initial else {}
    d1, qwen = signals.get('D1', {}), signals.get('QWEN_4B', {})
    second_opinion = (review['scope']['policy_version'] == QWEN_ON_SECRET_POLICY
                      and d1.get('detail', {}).get('categories') == ['SECRET_DISCLOSURE_REQUEST']
                      and qwen.get('status') == 'OK' and d1.get('score') is not None
                      and d1['score'] > initial['risk_score'])
    return {'review': safe_review, 'initial': safe_initial, 'event': event, 'final': final and {'action': final['action']},
            'ack': ack, 'history': history, 'remaining': remaining, 'second_opinion': second_opinion}


def overview(connection, hours, service_id):
    end = datetime.now(UTC)
    cutoff = end - timedelta(hours=hours)
    groups = {}
    state = records.c.body['state'].as_string()
    open_reviews = connection.execute(select(func.count()).where(
        records.c.kind == 'review', state == 'PENDING',
        records.c.body['scope']['service_id'].as_string() == service_id,
        records.c.body['expires_at'].as_string().cast(records.c.created_at.type) > end)).scalar_one()
    attempts = (records.c.kind == 'attempt', records.c.created_at >= cutoff, records.c.created_at < end,
                records.c.body['service_id'].as_string() == service_id)
    action = records.c.body['action'].as_string()
    # Group grants and their receipts in one pass. Counting separate ACKs per
    # decision would scan the JSON event history for each grant on a busy desk.
    receipt = and_(records.c.kind == 'event', records.c.body['kind'].as_string() == 'RESULT')
    execution = records.c.body['execution_status'].as_string()
    grants = select(
        func.bool_or(records.c.kind == 'event').label('received'),
        func.bool_or(execution == 'SUCCEEDED').label('succeeded'),
        func.bool_or(execution == 'UNKNOWN').label('unknown'),
    ).where(records.c.created_at >= cutoff, or_(
        and_(*attempts, action == 'ALLOW'), receipt
    )).group_by(records.c.body['decision_id'].as_string()).having(
        func.bool_or(records.c.kind == 'attempt')
    ).subquery()
    total, with_ack, succeeded, unknown = connection.execute(select(
        func.count(), func.count().filter(grants.c.received),
        func.count().filter(grants.c.succeeded), func.count().filter(grants.c.unknown),
    )).one()
    groups['ack'] = {'total': total, 'received': with_ack, 'succeeded': succeeded, 'unknown': unknown}
    groups['queue'] = {'open': open_reviews}
    groups['recent'] = explorer(connection, 0, hours, 'DECISION_REQUEST', '', '', '', 'newest', service_id)[0][:5]
    # One snapshot feeds both the rolling time series and the totals.
    minutes = 15 if hours == 24 else 60
    step = timedelta(minutes=minutes)
    size = hours * 60 // minutes
    bucket = func.floor((func.extract('epoch', records.c.created_at) - cutoff.timestamp()) / step.total_seconds())
    counts = {key: [0] * size for key in ('ALLOW', 'REVIEW', 'BLOCK')}
    for key, index, n in connection.execute(select(action, bucket, func.count()).where(*attempts).group_by(action, bucket)):
        if key in counts:
            counts[key][max(0, min(int(index), size - 1))] = n
    groups['action'] = {key: sum(values) for key, values in counts.items()}
    series = [(cutoff + step * i, sum(row)) for i, row in enumerate(zip(*counts.values()))]
    return groups, {'counts': counts, 'series': series, 'cutoff': cutoff, 'end': end, 'minutes': minutes}


def last_signals(connection, service_id):
    """Last observed checks, not synthetic readiness for detectors that never ran."""
    seen = {}
    recent = connection.execute(select(records.c.created_at, records.c.body['detector_signals']).where(
        records.c.kind == 'attempt', records.c.body['service_id'].as_string() == service_id
    ).order_by(records.c.created_at.desc()).limit(100))
    for created_at, signals in recent:
        for signal in signals or ():
            name = signal['detector']
            if name in ('D1', 'QWEN_4B') and name not in seen:
                seen[name] = (signal, created_at)
    return seen


def reliability(connection, service_id):
    latest = connection.execute(select(func.max(records.c.body['observed_at'].as_string())).where(
        records.c.kind == 'event', _service_events(service_id),
        records.c.body['kind'].as_string() == 'HEARTBEAT')).scalar()
    age = max(0, int(datetime.now(UTC).timestamp() - epoch(latest))) if latest else None
    signals = connection.execute(select(audit.c.body).where(audit.c.body['event'].as_string().in_(
        ['LOGIN_FAILED', 'ADMIN_CHANGE_DENIED'])).order_by(audit.c.sequence.desc()).limit(20)).scalars().all()
    return age, signals
