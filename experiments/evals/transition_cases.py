"""Executable, small-scale patch replays grounded in six locked transitions."""

from dataclasses import dataclass
from textwrap import dedent
from types import ModuleType


@dataclass(frozen=True)
class Replay:
    label: str
    path: str
    contract: str
    intent: str
    reason: str
    excerpts: tuple[tuple[str, str], ...]
    baseline: str
    inline: str
    shared: str
    examples: tuple
    extra: tuple[str, str] | None = None

    def check(self, source, extra=None):
        namespace = {}
        if extra:
            module = ModuleType("parametrize")
            exec(compile(dedent(extra), "<parametrize replay>", "exec"), module.__dict__)
            namespace["parametrize"] = module
        exec(compile(dedent(source), "<review replay>", "exec"), namespace)
        exercise = namespace["exercise"]
        for arguments, expected in self.examples:
            actual = exercise(*arguments)
            if actual != expected:
                raise ValueError(f"{self.label} violates the replay contract: {actual!r} != {expected!r}")


REQUESTS_BASE = """\
def send(proxies, env, inherit, existing_auth):
    return dict(proxies), existing_auth

def redirect(proxies, env, inherit):
    return dict(proxies), None

def exercise(proxies, env, inherit, existing_auth):
    return send(proxies, env, inherit, existing_auth), redirect(proxies, env, inherit)
"""
REQUESTS_INLINE = REQUESTS_BASE.replace(
    "    return dict(proxies),",
    "    selected = {**env, **proxies} if inherit else dict(proxies)\n    return selected,",
)
REQUESTS_SHARED = """\
def resolve_proxies(proxies, env, inherit):
    return {**env, **proxies} if inherit else dict(proxies)

""" + REQUESTS_BASE.replace("dict(proxies),", "resolve_proxies(proxies, env, inherit),")

PYTEST_BASE = """\
def make_id(value, explicit):
    return str(value) if explicit is None else explicit

def exercise(values, ids):
    return [make_id(value, explicit) for value, explicit in zip(values, ids, strict=True)]
"""
PYTEST_ID = """\
def make_id(value, explicit):
    if explicit is not None:
        return explicit
    if isinstance(value, bytes):
        return value.decode("ascii", errors="backslashreplace")
    return str(value)
"""
PYTEST_INLINE = PYTEST_ID + PYTEST_BASE[PYTEST_BASE.index("\ndef exercise"):]
PYTEST_SHARED = PYTEST_BASE[PYTEST_BASE.index("def exercise"):].replace(
    "make_id(", "parametrize.make_id(",
)

FASTAPI_BASE = """\
def router_scope(inherited, router):
    return dict(inherited)

def form_kwargs(scope, route):
    return dict(scope)

def exercise(inherited, router, route):
    return form_kwargs(router_scope(inherited, router), route)
"""
FASTAPI_INLINE = FASTAPI_BASE.replace(
    "return dict(inherited)", "return {**inherited, **router} if router else dict(inherited)",
).replace("return dict(scope)", "return {**scope, **route} if route else dict(scope)")
FASTAPI_SHARED = """\
def _resolve_form_limits(inherited, overrides):
    return {**inherited, **(overrides or {})}

""" + FASTAPI_BASE.replace(
    "return dict(inherited)", "return _resolve_form_limits(inherited, router)",
).replace("return dict(scope)", "return _resolve_form_limits(scope, route)")

DJANGO_BASE = """\
def exercise(old_type, new_type, old_comment, new_comment, supports, independent):
    actions = []
    if old_type != new_type or (supports and old_comment != new_comment):
        actions.append(("alter_type", new_type))
    return actions
"""
DJANGO_INLINE = """\
def exercise(old_type, new_type, old_comment, new_comment, supports, independent):
    actions = []
    if old_type != new_type or (supports and old_comment != new_comment and not independent):
        actions.append(("alter_type", new_type))
    if supports and old_comment != new_comment and independent:
        actions.append(("alter_comment", new_comment))
    return actions
"""
DJANGO_SHARED = """\
def _column_comment_action(old, new, supports, independent):
    if not supports or old == new:
        return None
    return ("alter_comment", new) if independent else ("with_alter_type", new)

def exercise(old_type, new_type, old_comment, new_comment, supports, independent):
    comment_action = _column_comment_action(old_comment, new_comment, supports, independent)
    if comment_action and comment_action[0] == "with_alter_type":
        return [("alter_type", new_type)]
    actions = [("alter_type", new_type)] if old_type != new_type else []
    return actions + ([comment_action] if comment_action else [])
"""

