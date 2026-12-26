#!/usr/bin/env python
"""测试字段映射逻辑"""

# 模拟字段映射逻辑
def test_field_mapping():
    # 模拟数据
    field_mapping = {
        '用户ID': 'student.用户ID',
        '昵称': 'student.昵称',
        '真实姓名': 'student.姓名',
        '备注名': 'student.备注名',
        '手机号码': 'student.手机号',
        '微信': 'student.微信号',
        '年龄': 'student.年龄'
    }

    # 模拟飞书表格字段
    feishu_field_names = ['用户ID', '昵称', '姓名', '备注名', '手机号', '微信号', '年龄', '性别', '城市']

    # 测试CSV字段
    csv_fields = ['用户ID', '昵称', '真实姓名', '备注名', '手机号码', '微信', '年龄']

    print("=" * 60)
    print("测试字段映射逻辑")
    print("=" * 60)

    for csv_field in csv_fields:
        print(f"\n处理字段: {csv_field}")

        # 当前的错误逻辑
        feishu_field = field_mapping.get(csv_field)
        print(f"  1. 从映射获取: {feishu_field}")

        # 这里是问题：如果 feishu_field 已经有值（如 "student.姓名"）
        # 下面的条件就不会执行
        if not feishu_field and '.' in field_mapping.get(csv_field, ''):
            print(f"  2. 进入前缀处理分支（不会执行）")
            table_field = field_mapping.get(csv_field, '')
            if table_field.startswith('student.'):
                feishu_field = table_field[8:]
                print(f"  3. 移除前缀后: {feishu_field}")
        else:
            print(f"  2. 未进入前缀处理分支（因为 feishu_field = '{feishu_field}' 不为空）")

        # 检查是否在飞书字段列表中
        if feishu_field and feishu_field in feishu_field_names:
            print(f"  ✅ 字段 '{feishu_field}' 在飞书表格中存在")
        else:
            print(f"  ❌ 字段 '{feishu_field}' 不在飞书表格中（会被跳过！）")
            print(f"     飞书表格中有: {[f for f in feishu_field_names if csv_field.replace('真实', '') in f or f in csv_field]}")

    print("\n" + "=" * 60)
    print("正确的逻辑应该是:")
    print("=" * 60)

    for csv_field in csv_fields:
        print(f"\n处理字段: {csv_field}")

        # 正确的逻辑
        feishu_field = field_mapping.get(csv_field)
        print(f"  1. 从映射获取: {feishu_field}")

        # 应该检查 feishu_field 本身是否包含前缀
        if feishu_field and '.' in feishu_field:
            print(f"  2. 检测到前缀，需要处理")
            if feishu_field.startswith('student.'):
                feishu_field = feishu_field[8:]  # 移除 'student.' 前缀
                print(f"  3. 移除前缀后: {feishu_field}")

        # 检查是否在飞书字段列表中
        if feishu_field and feishu_field in feishu_field_names:
            print(f"  ✅ 字段 '{feishu_field}' 在飞书表格中存在，会被更新")
        else:
            print(f"  ❌ 字段 '{feishu_field}' 不在飞书表格中")

if __name__ == "__main__":
    test_field_mapping()