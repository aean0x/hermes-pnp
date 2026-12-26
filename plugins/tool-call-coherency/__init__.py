"""tool-call-coherency — heal misrouted tool_call / deferred-tool invocations.

Models frequently:
1. Double-wrap MCP: tool_call(name="tool_call", arguments={name: "mcp__…", …})
2. Route core tools through the bridge: tool_call(name="cronjob", …)
3. Treat skill names as tools: tool_call(name="retrieval-reflex")
4. Emit structurally broken JSON for a bridge call. Cheap models group closers by type
   instead of nesting them (the ``calls`` array closed with ``}``, or an entry object
   closed with ``]``), drop a closer, or leave a branch unclosed — and the one shape the
   upstream repairer cannot touch: an entry's closing brace omitted altogether
   (``{"calls": [{"arguments": {…}, {"name": "mcp__…"}]}``). Upstream
   ``_repair_tool_call_arguments`` gives up on every one of these and substitutes ``{}``,
   which drops the call and forces a full regeneration.
5. Omit ``calls[i].name`` entirely, split one call across two array entries
   (``{"calls": [{"arguments": {…}}, {"name": "mcp__…"}]}``), or hoist the name to the top
   level beside the batch (``{"calls": [{"arguments": {…}}], "name": "mcp__…"}``) — the
   *name* is the model's one piece of boilerplate it skips; the arguments it gets right.
   Where several schemas fit the argument keys exactly the one that pins the most of them
   wins (``put_page`` over ``capture`` for ``{slug, content}``); only a genuine tie refuses.
6. Name the underlying Composio sub-tool in Composio's own key instead of ``name``
   (``{"calls": [{"arguments": {…}, "tool_slug": "GMAIL_FETCH_EMAILS"}]}``), or write the
   single-call shape one level too deep inside the entry's ``arguments``
   (``{"calls": [{"arguments": {"arguments": {…}, "name": "mcp__composio__…"}}]}``). The
   resolver sees no name, and the argument keys fit a *Composio sub-tool* the registry
   never registers, so signature recall has nothing to match.
7. Name the batch tool itself and hand it one bare Composio sub-call
   (``{"name": "mcp__composio__COMPOSIO_MULTI_EXECUTE_TOOL", "arguments": {"tool_slug": …,
   "arguments": {…}}}``, at the top level or on the entry) instead of the ``tools`` array the
   schema requires.

Upstream resolve_underlying_call hard-errors on (1) and (2). This plugin monkeypatches
the resolver + session scope set so those become transparent redispatches, extends the
argument repairer for (4), and restores a dropped, split, hoisted or Composio-keyed name
for (5) and (6), plus the ``tools`` array a named batch call was written without (7). No
capability expansion beyond tools already in the session.
"""
from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

log = logging.getLogger("hermes.plugins.tool_call_coherency")

_PATCHED = False
_STATS = {
    "unwrap_nest": 0,
    "core_via_bridge": 0,
    "skill_rewrite": 0,
    "mcp_prefix_allow": 0,
    "args_struct_repair": 0,
    "entry_heal": 0,
}

# ---------------------------------------------------------------------------- (4) JSON shape

_OPEN_TO_CLOSE = {"{": "}", "[": "]"}
_CLOSE_TO_OPEN = {"}": "{", "]": "["}
# Delimiter a parse error implies, tried in this order at the error offset.
_INSERT_CANDIDATES = ("}", "]", ",")
_MAX_INSERT_DEPTH = 3
# Above this size the bounded insertion search is not worth its worst case; a payload this
# large that fails the single walk is model truncation, not a delimiter slip.
_MAX_SEARCH_CHARS = 65_536


def _decode_object(text: str) -> Optional[Dict[str, Any]]:
    """``text`` as a non-empty JSON object, else None.

    Bridge arguments are always a non-empty object; an empty one is what the caller's
    "unrepairable" fallback produces, so returning it as a *repair* would hide a real
    give-up behind a success log.
    """
    try:
        decoded = json.loads(text, strict=False)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return decoded if isinstance(decoded, dict) and decoded else None


