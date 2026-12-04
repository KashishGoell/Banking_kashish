"""Function (tool) calling for the transaction-explanation use case.

The model can only *request* a tool. This service validates the arguments and the caller's ownership of the account
(using the caller's own JWT against account-service, which returns 403 for anyone else's account), executes the call,
and returns a minimised, masked result to the model. The model never sees other customers' data or raw account numbers.
"""
import json
import logging

import httpx

from core import forward_headers, log_event, mask_account

TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "list_my_accounts",
            "description": "List the authenticated customer's own bank accounts (id, type, masked number, balance).",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_recent_transactions",
            "description": "Get the most recent transactions (newest first) for ONE account owned by the authenticated customer.",
            "parameters": {
                "type": "object",
                "properties": {
                    "account_id": {"type": "integer", "description": "Internal account id returned by list_my_accounts"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 10, "description": "How many transactions (default 3)"},
                },
                "required": ["account_id"],
                "additionalProperties": False,
            },
        },
    },
]


class ToolExecutor:
    def __init__(self, settings, user: dict):
        self.settings = settings
        self.user = user
        self.trace: list[dict] = []

    def _get(self, url: str, params: dict | None = None):
        return httpx.get(url, params=params, headers=forward_headers(self.user), timeout=8.0)

    def execute(self, name: str, raw_arguments: str) -> dict:
        try:
            args = json.loads(raw_arguments or "{}")
            if not isinstance(args, dict):
                raise ValueError
        except ValueError:
            return self._done(name, {}, "REJECTED_BAD_ARGUMENTS", {"error": "Arguments must be a JSON object"})
        if name == "list_my_accounts":
            return self._list_accounts(args)
        if name == "get_recent_transactions":
            return self._recent(args)
        return self._done(name, args, "REJECTED_UNKNOWN_TOOL", {"error": f"Unknown tool {name}"})

    def _done(self, name: str, args: dict, status: str, result: dict) -> dict:
        preview = {k: v for k, v in result.items() if k != "transactions"}
        if "transactions" in result:
            preview["transactions_returned"] = len(result["transactions"])
        self.trace.append({"tool": name, "arguments": args, "status": status, "result_preview": preview})
        log_event("tool_call", tool=name, arguments=args, status=status, user_id=self.user["user_id"],
                  level=logging.WARNING if status.startswith(("DENIED", "REJECTED")) else logging.INFO)
        return result

    def _list_accounts(self, args: dict) -> dict:
        try:
            r = self._get(f"{self.settings.account_service_url}/accounts")
            r.raise_for_status()
        except Exception as exc:
            return self._done("list_my_accounts", args, "ERROR", {"error": f"account-service unavailable ({exc.__class__.__name__})"})
        accounts = [{"account_id": a["id"], "type": a["account_type"], "account": mask_account(a["account_number"]),
                     "balance_inr": a["balance"]} for a in r.json()["accounts"]]
        return self._done("list_my_accounts", args, "OK", {"accounts": accounts})

    def _recent(self, args: dict) -> dict:
        account_id = args.get("account_id")
        if not isinstance(account_id, int) or isinstance(account_id, bool):
            return self._done("get_recent_transactions", args, "REJECTED_BAD_ARGUMENTS", {"error": "account_id must be an integer"})
        limit = args.get("limit", 3)
        limit = max(1, min(10, limit if isinstance(limit, int) else 3))
        # 1) ownership validation by this service
        try:
            acc = self._get(f"{self.settings.account_service_url}/accounts/{account_id}")
        except httpx.RequestError as exc:
            return self._done("get_recent_transactions", args, "ERROR", {"error": f"account-service unavailable ({exc.__class__.__name__})"})
        if acc.status_code in (403, 404) or (acc.status_code == 200 and acc.json().get("user_id") != self.user["user_id"]):
            return self._done("get_recent_transactions", args, "DENIED_NOT_OWNER",
                              {"error": "Access denied: this account does not belong to the signed-in customer."})
        if acc.status_code != 200:
            return self._done("get_recent_transactions", args, "ERROR", {"error": "Could not verify the account"})
        # 2) execute
        try:
            st = self._get(f"{self.settings.transaction_service_url}/accounts/{account_id}/statement", params={"limit": limit})
            st.raise_for_status()
        except Exception as exc:
            return self._done("get_recent_transactions", args, "ERROR", {"error": f"transaction-service unavailable ({exc.__class__.__name__})"})
        data = st.json()
        txns = [{"date": t["created_at"][:16].replace("T", " "), "type": t["type"], "direction": t["direction"],
                 "amount_inr": t["amount"], "balance_after_inr": t["running_balance"], "description": t["description"]}
                for t in data["transactions"][:limit]]
        # 3) minimised, masked result for the model
        return self._done("get_recent_transactions", {"account_id": account_id, "limit": limit}, "OK",
                          {"account": mask_account(data["account_number"]), "current_balance_inr": data["current_balance"], "transactions": txns})
