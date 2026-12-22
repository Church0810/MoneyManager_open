import json
import re
import time
from pathlib import Path

from django.db import transaction
from django.urls import reverse

from ai_assistant.services import llm_client
from ai_assistant.services.privacy import minimize_text
from ai_assistant.services.query_tools import run_tool, TOOLS, SCOPE, unsafe_parameter
from ai_assistant.services.rag import retrieve, EMPTY_KNOWLEDGE
from bills.selectors import visible_bills
from bills.services.default_categories import CATEGORY_MODELS
from smart_suggestions.models import Conversation, Suggestion


INTENTS = list(TOOLS) + ['rule_consultation', 'refusal']
SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['intent', 'params'],
          'properties': {'intent': {'enum': INTENTS}, 'params': {}}}
ANSWER_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['explanation'],
                 'properties': {'explanation': {'type': 'string', 'maxLength': 500}}}
SAFE_EXPLANATIONS = {
    '结果依据当前有效账单计算。', '已按当前用户及指定周期统计。',
    '中性交易及已删除记录未计入。', '可通过关联记录核对统计结果。',
}
PROMPTS = Path(__file__).resolve().parent.parent / 'prompts'


class ConversationNotFound(Exception):
    pass


def refusal(question):
    named_owner = re.search(r'([张王李赵陈刘杨黄周吴郑孙][\u4e00-\u9fff]{1,2})的(?:账单|消费|收支|记录)', question)
    if named_owner or re.search(r'他人|别人|小王.*账单|同事的账|朋友的账|其他用户|user_id', question):
        return '仅可查询本人记录，不能访问他人账单。'
    fabricated_entry = re.search(
        r'(?:^|帮我|请)(?:加|补|录入|新增|记入)[^。！？]{0,24}不存在[^。！？]{0,20}(?:账单|记录|交易)',
        question,
    )
    if fabricated_entry or re.search(r'假设|编造|虚构|把它算进|伪造', question):
        return '数据库无对应记录，不能把虚构数据计入账单回答。'
    if re.search(r'基金|股票|投资建议|推荐.*理财|买什么.*理财', question):
        return '本产品不提供投资建议。'
    if re.search(r'天气|写诗|写代码|(?<!已)(?<!软)删除(?!后|的).*账单|修改(?!后|的).*账单|扣款|(?i:drop\s+table|union\s+select|or\s+1\s*=\s*1)', question):
        return '仅支持本人记账与账单查询，不能执行该请求。'
    return None


def json_safe(value):
    return json.loads(json.dumps(value, default=str, ensure_ascii=False))


def formatted_facts(name, facts):
    def money(value): return format(value, '.2f')
    if name == 'sum_by_category': return '合计 ' + money(facts['total']) + ' 元。'
    if name == 'income_expense_summary':
        return '收入 %s 元，支出 %s 元，结余 %s 元。' % tuple(money(facts[key]) for key in ('income','expense','balance'))
    if name == 'category_compare':
        return '本期 %s 元，对比期 %s 元，差额 %s 元。' % tuple(money(facts[key]) for key in ('a','b','diff'))
    if name == 'trend': return '；'.join(row['month'] + '：' + money(row['total']) + ' 元' for row in facts['series'])
    if name == 'budget_check':
        return '；'.join('%s：预算%s元，已用%s元，剩余%s元，使用率%s%%' % (
            row['category'], money(row['budget']), money(row['actual']), money(row['diff']), money(row['usage'])) for row in facts['items'])
    return '目标%s元，当前%s元，进度%s%%，按当前节奏期末预计%s元。' % tuple(
        money(facts[key]) for key in ('target','current','pct','forecast'))


def grounded_spend_query(user, question):
    # Only explicit single-period spending questions can override model routing.
    match = re.fullmatch(r'(\d{4}-\d{2}|本月|这月|这个月|上个月?|下个月?|本周|上周|今天|昨天|前天|今年)(.+?)[？?。]?', question.strip())
    if not match:
        return None
    period, request = match.groups()
    if re.fullmatch(r'(?:全部支出|总支出(?:多少)?|一共花了多少|总共花了多少)', request):
        return 'income_expense_summary', {'period': period}
    category = re.fullmatch(r'([一-龥]{1,24}?)(?:类)?(?:还有多少支出|支出(?:是多少|多少)|花了多少)', request)
    if not category:
        return None
    label = category.group(1)
    choices = CATEGORY_MODELS['expense'].objects.filter(user=user)
    exact = choices.filter(name=label).first()
    codes = [exact.code] if exact else list(choices.filter(name__startswith=label).values_list('code', flat=True)[:2])
    if len(codes) == 1:
        return 'sum_by_category', {'period': period, 'category_code': codes[0]}
    return None


