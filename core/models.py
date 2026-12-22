# core/models.py
from django.db import models
from django.contrib.auth.models import User


class UserProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    nickname = models.CharField(max_length=50, blank=True, default='', verbose_name='昵称')
    security_question = models.CharField(max_length=200, blank=True, default='')
    security_answer = models.CharField(max_length=200, blank=True, default='')
    avatar = models.ImageField(upload_to='avatars/', null=True, blank=True)

    def __str__(self):
        return f"{self.user.username} 的配置文件"


# 更安全的信号处理
from django.db.models.signals import post_save
from django.dispatch import receiver

@receiver(post_save, sender=User)
def handle_user_profile(sender, instance, **kwargs):
    """处理用户配置文件 - 只在需要时创建"""
    if not hasattr(instance, 'profile'):
        UserProfile.objects.get_or_create(user=instance)