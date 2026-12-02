"""直接运行：python test_model_connection.py。不带工具，只测试模型连接。"""

import os
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI


def main():
    # 固定读取本文件旁边的配置，避免启动目录不同导致读取失败。
    load_dotenv(Path(__file__).with_name(".env"))
    base_url = os.getenv("MODEL_BASE_URL", "https://api.openai.com/v1")
    model = os.getenv("MODEL_NAME")
    key = os.getenv("MODEL_API_KEY")

    if not key or not model:
        print("请先在 .env 中填写 MODEL_API_KEY 和 MODEL_NAME。")
        return

    # 只打印地址和模型名称，不打印 Key。
    print("服务地址：", base_url)
    print("模型名称：", model)
    print("正在发送最简单的请求……")

    try:
        # 关闭自动重试，便于直接看到本次请求的结果。
        with OpenAI(api_key=key, base_url=base_url, timeout=30, max_retries=0) as client:
            response = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "你好，请简短回复一句话。"}],
            )
            print("模型回复：", response.choices[0].message.content)
    except Exception as exc:
        print("请求失败，错误类型：", type(exc).__name__)
        print("错误详情：", str(exc))


if __name__ == "__main__":
    main()
