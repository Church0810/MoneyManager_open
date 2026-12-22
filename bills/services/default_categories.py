"""D-4 离线修复：仅恢复可确定的旧 code，不推断账单分类。"""
from django.contrib.auth import get_user_model
from django.db import transaction

from bills.models import BillRecord, ExpenseCategory, IncomeCategory, NeutralCategory


CATEGORY_MODELS = {
    'expense': ExpenseCategory,
    'income': IncomeCategory,
    'neutral': NeutralCategory,
}


def initialize_default_categories(user):
    with transaction.atomic():
        for model in CATEGORY_MODELS.values():
            model.initialize_default_categories(user)


def truncated_codes(model):
    return {item['code'][:20]: item['code'] for item in model.DEFAULT_CATEGORIES
            if len(item['code']) > 20}


def inventory_user(user):
    result = {'user_id': user.pk, 'categories': {}}
    for kind, model in CATEGORY_MODELS.items():
        codes = set(model.objects.filter(user=user).values_list('code', flat=True))
        defaults = {item['code'] for item in model.DEFAULT_CATEGORIES}
        result['categories'][kind] = {
            'count': len(codes), 'default_count': len(codes & defaults),
            'missing_defaults': sorted(defaults - codes),
            'truncated_codes': sorted(codes & truncated_codes(model).keys()),
            'empty_codes': int('' in codes),
        }
    # 仅限离线完整性盘点，显式包含软删除行；每次均绑定所属用户。
    bills = BillRecord.objects.filter(user=user)
    result['bills'] = {'count': bills.count(), 'deleted_count': bills.filter(is_deleted=True).count(),
                       'truncated_count': 0, 'unresolved_count': 0}
    for kind, code in bills.values_list('bill_type', 'category'):
        model = CATEGORY_MODELS.get(kind)
        if model is None:
            result['bills']['unresolved_count'] += 1
            continue
        if code in truncated_codes(model):
            result['bills']['truncated_count'] += 1
        elif not code or not model.objects.filter(user=user, code=code).exists():
            result['bills']['unresolved_count'] += 1
    return result


def inventory_all_users():
    return [inventory_user(user) for user in get_user_model().objects.order_by('pk')]


@transaction.atomic
def repair_all_users():
    """全用户事务；不确定或冲突时全部回滚，交由人工裁决。"""
    users = list(get_user_model().objects.select_for_update().order_by('pk'))
    before = [inventory_user(user) for user in users]
    changes = {'category_codes': 0, 'categories_added': 0, 'bill_codes': 0}
    for user in users:
        for model in CATEGORY_MODELS.values():
            scoped = model.objects.select_for_update().filter(user=user)
            if scoped.filter(code='').exists():
                raise ValueError('分类存在空 code，无法确定原值；已回滚，请先确认修复映射。')
            for old, new in truncated_codes(model).items():
                if scoped.filter(code=old).exists():
                    if scoped.filter(code=new).exists():
                        raise ValueError('截断分类与完整 code 冲突；已回滚，请先确认合并规则。')
                    changes['category_codes'] += scoped.filter(code=old).update(code=new)
            count = scoped.count()
            model.initialize_default_categories(user)
            changes['categories_added'] += scoped.count() - count
        for kind, model in CATEGORY_MODELS.items():
            for old, new in truncated_codes(model).items():
                # 修复全部存量（含软删除），只更新 category，保留金额/哈希/状态。
                changes['bill_codes'] += BillRecord.objects.filter(
                    user=user, bill_type=kind, category=old).update(category=new)
    after = [inventory_user(user) for user in users]
    for row in after:
        if row['bills']['unresolved_count'] or row['bills']['truncated_count'] or any(
                value['missing_defaults'] or value['truncated_codes'] or value['empty_codes']
                for value in row['categories'].values()):
            raise ValueError('存在无法确定的分类 code；已回滚，请先确认修复映射。')
    return {'before': before, 'changes': changes, 'after': after}
