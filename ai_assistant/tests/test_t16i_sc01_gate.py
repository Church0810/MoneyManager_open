from django.test import SimpleTestCase

from scripts.sc01_browser_timing import summarize
from scripts.sc01_human_timing import results


class Sc01GateTests(SimpleTestCase):
    def rows(self, *, manual_attempts=20, ai_attempts=20, ai_elapsed=50):
        return [
            {'side': side, 'ok': index < attempts - 1,
             'elapsed_ms': elapsed if index < attempts - 1 else 1000, 'bills': []}
            for side, attempts, elapsed in (
                ('manual', manual_attempts, 100), ('ai', ai_attempts, ai_elapsed)
            )
            for index in range(attempts)
        ]

    def test_full_attempts_allow_failures_at_reduction_threshold(self):
        summary = summarize(self.rows(), halt=None)
        self.assertEqual(summary['manual']['successful'], 19)
        self.assertEqual(summary['ai']['successful'], 19)
        self.assertEqual(summary['manual']['mean_ms'], 100)
        self.assertEqual(summary['ai']['mean_ms'], 50)
        self.assertEqual(summary['reduction_pct'], 50)
        self.assertTrue(summary['gate_met'])

    def test_more_than_twenty_attempts_are_allowed(self):
        summary = summarize(self.rows(manual_attempts=21), halt=None)
        self.assertTrue(summary['gate_met'])

    def test_reduction_below_threshold_fails(self):
        summary = summarize(self.rows(ai_elapsed=51), halt=None)
        self.assertEqual(summary['reduction_pct'], 49)
        self.assertFalse(summary['gate_met'])

    def test_either_side_with_fewer_than_twenty_attempts_fails(self):
        for side in ('manual', 'ai'):
            with self.subTest(side=side):
                summary = summarize(self.rows(**{f'{side}_attempts': 19}), halt=None)
                self.assertEqual(summary['reduction_pct'], 50)
                self.assertFalse(summary['gate_met'])

    def test_halt_fails_even_with_full_attempts(self):
        summary = summarize(self.rows(), halt='逐笔勾稽异常')
        self.assertIsNone(summary['reduction_pct'])
        self.assertFalse(summary['gate_met'])

    def test_human_gate_requires_questionnaire(self):
        rows = self.rows()
        self.assertTrue(results(rows, halt=None, survey={'ease': 4, 'trust': 5, 'reuse': 4})['gate_met'])
        for survey in (None, {}):
            with self.subTest(survey=survey):
                self.assertFalse(results(rows, halt=None, survey=survey)['gate_met'])
