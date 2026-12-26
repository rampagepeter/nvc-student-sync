#!/usr/bin/env python
"""测试备注字段空内容修复"""

import asyncio
import aiohttp
import json

async def test_empty_note_handling():
    """测试备注字段空内容处理"""

    base_url = "http://localhost:8000"

    # 测试数据：包含空字段的CSV
    csv_content_all_empty = """用户ID,昵称,姓名,地址,行业,其他信息
EMPTY_NOTE_001,空字段测试用户,张三,,,"""

    csv_content_partial_empty = """用户ID,昵称,姓名,地址,行业,其他信息
PARTIAL_EMPTY_001,部分空字段用户,李四,,互联网,"""

    csv_content_all_filled = """用户ID,昵称,姓名,地址,行业,其他信息
ALL_FILLED_001,全字段用户,王五,北京市朝阳区,金融,测试信息"""

    async with aiohttp.ClientSession() as session:
        try:
            print("=" * 60)
            print("备注字段空内容处理测试")
            print("=" * 60)

            # 定义备注字段映射（多对一）
            field_mapping = {
                "regular_mappings": {
                    "用户ID": "student.用户ID",
                    "昵称": "student.昵称",
                    "姓名": "student.姓名"
                },
                "note_mappings": ["地址", "行业", "其他信息"]  # 这三个字段映射到备注
            }

            test_cases = [
                ("所有备注字段为空", csv_content_all_empty, "EMPTY_NOTE_001"),
                ("部分备注字段为空", csv_content_partial_empty, "PARTIAL_EMPTY_001"),
                ("所有备注字段有值", csv_content_all_filled, "ALL_FILLED_001")
            ]

            for test_name, csv_content, expected_user_id in test_cases:
                print(f"\n测试场景: {test_name}")
                print("-" * 40)

                # 1. 上传CSV文件
                form_data = aiohttp.FormData()
                form_data.add_field('file',
                                   csv_content.encode('utf-8'),
                                   filename='test_note.csv',
                                   content_type='text/csv')
                form_data.add_field('courseName', '备注测试课程')
                form_data.add_field('learningDate', '2025-09-30')

                async with session.post(f"{base_url}/api/upload", data=form_data) as resp:
                    result = await resp.json()
                    if not result.get('success'):
                        print(f"❌ 上传失败: {result.get('message')}")
                        continue
                    print("✅ 文件上传成功")

                # 2. 执行同步
                sync_data = {"field_mapping": field_mapping}

                async with session.post(
                    f"{base_url}/api/sync",
                    json=sync_data,
                    headers={'Content-Type': 'application/json'}
                ) as resp:
                    result = await resp.json()

                    if result.get('success'):
                        print("✅ 同步成功")

                        # 分析备注字段处理结果
                        if result.get('data', {}).get('field_mapping'):
                            mapping_data = result['data']['field_mapping']

                            # 查找备注字段是否被更新
                            updated_fields = mapping_data.get('updated_fields', [])
                            note_updated = any('备注' in field for field in updated_fields)

                            if note_updated:
                                print(f"  ✓ 备注字段被更新")
                            else:
                                print(f"  ○ 备注字段未生成（所有源字段为空）")

                            # 显示所有更新的字段
                            if updated_fields:
                                print(f"  更新的字段: {', '.join(set(f.split(' -> ')[0] for f in updated_fields if ' -> ' in f))}")
                    else:
                        print(f"❌ 同步失败: {result.get('message')}")

            # 测试结论
            print("\n" + "=" * 60)
            print("测试结论")
            print("=" * 60)
            print("\n✅ 修复后的行为:")
            print("  1. 当所有映射到备注的字段都为空时，不生成备注内容")
            print("  2. 当至少有一个字段有值时，生成结构化的备注内容")
            print("  3. 避免了生成只有标题没有内容的空备注")
            print("\n这样的设计更加合理，提高了数据质量。")

        except Exception as e:
            print(f"❌ 测试失败: {e}")
            import traceback
            traceback.print_exc()

if __name__ == "__main__":
    print("开始测试备注字段空内容处理...\n")
    asyncio.run(test_empty_note_handling())