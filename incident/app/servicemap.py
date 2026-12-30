"""The dependency map (services.yaml): which service an alert belongs to, which
services are related, and which one likely failed first. Pure logic, no I/O
beyond reading the file. A bad map stops the service from starting."""

import os
import re

import yaml

SEVERITIES = ("info", "warning", "critical")
UNMAPPED = "unmapped:"


def rank(severity):
    return SEVERITIES.index(severity)


class ServiceMap:
    def __init__(self, doc):
        self.services = doc["services"]
        self.shared = [self._change(c) for c in doc.get("shared_changes") or []]
        self.changes = {}
        for name, svc in self.services.items():
            for dep in svc.get("depends_on") or []:
                if dep not in self.services:
                    raise ValueError(f"{name} depends on unknown service {dep}")
            for p in svc.get("policies") or []:
                if p["severity"] not in SEVERITIES:
                    raise ValueError(f"{p['name']}: unknown severity {p['severity']}")
            self.changes[name] = [self._change(c) for c in svc.get("changes") or []]
        self.upstream = {name: self._closure(name, ()) for name in self.services}

    @staticmethod
    def _change(c):
        return c["api"], re.compile(c["resource"])

    def _closure(self, name, path):
        if name in path:
            raise ValueError("dependency cycle: " + " -> ".join((*path, name)))
        out = set()
        for dep in self.services[name].get("depends_on") or []:
            out |= {dep} | self._closure(dep, (*path, name))
        return out

    def locate(self, policy, labels):
        """(service, severity) for an alert. An unknown policy is its own
        service, at warning: unknown must not be quiet, and must not outrank
        everything either."""
        for name, svc in self.services.items():
            for p in svc.get("policies") or []:
                when = p.get("when") or {}
                if p["name"] == policy and all(labels.get(k) == v for k, v in when.items()):
                    return name, p["severity"]
        return UNMAPPED + policy, "warning"

    def deps(self, service):
        return self.upstream.get(service, set())

    def related(self, a, b):
        """Same service, one depends on the other, or both depend on a third."""
        return a == b or a in self.deps(b) or b in self.deps(a) or bool(self.deps(a) & self.deps(b))

    def likely_first(self, started):
        """started: service -> earliest alert start. A service with a failing
        dependency is a likely victim, so it is ruled out; ties go to the
        earliest alert. Arrival order alone misleads, because the policies wait
        different times before they fire."""
        roots = [s for s in started if not self.deps(s) & set(started)]
        return min(roots, key=lambda s: (started[s], s))

    def relevance(self, api, resource, services):
        """3 touches an alerting service, 2 something it depends on, 1 a shared
        control, 0 no known link."""
        near = set(services)
        far = set().union(*(self.deps(s) for s in services)) - near if near else set()

        def hit(patterns):
            return any(api == a and rx.search(resource) for a, rx in patterns)

        if any(hit(self.changes.get(s, [])) for s in near):
            return 3
        if any(hit(self.changes.get(s, [])) for s in far):
            return 2
        return 1 if hit(self.shared) else 0


def load(path=None):
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "services.yaml")
    with open(path, encoding="utf-8") as f:
        return ServiceMap(yaml.safe_load(f))
