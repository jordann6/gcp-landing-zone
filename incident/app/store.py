"""A small Firestore client: read and write documents inside a transaction.

REST like the rest of the handler, so no client library. A transaction that
loses a race is retried from its first read, so the function passed to
transact() must have no side effects of its own.
"""

import copy
import random
import time

MAX_ATTEMPTS = 8
MAX_BACKOFF = 4


class Conflict(Exception):
    """Another transaction changed the same documents."""


def encode(v):
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):  # before int: bool is an int in Python
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, str):
        return {"stringValue": v}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [encode(x) for x in v]}}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {k: encode(x) for k, x in v.items()}}}
    raise TypeError(f"cannot store {type(v).__name__}")


def decode(v):
    kind, x = next(iter(v.items()))
    if kind == "integerValue":
        return int(x)
    if kind == "doubleValue":
        return float(x)
    if kind == "arrayValue":
        return [decode(i) for i in x.get("values", [])]
    if kind == "mapValue":
        return {k: decode(i) for k, i in x.get("fields", {}).items()}
    return x


class Txn:
    def __init__(self, store, token):
        self.store, self.token, self.writes, self.missing = store, token, {}, set()

    def get(self, path):
        """The document as a dict, or None. Sees this transaction's own writes.

        batchGet, not a plain GET: it reports a missing document as a result of
        the transaction instead of as an HTTP 404."""
        if path in self.writes:
            return copy.deepcopy(self.writes[path])
        body = {"documents": [f"{self.store.root}/{path}"], "transaction": self.token}
        for row in self.store.call("POST", f"{self.store.docs}:batchGet", json=body):
            if "found" in row:
                return {k: decode(v) for k, v in row["found"].get("fields", {}).items()}
            if "missing" in row:
                self.missing.add(path)
                return None
        raise RuntimeError(f"batchGet gave no answer for {path}")

    def set(self, path, data):
        self.writes[path] = data

    def write(self, path):
        w = {"update": {"name": f"{self.store.root}/{path}", "fields": encode(self.writes[path])["mapValue"]["fields"]}}
        if path in self.missing:
            # Read as missing, so it must still be missing. If another delivery
            # created it first this is a 409, and the transaction starts over.
            w["currentDocument"] = {"exists": False}
        return w


class Store:
    def __init__(self, call, project, database="(default)", host="https://firestore.googleapis.com"):
        self.call = call
        self.root = f"projects/{project}/databases/{database}/documents"
        self.docs = f"{host}/v1/{self.root}"

    def transact(self, fn, sleep=time.sleep):
        for attempt in range(MAX_ATTEMPTS):
            token = None
            try:
                token = self.call("POST", f"{self.docs}:beginTransaction", json={"options": {"readWrite": {}}})["transaction"]
                txn = Txn(self, token)
                result = fn(txn)
                self.call("POST", f"{self.docs}:commit", json={"writes": [txn.write(p) for p in txn.writes], "transaction": token})
                return result
            except Conflict:
                self._rollback(token)
                # Firestore locks what a transaction reads, so writers that read
                # together abort together. Spread them out, or they do it again.
                sleep(random.uniform(0, min(MAX_BACKOFF, 0.2 * 2**attempt)))
            except Exception:
                self._rollback(token)
                raise
        raise RuntimeError(f"transaction still conflicting after {MAX_ATTEMPTS} attempts")

    def _rollback(self, token):
        """Release the read locks now instead of when they time out."""
        if token:
            try:
                self.call("POST", f"{self.docs}:rollback", json={"transaction": token})
            except Exception:  # noqa: BLE001 (best effort, the original error matters)
                pass
