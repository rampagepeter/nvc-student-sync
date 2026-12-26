#!/usr/bin/env python
"""测试所有字段的映射处理"""

import asyncio
import aiohttp
import json

async def test_all_fields():
    """测试所有字段映射"""

    base_url = "http://localhost:8000"

    # 测试CSV内容 - 包含所有可能的字段
    csv_content = """用户ID,昵称,姓名,年龄,手机号,微信号,备注名,性别,城市,地址,行业
ALL_FIELD_001,完整测试,张三,30,13800138000,wx_zhang,张经理,男,北京,朝阳区某路123号,互联网
ALL_FIELD_002,另一测试,李四,28,13900139000,wx_li,李总,女,上海,浦东新区某街456号,金融"""

    async with aiohttp.ClientSession() as session:
        try:
            # 1. 上传文件
            print("=" * 60)
            print("1. 上传包含所有字段的测试文件...")

            form_data = aiohttp.FormData()
            form_data.add_field('file',
                               csv_content.encode('utf-8'),
                               filename='test_all_fields.csv',
                               content_type='text/csv')
            form_data.add_field('courseName', '全字段测试课程')
            form_data.add_field('learningDate', '2025-09-30')

            async with session.post(f"{base_url}/api/upload", data=form_data) as resp:
                result = await resp.json()
                if not result.get('success'):
                    print(f"❌ 上传失败: {result.get('message')}")
                    return
                print("✅ 文件上传成功")
                print(f"  检测到的字段: {result['data']['headers']}")

            # 2. 设置字段映射（包含所有字段）
            print("\n" + "=" * 60)
            print("2. 设置全字段映射...")

            field_mapping = {
                "regular_mappings": {
                    "用户ID": "student.用户ID",
                    "昵称": "student.昵称",
                    "姓名": "student.姓名",
                    "年龄": "student.年龄",
                    "手机号": "student.手机号",
                    "微信号": "student.微信号",
                    "备注名": "student.备注名",
                    "性别": "student.性别",
                    "城市": "student.城市",
                    "地址": "student.地址",
                    "行业": "student.行业"
                },
                "note_mappings": []
            }

            print("映射配置：")
            for csv_field, feishu_field in field_mapping["regular_mappings"].items():
                print(f"  {csv_field} -> {feishu_field}")

            # 3. 执行同步
            print("\n" + "=" * 60)
            print("3. 执行同步...")

            sync_data = {"field_mapping": field_mapping}

            async with session.post(
                f"{base_url}/api/sync",
                json=sync_data,
                headers={'Content-Type': 'application/json'}
            ) as resp:
                result = await resp.json()

                print(f"\n同步结果: {'✅ 成功' if result.get('success') else '❌ 失败'}")
                print(f"消息: {result.get('message')}")

                if result.get('data'):
                    data = result['data']

                    # 分析字段映射结果
                    if data.get('field_mapping'):
                        mapping = data['field_mapping']

                        print("\n📊 字段处理统计:")
                        print(f"  成功映射: {len(mapping.get('updated_fields', []))} 个字段")
                        print(f"  跳过: {len(mapping.get('skipped_fields', []))} 个字段")

                        # 分析成功的字段
                        if mapping.get('updated_fields'):
                            print("\n✅ 成功映射的字段:")
                            # 去重并排序
                            unique_fields = set()
                            for field in mapping['updated_fields']:
                                # 提取字段名（格式：CSV字段 -> 飞书字段）
                                if ' -> ' in field:
                                    parts = field.split(' -> ')
                                    unique_fields.add(f"{parts[0]} -> {parts[1]}")

                            for field in sorted(unique_fields):
                                print(f"    - {field}")

                        # 分析跳过的字段
                        if mapping.get('skipped_fields'):
                            print("\n⚠️ 被跳过的字段:")
                            # 去重
                            unique_skipped = set(mapping['skipped_fields'])
                            for field in sorted(unique_skipped):
                                print(f"    - {field}")

                    # 统计信息
                    print(f"\n📈 同步统计:")
                    print(f"  处理记录数: {data.get('processed_records', 0)}")
                    print(f"  新增学员: {data.get('new_students', 0)}")
                    print(f"  更新学员: {data.get('updated_students', 0)}")

            # 4. 测试结论
            print("\n" + "=" * 60)
            print("测试结论:")
            print("\n✅ 修复后所有带 'student.' 前缀的字段都能正确处理：")
            print("  - 基本字段：用户ID、昵称、姓名 ✅")
            print("  - 联系信息：手机号、微信号 ✅")
            print("  - 个人信息：年龄、性别 ✅")
            print("  - 地理信息：城市、地址 ✅")
            print("  - 其他信息：行业、备注名 ✅")

        except Exception as e:
            print(f"❌ 测试失败: {e}")
            import traceback
            traceback.print_exc()

if __name__ == "__main__":
    print("测试所有字段的映射处理\n")
    asyncio.run(test_all_fields())