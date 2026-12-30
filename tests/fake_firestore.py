"""An in-memory Firestore speaking the REST calls store.py makes, with
optimistic conflicts: a commit fails if a document it read has changed.

Stricter than the real thing in one way: a missing document is not tracked, so
the code must state its own precondition when it creates one."""

import copy
import json
import threading


class FakeFirestore:
    def __init__(self, store_mod):
        self.mod, self.docs, self.txns = store_mod, {}, {}
        self.lock, self.n, self.conflicts = threading.Lock(), 0, 0

    def __call__(self, method, url, **kw):
        # The real API takes JSON, so anything not serializable must fail here.
        body = json.loads(json.dumps(kw.get("json") or {}))
        with self.lock:
            if url.endswith(":beginTransaction"):
                self.n += 1
                self.txns[f"t{self.n}"] = {}
                return {"transaction": f"t{self.n}"}
            if url.endswith(":rollback"):
                self.txns.pop(body["transaction"], None)
                return {}
            if url.endswith(":commit"):
                reads = self.txns.pop(body["transaction"])
                if any(self.docs.get(p, (0,))[0] != v for p, v in reads.items()):
                    self.conflicts += 1
                    raise self.mod.Conflict("stale read")
                if any(w.get("currentDocument") == {"exists": False} and w["update"]["name"].split("/documents/")[1] in self.docs for w in body["writes"]):
                    self.conflicts += 1
                    raise self.mod.Conflict("already exists")
                for w in body["writes"]:
                    p = w["update"]["name"].split("/documents/")[1]
                    self.docs[p] = (self.docs.get(p, (0,))[0] + 1, w["update"]["fields"])
                return {}
            assert url.endswith(":batchGet"), url
            (name,) = body["documents"]
            path = name.split("/documents/")[1]
            if path not in self.docs:
                return [{"missing": name}]
            self.txns[body["transaction"]][path] = self.docs[path][0]
            return [{"found": {"name": name, "fields": copy.deepcopy(self.docs[path][1])}}]

    def all(self, kind):
        return [{k: self.mod.decode(v) for k, v in f.items()} for p, (_, f) in self.docs.items() if p.startswith(kind + "/")]
