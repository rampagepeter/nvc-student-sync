#!/usr/bin/env python
"""测试字段映射修复是否生效"""

import asyncio
import aiohttp
import json

async def test_field_mapping_fix():
    """测试字段映射修复"""

    base_url = "http://localhost:8000"

    # 测试CSV内容 - 包含所有需要映射的字段
    csv_content = """用户ID,昵称,姓名,年龄,手机号,微信号,备注名
TEST_FIX_001,测试昵称,测试姓名,30,13800138000,wx_test,测试备注名
TEST_FIX_002,另一个昵称,另一个姓名,25,13900139000,wx_test2,另一个备注名"""

    async with aiohttp.ClientSession() as session:
        try:
            # 1. 上传文件
            print("=" * 50)
            print("1. 上传测试文件...")

            form_data = aiohttp.FormData()
            form_data.add_field('file',
                               csv_content.encode('utf-8'),
                               filename='test_fix.csv',
                               content_type='text/csv')
            form_data.add_field('courseName', '字段映射修复测试')
            form_data.add_field('learningDate', '2025-09-30')

            async with session.post(f"{base_url}/api/upload", data=form_data) as resp:
                result = await resp.json()
                if not result.get('success'):
                    print(f"❌ 上传失败: {result.get('message')}")
                    return
                print("✅ 文件上传成功")

            # 2. 设置字段映射
            print("\n" + "=" * 50)
            print("2. 设置字段映射（带前缀）...")

            field_mapping = {
                "regular_mappings": {
                    "用户ID": "student.用户ID",
                    "昵称": "student.昵称",
                    "姓名": "student.姓名",
                    "年龄": "student.年龄",
                    "手机号": "student.手机号",
                    "微信号": "student.微信号",
                    "备注名": "student.备注名"
                },
                "note_mappings": []
            }

            # 3. 执行同步
            print("\n" + "=" * 50)
            print("3. 执行同步...")

            sync_data = {"field_mapping": field_mapping}

            async with session.post(
                f"{base_url}/api/sync",
                json=sync_data,
                headers={'Content-Type': 'application/json'}
            ) as resp:
                result = await resp.json()

                print(f"同步结果: {result.get('success')}")
                print(f"消息: {result.get('message')}")

                if result.get('data'):
                    data = result['data']

                    # 检查字段映射结果
                    if data.get('field_mapping'):
                        mapping = data['field_mapping']

                        print("\n📊 字段映射结果:")
                        print(f"  更新的字段数: {len(mapping.get('updated_fields', []))}")
                        print(f"  跳过的字段数: {len(mapping.get('skipped_fields', []))}")

                        if mapping.get('updated_fields'):
                            print("\n✅ 成功映射的字段:")
                            for field in mapping['updated_fields']:
                                print(f"    - {field}")

                        if mapping.get('skipped_fields'):
                            print("\n❌ 被跳过的字段:")
                            for field in mapping['skipped_fields']:
                                print(f"    - {field}")

                        # 判断修复是否成功
                        updated_count = len(mapping.get('updated_fields', []))
                        if updated_count > 0:
                            print("\n🎉 修复成功！字段映射正常工作")
                        else:
                            print("\n⚠️ 修复可能未生效，没有字段被更新")

                    # 显示统计
                    print(f"\n统计信息:")
                    print(f"  新学员: {data.get('new_students', 0)}")
                    print(f"  更新学员: {data.get('updated_students', 0)}")

                    # 检查冲突
                    if data.get('has_conflicts'):
                        print(f"\n检测到冲突: {data.get('conflicts_count', 0)}个")
                        if data.get('field_mapping', {}).get('conflicts'):
                            for conflict in data['field_mapping']['conflicts']:
                                print(f"  - {conflict['field_name']}: {conflict['existing_value']} -> {conflict['new_value']}")

            print("\n" + "=" * 50)
            print("测试完成!")

        except Exception as e:
            print(f"❌ 测试失败: {e}")
            import traceback
            traceback.print_exc()

if __name__ == "__main__":
    print("测试字段映射修复...\n")
    asyncio.run(test_field_mapping_fix())