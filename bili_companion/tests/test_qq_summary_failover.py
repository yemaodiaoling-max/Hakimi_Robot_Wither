"""The closing QQ video notes move to the second Sol account when the first account refuses the call."""
from contextvars import ContextVar
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bili_companion.cognition.gateway import CognitionUnavailable
from bili_companion.cognition.live import BudgetPaused
from bili_companion.runtime import qq_request
from bili_companion.runtime.qq_request import QQVideoRequests


class Engine:
    observer_model = 'gpt-6.2-sol'

    def __init__(self, name, error=None):
        self.name, self.error, self.calls = name, error, 0
        self.ledger = SimpleNamespace(owner=ContextVar('owner', default=None))

    def _payload(self, instruction, data):
        return {'instruction': instruction, 'data': data, 'generationConfig': {}}

    def _call(self, model, payload, *, purpose):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return ({'_provider_response_metadata': {'reported_model': 'gpt-6.2-sol'}, 'account': self.name},
                f'{self.name}-request', None)


def refused():
    error = CognitionUnavailable('provider_http_403')
    error.request_ids = ('refused-request',)
    return error


class SummaryFailoverTest(unittest.TestCase):
    def service(self, first, second):
        service = object.__new__(QQVideoRequests)
        service.monotonic = lambda: 0.0
        service.collector = SimpleNamespace(ffmpeg='ffmpeg')
        service.feedback_engine_factory = (lambda *, timeout: first) if first else None
        service.feedback_fallback_factory = (lambda *, timeout: second) if second else None
        return service

    def feedback(self, service):
        report = {'model_request_ids': []}
        notes = lambda response, evidence, allow_screenshot: dict(status='extracted', video_notes=response['account'])
        with patch.object(qq_request, 'feedback_data', lambda report, request: ({}, [])), \
                patch.object(qq_request, 'validate_feedback', notes):
            service.add_feedback('r' * 64, {'question': '?'}, report, deadline=120.0)
        return report

    def test_refused_first_account_falls_back_to_the_second(self):
        first, second = Engine('first', refused()), Engine('second')
        report = self.feedback(self.service(first, second))
        self.assertEqual((first.calls, second.calls), (1, 1))
        self.assertEqual(report['synthesis_status'], 'completed')
        self.assertEqual(report['feedback']['video_notes'], 'second')
        self.assertEqual(report['summary_failovers'], ['provider_http_403'])
        self.assertEqual(report['model_request_ids'], ['refused-request', 'second-request'])

    def test_healthy_first_account_never_touches_the_second(self):
        first, second = Engine('first'), Engine('second')
        report = self.feedback(self.service(first, second))
        self.assertEqual((first.calls, second.calls), (1, 0))
        self.assertEqual(report['feedback']['video_notes'], 'first')
        self.assertNotIn('summary_failovers', report)

    def test_spent_budget_is_not_retried_elsewhere(self):
        first, second = Engine('first', BudgetPaused('model_budget_exhausted')), Engine('second')
        report = self.feedback(self.service(first, second))
        self.assertEqual((first.calls, second.calls), (1, 0))
        self.assertEqual(report['synthesis_status'], 'unavailable')
        self.assertEqual(report['feedback']['error'], 'model_budget_exhausted')

    def test_both_accounts_failing_reports_the_last_error(self):
        first, second = Engine('first', refused()), Engine('second', CognitionUnavailable('server_error'))
        report = self.feedback(self.service(first, second))
        self.assertEqual((first.calls, second.calls), (1, 1))
        self.assertEqual(report['synthesis_status'], 'unavailable')
        self.assertEqual(report['feedback']['error'], 'server_error')
        self.assertEqual(report['summary_failovers'], ['provider_http_403'])

    def test_without_a_second_account_the_first_error_stands(self):
        first = Engine('first', refused())
        report = self.feedback(self.service(first, None))
        self.assertEqual(report['feedback']['error'], 'provider_http_403')
        self.assertNotIn('summary_failovers', report)


if __name__ == '__main__':
    unittest.main()
