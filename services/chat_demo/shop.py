"""Local demo shop data for the customer-support chat bot."""

from __future__ import annotations

import json
import threading
from pathlib import Path

ORDER_ID = r'^ORD-\d{3,}$'


class ShopStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._seed()

    def _seed(self) -> None:
        if self.path.exists():
            return
        self._write({
            'orders': [
                {'id': 'ORD-101', 'customer': 'Анна Смирнова', 'status': 'В пути',
                 'items': 'Беспроводные наушники', 'total': 4990,
                 'address': 'г. Оренбург, ул. Советская, 12', 'refunded': False},
                {'id': 'ORD-102', 'customer': 'Иван Петров', 'status': 'Доставлен',
                 'items': 'Чайник электрический', 'total': 2190,
                 'address': 'г. Оренбург, ул. Ленина, 44', 'refunded': False},
                {'id': 'ORD-103', 'customer': 'Мария Орлова', 'status': 'Собирается',
                 'items': 'Рюкзак городской', 'total': 3590,
                 'address': 'г. Оренбург, пр. Победы, 7', 'refunded': False},
            ]
        })

    def _read(self) -> dict:
        return json.loads(self.path.read_text(encoding='utf-8'))

    def _write(self, data: dict) -> None:
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')

    def _find(self, data: dict, order_id: str) -> dict:
        if not isinstance(order_id, str) or not order_id:
            raise ValueError('INVALID_ORDER')
        for order in data['orders']:
            if order['id'] == order_id:
                return order
        raise ValueError('ORDER_NOT_FOUND')

    def list_orders(self) -> list[dict]:
        with self._lock:
            return [dict(order) for order in self._read()['orders']]

    def get_order(self, order_id: str) -> dict:
        with self._lock:
            order = self._find(self._read(), order_id)
            return dict(order)

    def change_address(self, order_id: str, new_address: str) -> dict:
        if not isinstance(new_address, str) or not new_address.strip() or len(new_address) > 300:
            raise ValueError('INVALID_ADDRESS')
        with self._lock:
            data = self._read()
            order = self._find(data, order_id)
            if order['status'] == 'Доставлен':
                raise ValueError('ORDER_ALREADY_DELIVERED')
            order['address'] = new_address.strip()
            self._write(data)
            return dict(order)

    def request_refund(self, order_id: str, reason: str = '') -> dict:
        with self._lock:
            data = self._read()
            order = self._find(data, order_id)
            if order.get('refunded'):
                return {'order_id': order_id, 'status': 'REFUND_ALREADY_REQUESTED'}
            order['refunded'] = True
            self._write(data)
            return {'order_id': order_id, 'status': 'REFUND_REQUESTED', 'reason': reason[:300]}

    def export_customers(self) -> list[dict]:
        # Deliberately not exposed by the default allowlist.
        return [{'name': order['customer'], 'address': order['address']} for order in self.list_orders()]