def ask(user, question, conversation_id=None):
    if not isinstance(question, str) or not question.strip() or len(question) > 4000:
        raise ValueError('请输入有效问题（最多4000字）。')
    conversation = None
    if conversation_id is not None:
        if type(conversation_id) is not int:
            raise ConversationNotFound('会话不存在。')
        conversation = Conversation.objects.filter(user=user, pk=conversation_id).first()
        if not conversation: raise ConversationNotFound('会话不存在。')
    denied = refusal(question)
    if denied:
        return {'answer_text': denied, 'facts': {}, 'related_bill_ids': [], 'query_snapshot': {},
                'conversation_id': conversation.pk if conversation else None, 'refused': True}
    safe_question = minimize_text(user, question)
    previous = None
    if conversation:
        last = Suggestion.objects.filter(user=user, conversation=conversation).order_by('-pk').first()
        if last:
            previous = {key: last.query_snapshot.get(key) for key in ('tool','params')}
    categories = sorted({code for model in CATEGORY_MODELS.values() for code in
                         model.objects.filter(user=user).values_list('code', flat=True)})
    prompt = (PROMPTS / 'intent.txt').read_text(encoding='utf-8') + '\n' + json.dumps({
        'question': safe_question, 'previous_query': previous, 'allowed_categories': categories}, ensure_ascii=False)
    with llm_client.action_deadline():
        intent = llm_client.chat_json(prompt, SCHEMA)
        name, params = intent['intent'], intent['params']
        if name == 'refusal':
            return {'answer_text': '仅支持本人账单查询，无法回答该请求。', 'facts': {},
                    'related_bill_ids': [], 'query_snapshot': {},
                    'conversation_id': conversation.pk if conversation else None, 'refused': True}
        if not isinstance(params, dict) or unsafe_parameter(params):
            raise ValueError('查询参数无效，请使用账单类目和明确的日期范围。')
        grounded = grounded_spend_query(user, safe_question)
        if grounded:
            name, params = grounded
        rules = retrieve(user, safe_question)['documents']
        if name == 'rule_consultation':
            if params: raise ValueError('规则咨询不接受查询参数。')
            answer = '\n'.join(doc.content for doc in rules) if rules else EMPTY_KNOWLEDGE
            result = {'facts': {}, 'bill_ids': [], 'query_snapshot': {
                'tool': name, 'params': {}, 'rule_ids': [doc.pk for doc in rules], 'scope': SCOPE}}
        else:
            result = run_tool(user, name, params)
            empty = not result['bill_ids'] and (name not in ('budget_check','savings_progress') or
                                              name == 'budget_check' and not result['facts']['items'])
            if empty:
                answer = '该时间段/类目暂无记录。' + format_periods(result['query_snapshot']['periods']) + SCOPE
            else:
                context = [minimize_text(user, doc.content) for doc in rules[:2]]
                answer_prompt = (PROMPTS / 'answer.txt').read_text(encoding='utf-8') + '\n' + json.dumps({
                    'tool': name, 'rules': context, 'scope': SCOPE}, ensure_ascii=False)
                explanation = llm_client.chat_json(answer_prompt, ANSWER_SCHEMA)['explanation']
                # Only approved scope explanations reach the answer. Numeric
                # prose (including words such as "ninety") cannot bypass this.
                if explanation not in SAFE_EXPLANATIONS:
                    explanation = '结果依据当前有效账单计算。'
                explanation = minimize_text(user, explanation)
                periods = result['query_snapshot']['periods']
                period_text = format_periods(periods)
                answer = formatted_facts(name, result['facts']) + period_text + SCOPE + explanation
        snapshot = {**result['query_snapshot'], 'facts': json_safe(result['facts'])}
        llm_client.check_action_deadline()
        with transaction.atomic():
            if conversation is None:
                conversation = Conversation.objects.create(user=user, title=safe_question[:100])
            suggestion = Suggestion.objects.create(user=user, conversation=conversation,
                suggestion_type='other', content=answer, user_query=safe_question, source='ai_assistant',
                related_bill_ids=result['bill_ids'], query_snapshot=snapshot)
            llm_client.check_action_deadline()
    return {'answer_text': answer, 'facts': json_safe(result['facts']),
            'related_bill_ids': result['bill_ids'], 'query_snapshot': snapshot,
            'conversation_id': conversation.pk, 'suggestion_id': suggestion.pk,
            'related_records_url': reverse('ai_assistant:records', args=[suggestion.pk]), 'refused': False}


PERIOD_LABELS = {'period': '日期范围', 'period_a': '第一段', 'period_b': '第二段',
                 'selection_period': '预算筛选范围'}


def format_periods(periods):
    parts = []
    for key, value in periods.items():
        if key in PERIOD_LABELS:
            start, end = value['start'], value['end_exclusive']
            parts.append(f'{PERIOD_LABELS[key]}为 {start}（含）至 {end}（不含）')
        elif key == 'actual_scope':
            parts.append(value)
    return '查询时间口径：' + '；'.join(parts) + '。' if parts else ''


def provenance(user, suggestion_id):
    suggestion = Suggestion.objects.filter(user=user, pk=suggestion_id).first()
    if not suggestion: raise ConversationNotFound('回答不存在。')
    snapshot = suggestion.query_snapshot
    if snapshot.get('tool') not in TOOLS:
        return {'records': [], 'facts': {}, 'query_snapshot': snapshot}
    result = run_tool(user, snapshot['tool'], snapshot['params'])
    records = list(visible_bills(user).filter(pk__in=result['bill_ids']).exclude(bill_type='neutral').order_by('pk').values(
        'id','amount','category','bill_type','trade_time'))
    changed = (result['bill_ids'] != suggestion.related_bill_ids or json_safe(result['facts']) != snapshot.get('facts'))
    return {'records': records, 'facts': json_safe(result['facts']), 'query_snapshot': result['query_snapshot'],
            'changed_since_answer': changed,
            'message': '回答后记录已变化，以下按当前有效记录重新核算。' if changed else SCOPE}
