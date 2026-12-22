from django.db import models
from django.conf import settings
from django.utils import timezone
import hashlib
import json
from bills.encrypted_fields import EncryptedBillText


class ExpenseCategory(models.Model):
    """
    支出分类模型
    """
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='expense_categories',
        verbose_name='用户'
    )
    name = models.CharField('分类名称', max_length=50)
    code = models.CharField('分类代码', max_length=50)
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)
    
    class Meta:
        verbose_name = '支出分类'
        verbose_name_plural = '支出分类'
        unique_together = [['user', 'code']]
    
    def __str__(self):
        return f"{self.name} ({self.code})"
    
    DEFAULT_CATEGORIES = [
        {'name': '购物消费', 'code': 'shopping'},
        {'name': '餐饮美食', 'code': 'food'},
        {'name': '交通出行', 'code': 'transport'},
        {'name': '生活缴费', 'code': 'utilities'},
        {'name': '酒店旅游', 'code': 'hotel_travel'},
        {'name': '娱乐休闲', 'code': 'entertainment'},
        {'name': '医疗健康', 'code': 'medical'},
        {'name': '教育缴费', 'code': 'education'},
        {'name': '金融保险', 'code': 'finance_insurance'},
        {'name': '转账还款', 'code': 'transfer_repayment'},
        {'name': '二维码收款', 'code': 'scan_payment'},
        {'name': '其他', 'code': 'other'},
    ]

    @classmethod
    def initialize_default_categories(cls, user):
        """幂等补齐用户默认分类。"""
        
        for category_data in cls.DEFAULT_CATEGORIES:
            cls.objects.get_or_create(
                user=user,
                code=category_data['code'],
                defaults={'name': category_data['name']}
            )


class IncomeCategory(models.Model):
    """
    收入分类模型
    """
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='income_categories',
        verbose_name='用户'
    )
    name = models.CharField('分类名称', max_length=50)
    code = models.CharField('分类代码', max_length=50)
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)
    
    class Meta:
        verbose_name = '收入分类'
        verbose_name_plural = '收入分类'
        unique_together = [['user', 'code']]
    
    def __str__(self):
        return f"{self.name} ({self.code})"
    
    DEFAULT_CATEGORIES = [
        {'name': '转账收款', 'code': 'transfer'},
        {'name': '工资', 'code': 'salary'},
        {'name': '奖金', 'code': 'bonus'},
        {'name': '投资收益', 'code': 'investment_income'},
        {'name': '红包收入', 'code': 'red_packet'},
        {'name': '退款', 'code': 'refund'},
        {'name': '其他收入', 'code': 'other_income'},
    ]

    @classmethod
    def initialize_default_categories(cls, user):
        """幂等补齐用户默认分类。"""
        
        for category_data in cls.DEFAULT_CATEGORIES:
            cls.objects.get_or_create(
                user=user,
                code=category_data['code'],
                defaults={'name': category_data['name']}
            )


class NeutralCategory(models.Model):
    """
    中性分类模型（资产转化、还款等）
    """
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='neutral_categories',
        verbose_name='用户'
    )
    name = models.CharField('分类名称', max_length=50)
    code = models.CharField('分类代码', max_length=50)
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)
    
    class Meta:
        verbose_name = '中性分类'
        verbose_name_plural = '中性分类'
        unique_together = [['user', 'code']]
    
    def __str__(self):
        return f"{self.name} ({self.code})"
    
    DEFAULT_CATEGORIES = [
        {'name': '内部转账', 'code': 'internal_transfer'},
        {'name': '信用卡还款', 'code': 'credit_card_repayment'},
        {'name': '贷款还款', 'code': 'loan_repayment'},
        {'name': '理财买入/赎回', 'code': 'investment_allocation'},
        {'name': '代付垫资', 'code': 'reimbursement_advance'},
        {'name': '其他中性', 'code': 'other_neutral'},
    ]

    @classmethod
    def initialize_default_categories(cls, user):
        """幂等补齐用户默认中性分类。"""
        
        for category_data in cls.DEFAULT_CATEGORIES:
            cls.objects.get_or_create(
                user=user,
                code=category_data['code'],
                defaults={'name': category_data['name']}
            )


