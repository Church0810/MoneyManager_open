"""Measure T-18 against the disposable MySQL schema using real model calls."""
import argparse
import csv
import json
from collections import Counter
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep

import django

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'fixtures' / 't18_sc03_import_500.csv'


def measure(run_id):
    from django.conf import settings
    from django.contrib.auth import get_user_model
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.core.management import call_command
    from django.db import connection
    from django.test import Client, override_settings
    from django.test.utils import setup_test_environment
    from django.urls import reverse

    from ai_assistant.models import ClassificationJob
    from ai_assistant.services.batch_classification import OTHER_CODES, category_catalog
    from ai_assistant.services.batch_cost import BatchCost
    from bills.selectors import visible_bills
    from bills.services.default_categories import initialize_default_categories

    if connection.settings_dict['NAME'] != 'managedb_eval_t18':
        raise SystemExit('仅允许在 managedb_eval_t18 执行。')
    if not settings.LLM_API_KEY or settings.LLM_MODEL != 'qwen-plus':
        raise SystemExit('请为隔离进程装载已确认的模型凭据。')
    with FIXTURE.open(encoding='utf-8-sig', newline='') as handle:
        fixture = {row['交易订单号']: row for row in csv.DictReader(handle)}
    assert len(fixture) == 500

    setup_test_environment()
    user = get_user_model().objects.create_user(f't18-sc03-{run_id}')
    initialize_default_categories(user)
    call_command('init_knowledge')
    with override_settings(ALLOWED_HOSTS=['testserver']):
        client = Client()
        client.force_login(user)
        upload = SimpleUploadedFile(FIXTURE.name, FIXTURE.read_bytes(), content_type='text/csv')
        started = monotonic()
        response = client.post(reverse('bills:import_bill'), {'file': upload})
        post_ms = round((monotonic() - started) * 1000, 3)
        assert response.status_code == 200 and response.context['report']['success_count'] == 500
        initial = response.context['report']
        job = ClassificationJob.objects.get(pk=initial['job_id'], user=user)
        status_url = reverse('bills:import_classification_status', args=[job.pk])
        deadline = monotonic() + 600
        while monotonic() < deadline:
            status = client.get(status_url).json()
            if status['status'] in {'completed', 'completed_errors', 'halted'}:
                break
            sleep(0.25)
        else:
            raise SystemExit('分类作业未在限定时间内进入终态。')
    job.refresh_from_db()
    catalog = category_catalog(user)
    rows = []
    bill_scope = visible_bills(user).filter(classificationitem__job=job)
    assert bill_scope.count() == 500
    for item in job.items.filter(bill__in=bill_scope).select_related('bill').order_by('bill__alipay_transaction_id'):
        bill = item.bill
        raw = fixture[bill.alipay_transaction_id]
        expected_direction = {'支出': 'expense', '收入': 'income', '不计收支': 'neutral'}[raw['收/支']]
        assert bill.bill_type == expected_direction and bill.amount == Decimal(raw['金额'])
        legacy = bill.auto_categorize()
        if legacy not in catalog[bill.bill_type]:
            legacy = next(code for code in OTHER_CODES if code in catalog[bill.bill_type])
        rows.append(dict(id=bill.alipay_transaction_id.rsplit('_', 1)[1], text=bill.product_desc,
                         direction=bill.bill_type, category=bill.category, legacy_category=legacy,
                         stage=item.status, need_review=bill.need_review, confidence=float(bill.ai_confidence)
                         if bill.ai_confidence is not None else None))
    contributions = dict(Counter(row['stage'] for row in rows if row['category'] not in OTHER_CODES))
    non_other = sum(contributions.values())
    rate = non_other * 100 / 500
    word_only = [row for row in rows if row['text'] == '还款']
    conflict_closed = [row for row in word_only if row['legacy_category'] == 'credit_card_repayment'
                       and row['stage'] == 'llm' and row['category'] == 'other_neutral' and row['need_review']]
    return dict(model=settings.LLM_MODEL, fixture_sha256=sha256(FIXTURE.read_bytes()).hexdigest(),
                total=500, direction_counts=dict(Counter(row['direction'] for row in rows)),
                stage_counts=dict(Counter(row['stage'] for row in rows)), status=job.status,
                non_other=non_other, non_other_rate=rate, non_other_contributions=contributions,
                initial_other=initial['other_count'], final_other=status['other_count'],
                initial_other_percentage=initial['other_percentage'], final_other_percentage=status['other_percentage'],
                post_ms=post_ms, rule_ms=str(job.rule_ms), sdk_calls=job.sdk_calls,
                input_tokens=job.input_tokens, output_tokens=job.output_tokens, estimated_cost_cny=str(job.estimated_cost),
                cost_input_cny_per_million=str(BatchCost.INPUT_RATE), cost_output_cny_per_million=str(BatchCost.OUTPUT_RATE),
                failure_count=status['failure_count'],
                badcase={'observed_ambiguous': len(word_only), 'resolved_to_review': len(conflict_closed)},
                gate_met=job.status in {'completed', 'completed_errors'} and 0 < job.sdk_calls
                and rate >= 90 and job.rule_ms <= 5000 and job.estimated_cost <= 1,
                rows=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path, required=True, help='新建的 JSON 路径；不会覆盖历史结果')
    parser.add_argument('--run-id', required=True, choices=['initial', 'recheck', 'validation'])
    args = parser.parse_args()
    target = args.report
    if target.exists():
        parser.error('报告已存在。')
    django.setup()
    report = measure(args.run_id)
    with target.open('x', encoding='utf-8') as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
        file.write('\n')
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}, ensure_ascii=False))
    return 0 if report['gate_met'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
