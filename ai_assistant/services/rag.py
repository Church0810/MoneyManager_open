"""Scoped deterministic retrieval; no model or monetary computation."""
import re

import numpy as np
from django.db.models import Q

from ai_assistant.models import KnowledgeDoc
from bills.services.default_categories import CATEGORY_MODELS


EMPTY_KNOWLEDGE = '暂无规则文档，请先初始化知识库。'


def documents(user):
    return KnowledgeDoc.objects.filter(Q(user__isnull=True) | Q(user=user, doc_type='preference_rule'))


def aliases(doc):
    if doc.doc_type == 'alias':
        return [word.strip() for word in doc.content.split('→')[0].split('、') if word.strip()]
    return []


def retrieve(user, query, top_k=5, embedding=None):
    if not user.is_authenticated:
        raise ValueError('请先登录。')
    if not isinstance(query, str) or not query.strip():
        return {'documents': [], 'message': EMPTY_KNOWLEDGE}
    query = query.strip().lower()
    allowed = set()
    for model in CATEGORY_MODELS.values():
        allowed.update(model.objects.filter(user=user).values_list('code', flat=True))
    candidates = documents(user).order_by('pk')
    ranked = []
    for doc in candidates:
        if doc.category_code and doc.category_code not in allowed:
            continue
        exact = query == (doc.category_code or '').lower() or query == doc.title.lower()
        matches = [alias for alias in aliases(doc) if alias.lower() in query]
        tokens = re.findall(r'[a-z_]+|[\u4e00-\u9fff]{2}', query)
        score = sum(token in (doc.title + doc.content).lower() for token in tokens)
        if embedding is not None and doc.embedding:
            a, b = np.asarray(embedding, dtype=float), np.asarray(doc.embedding, dtype=float)
            if a.ndim == b.ndim == 1 and a.shape == b.shape and np.isfinite(a).all() and np.isfinite(b).all():
                divisor = np.linalg.norm(a) * np.linalg.norm(b)
                if divisor: score += float(np.dot(a, b) / divisor)
        # Exact code/title or a contained exact alias ranks before keyword overlap.
        if exact or matches or score > 0:
            ranked.append((int(exact or bool(matches)), score, doc.pk, doc))
    ranked.sort(key=lambda row: (-row[0], -row[1], row[2]))
    docs = [row[3] for row in ranked[:max(1, min(int(top_k), 20))]]
    return {'documents': docs, 'message': '' if docs else EMPTY_KNOWLEDGE}


def rebuild_index(user=None):
    queryset = KnowledgeDoc.objects.filter(user=user) if user else KnowledgeDoc.objects.filter(user__isnull=True)
    for doc in queryset.order_by('pk'):
        doc.save()  # new content hash invalidates old embedding and records version