class BillRecord(models.Model):
    """账单记录模型"""

    # 记录类型
    RECORD_TYPE_CHOICES = [
        ('import', '导入'),
        ('manual', '手动添加'),
        ('ai', 'AI记账'),
    ]

    # 来源平台
    SOURCE_PLATFORM_CHOICES = [
        ('wechat', '微信'),
        ('alipay', '支付宝'),
        ('manual', '手动记录'),
    ]

    # 收支类型
    BILL_TYPE_CHOICES = [
        ('income', '收入'),
        ('expense', '支出'),
        ('neutral', '中性交易'),
    ]

    # 支付方式
    PAYMENT_METHOD_CHOICES = [
        ('cash', '现金'),
        ('wechat', '微信支付'),
        ('alipay', '支付宝'),
        ('bank_card', '银行卡'),
        ('credit_card', '信用卡'),
        ('huabei', '花呗'),
        ('transfer', '转账'),
        ('other', '其他'),
    ]

    # 分类
    CATEGORY_CHOICES = [
        # 支出分类
        ('shopping', '购物消费'),
        ('food', '餐饮美食'),
        ('transport', '交通出行'),
        ('utilities', '生活缴费'),
        ('hotel_travel', '酒店旅游'),
        ('entertainment', '娱乐休闲'),
        ('medical', '医疗健康'),
        ('education', '教育缴费'),
        ('finance_insurance', '金融保险'),
        ('transfer_repayment', '转账还款'),
        ('scan_payment', '二维码收款'),
        ('other', '其他'),
        
        # 收入分类
        ('transfer', '转账收款'),
        ('salary', '工资'),
        ('bonus', '奖金'),
        ('investment_income', '投资收益'),
        ('red_packet', '红包收入'),
        ('refund', '退款'),
        ('other_income', '其他收入'),

        # 中性分类
        ('internal_transfer', '内部转账'),
        ('credit_card_repayment', '信用卡还款'),
        ('loan_repayment', '贷款还款'),
        ('investment_allocation', '理财买入/赎回'),
        ('reimbursement_advance', '代付垫资'),
        ('other_neutral', '其他中性'),
    ]

    # 用户关联
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='bills',
        verbose_name='用户'
    )

    # 基本标识
    record_type = models.CharField('记录类型', max_length=10, choices=RECORD_TYPE_CHOICES)
    source_platform = models.CharField('来源平台', max_length=20, choices=SOURCE_PLATFORM_CHOICES)
    import_batch = models.CharField('导入批次', max_length=32, blank=True, default='', db_index=True)

    # 交易信息
    trade_time = models.DateTimeField('交易时间')
    bill_type = models.CharField('收支类型', max_length=10, choices=BILL_TYPE_CHOICES)
    amount = models.DecimalField('金额', max_digits=12, decimal_places=2)

    # 分类信息
    category = models.CharField('分类', max_length=50, choices=CATEGORY_CHOICES)
    ai_category_confirmed = models.BooleanField('AI分类已确认', default=False)
    ai_confidence = models.DecimalField('AI置信度', max_digits=3, decimal_places=2,
                                        null=True, blank=True)
    need_review = models.BooleanField('待复核', default=False)
    sub_category = models.CharField('子分类', max_length=50, blank=True)
    tags = models.JSONField('标签', default=list, blank=True)

    # 交易方信息
    counterparty = EncryptedBillText('交易对方', max_length=200, blank=True)
    product_desc = models.TextField('商品说明', blank=True)

    # 支付信息
    payment_method = models.CharField('支付方式', max_length=20, choices=PAYMENT_METHOD_CHOICES, blank=True)

    # 交易状态
    status = models.CharField('交易状态', max_length=50, blank=True, default='交易成功')

    # 微信特有字段
    wechat_transaction_id = models.CharField('微信交易单号', max_length=100, blank=True)
    wechat_merchant_id = models.CharField('商户单号', max_length=100, blank=True)

    # 支付宝特有字段
    alipay_transaction_id = models.CharField('支付宝交易号', max_length=100, blank=True)
    alipay_merchant_id = models.CharField('商家订单号', max_length=100, blank=True)

    # 备注信息
    description = EncryptedBillText('备注', blank=True)
    location = models.CharField('地点', max_length=200, blank=True)

    # 哈希值用于去重
    data_hash = models.CharField('数据哈希', max_length=64, blank=True, db_index=True)

    # 系统字段
    version = models.PositiveIntegerField('编辑版本', default=0)
    is_deleted = models.BooleanField('已删除', default=False)
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    class Meta:
        verbose_name = '账单记录'
        verbose_name_plural = '账单记录'
        ordering = ['-trade_time']
        indexes = [
            models.Index(fields=['user', 'trade_time']),
            models.Index(fields=['user', 'bill_type']),
            models.Index(fields=['user', 'category']),
            models.Index(fields=['trade_time']),
        ]
        unique_together = [['user', 'data_hash']]

    def __str__(self):
        return f"{self.user.username} - {self.trade_time.strftime('%Y-%m-%d %H:%M')} - ¥{self.amount}"

    def manual_data_hash(self, override_token=None):
        trade_time = self._meta.get_field('trade_time').to_python(self.trade_time)
        amount = self._meta.get_field('amount').to_python(self.amount)
        identity = [
            'manual', self.user_id, str(trade_time), format(amount, '.2f'),
            self.counterparty, self.category, self.bill_type, self.product_desc,
            self.description,
        ]
        if override_token is not None:
            identity.append(override_token)
        return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()

    def save(self, *args, **kwargs):
        if self.record_type == 'manual' and not self.category and self.product_desc:
            self.category = self.auto_categorize()

        if not self.data_hash:
            if self.record_type == 'manual':
                self.data_hash = self.manual_data_hash()
            else:
                hash_str = f"{self.user.id}-{self.trade_time}-{self.amount}-{self.counterparty}"
                self.data_hash = hashlib.sha256(hash_str.encode()).hexdigest()

        if self.record_type != 'manual' and not self.category and self.product_desc:
            self.category = self.auto_categorize()

        super().save(*args, **kwargs)

    KEYWORD_GROUPS = {
        # 餐饮美食 - 包含餐饮、美食、外卖等
        'food': [
            '餐饮', '餐厅', '饭店', '美食', '外卖', '小吃', '快餐', '奶茶', '咖啡', '蛋糕', '甜品',
            '麦当劳', '肯德基', '美团外卖', '饿了么', '星巴克', '瑞幸', '奈雪', '喜茶', '一点点',
            '茶颜悦色', '蜜雪冰城', 'CoCo', '书亦', '沪上阿姨', '鲜果时间', '甘茶度', '茶百道',
            '汉霸', '老乡鸡', '沙县小吃', '兰州拉面', '黄焖鸡', '麻辣烫', '烧烤', '火锅', '寿司',
            '披萨', '汉堡', '三明治', '自助餐', '日料', '韩料', '西餐', '中餐', '粤菜', '川菜',
            '湘菜', '东北菜', '家常菜', '私房菜', '钵钵鸡', '串串', '冒菜', '凉皮', '肉夹馍'
        ],

        # 购物 - 包含电商、超市、商场等
        'shopping': [
            '购物', '超市', '商场', '百货', '电商', '平台',
            # 主流电商平台
            '拼多多', '淘宝', '天猫', '京东', '唯品会', '得物', '小红书', '抖音', '快手',
            '苏宁', '国美', '当当', '蘑菇街', '网易严选', '考拉', '亚马逊', '有赞', '微店',
            # 线下商超
            '沃尔玛', '永辉', '大润发', '家乐福', '华润万家', '卜蜂莲花', '麦德龙', '山姆',
            '盒马', '美团买菜', '叮咚买菜', '朴朴', '美团优选', '多多买菜', '橙心优选',
            # 便利店
            '全家', '711', '罗森', '喜士多', '便利蜂', '快客', '好德', '可的',
            # 购物行为
            '下单', '订单', '支付', '付款', '退货', '换货', '快递', '发货', '收货',
            '秒杀', '满减', '优惠券', '促销', '打折', '特卖', '闪购', '清仓',
            # 购物相关
            '宝贝', '商品', '购物车', '店铺', '旗舰店', '专卖店', '自营'
        ],

        # 交通出行 - 包含出行、交通、车辆等
        'transport': [
            '交通', '出行', '打车', '滴滴', '高德', '曹操', '首汽', 'T3',
            '地铁', '公交', '火车', '高铁', '飞机', '机票', '动车',
            '共享单车', '哈啰', '美团单车', '青桔', 'ofo',
            '加油', '油费', '停车', '高速', '过路费', '租车', '代驾',
            ' taxi ', 'uber', 'lyft', 'grab'
        ],

        # 娱乐旅游 - 包含娱乐、旅游、酒店等
        'entertainment': [
            '娱乐', '电影', '游戏', 'KTV', '游乐', '旅游', '酒店', '民宿', '景点', '门票',
            '万达', '横店', 'CGV', '百老汇', '太平洋', '博纳', 'UME', '金逸',
            '爱奇艺', '腾讯视频', '优酷', '芒果TV', 'B站', '哔哩', 'Netflix', 'YouTube',
            '携程', '去哪儿', '飞猪', '马蜂窝', '途牛', '同程',
            '美团酒店', '美团门票', '大众点评', '口碑'
        ],

        # 生活日用 - 包含生活、服务、日用品等
        'utilities': [
            '生活', '服务', '缴费', '充值', '维修', '保养', '理发', '洗衣', '清洁',
            '物业', '水电', '燃气', '通讯', '宽带', '手机充值', '话费', '流量',
            '快递', '顺丰', '中通', '圆通', '申通', '韵达', '百世', '邮政', '京东物流',
            '搬家', '装修', '家政', '保洁', '保姆', '月嫂', '育儿嫂',
            '物业费', '房租', '租金', '中介费',
            '话费', '流量费', '宽带费', '水电费', '燃气费'
        ],

        # 投资理财 - 包含理财、投资、金融等
        'investment_income': [
            '理财', '投资', '基金', '股票', '债券', '期货', '期权', '外汇', '黄金', '白银',
            '余额宝', '理财通', '零钱通', '余利宝', '朝朝宝', '超级现金宝',
            '分红', '收益', '股息', '利息', '盈利', '持仓收益', '理财收益', '投资收益'
        ],

        # 转账收款 - 包含转账、收款等
        'transfer': [
            '转账', '收款', '付款', '礼金', '汇款', '借款', '还钱', '借钱',
            '微信转账', '支付宝转账', '银行转账', '跨行转账',
            '汇款', '电汇', '转账汇款', '对公转账', '对私转账',
            '收款', '收钱', '付钱', '给钱'
        ],

        # 红包收入 - 包含各种红包
        'red_packet': [
            '红包', '微信红包', '支付宝红包', 'QQ红包', '拜年红包', '生日红包', '结婚红包',
            '压岁钱', '份子钱', '人情往来', '红包收入', '抢红包', '发红包'
        ],

        # 退款 - 包含各种退款
        'refund': [
            '退款', '退货退款', '退款成功', '退款到账', '售后退款', '退款申请',
            '原路退回', '退款处理', '退款完成', '退款金额', '退款原因'
        ],

        # 工资 - 单独拆分工资类型
        'salary': [
            '工资', '薪资', '月薪', '年薪', '底薪', '基本工资', '工资收入', '月薪收入', '薪资收入'
        ],

        # 奖金 - 单独拆分奖金类型
        'bonus': [
            '奖金', '年终奖', '季度奖', '绩效奖', '提成',
            '全勤奖', '高温补贴', '交通补贴', '住房补贴',
            '餐补', '通讯补贴', '奖金收入', '绩效收入'
        ],

        # 其他收入 - 明确支持系统定义的其他收入类型
        'other_income': [
            '其他收入', '兼职', '副业', '外快', '小费', '礼金', '捐赠', '赞助',
            '稿费', '版权', '专利', '租金', '中介费', '佣金', '服务费',
            '奖励', '补贴', '津贴', '抚恤金', '救济金'
        ],

        # 扫码收款 - 包含扫码收款相关
        'scan_payment': [
            '扫码', '扫码收款', '收款码', '付款码', '扫码支付', '扫描收款',
            '二维码收款', '收款二维码', '扫码收钱', '扫码付钱',
            '收款码收款', '付款码付款', '扫码交易', '扫码消费'
        ],

        # 平台补贴 - 包含各种平台补贴
        'platform_subsidy': [
            '补贴', '平台补贴', '优惠券补贴', '满减补贴', '活动补贴', '推广补贴',
            '返利', '返现', '现金返还', '消费返利', '推广返利',
            '补贴金', '补贴款', '奖励金', '活动奖励'
        ],

        # 内部转账
        'internal_transfer': [
            '内部转账', '充值', '提现', '零钱充值', '零钱提现', '资金划转',
            '转账到零钱', '转账到银行卡', '转账到零钱通', '转账到余额宝'
        ],

        # 信用卡还款
        'credit_card_repayment': [
            '信用卡还款', '账单分期', '还信用卡', '还款'
        ],

        # 理财买入/赎回
        'investment_allocation': [
            '理财', '基金买入', '股票买入', '赎回', '证券', '买入', '卖出',
            '定投', '申购', '认购'
        ]
    }

    def auto_categorize(self):
        """自动分类逻辑 - 使用相似词匹配，支持所有系统定义的收入类型"""
        desc = self.product_desc.lower()
        counterparty = self.counterparty.lower() if self.counterparty else ""
        full_desc = desc + ' ' + counterparty
        
        # 定义核心关键词和相似词，确保支持所有系统定义的收入类型
        keyword_groups = self.KEYWORD_GROUPS

        # 按优先级检查分类（从最具体到最一般）
        if hasattr(self, 'bill_type') and self.bill_type == 'income':
            # 收入类型优先级：只识别收入相关的分类
            priority_order = [
                'refund', 'salary', 'bonus', 'investment_income', 'red_packet', 
                'platform_subsidy', 'scan_payment', 'transfer',
                'internal_transfer', 'investment_allocation',
                'other_income'
            ]
        elif hasattr(self, 'bill_type') and self.bill_type == 'neutral':
            # 中性类型优先级
            priority_order = [
                'internal_transfer', 'credit_card_repayment', 'loan_repayment',
                'investment_allocation', 'reimbursement_advance', 'other_neutral'
            ]
        else:
            # 默认（支出）类型优先级
            priority_order = [
                'internal_transfer', 'credit_card_repayment', 'investment_allocation',
                'food', 'shopping', 'transport', 'entertainment', 'utilities', 
                'medical', 'education', 'finance_insurance', 'transfer_repayment',
                'scan_payment', 'other'
            ]
        
        for category in priority_order:
            keywords = keyword_groups.get(category, [])
            if any(keyword.lower() in full_desc for keyword in keywords):
                return category
        
        # 根据账单类型返回不同的兜底分类
        if hasattr(self, 'bill_type') and self.bill_type == 'income':
            # 收入类型默认返回 other_income
            return 'other_income'
        elif hasattr(self, 'bill_type') and self.bill_type == 'expense':
            # 支出类型默认返回 other
            return 'other'
        elif hasattr(self, 'bill_type') and self.bill_type == 'neutral':
            # 中性类型默认返回 other_neutral
            return 'other_neutral'
        else:
            # 未知类型默认返回 other
            return 'other'

    def get_category_display_name(self):
        """获取分类显示名称"""
        for code, name in self.CATEGORY_CHOICES:
            if code == self.category:
                return name
        return '其他'

    def get_bill_type_display_name(self):
        """获取收支类型显示名称"""
        for code, name in self.BILL_TYPE_CHOICES:
            if code == self.bill_type:
                return name
        return '支出'

    def to_dict(self):
        """转换为字典格式"""
        return {
            'id': self.id,
            'trade_time': self.trade_time.strftime('%Y-%m-%d %H:%M:%S'),
            'amount': float(self.amount),
            'bill_type': self.bill_type,
            'bill_type_display': self.get_bill_type_display_name(),
            'category': self.category,
            'category_display': self.get_category_display_name(),
            'counterparty': self.counterparty,
            'product_desc': self.product_desc,
            'payment_method': self.get_payment_method_display() if self.payment_method else '',
            'description': self.description,
            'location': self.location,
            'source_platform': self.source_platform,
            'record_type': self.record_type,
        }


class PrivacyDeletionAudit(models.Model):
    """Minimal receipt independent of the continued existence of the account."""

    confirmation_id = models.UUIDField(unique=True, editable=False)
    actor_id = models.PositiveIntegerField(editable=False)
    deleted_counts = models.JSONField(editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = '本人数据删除审计'
