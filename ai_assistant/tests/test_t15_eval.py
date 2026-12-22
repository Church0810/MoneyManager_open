import io
import json
import tempfile
from collections import Counter
from pathlib import Path
from unittest.mock import patch
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import call_command, CommandError
from django.test import TestCase
from ai_assistant.models import QaEvalSample
from ai_assistant.services.evaluation import evaluate
from bills.models import BillRecord


class T15EvalTests(TestCase):
    def test_fixture_60_ratio_all_ec_schema_and_loading(self):
        path=Path(settings.BASE_DIR)/'fixtures/eval_samples.json'
        rows=json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(len(rows),60)
        self.assertEqual([row['pk'] for row in rows], list(range(1001, 1061)))
        self.assertEqual(Counter(r['fields']['sample_type'] for r in rows),{'典型':33,'边界':15,'对抗拒答':9,'格式表达':3})
        ecs={ec for r in rows for ec in r['fields']['expected_fields'].get('ec',[])}
        self.assertEqual(ecs,{'EC-%02d'%i for i in range(1,13)})
        call_command('loaddata',str(path),verbosity=0)
        self.assertEqual(QaEvalSample.objects.count(),60)
        self.assertFalse(QaEvalSample.objects.exclude(pass_status=None).exists())

    def test_ac_11_3_report_every_sample_attribution_previous_and_no_synthetic_data_left(self):
        with tempfile.TemporaryDirectory(dir=settings.BASE_DIR/'.venv') as temp:
            call_command('run_eval',report=temp,name='first',stdout=io.StringIO())
            report=json.loads((Path(temp)/'first.json').read_text(encoding='utf-8'))
            self.assertEqual(report['total'],60)
            self.assertEqual(len(report['samples']),60)
            self.assertEqual(report['mode'],'mock')
            self.assertIsNone(report['usability_score'])
            self.assertEqual(report['passed'],60,[r for r in report['samples'] if not r['passed']])
            self.assertEqual(BillRecord.objects.count(),0)
            self.assertEqual(User.objects.count(),0)
            call_command('run_eval',report=temp,name='second',previous=str(Path(temp)/'first.json'),stdout=io.StringIO())
            second=json.loads((Path(temp)/'second.json').read_text(encoding='utf-8'))
            self.assertEqual(second['previous_rate'],report['rate'])
            self.assertEqual(second['rate_delta'],0)
            self.assertNotIn('question', (Path(temp)/'second.md').read_text(encoding='utf-8'))

    def test_bad_expected_fact_is_actually_detected(self):
        call_command('loaddata','fixtures/eval_samples.json',verbosity=0)
        sample=QaEvalSample.objects.get(pk=1001)
        sample.expected_fields['expected']['facts']['total']='999'
        result=evaluate(sample)
        self.assertFalse(result['passed'])
        self.assertEqual(result['failure_reason'],'口径错误')

    def test_real_eval_gate_without_confirmation_never_calls_sdk(self):
        with patch('ai_assistant.services.llm_client.OpenAI') as sdk:
            with self.assertRaises(CommandError):call_command('run_eval',mode='real',stdout=io.StringIO())
        sdk.assert_not_called()
        self.assertEqual(QaEvalSample.objects.count(),0)