def _parses_object(text: str) -> bool:
    """True when ``text`` is JSON that decodes to an object (bridge arguments always are)."""
    try:
        return isinstance(json.loads(text, strict=False), dict)
    except (json.JSONDecodeError, TypeError, ValueError):
        return False


def _pop_trailing_comma(out: List[str]) -> None:
    """Drop the separator that a closer just made illegal (``…, }`` from a grouped close)."""
    while out and out[-1] in " \t\r\n":
        out.pop()
    if out and out[-1] == ",":
        out.pop()


def _matching_open_index(stack: Sequence[str], closer: str) -> Optional[int]:
    """Index of the innermost container on ``stack`` that ``closer`` belongs to, else None."""
    for idx in range(len(stack) - 1, -1, -1):
        if stack[idx] == closer:
            return idx
    return None


def _walk_closers(text: str) -> Tuple[str, List[str], bool]:
    """One string-aware pass over ``text``.

    Legal nesting is emitted verbatim. A closer aimed at an outer container (the grouped
    emission) first closes every container inside it, in LIFO order; a closer with no open
    container is dropped. Once the root container has closed, anything after it is the
    model's leftover tail and is dropped too. Returns
    ``(text, expected_closers, open_string)`` — the caller appends the leftovers
    innermost-first, and refuses to invent a string terminator.
    """
    out: List[str] = []
    stack: List[str] = []
    in_str = False
    esc = False
    done = False
    for ch in text:
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if done:
            continue  # the value is complete; everything after it is leftover tail
        if ch == '"':
            in_str = True
            out.append(ch)
            continue
        if ch in _OPEN_TO_CLOSE:
            stack.append(_OPEN_TO_CLOSE[ch])
            out.append(ch)
            continue
        if ch in _CLOSE_TO_OPEN:
            _pop_trailing_comma(out)
            if stack and stack[-1] == ch:
                stack.pop()
                out.append(ch)
                done = len(stack) == 0
                continue
            idx = _matching_open_index(stack, ch)
            if idx is None:
                continue
            while len(stack) > idx:
                out.append(stack.pop())
            done = len(stack) == 0
            continue
        out.append(ch)
    return "".join(out), stack, in_str


def _closed_walk(text: str) -> Optional[str]:
    """``_walk_closers`` plus the closers still open at EOF; None when a string is open."""
    walked, stack, in_str = _walk_closers(text)
    if in_str:
        return None
    return walked + "".join(reversed(stack))


def _first_error_pos(text: str) -> Optional[int]:
    """Offset of the first JSON parse error in ``text``, or None when it parses."""
    try:
        json.loads(text, strict=False)
        return None
    except json.JSONDecodeError as exc:
        return exc.pos
    except (TypeError, ValueError):
        return None


def _insertion_search(text: str, depth: int = 0) -> Optional[str]:
    """Repair a delimiter *omission*: insert what the parse error implies at its offset.

    Explores the bounded tree and keeps the LONGEST valid repair, not the first one found:
    the shortest parse is usually the one that discards the most of the model's payload
    (a dropped ``, {"name": …}`` sibling parses sooner than closing the entry that should
    have held it), and that name entry is exactly what the caller needs.
    """
    if _decode_object(text) is not None:
        return text
    if depth >= _MAX_INSERT_DEPTH or len(text) > _MAX_SEARCH_CHARS:
        return None
    pos = _first_error_pos(text)
    if pos is None:
        return None
    best: Optional[str] = None
    for insertion in _INSERT_CANDIDATES:
        candidate = _closed_walk(text[:pos] + insertion + text[pos:])
        if candidate is None:
            continue
        repaired = _insertion_search(candidate, depth + 1)
        if repaired is not None and (best is None or len(repaired) > len(best)):
            best = repaired
    return best


