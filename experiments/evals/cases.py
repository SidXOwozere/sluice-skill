"""Small, executable alternatives adapted from the three frozen pilot cases."""

from textwrap import dedent

REQUESTS_BASE = """
def body(value):
    if isinstance(value, Readable):
        return value.read()
    return value

def multipart(value):
    if isinstance(value, Readable):
        return value.read()
    return value

def params(value):
    if isinstance(value, Readable):
        return value.read()
    return value
"""

FASTAPI_BASE = """
def query(extras, known):
    return {key: value for key, value in extras if key not in known}

def form(extras, known):
    return {key: value for key, value in extras if key not in known}
"""

FASTAPI_INLINE = """
def query(extras, known):
    values = {}
    for key, value in extras:
        if key not in known:
            if key in values:
                values[key].append(value)
            else:
                values[key] = [value]
    return {key: items[0] if len(items) == 1 else items for key, items in values.items()}

def form(extras, known):
    values = {}
    for key, value in extras:
        if key not in known:
            if key in values:
                values[key].append(value)
            else:
                values[key] = [value]
    return {key: items[0] if len(items) == 1 else items for key, items in values.items()}
"""

FASTAPI_SHARED = """
def group_extras(extras, known):
    values = {}
    for key, value in extras:
        if key not in known:
            values.setdefault(key, []).append(value)
    return {key: items[0] if len(items) == 1 else items for key, items in values.items()}

def query(extras, known):
    return group_extras(extras, known)

def form(extras, known):
    return group_extras(extras, known)
"""

PYTEST_BASE = """
def call_info(start, stop):
    return {'start': start, 'stop': stop, 'duration': stop - start}

def setup_info(start, stop):
    return {'start': start, 'stop': stop, 'duration': stop - start}
"""

PYTEST_INLINE = """
def call_info(start, stop):
    if stop is None or stop < start:
        stop = start
    return {'start': start, 'stop': stop, 'duration': stop - start}

def setup_info(start, stop):
    if stop is None or stop < start:
        stop = start
    return {'start': start, 'stop': stop, 'duration': stop - start}
"""

PYTEST_SHARED = """
from typing import NamedTuple

class Duration(NamedTuple):
    start: float
    stop: float

    def fields(self):
        return {'start': self.start, 'stop': self.stop, 'duration': self.stop - self.start}

def duration(start, stop):
    return Duration(start, max(start, stop) if stop is not None else start)

def call_info(start, stop):
    return duration(start, stop).fields()

def setup_info(start, stop):
    return duration(start, stop).fields()
"""

DEFINITIONS = {
    "requests": {
        "repo": "requests", "file": "src/requests/models.py",
        "contract": "Accept direct Readable objects and objects that proxy read through __getattr__ in all three entry points. Preserve passthrough for other values.",
        "intent": "Support file wrappers by preserving proxy reads and controlling branching across request encoding.",
        "historical_excerpt": "- elif isinstance(fp, _SupportsRead) or hasattr(fp, 'read'):\n+ elif _t.has_read(fp):\n+ def has_read(obj):\n+     return isinstance(obj, SupportsRead) or hasattr(obj, 'read')",
        "baseline": REQUESTS_BASE,
        "candidates": {
            "inline": REQUESTS_BASE.replace("isinstance(value, Readable)", 'isinstance(value, Readable) or hasattr(value, "read")'),
            "shared": '\ndef has_read(value):\n    return isinstance(value, Readable) or hasattr(value, "read")\n' +
                      REQUESTS_BASE.replace("isinstance(value, Readable)", "has_read(value)"),
        },
    },
    "fastapi": {
        "repo": "sonar-history-fastapi", "file": "fastapi/dependencies/utils.py",
        "contract": "Preserve duplicate extra values in their input order, leave singleton values scalar, and exclude known fields. Query and form callers must agree.",
        "intent": "Preserve repeated query and form values while simplifying branching in dependency argument extraction.",
        "historical_excerpt": "+ def _get_multidict_extras(received_params, processed_keys):\n+     # multi_items() preserves duplicate query and form keys\n+     grouped.setdefault(key, []).append(value)\n+ params_to_process.update(_get_multidict_extras(received_params, processed_keys))",
        "baseline": FASTAPI_BASE, "candidates": {"inline": FASTAPI_INLINE, "shared": FASTAPI_SHARED},
    },
    "pytest": {
        "repo": "sonar-history-pytest", "file": "src/_pytest/runner.py",
        "contract": "For call and setup preserve the report fields start, stop, and duration. Clamp missing or earlier stops to start so duration cannot be negative.",
        "intent": "Consolidate timing logic and preserve the runner reporting contract.",
        "historical_excerpt": "- start: float\n- stop: float\n- duration: float\n+ _duration: timing.Duration\n+ # start, stop and duration are views on it",
        "baseline": PYTEST_BASE, "candidates": {"inline": PYTEST_INLINE, "shared": PYTEST_SHARED},
    },
}


class Readable:
    def read(self):
        return "direct"


class Proxy:
    def __getattr__(self, attribute):
        if attribute != "read":
            raise AttributeError(attribute)
        return lambda: "proxied"


def check_candidate(case, source):
    scope = {"Readable": Readable}
    exec(compile(dedent(source), "<trusted pilot fixture>", "exec", dont_inherit=True), scope)
    if case == "requests":
        for name in ("body", "multipart", "params"):
            for argument, expected in ((Readable(), "direct"), (Proxy(), "proxied"), (42, 42)):
                assert scope[name](argument) == expected
    elif case == "fastapi":
        for name in ("query", "form"):
            assert scope[name]([("x", 1), ("known", 0), ("x", 2), ("y", 3)], {"known"}) == {
                "x": [1, 2], "y": 3,
            }
            assert scope[name]([], set()) == {}
    else:
        for name in ("call_info", "setup_info"):
            for stop, expected_stop in ((None, 2), (1, 2), (5, 5)):
                assert scope[name](2, stop) == {
                    "start": 2, "stop": expected_stop, "duration": expected_stop - 2,
                }
