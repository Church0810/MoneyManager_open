"""the approved diagnostic: one committed-code vision diagnostic; no database access or raw output."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from decimal import Decimal

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'fixtures' / 'receipts_t24' / 'receipt_01.png'
FIXTURE_SHA256 = '8c772fb27036cc099958ee4eac35ff3d006fd6f66000a999f6428bf6fd43a4ee'
ENDPOINT = 'https://dashscope.aliyuncs.com/compatible-mode/v1'
MARKER = ROOT / '.venv' / 't24c-diagnostic.started'
REPORT = ROOT / '.venv' / 't24c-diagnostic.json'


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT, text=True).strip()


def claim_attempt(marker, commit):
    with marker.open('x', encoding='utf-8') as handle:
        handle.write(commit + '\n')
        handle.flush()
        os.fsync(handle.fileno())


def run():
    os.environ['DJANGO_SETTINGS_MODULE'] = 'MoneyManager.settings'
    import django
    django.setup()
    from django.conf import settings
    from django.core.files.uploadedfile import SimpleUploadedFile
    from ai_assistant.services.llm_client import LLMClient, LLMUnavailable
    from ai_assistant.services.receipt import SCHEMA, receipt_image, receipt_prompt
    from ai_assistant.services.receipt_cost import ReceiptCost
    from bills.services.default_categories import CATEGORY_MODELS

    class DiagnosticCost(ReceiptCost):
        LIMIT = Decimal('0.01')
        MAX_CALLS = 1
        reservation = None

        def reserve(self, request, *, image_size):
            self.reservation = super().reserve(request, image_size=image_size)
            return self.reservation

    if (git('branch', '--show-current') != 'master' or git('diff', '--name-only')
            or git('diff', '--cached', '--name-only')):
        raise SystemExit('halt: diagnostic requires committed master code.')
    git('ls-files', '--error-unmatch', '--', 'scripts/t24c_receipt_diagnose.py')
    commit = git('log', '-1', '--format=%H')
    if (settings.LLM_VISION_MODEL != 'qwen-vl-plus'
            or settings.LLM_BASE_URL.rstrip('/') != ENDPOINT
            or not (settings.LLM_API_KEY or '').strip()):
        raise SystemExit('halt: approved endpoint, model or configured credential unavailable.')
    data = FIXTURE.read_bytes()
    if hashlib.sha256(data).hexdigest() != FIXTURE_SHA256:
        raise SystemExit('halt: synthetic fixture hash mismatch.')
    _, image, size = receipt_image(SimpleUploadedFile(FIXTURE.name, data, content_type='image/png'))
    names = {kind: [item['name'] for item in model.DEFAULT_CATEGORIES]
             for kind, model in CATEGORY_MODELS.items()}
    if REPORT.exists():
        raise SystemExit('halt: existing diagnostic report; no further attempts.')
    try:
        claim_attempt(MARKER, commit)
    except FileExistsError:
        raise SystemExit('halt: diagnostic already claimed; no further attempts.') from None

    cost = DiagnosticCost()
    status = provider_code = error_class = None
    try:
        status = LLMClient().diagnose_vision(receipt_prompt(names), image, SCHEMA,
                                             image_size=size, accounting=cost)
    except LLMUnavailable as error:
        status, provider_code, error_class = error.http_status, error.provider_code, error.error_class
    snapshot = cost.snapshot()
    reserved = cost.reservation
    observed = snapshot['observed_calls'] == 1
    result = {
        'code_commit': commit, 'model': snapshot['model'], 'fixture': FIXTURE.name,
        'synthetic_only': True, 'http_status': status, 'provider_code': provider_code,
        'error_class': error_class, 'sdk_calls': snapshot['sdk_calls'],
        'reserved_input_tokens': reserved[0] if reserved else None,
        'reserved_output_tokens': reserved[1] if reserved else None,
        'observed_input_tokens': snapshot['input_tokens'] if observed else None,
        'observed_output_tokens': snapshot['output_tokens'] if observed else None,
        'estimated_cost_cny': snapshot['estimated_cost'], 'budget_cny': str(cost.LIMIT),
        'estimate_is_not_a_bill': True,
    }
    with REPORT.open('x', encoding='utf-8') as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if snapshot['refused'] or snapshot['sdk_calls'] != 1:
        raise SystemExit('halt: diagnostic call count or budget guard did not pass.')


if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))
    try:
        run()
    except Exception:
        raise SystemExit('halt: unexpected diagnostic error; do not retry.') from None