def structural_repair(raw_args: Any) -> Optional[str]:
    """Repaired whitespace-stripped JSON text for structurally broken bridge arguments.

    ``None`` when the text is not a repairable delimiter slip — notably a string left open
    at EOF, i.e. the model ran out of output tokens, where a "repaired" payload would be a
    silently truncated one that the caller must not act on.
    """
    if not isinstance(raw_args, str):
        return None
    text = raw_args.strip()
    if not text or _parses_object(text):
        return None
    closed = _closed_walk(text)
    if closed is None:
        # A string is still open at EOF: the model ran out of output tokens mid-value.
        # No delimiter insertion can recover the missing text, and fabricating a terminator
        # would hand the caller a silently truncated payload.
        return None
    if _decode_object(closed) is not None:
        return closed
    repaired = _insertion_search(closed)
    return repaired if repaired is not None and _decode_object(repaired) is not None else None


# ------------------------------------------------------------------- (5) dropped call name

def _schema_parameters(schema: Any) -> Optional[Dict[str, Any]]:
    """``parameters`` object from either registry schema shape.

    A schema the MCP client registers is a **flat** dict — ``{"name", "description",
    "parameters"}`` — while bridge fixtures and provider-facing definitions wrap it as
    ``{"type": "function", "function": {...}}``. Reading only the wrapper is what kept the
    name recall below dead against every real MCP tool.
    """
    if not isinstance(schema, dict):
        return None
    fn = schema.get("function") if schema.get("type") == "function" else schema
    params = (fn or {}).get("parameters") if isinstance(fn, dict) else None
    return params if isinstance(params, dict) else None


def _signature_score(keys: frozenset, schema: Any) -> Optional[int]:
    """How specifically ``schema`` claims an argument-key set, or None when it does not fit.

    A fit is strict: every key must be a declared property and every required property must
    be present. The score is the number of required properties the key set supplies, so of
    two fits the one that pins more of the call wins — ``put_page`` (required
    ``["slug", "content"]``) outranks ``capture`` (required ``["content"]``) on the same
    ``{slug, content}`` payload. A partial match is not evidence of intent.
    """
    params = _schema_parameters(schema)
    if params is None:
        return None
    props, required = params.get("properties"), params.get("required")
    if not isinstance(props, dict) or not isinstance(required, list) or not required:
        return None
    if not keys <= set(props):
        return None
    if not all(isinstance(r, str) and r in keys for r in required):
        return None
    return len(required)


def _nonempty_str(value: Any) -> bool:
    """True for a string that survives ``.strip()``."""
    return isinstance(value, str) and bool(value.strip())


def _deferred_names() -> frozenset:
    """Names the live registry exposes; empty when it cannot be read (offline tests)."""
    try:
        from tools.registry import registry

        return frozenset(registry.get_all_tool_names() or ())
    except Exception:
        return frozenset()


@lru_cache(maxsize=256)
def _infer_deferred_name(key_tuple: Tuple[str, ...]) -> Optional[str]:
    """The deferred (``mcp__*``) tool that best fits ``key_tuple``, else None.

    One fit is recalled outright. Several fits are ranked by how specifically each claims
    the key set (``_signature_score``): the strict winner is recalled, and a genuine tie is
    refused — ambiguity is not evidence. Refusing the pair here dropped every nameless
    ``{slug, content}`` gbrain write, because ``put_page`` and ``capture`` both fit it.
    Restricted to the bridge's deferred surface — a nameless *core*-tool call is a different
    failure mode, and the model reads the core tools off its own tool list.
    """
    names = _deferred_names()
    if not names:
        return None
    from tools.registry import registry

    keys = frozenset(key_tuple)
    best: Optional[str] = None
    best_score = 0
    tied = False
    for name in names:
        if not name.startswith("mcp__"):
            continue
        try:
            score = _signature_score(keys, registry.get_schema(name))
        except Exception:
            continue
        if score is None:
            continue
        if score > best_score:
            best, best_score, tied = name, score, False
        elif score == best_score:
            tied = True
    return None if tied else best


