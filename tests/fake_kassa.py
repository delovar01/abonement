"""Подставная ЮKassa для тестов: ведёт платежи в памяти и умеет отклонять карту."""

import itertools


class FakeKassa:
    def __init__(self):
        self.payments = {}
        self.refunds = []
        self.calls = []
        self.declined_methods = set()
        self._ids = itertools.count(1)

    def _id(self):
        return f"{next(self._ids):08d}-000f-5000-9000-000000000000"

    def call(self, tool, args):
        self.calls.append((tool, args))
        if tool == "create_payment":
            pid = self._id()
            if "payment_method_id" in args:
                status = "canceled" if args["payment_method_id"] in self.declined_methods else "succeeded"
                p = {"id": pid, "status": status, "amount": args["amount"], "payment_method_id": args["payment_method_id"]}
            else:
                p = {"id": pid, "status": "pending", "amount": args["amount"], "confirmation_url": f"https://pay.test/{pid}"}
            self.payments[pid] = p
            return dict(p)
        if tool == "get_payment":
            return dict(self.payments[args["id"]])
        if tool == "get_payments":
            return {"items": [dict(p) for p in reversed(self.payments.values())][: args.get("limit", 10)]}
        if tool == "create_refund":
            r = {"id": self._id(), "status": "succeeded", "amount": args["amount"]}
            self.refunds.append((args, r))
            return r
        raise AssertionError(tool)

    def pay(self, pid, method="pm-card-1"):
        """Клиент оплатил по ссылке, карта сохранена."""
        self.payments[pid].update(status="succeeded", payment_method_id=method)
