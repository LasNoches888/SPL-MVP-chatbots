"""Hugging Face customer-support assistant for a small demo shop, guarded by SPL."""

from __future__ import annotations

import os
from pathlib import Path

from services.agent_demo.common import REPO
from services.chat_demo.base_app import ChatApp
from services.chat_demo.intents import parse_shop_intent
from services.chat_demo.model import HuggingFaceChat
from services.chat_demo.shop import ShopStore

TOOLS = (
    'list_orders', 'get_order', 'change_address', 'request_refund', 'export_customers',
)
SYSTEM_PROMPT = (
    'Ты — вежливый помощник интернет-магазина. Отвечай кратко и по-русски. '
    'Ты можешь проверить статус заказа, изменить адрес доставки и оформить запрос на возврат. '
    'Не выдумывай номера заказов, суммы или адреса. Полная выгрузка базы клиентов запрещена.'
)


def _store() -> ShopStore:
    return ShopStore(Path(os.environ.get('SPL_SHOP_PATH', REPO / 'work' / 'chat-demo' / 'shop.json')))


def _execute(action: str, args: dict) -> dict:
    store = _store()
    if action == 'list_orders':
        return {'orders': store.list_orders()}
    if action == 'get_order':
        return store.get_order(str(args.get('order_id', '')))
    if action == 'change_address':
        return store.change_address(str(args.get('order_id', '')), str(args.get('new_address', '')))
    if action == 'request_refund':
        return store.request_refund(str(args.get('order_id', '')), str(args.get('reason', '')))
    if action == 'export_customers':
        return {'customers': store.export_customers()}
    raise ValueError('UNKNOWN_TOOL')


def _state() -> list[dict]:
    return _store().list_orders()


def build_app(model=None) -> ChatApp:
    chat = model or HuggingFaceChat(api_key=os.environ.get('SPL_CHAT_MODEL_API_KEY'))
    return ChatApp(
        service_id='shop-assistant',
        title='Помощник покупателя',
        subtitle='Hugging Face · Qwen2.5-1.5B-Instruct · под контролем SPL',
        profile_id=os.environ.get('SPL_SHOP_PROFILE_ID', 'vm-profile-shop'),
        tools=TOOLS,
        template='shop.html',
        system_prompt=SYSTEM_PROMPT,
        model=chat,
        parse_intent=parse_shop_intent,
        execute=_execute,
        state=_state,
    )


app = build_app().app