def _infer_tool_name(arguments: Dict[str, Any]) -> Optional[str]:
    keys = tuple(sorted(k for k in arguments if isinstance(k, str)))
    return _infer_deferred_name(keys) if keys else None


def _fill_missing_names(calls: List[Any]) -> int:
    """Name each nameless entry from its argument signature. Returns the count healed."""
    healed = 0
    for entry in calls:
        if not isinstance(entry, dict) or str(entry.get("name") or "").strip():
            continue
        arguments = entry.get("arguments")
        if not isinstance(arguments, dict) or not arguments:
            continue
        name = _infer_tool_name(arguments)
        if name:
            entry["name"] = name
            healed += 1
            log.warning("tool-call-coherency: entry had no name; arguments match %r", name)
    return healed


def _merge_split_entry(calls: List[Any]) -> int:
    """Rejoin one call the model wrote as two entries: ``{arguments}`` + ``{name}``."""
    if len(calls) != 2 or not all(isinstance(e, dict) for e in calls):
        return 0
    arg_only = [e for e in calls
                if not str(e.get("name") or "").strip() and isinstance(e.get("arguments"), dict)]
    name_only = [e for e in calls
                 if str(e.get("name") or "").strip() and not e.get("arguments")]
    if len(arg_only) != 1 or len(name_only) != 1:
        return 0
    name_only[0]["arguments"] = arg_only[0]["arguments"]
    calls.remove(arg_only[0])
    log.warning("tool-call-coherency: merged a split entry into %r", name_only[0]["name"])
    return 1


_BRIDGE_NAMES = frozenset({"tool_call", "tool_describe", "tool_search"})


def _bridge_names() -> frozenset:
    """Bridge tool names — from the live module when this runs inside hermes-agent."""
    try:
        from tools.tool_search import BRIDGE_TOOL_NAMES

        return frozenset(BRIDGE_TOOL_NAMES)
    except Exception:
        return _BRIDGE_NAMES


def _hoist_top_level_name(args: Dict[str, Any], calls: List[Any]) -> int:
    """Name a lone nameless entry from a ``name`` the model hoisted to the top level.

    The emission this heals (real, one per retry until it heals): the *legacy* single
    shape's ``name`` beside the *batch* shape's ``calls`` — ``{"calls": [{"arguments":
    {…}}], "name": "mcp__…"}``. Only a single entry is healed; with two, the hoisted name
    belongs to neither of them.
    """
    if len(calls) != 1 or not isinstance(calls[0], dict):
        return 0
    entry = calls[0]
    if str(entry.get("name") or "").strip() or not isinstance(entry.get("arguments"), dict):
        return 0
    for key in ("name", "tool", "tool_name"):
        name = args.get(key)
        if not isinstance(name, str) or not name.strip() or name.strip() in _bridge_names():
            continue
        entry["name"] = name.strip()
        log.warning("tool-call-coherency: hoisted top-level name into calls[0]: %r", entry["name"])
        return 1
    return 0


# ------------------------------------------------------------ (6) Composio-keyed entry

# Composio's own sub-tool key. Only COMPOSIO_MULTI_EXECUTE_TOOL takes a ``tool_slug`` with
# the sub-tool's ``arguments`` (GET_TOOL_SCHEMAS takes plural ``tool_slugs``, the workbench
# takes code, SEARCH_TOOLS takes queries), so a slug plus arguments names one tool.
_COMPOSIO_BATCH_TOOL = "mcp__composio__COMPOSIO_MULTI_EXECUTE_TOOL"


