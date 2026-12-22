"""Shared GPT client for Pro discovery, comparisons and fit analysis."""
import os

from dotenv import load_dotenv

from api_module.chat_model import LUNA_6, create_chat_model

load_dotenv()

CHAT_LLM = create_chat_model(
    model=os.getenv("OPENAI_PRO_MODEL", LUNA_6),
    api_key=os.environ["OPENAI_API_KEY"],
    reasoning_effort="low",
)
