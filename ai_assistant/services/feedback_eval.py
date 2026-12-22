"""Convert a user's corrected extraction into a private confirmation replay."""
from ai_assistant.models import FeedbackSample, QaEvalSample


CORRECTABLE_FIELDS = ('amount', 'trade_time', 'bill_type', 'category_code', 'note')


def own_extraction_feedback(user):
    return FeedbackSample.objects.filter(user=user, sample_type='抽取', bill__user=user,
                                         bill__is_deleted=False)


def convert_feedback(sample):
    original = sample.extracted_result
    final = sample.final_result
    expected = {field: final[field] for field in CORRECTABLE_FIELDS}
    changes = {field: value for field, value in expected.items() if value != original.get(field)}
    return QaEvalSample.objects.get_or_create(source_feedback=sample, defaults={
        'question': sample.input_text,
        'expected_intent': 'confirm',
        'expected_answer_type': '确认回执',
        'expected_fields': {'operation': 'feedback_confirm', 'expected': expected,
                            'original': original, 'changes': changes,
                            'final_category_name': final['category_name']},
        'sample_type': '边界',
    })