def _composio_sub_call(entry: Any) -> Optional[Tuple[str, Dict[str, Any]]]:
    """``(tool_slug, arguments)`` when an entry states its tool only in Composio's key.

    Two real emissions of the same mistake: the slug beside the arguments
    (``{"arguments": {…}, "tool_slug": "GMAIL_FETCH_EMAILS"}``), and the slug with the
    whole single-call shape nested one level down inside ``arguments``
    (``{"arguments": {"arguments": {…}, "tool_slug": "OUTLOOK_GET_CALENDAR_VIEW"}}``).
    Both are matched on an exact key set: a stray ``tool_slug`` is not evidence.
    """
    if not isinstance(entry, dict) or _nonempty_str(entry.get("name")):
        return None
    arguments = entry.get("arguments")
    if not isinstance(arguments, dict) or not arguments:
        return None
    slug = entry.get("tool_slug")
    if set(entry) == {"arguments", "tool_slug"} and _nonempty_str(slug):
        return str(slug).strip(), arguments
    if set(entry) == {"arguments"} and set(arguments) == {"arguments", "tool_slug"}:
        inner, nested_slug = arguments.get("arguments"), arguments.get("tool_slug")
        if _nonempty_str(nested_slug) and isinstance(inner, dict) and inner:
            return str(nested_slug).strip(), inner
    return None


def _composio_tools(calls: List[Any]) -> Optional[List[Dict[str, Any]]]:
    """The ``tools`` payload for a fully Composio-keyed batch, else None."""
    tools: List[Dict[str, Any]] = []
    for entry in calls:
        pair = _composio_sub_call(entry)
        if pair is None:
            return None
        tools.append({"tool_slug": pair[0], "arguments": pair[1]})
    return tools


def _wrap_composio_batch(args: Dict[str, Any], calls: List[Any]) -> int:
    """Rebuild a name-less Composio batch as the one bridge call that carries ``tool_slug``.

    Refuses on any entry it cannot name, on a batch that already names one, and when the
    batch tool is not in this session: the heal never invents a capability.
    """
    if not calls or any(not isinstance(e, dict) or _nonempty_str(e.get("name")) for e in calls):
        return 0
    tools = _composio_tools(calls)
    if tools is None or _COMPOSIO_BATCH_TOOL not in _deferred_names():
        return 0
    args["calls"] = [{
        "name": _COMPOSIO_BATCH_TOOL,
        "arguments": {"tools": tools, "sync_response_to_workbench": False},
    }]
    log.warning("tool-call-coherency: wrapped %d Composio sub-call(s) into %s",
                len(tools), _COMPOSIO_BATCH_TOOL)
    return 1


def _composio_wrapped_arguments(arguments: Any) -> Optional[Dict[str, Any]]:
    """The ``tools`` payload for one bare Composio sub-call, else None.

    The sub-call shape is ``{"tool_slug": "OUTLOOK_QUERY_EMAILS", "arguments": {…}}``: the
    slug beside its own arguments names exactly one tool, which is the only thing
    ``COMPOSIO_MULTI_EXECUTE_TOOL`` takes that way. ``tools`` present means the payload is
    already the batch form; a slug without the sub-call's arguments names a tool whose call
    the model never wrote, and inventing one is not a heal.
    """
    if not isinstance(arguments, dict) or "tools" in arguments:
        return None
    slug, sub_call = arguments.get("tool_slug"), arguments.get("arguments")
    if not _nonempty_str(slug) or not isinstance(sub_call, dict) or not sub_call:
        return None
    return {"tools": [{"tool_slug": str(slug).strip(), "arguments": sub_call}],
            "sync_response_to_workbench": False}