PYDANTIC_BASE = """\
def validate_model(data):
    return {**{"count": 10}, **data}

def exercise(values, has_field_info_default):
    return validate_model(values)
"""
PYDANTIC_INLINE = PYDANTIC_BASE.replace(
    "    return validate_model(values)",
    """    if has_field_info_default:
        values = {key: value for key, value in values.items() if value != "<field default>"}
    return validate_model(values)""",
)
PYDANTIC_SHARED = PYDANTIC_BASE.replace("def exercise", """\
def _validation_input(values, has_field_info_default):
    if not has_field_info_default:
        return values
    return {key: value for key, value in values.items() if value != "<field default>"}

def exercise""").replace("return validate_model(values)", (
    "return validate_model(_validation_input(values, has_field_info_default))"
))

CLICK_BASE = """\
def exercise(name, opts, metavar, positional):
    return name
"""
CLICK_INLINE = """\
def exercise(name, opts, metavar, positional):
    if positional:
        return metavar if metavar is not None else name.upper()
    if not opts:
        return name
    return max(opts, key=lambda opt: len(opt) - len(opt.lstrip("-")))
"""
CLICK_SHARED = """\
def _option_spec(name, opts):
    return max(opts, default=name, key=lambda opt: len(opt) - len(opt.lstrip("-")))

def _argument_spec(name, metavar):
    return name.upper() if metavar is None else metavar

def exercise(name, opts, metavar, positional):
    if positional:
        return _argument_spec(name, metavar)
    return _option_spec(name, opts)
"""

