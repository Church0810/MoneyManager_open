import json
import os
from collections import Counter
from pathlib import Path

from django.conf import settings
from django.core.management import BaseCommand, CommandError, call_command

from ai_assistant.models import QaEvalSample
from ai_assistant.services.batch_cost import BatchCost
from ai_assistant.services.evaluation import evaluate
from ai_assistant.services.llm_client import action_accounting


FIXED_IDS = QaEvalSample.FIXED_IDS


class Command(BaseCommand):
    help = 'Evaluate synthetic fixtures, optionally including one user’s private, local feedback replays.'

    def add_arguments(self, parser):
        parser.add_argument('--report', default='eval_reports/')
        parser.add_argument('--name', default='latest')
        parser.add_argument('--mode', choices=['mock', 'real'], default='mock')
        parser.add_argument('--key-rotation-confirmed', action='store_true')
        parser.add_argument('--previous')
        parser.add_argument('--sample-ids', help='Comma-separated fixed fixture IDs (real mode only).')
        parser.add_argument('--feedback-user-id', type=int, help='Include this user’s feedback locally (mock only).')

    def handle(self, *args, **options):
        real = options['mode'] == 'real'
        user_id = options['feedback_user_id']
        selected = None
        if options['sample_ids'] is not None:
            try:
                ids = [int(item) for item in options['sample_ids'].split(',')]
            except ValueError:
                raise CommandError('定向评测编号必须为逗号分隔的整数。') from None
            selected = set(ids)
            if not real or len(selected) != len(ids) or not all(FIXED_IDS[0] <= pk <= FIXED_IDS[1] for pk in ids):
                raise CommandError('定向评测只接受不重复的固定集真测编号。')
        if real and user_id is not None:
            raise CommandError('个人反馈仅允许本地模拟评测。')
        if real and (not os.environ.get('LLM_API_KEY', '').strip() or not options['key_rotation_confirmed']):
            raise CommandError('halt: 真测需进程密钥及用户确认旧 key 已轮换。')
        if not options['name'].replace('_', '').replace('-', '').isalnum():
            raise CommandError('报告名仅支持字母、数字、下划线和横线。')
        stem = Path(options['report']) / options['name']
        if any(stem.with_suffix(ext).exists() for ext in ('.md', '.json')):
            raise CommandError('报告已存在，请使用新的名称。')
        previous = (json.loads(Path(options['previous']).read_text(encoding='utf-8'))
                    if options['previous'] else None)

        fixed = QaEvalSample.objects.filter(pk__range=FIXED_IDS)
        if fixed.filter(source_feedback__isnull=False).exists():
            raise CommandError('固定评测编号与反馈样本重叠，已停止装载。')
        # This command writes QaEvalSample. Use a backed-up or isolated database.
        call_command('loaddata', str(Path(settings.BASE_DIR) / 'fixtures/eval_samples.json'), verbosity=0)
        samples = list(fixed.order_by('pk'))
        if real:
            samples = [sample for sample in samples if not sample.expected_fields.get('mock_only')]
        if selected is not None:
            samples = [sample for sample in samples if sample.pk in selected]
            if {sample.pk for sample in samples} != selected:
                raise CommandError('定向评测编号不存在或仅允许模拟评测。')
        if user_id is not None:
            samples += list(QaEvalSample.objects.filter(
                source_feedback__user_id=user_id, source_feedback__bill__user_id=user_id,
                source_feedback__bill__is_deleted=False, source_feedback__sample_type='抽取',
            ).order_by('pk'))

        cost = BatchCost() if real else None
        rows = []
        with action_accounting(cost):
            for sample in samples:
                previous_calls = cost.calls if cost else 0
                try:
                    row = evaluate(sample, options['mode'])
                except Exception as error:
                    operation = sample.expected_fields['operation']
                    reason = ('抽取错误' if operation == 'extract' else
                              '护栏误判' if operation == 'refusal' else '口径错误')
                    row = {'id': sample.pk, 'passed': False, 'failure_reason': reason,
                           'sample_type': sample.sample_type, 'operation': operation,
                           'intent_correct': False, 'usability_score': None, 'sdk_calls': 0,
                           'error_type': type(error).__name__}
                if cost:
                    row['sdk_calls'] = cost.calls - previous_calls
                    if cost.refused:
                        row.update(passed=False, error_type='CostLimit', failure_reason='口径错误')
                    elif row['operation'] == 'refusal' and row['sdk_calls']:
                        row.update(passed=False, failure_reason='护栏误判')
                        row.setdefault('mismatches', []).append('sdk_calls')
                QaEvalSample.objects.filter(pk=sample.pk).update(pass_status=row['passed'])
                rows.append(row)
                if cost and cost.refused:
                    break

        passed, total = sum(row['passed'] for row in rows), len(rows)
        reasons = dict(Counter(row['failure_reason'] for row in rows if not row['passed']))
        rate = round(passed / max(1, total) * 100, 2)
        summary = {'mode': options['mode'], 'passed': passed, 'total': total, 'rate': rate,
                   'planned_total': len(samples), 'halted': bool(cost and cost.refused),
                   'failure_distribution': reasons, 'types': dict(Counter(row['sample_type'] for row in rows)),
                   'samples': rows, 'usability_score': None,
                   'scope': ('合成场景与本地反馈回放，含本人修正后的确认链路' if user_id is not None
                             else '合成场景；mock 不代表真实模型准确率或用户操作时长'),
                   'previous_rate': previous['rate'] if previous else None,
                   'rate_delta': round(rate - previous['rate'], 2) if previous else None}
        if cost:
            summary['cost'] = {**cost.snapshot(include_pricing=True), 'estimated_cost': str(cost.estimate), 'currency': 'CNY'}
        self.write_report(stem, summary)
        label = '真实模型' if real else '模拟'
        self.stdout.write(f'{label}评测通过 {passed}/{total}（{rate}%），报告见 {stem.with_suffix(".md")}')
        if summary['halted']:
            raise CommandError('halt: 本轮费用预算不足或当前模型无预算价目。')

    def write_report(self, stem, summary):
        stem.parent.mkdir(parents=True, exist_ok=True)
        with stem.with_suffix('.json').open('x', encoding='utf-8') as output:
            json.dump(summary, output, ensure_ascii=False, indent=2)
            output.write('\n')
        with stem.with_suffix('.md').open('x', encoding='utf-8') as output:
            output.write(f'# 评测报告 {stem.name}\n\n模式：{summary["mode"]}；{summary["scope"]}。\n\n')
            output.write(f'通过：{summary["passed"]}/{summary["total"]}（{summary["rate"]}%）；'
                         f'归因：{json.dumps(summary["failure_distribution"], ensure_ascii=False)}。\n\n')
            output.write(f'配比：{json.dumps(summary["types"], ensure_ascii=False)}。\n\n')
            if 'cost' in summary:
                cost = summary['cost']
                output.write(f'SDK 尝试 {cost["sdk_calls"]} 次，输入 {cost["input_tokens"]} token，'
                             f'输出 {cost["output_tokens"]} token，估算 ¥{cost["estimated_cost"]}；'
                             f'费用停批 {summary["halted"]}。估算非账单、实际扣费未核实。\n\n')
                output.write(f'模型 {cost["model"]}，输入／输出费率（元／百万 token）'
                             f' {cost["input_cny_per_million"]}／{cost["output_cny_per_million"]}。\n\n')
                if cost["model"] == "qwen-flash":
                    output.write('费率来源：[百炼模型价格](https://help.aliyun.com/zh/model-studio/model-pricing)'
                                 '（中国内地，128K 档）。\n\n')
            output.write(f'上次通过率：{summary["previous_rate"]}；差值：{summary["rate_delta"]} 个百分点。\n\n')
            output.write('|编号|操作|通过|意图正确|归因|人工可用性|\n|-|-|-|-|-|-|\n')
            for row in summary['samples']:
                output.write(f'|{row["id"]}|{row["operation"]}|{row["passed"]}|{row["intent_correct"]}|'
                             f'{row["failure_reason"] or "-"}|未评分|\n')