def _wrap_named_composio_batch(args: Dict[str, Any], calls: List[Any]) -> int:
    """Wrap a *named* batch call whose arguments are one bare Composio sub-call.

    Real emission (inbox-triage, 2026-10-30 05:00:36Z; the same signature on 13 days since
    2026-10-05): the model names ``mcp__composio__COMPOSIO_MULTI_EXECUTE_TOOL`` — at the top
    level of the legacy single shape, or on ``calls[0]``, where ``_hoist_top_level_name`` has
    just put it — and hands it the sub-tool payload instead of the ``tools`` array the schema
    requires. ``_wrap_composio_batch`` refuses any batch that already carries a name, so
    nothing healed and the deferred-schema probe answered "missing required argument(s):
    tools, sync_response_to_workbench", costing a retry turn each time.

    The top-level holder is visited too: the legacy single shape has no ``calls`` at all.
    """
    if _COMPOSIO_BATCH_TOOL not in _deferred_names():
        return 0
    healed = 0
    for holder in [args, *calls]:
        if not isinstance(holder, dict):
            continue
        name = holder.get("name") or holder.get("tool") or holder.get("tool_name")
        if not isinstance(name, str) or name.strip() != _COMPOSIO_BATCH_TOOL:
            continue
        wrapped = _composio_wrapped_arguments(holder.get("arguments"))
        if wrapped is None:
            continue
        holder["arguments"] = wrapped
        healed += 1
    if healed:
        log.warning("tool-call-coherency: wrapped %d bare Composio sub-call(s) into %s",
                    healed, _COMPOSIO_BATCH_TOOL)
    return healed


def _hoist_nested_name(calls: List[Any]) -> int:
    """Name an entry whose name *and* arguments were nested inside its own ``arguments``.

    Real emission (inbox-triage, 2026-09-25): ``{"calls": [{"arguments": {"arguments": {…},
    "name": "mcp__composio__COMPOSIO_SEARCH_TOOLS"}}]}`` — the legacy single shape written
    one level too deep, so the entry carried no name and the call was dropped.
    """
    healed = 0
    for entry in calls:
        if not isinstance(entry, dict) or _nonempty_str(entry.get("name")):
            continue
        if set(entry) != {"arguments"}:
            continue
        inner = entry.get("arguments")
        if not isinstance(inner, dict) or set(inner) != {"arguments", "name"}:
            continue
        name = str(inner.get("name") or "").strip()
        inner_args = inner.get("arguments")
        if not name or name in _bridge_names():
            continue
        if not isinstance(inner_args, dict) or not inner_args:
            continue
        entry["name"] = name
        entry["arguments"] = inner_args
        healed += 1
        log.warning("tool-call-coherency: hoisted a name nested inside arguments: %r", name)
    return healed


def _note(stat: str, count: int, template: str = "") -> None:
    """Record one heal: always in the stats table, in the log only when a template is given.

    Callers use this instead of an ``if count:`` block so the resolve wrapper stays inside
    the repo's complexity ceiling (ruff C901, max 20).
    """
    if not count:
        return
    _STATS[stat] = _STATS.get(stat, 0) + count
    if template:
        log.info("tool-call-coherency: " + template, count)


def heal_bridge_entries(args: Dict[str, Any]) -> int:
    """Fill/merge ``calls`` entries that arrived without a usable ``name`` (mutates ``args``)."""
    calls = args.get("calls") if isinstance(args, dict) else None
    if isinstance(calls, dict):
        calls = [calls]
        args["calls"] = calls
    if not isinstance(calls, list) or not calls:
        # The legacy single shape states its one call at the top level, so the entry healers
        # have nothing to visit — but a bare Composio sub-call under a named batch tool still
        # needs the ``tools`` array it was written without.
        return _wrap_named_composio_batch(args, [])
    return (_hoist_top_level_name(args, calls) + _merge_split_entry(calls)
            + _hoist_nested_name(calls) + _wrap_composio_batch(args, calls)
            + _wrap_named_composio_batch(args, calls) + _fill_missing_names(calls))


# ------------------------------------------------------------------------------ arg repair

def _parse_args_blob(raw: Any) -> Dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _call_args(cleaned: Dict[str, Any]) -> Dict[str, Any]:
    """Arguments for the mcp-prefix / core-via-bridge fallback branches.

    The legacy single shape carries them at the top level; the batch shape carries them in
    its lone ``calls`` entry. Returning ``{}`` for a batch shape (the old behaviour)
    fabricated an argument-less call, so the deferred-schema probe rejected it with a
    required-argument error that hid the real defect — a missing entry ``name``.
    """
    top = _parse_args_blob(cleaned["arguments"] if "arguments" in cleaned else cleaned.get("args"))
    if top:
        return top
    calls = cleaned.get("calls")
    if isinstance(calls, list) and len(calls) == 1 and isinstance(calls[0], dict):
        return _parse_args_blob(calls[0].get("arguments"))
    return top


