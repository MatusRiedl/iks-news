"""
Quick CLI test — runs a single message through the AI without Discord.
Usage: python iksAI/test_chat.py "your question here"
"""

import asyncio
import os
import sys
from chat_handler import get_ai_response


async def main() -> None:
    api_key = os.getenv("OPENAI_MINI_API_KEY")
    if not api_key:
        raise RuntimeError("Missing OPENAI_MINI_API_KEY in the environment.")

    question = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else "What is happening in the markets today?"
    print(f"You: {question}\n")
    print("AI thinking...\n")
    reply = await get_ai_response(question, api_key=api_key)
    if reply is None:
        print("IksNews: [SKIP]")
        return
    print(f"IksNews: {reply}")


if __name__ == "__main__":
    asyncio.run(main())
