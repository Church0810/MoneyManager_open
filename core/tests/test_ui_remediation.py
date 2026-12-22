import re

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse


class UiRemediationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.user = users.create_user('ui-remediation', password='synthetic-ui-password')
        cls.other = users.create_user('ui-remediation-other')
        for user in (cls.user, cls.other):
            user.profile.security_question = '合成密保问题'
            user.profile.security_answer = 'synthetic-old-answer'
            user.profile.save(update_fields=['security_question', 'security_answer'])

    def setUp(self):
        self.client.force_login(self.user)

    def test_dashboard_renders_without_extra_template_library(self):
        response = self.client.get(reverse('dashboard'))
        self.assertTemplateUsed(response, 'dashboard_home.html')
        self.assertEqual(response.status_code, 200)

    def test_profile_never_prefills_old_security_answer(self):
        response = self.client.get(reverse('profile'))
        self.assertContains(response, '已设置密保')
        self.assertNotContains(response, self.user.profile.security_answer)
        self.assertContains(response, 'name="security_answer" autocomplete="off"')

    def test_security_update_rejects_missing_or_wrong_password(self):
        for password in (None, 'synthetic-wrong-password'):
            with self.subTest(password_supplied=password is not None):
                response = self.post_security_update(password)
                self.assertContains(response, '请验证当前登录密码后再更新密保。')
                self.assertNotContains(response, 'synthetic-new-answer')
                self.user.profile.refresh_from_db()
                self.assertEqual(self.user.profile.security_answer, 'synthetic-old-answer')

    def test_security_update_with_current_password_only_changes_own_profile(self):
        response = self.post_security_update('synthetic-ui-password')
        self.assertContains(response, '安全设置更新成功')
        self.assertNotContains(response, 'synthetic-new-answer')
        self.user.profile.refresh_from_db()
        self.other.profile.refresh_from_db()
        self.assertEqual(self.user.profile.security_answer, 'synthetic-new-answer')
        self.assertEqual(self.other.profile.security_answer, 'synthetic-old-answer')

    def post_security_update(self, password):
        data = {'action': 'update_security', 'security_question': '新的合成密保问题',
                'security_answer': 'synthetic-new-answer'}
        if password is not None:
            data['current_password'] = password
        return self.client.post(reverse('profile'), data, follow=True)

    def test_bills_and_ai_share_navigation_with_one_active_link(self):
        routes = ('analytics:imported_bills', 'bills:manual_entry', 'ai_assistant:page', 'bills:import_bill')
        for route in (*routes, 'ai_assistant:feedback_samples', 'analytics:overview'):
            with self.subTest(route=route):
                response = self.client.get(reverse(route))
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                primary = re.search(r'<nav[^>]+aria-label="主导航">(.*?)</nav>', html, re.S).group(1)
                self.assertEqual(primary.count('aria-current='), 1)
                for destination in routes[:3]:
                    self.assertIn(f'href="{reverse(destination)}"', primary)
                if route in routes:
                    actions = re.search(r'<nav[^>]+aria-label="账单操作">(.*?)</nav>', html, re.S).group(1)
                    self.assertEqual(actions.count('aria-current="page"'), 1)
                    self.assertIn(f'href="{reverse(route)}" aria-current="page"', actions)
                    for destination in routes:
                        self.assertIn(f'href="{reverse(destination)}"', actions)