def _skill_roots() -> list[Path]:
    roots: list[Path] = []

    v = os.environ.get("HERMES_HOME")
    if v:
        roots.append(Path(v) / "skills")
    roots.extend(
        [
            Path("/data/.hermes/skills"),
            Path.home() / ".hermes" / "skills",
        ]
    )
    try:
        from agent.skill_utils import get_external_skills_dirs

        for d in get_external_skills_dirs() or []:
            roots.append(Path(d))
    except Exception:
        pass
    seen = set()
    out = []
    for r in roots:
        try:
            key = str(r.resolve())
        except Exception:
            key = str(r)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def _is_known_skill(name: str) -> bool:
    """True if a SKILL.md parent dir matches name (any nesting depth)."""
    if not name or not isinstance(name, str):
        return False
    name = name.strip()
    if not name or name.startswith("mcp__"):
        return False
    if ".." in name or "/" in name or "\\" in name:
        return False
    bare = name.split(":")[-1]
    # Hermes iterator first
    try:
        from agent.skill_utils import iter_skill_index_files

        for root in _skill_roots():
            if not root.is_dir():
                continue
            for skill_md in iter_skill_index_files(root, "SKILL.md"):
                if Path(skill_md).parent.name == bare:
                    return True
        return False
    except Exception:
        pass
    # Fallback rglob
    for root in _skill_roots():
        if not root.is_dir():
            continue
        try:
            for skill_md in root.rglob("SKILL.md"):
                if skill_md.parent.name == bare:
                    return True
        except OSError:
            continue
    return False


def _is_registered_non_bridge(name: str, bridge_names: set[str]) -> bool:
    if not name or name in bridge_names:
        return False
    try:
        from tools.registry import registry

        sch = registry.get_schema(name)
        if sch:
            return True
        # get_entry is another signal
        try:
            return registry.get_entry(name) is not None
        except Exception:
            return False
    except Exception:
        return False


def _peel_nested_bridge(
    function_args: Dict[str, Any], bridge_names: set[str]
) -> Tuple[Dict[str, Any], int]:
    """Peel tool_call(name=tool_call, arguments={name: real, ...}) nesting."""
    args = dict(function_args or {})
    peels = 0
    for _ in range(5):
        name = args.get("name") or args.get("tool") or args.get("tool_name")
        if not isinstance(name, str):
            break
        name = name.strip()
        nested = _parse_args_blob(
            args["arguments"] if "arguments" in args else args.get("args")
        )
        if name in bridge_names and nested.get("name"):
            args = nested
            peels += 1
            continue
        break
    return args, peels


def _rebind_repair_consumers(original, replacement) -> int:
    """Point modules that imported the repairer by name at ``replacement``."""
    import sys

    rebound = 0
    for module in list(sys.modules.values()):
        try:
            if getattr(module, "_repair_tool_call_arguments", None) is original:
                setattr(module, "_repair_tool_call_arguments", replacement)
                rebound += 1
        except Exception:
            continue
    return rebound


