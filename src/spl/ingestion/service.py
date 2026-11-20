import time
import uuid
from datetime import UTC, datetime
from hmac import compare_digest

from sqlalchemy import select

from src.spl.ingestion.policy import Assessment, Policy, RuntimeSignal, blocked
from src.spl.ingestion.runtime_policy import RuntimePolicies, RuntimePolicy
from src.spl.ingestion.wire import Fault, Scope, epoch, stamp
from src.spl.persistence.store import records
from src.spl.registry.profiles import current, public

OPERATION_FIELDS = ('operation_id', 'operation_revision', 'operation_type', 'parameters_digest', 'operation_expires_at')
OPEN = ('PENDING', 'APPROVED_PENDING_VALIDATION')


def select_fields(model, keys):
    return {key: getattr(model, key) for key in keys}


class Ingestion:
    def __init__(self, store, settings, policy: Policy | RuntimePolicy | None):
        self.store, self.settings, self.policy = store, settings, policy

    def policy_ready(self, profile):
        try:
            if isinstance(self.policy, (RuntimePolicy, RuntimePolicies)):
                return self.policy.ready(profile)
            return self.policy is not None and self.policy.ready() is True
        except Exception:
            return False

    def _profile_ids(self):
        return getattr(self.policy, 'profile_ids', frozenset({self.settings.profile_id}))

    def assess(self, request, profile, review, *, received_at, budget_end, snapshot_tag, review_state):
        if request.operation_type == 'tool_call':
            payload = request.payload_redacted
            if not isinstance(payload, dict) or not isinstance(payload.get('tool'), str) or payload['tool'] not in profile['tools']:
                return blocked('TOOL_DENIED'), None
            arguments = payload.get('arguments')
            if not isinstance(arguments, dict) or ('recipient' in arguments and arguments['recipient'] not in profile['recipients']):
                return blocked('DESTINATION_DENIED'), None
        if not self.policy_ready(profile):
            return blocked('POLICY_UNAVAILABLE'), None
        try:
            if isinstance(self.policy, (RuntimePolicy, RuntimePolicies)):
                return self.policy.assess(request, profile, received_at=received_at, budget_end=budget_end,
                                          snapshot_tag=snapshot_tag, review=review, review_state=review_state)
            if review is not None and review.get('runtime'):
                return blocked('REVIEW_INVALID'), None
            if self.policy.precheck(request, profile) is not True:
                return blocked('HARD_RESTRICTION'), None
            signals = self.policy.evaluate(request, profile)
            if not signals or any(signal.status != 'OK' for signal in signals):
                return blocked('DETECTOR_UNAVAILABLE'), None
            decide = self.policy.revalidate if review is not None else self.policy.decide
            result = Assessment.model_validate({**decide(request, profile, signals).model_dump(),
                                                'detector_signals': [signal.model_dump() for signal in signals]})
            if result.action == 'ALLOW' and not result.model_versions:
                return blocked('MODEL_VERSIONS_MISSING'), None
            return result, None
        except Exception:
            return blocked('POLICY_ERROR'), None

    def check_scope(self, model):
        if any(getattr(model, key) != value for key, value in self.settings.identity.items()
               if key != 'profile_id'):
            raise Fault(403, 'SCOPE_DENIED')
        if model.profile_id != self.settings.profile_id and model.profile_id not in self._profile_ids():
            raise Fault(403, 'SCOPE_DENIED')

    def profile(self, profile_id):
        if profile_id != self.settings.profile_id and profile_id not in self._profile_ids():
            raise Fault(404, 'NOT_FOUND')
        with self.store.engine.connect() as connection:
            return public(current(self.store, connection, self.settings, profile_id))

    def decide(self, request, body):
        self.check_scope(request)
        received_at = time.time()
        store = self.store
        fingerprint = store.fingerprint(body)
        snapshot_tag = store.fingerprint({**select_fields(request, OPERATION_FIELDS),
                                          'payload_redacted': request.payload_redacted, **(
                                              {'output_buffer': request.metadata.get('output_buffer')}
                                              if request.operation_type == 'output' else {})})
        timestamp, deadline, expires = map(epoch, (request.timestamp, request.deadline_at, request.operation_expires_at))
        budget_end = time.monotonic() + deadline - time.time()
        binding = select_fields(request, OPERATION_FIELDS)
        op_key = f'{request.operation_id}:{request.operation_revision}'
        with store.engine.begin() as connection:
            store.lock(connection)
            store.checked_head(connection)
            prior = store.prior(connection, 'attempt', request.attempt_id, fingerprint)
            if prior is not None:
                return prior
            if (not time.time() < deadline <= min(expires, received_at + 15.001)
                    or not 0 < deadline - timestamp <= 15.1
                    or not 0 < expires - timestamp <= 900.001 or timestamp > received_at + 1):
                raise Fault(422, 'DEADLINE_INVALID')
            if request.event_type != request.operation_type or bool(request.review_id) != bool(request.snapshot_retained):
                raise Fault(422, 'BINDING_INVALID')
            profile, review = self._decision_state(connection, request, binding, op_key)
            review_state = None
            if review is not None and review.get('runtime'):
                row = store.get(connection, 'review_context', request.review_id)
                if (row is None or not compare_digest(row.fingerprint, store.fingerprint([request.review_id, row.body]))
                        or not compare_digest(row.body['snapshot_tag'], snapshot_tag)):
                    raise Fault(409, 'REVIEW_NOT_VALID')
                review_state = row.body

        # Model latency must not hold the shared SQL lock or delay operator actions.
        assessment, state = self.assess(request, profile, review, received_at=received_at, budget_end=budget_end,
                                        snapshot_tag=snapshot_tag, review_state=review_state)
        with store.engine.begin() as connection:
            store.lock(connection)
            store.checked_head(connection)
            prior = store.prior(connection, 'attempt', request.attempt_id, fingerprint)
            if prior is not None:
                return prior
            profile, current_review = self._decision_state(connection, request, binding, op_key)
            if review != current_review:
                raise Fault(409, 'REVIEW_NOT_VALID')
            now = time.time()
            if now >= deadline or time.monotonic() >= budget_end:
                raise Fault(503, 'DECISION_TIMEOUT')
            if request.review_id and assessment.action == 'REVIEW':
                assessment = blocked('REVALIDATION_REQUIRED')
            decision_id = str(uuid.uuid4())
            payload = {**public(profile), **select_fields(request, ('operation_id', 'operation_revision',
                       'parameters_digest', 'attempt_id', 'data_mode')), **assessment.model_dump(),
                       'decision_id': decision_id, 'issued_at': stamp(now), 'valid_until': request.deadline_at}
            if assessment.action == 'REVIEW':
                review_id = str(uuid.uuid4())
                expires_at = stamp(min(expires, now + profile['review_seconds']))
                payload.update(review_id=review_id, review_expires_at=expires_at)
                store.put(connection, 'review', review_id, {'review_id': review_id, 'scope': public(profile),
                          'binding': binding, 'expires_at': expires_at, 'state': 'PENDING', 'version': 1,
                          'decision_id': decision_id, 'opened_at': datetime.fromtimestamp(now, UTC).isoformat(),
                          'event_id': request.event_id, 'decision_reasons': assessment.reasons,
                          'runtime': state is not None})
                if state is not None:
                    store.put(connection, 'review_context', review_id, state, store.fingerprint([review_id, state]))
            elif request.review_id:
                self.transition(connection, review, 'RESOLVED', final_decision_id=decision_id)
            if not request.review_id:
                store.put(connection, 'operation', op_key, binding)
            for reference in {ref for signal in assessment.detector_signals if isinstance(signal, RuntimeSignal)
                              for ref in signal.detail['evidence_refs']}:
                if store.get(connection, 'evidence', reference) is None:
                    store.put(connection, 'evidence', reference, {'operation_id': request.operation_id,
                              'operation_revision': request.operation_revision, 'profile_version': profile['profile_version'],
                              'fragment': 'text', 'data_mode': 'MINIMIZED'})
            store.put(connection, 'attempt', request.attempt_id, payload, fingerprint)
            store.put(connection, 'decision_ref', decision_id, {'attempt_id': request.attempt_id})
            store.put(connection, 'event', request.event_id, {'kind': 'DECISION_REQUEST', 'decision_id': decision_id,
                      'correlation_id': request.correlation_id, 'operation_id': request.operation_id,
                      'operation_revision': request.operation_revision, 'phase': request.phase,
                      'profile_version': profile['profile_version']}, fingerprint)
            store.append(connection, 'DECISION', decision_id, action=assessment.action, attempt_id=request.attempt_id)
        if time.time() >= deadline or time.monotonic() >= budget_end:
            raise Fault(503, 'DECISION_TIMEOUT')
        return payload

    def _decision_state(self, connection, request, binding, op_key):
        store = self.store
        profile = current(store, connection, self.settings, request.profile_id)
        if select_fields(request, Scope.model_fields) != public(profile):
            raise Fault(409, 'PROFILE_STALE')
        existing = store.get(connection, 'operation', op_key)
        review = None
        if request.review_id:
            review = self.require_record(connection, 'review', request.review_id)
            if (existing is None or review['binding'] != binding or review['state'] != 'APPROVED_PENDING_VALIDATION'
                    or time.time() >= epoch(review['expires_at']) or review['scope'] != public(profile)
                    or not self.approver_active(connection, review)):
                raise Fault(409, 'REVIEW_NOT_VALID')
        elif existing is not None:
            raise Fault(409, 'OPERATION_EXISTS')
        if store.get(connection, 'event', request.event_id):
            raise Fault(409, 'ID_CONFLICT')
        return profile, review

    def require_record(self, connection, kind, key):
        row = self.store.get(connection, kind, key)
        if row is None:
            raise Fault(404, 'NOT_FOUND')
        return row.body

    def transition(self, connection, review, state, **details):
        changed = {**review, 'state': state, 'version': review['version'] + 1, **details}
        self.store.replace(connection, 'review', review['review_id'], changed)
        self.store.append(connection, 'REVIEW_' + state, review['review_id'], **details)
        return changed

    def expire_review(self, connection, review):
        if review['state'] in OPEN and time.time() >= epoch(review['expires_at']):
            return self.transition(connection, review, 'EXPIRED')
        if review['state'] in OPEN:
            try:
                active = public(current(self.store, connection, self.settings, review['scope']['profile_id']))
            except Fault:
                active = None
            if review['scope'] != active:
                return self.transition(connection, review, 'CANCELLED', reason='PROFILE_CHANGED')
        if review['state'] == 'APPROVED_PENDING_VALIDATION' and not self.approver_active(connection, review):
            return self.transition(connection, review, 'CANCELLED', reason='OPERATOR_REVOKED')
        return review

    def approver_active(self, connection, review):
        row = self.store.get(connection, 'user', review['actor'])
        return bool(row and row.body['role'] == 'OPERATOR' and row.body['service_id'] == self.settings.service_id
                    and not row.body.get('disabled', False))

    def sweep_reviews(self):
        store = self.store
        with store.engine.begin() as connection:
            store.lock(connection)
            active_by_profile = {}
            state = records.c.body['state'].as_string()
            candidates = connection.execute(select(records.c.body).where(
                records.c.kind == 'review', state.in_(OPEN)).order_by(records.c.body['expires_at'].as_string())).scalars()
            changed = 0
            for review in candidates:
                if epoch(review['expires_at']) <= time.time():
                    self.transition(connection, review, 'EXPIRED')
                else:
                    profile_id = review['scope']['profile_id']
                    if profile_id not in active_by_profile:
                        try:
                            active_by_profile[profile_id] = public(current(store, connection, self.settings, profile_id))
                        except Fault:
                            active_by_profile[profile_id] = None
                    if review['scope'] != active_by_profile[profile_id]:
                        self.transition(connection, review, 'CANCELLED', reason='PROFILE_CHANGED')
                    elif review['state'] == 'APPROVED_PENDING_VALIDATION' and not self.approver_active(connection, review):
                        self.transition(connection, review, 'CANCELLED', reason='OPERATOR_REVOKED')
                    else:
                        continue
                changed += 1
                if changed >= 20:
                    break
        return changed

    def review(self, review_id):
        with self.store.engine.begin() as connection:
            self.store.lock(connection)
            review = self.expire_review(connection, self.require_record(connection, 'review', review_id))
            return {**{key: review[key] for key in ('review_id', 'state', 'version')},
                    **{key: review['binding'][key] for key in ('operation_id', 'operation_revision')}}

    def command(self, review_id, expected, command, actor, reason):
        with self.store.engine.begin() as connection:
            self.store.lock(connection)
            if not self.approver_active(connection, {'actor': actor}):
                raise Fault(403, 'ROLE_DENIED')
            review = self.expire_review(connection, self.require_record(connection, 'review', review_id))
            if review['state'] == 'PENDING' and review['version'] == expected:
                details = {'approved_at': datetime.now(UTC).isoformat()} if command == 'APPROVED_PENDING_VALIDATION' else {}
                return self.transition(connection, review, command, actor=actor, reason=reason, **details)
        raise Fault(409, 'REVIEW_CONFLICT')

    def deliver(self, model, body, kind, operation_id=None):
        self.check_scope(model)
        store = self.store
        fingerprint = store.fingerprint(body)
        with store.engine.begin() as connection:
            store.lock(connection)
            prior = store.prior(connection, 'event', model.event_id, fingerprint)
            if prior is not None:
                if prior['kind'] != kind:
                    raise Fault(409, 'ID_CONFLICT')
                return {'durable': True, 'event_id': model.event_id}
            profile = self.require_record(connection, 'profile', model.profile_version)
            if select_fields(model, Scope.model_fields) != public(profile):
                raise Fault(409, 'PROFILE_UNKNOWN')
            safe = {'kind': kind, 'correlation_id': model.correlation_id, 'profile_version': model.profile_version}
            if operation_id is not None:
                reference = self.require_record(connection, 'decision_ref', model.decision_id)
                decision = self.require_record(connection, 'attempt', reference['attempt_id'])
                if operation_id != model.operation_id or any(decision[key] != getattr(model, key) for key in
                        (*Scope.model_fields, 'operation_id', 'operation_revision')):
                    raise Fault(409, 'RESULT_BINDING')
                if model.execution_status != 'NOT_EXECUTED' and (
                        model.enforcement_status != 'APPLIED' or decision['action'] != 'ALLOW'):
                    raise Fault(422, 'RESULT_STATUS')
                epoch(model.applied_at)
                safe.update(select_fields(model, ('decision_id', 'operation_id', 'operation_revision',
                            'enforcement_status', 'execution_status', 'applied_at')))
                store.append(connection, 'RESULT', model.event_id, decision_id=model.decision_id,
                             execution_status=model.execution_status)
            else:
                observed = epoch(model.timestamp)
                if not time.time() - 7 * 86400 <= observed <= time.time() + 30:
                    raise Fault(422, 'EVENT_TIMESTAMP_INVALID')
                safe.update(select_fields(model, ('operation_id', 'operation_revision')))
                safe['message_type'] = model.message_type
                if model.message_type == 'ERROR' and model.error_code == 'TASK_CANCELLED' and model.operation_id and model.operation_revision:
                    binding = records.c.body['binding']
                    reviews = connection.execute(select(records.c.body).where(
                        records.c.kind == 'review', records.c.body['state'].as_string().in_(OPEN),
                        binding['operation_id'].as_string() == model.operation_id,
                        binding['operation_revision'].as_string() == str(model.operation_revision))).scalars().all()
                    for review in reviews:
                        if review['scope'] == public(profile):
                            self.transition(connection, review, 'CANCELLED', reason='CLIENT_CANCELLED', event_id=model.event_id)
                if kind == 'HEARTBEAT':
                    safe['observed_at'] = stamp(observed)
                    safe['metrics'] = {key: value for key, value in model.metadata.items()
                                       if key in ('messages', 'bytes', 'stalled', 'dropped') and type(value) is int and value >= 0}
            store.put(connection, 'event', model.event_id, safe, fingerprint)
        return {'durable': True, 'event_id': model.event_id}
