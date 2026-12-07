"""Paid model calls of CognitionEngine: cost bound, budget reservation, settlement and call records."""
from decimal import Decimal
import math
import re
import uuid

from .gateway import CognitionUnavailable, GatewayClient, reject_retired_model
from .live_results import BudgetPaused, usage_counts


class LiveCallsMixin:
    """Methods of CognitionEngine that make and account for one model call."""

    def _call(self, model, payload, *, purpose='generic',role='supervisor',parent_id='',epoch_guard=None):
        reject_retired_model(model)
        if purpose not in {'generic','video-selection','video-observe','live-observe','live-decision',
                'video-child-expression','video-child-memory','live-child-expression','live-child-memory','comment-reply',
                'video-qq-summary'}:
            raise ValueError('invalid cognition purpose')
        if role not in {'supervisor','expression','memory'}:raise ValueError('invalid cognition role')
        if isinstance(self.client, GatewayClient):
            payload = self.client.prepare_payload(model, payload)
        if self.spend_ledger is None:
            return self._call_without_cost_audit(model,payload,purpose=purpose,role=role,epoch_guard=epoch_guard)
        now = self.clock()
        incoming, outgoing = self.price_resolver(model, now)
        output_upper = payload.get('generationConfig', {}).get('maxOutputTokens', self.max_output)
        long_summary=(model=='gemini-4-hydrogen-high' or getattr(self.client,'media_mode',None)=='frames_transcript'
                      or getattr(self.client,'allow_long_text_output',False) is True)
        maximum = 8192 if long_summary and purpose == 'video-qq-summary' else 2048
        if purpose in {'video-observe', 'live-observe'}:
            maximum = self.max_output
        if type(output_upper) is not int or not 1 <= output_upper <= maximum:
            raise CognitionUnavailable('model_output_bound_invalid')
        # Native clients may count tokens; compatibility clients return a reviewed
        # conservative bound after enforcing their local input envelope. No model
        # generation is used for this preflight, and usage settles the actual cost.
        count = self.client.count_tokens(model, payload)
        if type(count) is not int or not 0 <= count <= 200_000:
            raise CognitionUnavailable('model_token_count_invalid')
        input_upper = math.ceil(count * 1.10) + 64
        upper = (Decimal(input_upper) * incoming + Decimal(output_upper) * outgoing) / 1_000_000
        lane = self.budget_lanes.get(purpose)
        media = isinstance(self.client, GatewayClient) and '_prepared_hydrogen_media' in payload
        request_limit = self.media_request_limit if media else self.request_limit
        if self.spend_ledger.is_capped(lane=lane) and upper > request_limit:
            raise BudgetPaused('request_cost_cap')
        request_id = 'bili-model-'+purpose+'-'+uuid.uuid4().hex
        if epoch_guard is not None and epoch_guard() is not True:raise CognitionUnavailable('stale_child_epoch')
        if not self.spend_ledger.reserve(request_id, upper, now, lane=lane):
            raise BudgetPaused('model_budget_exhausted')
        try:
            if not self.audit_costs:
                self.ledger.start_call(request_id,model,role,purpose,now,**self._call_identity())
            if self.audit_costs or self.call_provider:
                with self.ledger.database.connect(write=True) as db:
                    if self.audit_costs:
                        db.execute('INSERT INTO cognition_role_calls VALUES (?,?,?,?,?,?,?,?)',
                            (request_id,parent_id,role,model,purpose,'USD',str(incoming),str(outgoing)))
                    if self.call_provider:
                        db.execute('INSERT INTO cognition_call_providers VALUES (?,?)', (request_id, self.call_provider))
                        if self.account or self.profile_name:
                            db.execute('INSERT INTO cognition_call_accounts VALUES (?,?,?)',
                                       (request_id, self.account, self.profile_name))
        except Exception:
            self.spend_ledger.settle(request_id,0)
            raise
        if epoch_guard is not None and epoch_guard() is not True:
            self.spend_ledger.settle(request_id,0)
            failure=CognitionUnavailable('stale_child_epoch')
            failure.request_ids=(request_id,)
            if not self.audit_costs:self.ledger.finish_call(request_id,'failed',self.clock(),failure)
            raise failure
        try:
            response = self.client.generate(model, payload)
            if getattr(self.client,'usage_panel_actual_cost',False) is True:
                try:counts=usage_counts(response)
                except ValueError:counts={}
                actual=response.get('_provider_actual_cost_usd')
                if type(actual) is Decimal and actual.is_finite() and actual>=0:
                    self.spend_ledger.settle(request_id,actual)
                else:
                    # Use successful content while retaining unverified cost debt.
                    self.spend_ledger.ambiguous(request_id)
            else:
                counts = usage_counts(response)
                actual = (Decimal(counts['promptTokenCount'])*incoming+
                          Decimal(counts['billableOutputTokens'])*outgoing)/1_000_000
                cost_reader=getattr(self.client,'invoiced_cost',None)
                if cost_reader is not None:
                    actual=cost_reader(response,actual,incoming)
                self.spend_ledger.settle(request_id, actual)
        except Exception as exc:
            # HTTP errors, timeouts, lost responses or missing usage may be billed.
            self.spend_ledger.ambiguous(request_id)
            failure = self._call_failure(exc,request_id,'model_call_unsettled')
            if not self.audit_costs:self.ledger.finish_call(request_id,'failed',self.clock(),failure)
            raise failure from None
        if not self.audit_costs:self.ledger.finish_call(request_id,'completed',self.clock())
        return response, request_id, counts

    def _call_identity(self):
        """Account fingerprint and profile name for call records; empty when untagged."""
        if self.account is None and self.profile_name is None:
            return {}
        return dict(account=self.account, profile=self.profile_name)

    def _call_failure(self,exc,request_id,code):
        failure=CognitionUnavailable(code)
        failure.request_ids=(request_id,)
        detail=getattr(exc,'code',None)
        if type(detail) is str and re.fullmatch('[A-Za-z0-9_]{1,80}',detail):
            failure.cause_code=detail
        for field in ('http_status','provider_code','error_features'):
            value=getattr(exc,field,None)
            if value is not None:setattr(failure,field,value)
        if self.account is not None:
            failure.account=self.account
        if self.profile_name is not None:
            failure.profile=self.profile_name
        return failure

    def _call_without_cost_audit(self,model,payload,*,purpose,role,epoch_guard):
        """QQ-only calls retain lifecycle/ownership, with no prices or usage gate."""
        if epoch_guard is not None and epoch_guard() is not True:
            raise CognitionUnavailable('stale_child_epoch')
        request_id='bili-model-'+purpose+'-'+uuid.uuid4().hex
        self.ledger.start_call(request_id,model,role,purpose,self.clock(),**self._call_identity())
        try:
            response=self.client.generate(model,payload)
        except Exception as exc:
            failure=self._call_failure(exc,request_id,'model_request_failed')
            self.ledger.finish_call(request_id,'failed',self.clock(),failure)
            raise failure from None
        self.ledger.finish_call(request_id,'completed',self.clock())
        return response,request_id,{}

    def role_events_for(self,request_ids):
        events = [] if self.audit_costs else self.ledger.events_for(request_ids)
        with self.ledger.database.connect() as db:
            if self.audit_costs:
                for identity in request_ids:
                    row=db.execute('''SELECT c.*,b.state,b.reserved,b.actual FROM cognition_role_calls c
                        JOIN budget b ON b.id=c.request_id WHERE c.request_id=?''',(identity,)).fetchone()
                    if row:events.append(dict(role=row['role'],model=row['model'],parent_id=row['parent_id'],
                        request_id=identity,state=row['state'],currency='USD',
                        cost_usd=(row['actual'] if row['state']=='settled' else row['reserved'])/1_000_000))
            for event in events:
                identity = event.get('request_id', event.get('id'))
                row = db.execute('SELECT provider FROM cognition_call_providers WHERE request_id=?', (identity,)).fetchone()
                if row:
                    event['provider'] = row[0]
                    tagged = db.execute('SELECT account, profile FROM cognition_call_accounts WHERE request_id=?',
                                        (identity,)).fetchone()
                    if tagged:
                        for field, value in zip(('account', 'profile'), tagged):
                            if value is not None and event.get(field) is None:
                                event[field] = value
        if not self.audit_costs and self.spend_ledger is not None:
            with self.spend_ledger.database.connect() as db:
                for event in events:
                    if 'provider' in event:
                        row = db.execute('SELECT state, reserved, actual FROM budget WHERE id=?', (event['id'],)).fetchone()
                        if row:
                            event.update(accounting_state=row['state'], currency='USD',
                                cost_usd=(row['actual'] if row['state']=='settled' else row['reserved'])/1_000_000)
        return events