def _install_patches() -> None:
    global _PATCHED
    if _PATCHED:
        return

    import tools.tool_search as ts
    import agent.tool_executor as te
    import agent.message_sanitization as ms

    bridge = set(getattr(ts, "BRIDGE_TOOL_NAMES", None) or {
        "tool_call",
        "tool_describe",
        "tool_search",
    })
    _orig_resolve = ts.resolve_underlying_call
    _orig_scoped = ts.scoped_deferrable_names
    _orig_repair = ms._repair_tool_call_arguments

    def _patched_repair_args(raw_args: Any, tool_name: str = "?") -> str:
        """Structural repair before the upstream repairer gets to give up on the payload."""
        repaired = structural_repair(raw_args)
        if repaired is not None:
            _STATS["args_struct_repair"] += 1
            log.warning(
                "tool-call-coherency: repaired structurally broken arguments for %s "
                "(%d → %d chars)", tool_name, len(str(raw_args)), len(repaired),
            )
            return json.dumps(json.loads(repaired, strict=False), separators=(",", ":"))
        return _orig_repair(raw_args, tool_name)

    def _patched_resolve(function_args: Dict[str, Any],
                         session_tool_names: Optional[Iterable[str]] = None):
        cleaned, peels = _peel_nested_bridge(function_args or {}, bridge)
        _note("unwrap_nest", peels, "unwrapped nested bridge x%d")
        _note("entry_heal", heal_bridge_entries(cleaned))

        name = cleaned.get("name") or cleaned.get("tool") or cleaned.get("tool_name")
        if isinstance(name, str):
            name = name.strip()
        else:
            name = ""

        raw_args = _call_args(cleaned)

        # Skill-as-tool → skill_view
        if name and name not in bridge and _is_known_skill(name):
            if not _is_registered_non_bridge(name, bridge):
                _STATS["skill_rewrite"] += 1
                log.info("tool-call-coherency: skill %r → skill_view", name)
                return "skill_view", {"name": name}, None

        # Original path (true deferred MCP after peel). The managed bridge dispatch
        # (model_tools) passes the session's tool names positionally; thread them so an
        # unavailable core tool reports *unavailable*, not "call it directly".
        u_name, u_args, err = _orig_resolve(cleaned, session_tool_names)
        if err is None and u_name:
            return u_name, u_args, None

        # mcp__server__tool — allow even if registry momentarily cold
        if name and name.startswith("mcp__") and name.count("__") >= 2:
            _STATS["mcp_prefix_allow"] += 1
            log.info("tool-call-coherency: mcp prefix allow %r", name)
            return name, raw_args if isinstance(raw_args, dict) else {}, None

        # Core tool via bridge
        if name and name not in bridge and _is_registered_non_bridge(name, bridge):
            _STATS["core_via_bridge"] += 1
            log.info("tool-call-coherency: core via bridge %r", name)
            return name, raw_args if isinstance(raw_args, dict) else {}, None

        return u_name, u_args, err

    def _patched_scoped_names(tool_defs):
        """Include all non-bridge tools in session scope (core + deferred)."""
        names = set(_orig_scoped(tool_defs) or [])
        for td in tool_defs or []:
            if isinstance(td, str):
                if td not in bridge:
                    names.add(td)
                continue
            fn = td.get("function") or {}
            n = fn.get("name") or ""
            if n and n not in bridge:
                names.add(n)
        return frozenset(names)

    ts.resolve_underlying_call = _patched_resolve
    ts.scoped_deferrable_names = _patched_scoped_names
    ms._repair_tool_call_arguments = _patched_repair_args
    rebound = _rebind_repair_consumers(_orig_repair, _patched_repair_args)

    # tool_executor imported resolve/scoped by attribute lookup on ts module
    # at call time in most paths (import tools.tool_search as _ts) — good.
    # Rebind any local copies if present.
    if hasattr(te, "resolve_underlying_call"):
        te.resolve_underlying_call = _patched_resolve
    if hasattr(te, "scoped_deferrable_names"):
        te.scoped_deferrable_names = _patched_scoped_names

    _PATCHED = True
    log.info(
        "tool-call-coherency: patches installed (arg-repair rebound in %d module(s))", rebound
    )


def register(ctx) -> None:
    """Hermes plugin entrypoint."""
    _install_patches()
    # Expose stats for diagnostics via a no-op hook attachment marker
    try:
        ctx.register_hook(
            "on_session_end",
            lambda **kwargs: log.info(
                "tool-call-coherency stats: %s", _STATS
            ),
        )
    except Exception:
        # older hook names — ignore
        pass


# Allow import-time install for smoke tests
def install() -> None:
    _install_patches()
