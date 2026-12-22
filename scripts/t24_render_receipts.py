"""Render the fixed synthetic-only T-24 receipts. Does not contact a model or DB."""
import hashlib
import json
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / 'fixtures' / 'receipts_t24'
# Expected labels are test annotations, never sent to the model.
CASES = [
    ('合成午餐店', '午餐餐饮', '38.50', 'expense', 'food'),
    ('合成奶茶店', '奶茶饮品', '15.00', 'expense', 'food'),
    ('合成超市', '日用商品购物', '156.50', 'expense', 'shopping'),
    ('合成出租车公司', '出租车交通费', '26.00', 'expense', 'transport'),
    ('合成地铁公司', '地铁交通费', '6.00', 'expense', 'transport'),
    ('合成电力公司', '生活电费缴纳', '50.00', 'expense', 'utilities'),
    ('合成通信公司', '生活电话费缴纳', '79.90', 'expense', 'utilities'),
    ('合成影院', '电影票娱乐', '45.00', 'expense', 'entertainment'),
    ('合成诊所', '医疗诊疗费用', '108.20', 'expense', 'medical'),
    ('合成教育中心', '教育课程缴费', '320.00', 'expense', 'education'),
    ('合成旅店', '酒店住宿旅游', '288.00', 'expense', 'hotel_travel'),
    ('合成水果店', '水果餐饮食品', '23.80', 'expense', 'food'),
    ('合成服装店', '衣服购物消费', '199.00', 'expense', 'shopping'),
    ('合成咖啡店', '咖啡餐饮', '18.00', 'expense', 'food'),
    ('合成雇主甲', '工资收入', '5000.00', 'income', 'salary'),
    ('合成雇主乙', '奖金收入', '800.00', 'income', 'bonus'),
    ('合成退货商店', '退货退款收入', '52.00', 'income', 'refund'),
    ('合成红包发送方', '红包收入', '88.00', 'income', 'red_packet'),
    ('合成信用卡银行', '信用卡还款（中性，不计支出）', '1500.00', 'neutral', 'credit_card_repayment'),
    ('合成本人账户', '本人账户内部转账（中性）', '600.00', 'neutral', 'internal_transfer'),
]


def main():
    TARGET.mkdir(parents=True, exist_ok=True)
    font_path = Path('C:/Windows/Fonts/msyh.ttc')
    if not font_path.exists():
        raise SystemExit('缺少本地中文字体，停止生成。')
    font = ImageFont.truetype(str(font_path), 30)
    title = ImageFont.truetype(str(font_path), 38)
    rows = []
    for number, (merchant, purpose, amount, kind, category) in enumerate(CASES, 1):
        day = '2026-%02d-%02d' % (1 + (number - 1) % 10, 1 + number)
        ext = '.png' if number % 2 else '.jpg'
        path = TARGET / ('receipt_%02d%s' % (number, ext))
        if path.exists():
            raise SystemExit('固定票据已存在，禁止覆盖：' + path.name)
        with Image.new('RGB', (1080, 850), '#fffdf5') as image:
            draw = ImageDraw.Draw(image)
            draw.rectangle((25, 25, 1055, 825), outline='#454545', width=3)
            draw.text((60, 55), '合成票据 / 仅用于测试', font=title, fill='#a52323')
            lines = [f'商户：{merchant}', f'交易日期：{day}', f'交易事项：{purpose}',
                     '交易方向：' + {'expense': '支出', 'income': '收入', 'neutral': '中性交易'}[kind],
                     f'最终实付 / 实收金额：人民币 {amount} 元',
                     '交易状态：成功', '此图为程序渲染，不是真实消费凭证。']
            for y, text in zip(range(165, 760, 80), lines):
                draw.text((60, y), text, font=font, fill='#151515')
            image.save(path, quality=94)
        rows.append(dict(id=number, image=path.name,
                         sha256=hashlib.sha256(path.read_bytes()).hexdigest(), synthetic=True,
                         expected=dict(amount=amount, merchant=merchant, date=day,
                                       bill_type=kind, category_code=category)))
    (TARGET / 'manifest.json').write_text(json.dumps(dict(synthetic_only=True,
        limitation='仅证明本地合成票据固定集，不代表真实票据准确率。', cases=rows),
        ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print('已生成 20 张明确标注合成的固定票据及 SHA256 清单。')


if __name__ == '__main__':
    main()