REPLAYS = (
    Replay(
        "requests-5924", "requests/sessions.py",
        "Resolve the default proxy map the same way on initial sends and redirects. Explicit proxies win "
        "over inherited environment defaults. With inheritance off, ignore the environment. Preserve "
        "existing authentication on initial sends and clear it on redirects. The fixture models resolved "
        "maps and existing auth separately.",
        "Review separation of proxy resolution from per-request authentication in session sends and redirects.",
        "A small inline mapping expression at each caller avoids a new helper. The cited change moved "
        "resolution out of sessions and lowered that file's complexity, while its hotspot still rose. "
        "The target follows the separation rather than predicting a lower hotspot.",
        (("requests/sessions.py", "+        new_proxies = resolve_proxies"),
         ("requests/utils.py", "+def resolve_proxies(")),
        REQUESTS_BASE, REQUESTS_INLINE, REQUESTS_SHARED,
        ((({"http": "explicit"}, {"http": "default", "https": "env"}, True, "auth"),
          (({"http": "explicit", "https": "env"}, "auth"), ({"http": "explicit", "https": "env"}, None))),
         (({}, {"http": "env"}, False, "auth"), (({}, "auth"), ({}, None)))),
    ),
    Replay(
        "pytest-14856", "src/_pytest/python.py",
        "Preserve explicit parametrization IDs, even empty IDs. Generate implicit IDs using str() "
        "except for bytes, which should use ASCII with backslash replacement. Preserve order. "
        "The fixture models the ID owner and its collection caller.",
        "Review where the parametrization ID maker belongs relative to Python test collection.",
        "The inline patch touches only the collection file. The cited extraction reduced complexity "
        "in python.py but increased its hotspot. The target follows the move of ID generation out of collection.",
        (("src/_pytest/python.py", "+from _pytest.parametrize import IdMaker"),
         ("src/_pytest/python.py", "-class IdMaker:"),
         ("src/_pytest/parametrize.py", "+class IdMaker:")),
        PYTEST_BASE, PYTEST_INLINE, PYTEST_SHARED,
        ((([b"a", b"\xff", 3, b"b"], [None, None, None, ""]), ["a", "\\xff", "3", ""]),
         (([], []), [])),
        ("src/_pytest/parametrize.py", PYTEST_ID),
    ),
    Replay(
        "fastapi-router-limits", "fastapi/routing.py",
        "Compute form parser keyword arguments. Apply router overrides to inherited defaults, then "
        "route overrides. None and empty overrides inherit. Keys not overridden keep their original "
        "values. Explicit zero is preserved.",
        "Review the branching added by inherited router and per-route form parsing limits.",
        "Two small inline merges are cheap to review. Sharing the precedence rule keeps it from "
        "being repeated at each routing layer. The cited change added propagation branches; it "
        "already used a merge helper, so the replay tests one local aspect of the change.",
        (("fastapi/routing.py", "+def _resolve_form_limits("),
         ("fastapi/routing.py", "+                    limits = _resolve_form_limits(")),
        FASTAPI_BASE, FASTAPI_INLINE, FASTAPI_SHARED,
        ((({"max_files": 10, "max_fields": 20}, {"max_fields": 8}, {"max_files": 0}),
          {"max_files": 0, "max_fields": 8}),
         (({"max_fields": 20}, {}, None), {"max_fields": 20}),
         (({}, None, None), {})),
    ),
    Replay(
        "django-alter-field", "django/db/backends/base/schema.py",
        "For a column comment change, schedule a separate comment action on backends that support "
        "it or route it through the type action on other comment-capable backends. Ignore comment "
        "changes on unsupported backends. Preserve type changes and emit the type action before "
        "an independent comment action.",
        "Review comment-only schema changes in _alter_field and the independent comment helper.",
        "The direct two-guard change is close to the existing scheduler. The target computes the "
        "backend comment mode in one place, avoiding the repeated eligibility conditions of the cited change.",
        (("django/db/backends/base/schema.py", "+            sql, params = self._alter_column_comment_sql("),),
        DJANGO_BASE, DJANGO_INLINE, DJANGO_SHARED,
        ((("int", "int", "", "new", True, True), [("alter_comment", "new")]),
         (("int", "int", "", "new", True, False), [("alter_type", "int")]),
         (("int", "int", "", "new", False, True), []),
         (("int", "text", "", "new", True, True), [("alter_type", "text"), ("alter_comment", "new")]),
         (("int", "text", "same", "same", True, True), [("alter_type", "text")])),
    ),
    Replay(
        "pydantic-dataclass-rewrite", "pydantic/dataclasses.py",
        "Validate dataclass data after removing field-default placeholders when the class indicates "
        "it uses them. Preserve ordinary values and supply model defaults for missing fields. "
        "The fixture uses a string sentinel and a stub model validator.",
        "Review dataclass input filtering and branch placement in dataclass validation.",
        "The inline patch is shorter and matches the cited validation-body branch. The target isolates "
        "input filtering so the validation call has one path. It does not claim the overall rewrite was defective.",
        (("pydantic/dataclasses.py", "+def dataclass_validate_values("),),
        PYDANTIC_BASE, PYDANTIC_INLINE, PYDANTIC_SHARED,
        ((({"count": "<field default>", "name": "x"}, True), {"count": 10, "name": "x"}),
         (({"count": 4}, True), {"count": 4}),
         (({"name": "<field default>"}, False), {"count": 10, "name": "<field default>"})),
    ),
    Replay(
        "click-param-spec", "src/click/core.py",
        "For options, expose the first declaration with the longest dash prefix or the internal name "
        "when there are no declarations. For positional arguments, use the explicit metavar when "
        "present, including an empty one, otherwise the uppercased name.",
        "Review option spelling and argument metavar selection for parameter spec and contextual help.",
        "The inline patch keeps a small calculation local. The target keeps option and argument "
        "presentation separate, following the file's distinct spec owners while avoiding another combined dispatch body.",
        (("src/click/core.py", "+    def spec(self) -> str:"),
         ("src/click/core.py", "+    def get_help_spec(self, ctx: Context) -> str:")),
        CLICK_BASE, CLICK_INLINE, CLICK_SHARED,
        ((("times", ("-t", "--times", "--count"), None, False), "--times"),
         (("offset", ("-long", "--o"), None, False), "--o"),
         (("verbose", (), None, False), "verbose"),
         (("file", (), None, True), "FILE"),
         (("file", (), "", True), "")),
    ),
)
