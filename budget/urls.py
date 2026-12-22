from django.urls import path
from .views import (
    budget_create,
    budget_list,
    budget_detail,
    budget_edit,
    budget_adjust,
    budget_tracking,
    budget_comparison,
    budget_copy,
    budget_delete,
    add_savings_goal,
    savings_goal_detail,
    savings_goal_edit,
    savings_goal_delete
)

app_name = 'budget'

urlpatterns = [
    path('create/', budget_create, name='budget_create'),
    path('list/', budget_list, name='budget_list'),
    path('detail/<int:budget_id>/', budget_detail, name='budget_detail'),
    path('edit/<int:budget_id>/', budget_edit, name='budget_edit'),
    path('adjust/<int:budget_id>/', budget_adjust, name='budget_adjust'),
    path('tracking/', budget_tracking, name='budget_tracking'),
    path('add-savings-goal/', add_savings_goal, name='add_savings_goal'),
    path('comparison/', budget_comparison, name='budget_comparison'),
    path('copy/<int:budget_id>/', budget_copy, name='budget_copy'),
    path('delete/<int:budget_id>/', budget_delete, name='budget_delete'),
    # 储蓄目标相关路由
    path('savings-goal/detail/<int:goal_id>/', savings_goal_detail, name='savings_goal_detail'),
    path('savings-goal/edit/<int:goal_id>/', savings_goal_edit, name='savings_goal_edit'),
    path('savings-goal/delete/<int:goal_id>/', savings_goal_delete, name='savings_goal_delete'),
]