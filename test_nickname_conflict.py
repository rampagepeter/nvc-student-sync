#!/usr/bin/env python
"""
测试昵称和姓名字段的冲突检测功能
"""

import asyncio
import aiohttp
import json
import sys

async def test_nickname_conflict():
    """测试昵称冲突检测"""

    base_url = "http://localhost:8000"

    # 测试CSV内容 - 包含与总表不同的昵称和姓名
    csv_content = """用户ID,昵称,姓名,手机号
TEST001,测试昵称新,测试姓名新,13800138000
TEST002,另一个昵称新,另一个姓名新,13900139000"""

    async with aiohttp.ClientSession() as session:
        try:
            # 1. 首先上传文件
            print("=" * 50)
            print("1. 上传测试文件...")

            # 创建表单数据
            form_data = aiohttp.FormData()
            form_data.add_field('file',
                               csv_content.encode('utf-8'),
                               filename='test_conflict.csv',
                               content_type='text/csv')
            form_data.add_field('courseName', '冲突测试课程')
            form_data.add_field('learningDate', '2025-09-29')

            async with session.post(f"{base_url}/api/upload", data=form_data) as resp:
                result = await resp.json()
                print(f"上传结果: {json.dumps(result, ensure_ascii=False, indent=2)}")

                if not result.get('success'):
                    print(f"❌ 上传失败: {result.get('message')}")
                    return

            # 2. 获取映射建议
            print("\n" + "=" * 50)
            print("2. 获取字段映射建议...")

            async with session.post(f"{base_url}/api/mapping/get-suggestion") as resp:
                result = await resp.json()
                print(f"映射建议: {json.dumps(result, ensure_ascii=False, indent=2)}")

            # 3. 执行同步（使用映射）
            print("\n" + "=" * 50)
            print("3. 执行同步...")

            # 设置字段映射
            field_mapping = {
                "regular_mappings": {
                    "用户ID": "student.用户ID",
                    "昵称": "student.昵称",
                    "姓名": "student.姓名",
                    "手机号": "student.手机号"
                },
                "note_mappings": []
            }

            sync_data = {
                "field_mapping": field_mapping
            }

            async with session.post(
                f"{base_url}/api/sync",
                json=sync_data,
                headers={'Content-Type': 'application/json'}
            ) as resp:
                result = await resp.json()
                print(f"同步结果摘要:")
                print(f"  - 成功: {result.get('success')}")
                print(f"  - 消息: {result.get('message')}")

                if result.get('data'):
                    data = result['data']

                    # 检查冲突
                    if data.get('has_conflicts'):
                        print(f"\n✅ 检测到冲突!")
                        print(f"  - 冲突数量: {data.get('conflicts_count', 0)}")

                        # 显示冲突详情
                        if data.get('field_mapping', {}).get('conflicts'):
                            print("\n冲突详情:")
                            for conflict in data['field_mapping']['conflicts']:
                                print(f"\n  用户: {conflict['nickname']} (ID: {conflict['user_id']})")
                                print(f"  字段: {conflict['field_name']}")
                                print(f"  现有值: {conflict['existing_value']}")
                                print(f"  新值: {conflict['new_value']}")
                    else:
                        print(f"\n⚠️  没有检测到冲突")
                        print(f"  可能的原因：")
                        print(f"  1. 测试用户是新用户（总表中不存在）")
                        print(f"  2. 冲突检测逻辑仍有问题")

                    # 显示其他统计
                    print(f"\n其他统计:")
                    print(f"  - 处理记录: {data.get('processed_records', 0)}")
                    print(f"  - 新学员: {data.get('new_students', 0)}")
                    print(f"  - 更新学员: {data.get('updated_students', 0)}")

                    # 显示警告信息
                    if data.get('warnings'):
                        print(f"\n警告信息:")
                        for warning in data['warnings']:
                            print(f"  - {warning}")

            print("\n" + "=" * 50)
            print("测试完成!")

        except Exception as e:
            print(f"❌ 测试失败: {e}")
            import traceback
            traceback.print_exc()

if __name__ == "__main__":
    print("开始测试昵称冲突检测功能...")
    print("确保服务器运行在 http://localhost:8000")
    print()

    asyncio.run(test_nickname_conflict())