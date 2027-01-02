"""Guarded native input and control-pattern operations.

`user_path` (default) locates the control through accessibility data and then drives the
required mouse/keyboard path; `semantic` uses UI Automation control patterns and records
that mechanism. Semantic invocation is never evidence that a mouse-driven path works.

Every dispatch re-validates live state immediately before the native call: element
identity, enabled/visible flags, geometry stability, foreground ownership, modal state,
and the hit target under the intended screen point. Failures before the boundary raise
:class:`DriverError` or :class:`Pause`; failures after it raise
:class:`UncertainEffect` because the effect is unknown.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Any

import comtypes

from ...contracts import (
    ActionRequest,
    DispatchMechanism,
    DispatchState,
    DriverError,
    InputMode,
    Operation,
    Pause,
    Reason,
    Receipt,
    Rect,
    Snapshot,
    UncertainEffect,
)
from . import uia, win32

# --------------------------------------------------------------------------------------
# Key chords: only combinations the driver implements and validates
# --------------------------------------------------------------------------------------

VK_BY_NAME: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "win": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
}
for _letter in "abcdefghijklmnopqrstuvwxyz":
    VK_BY_NAME[_letter] = ord(_letter.upper())
for _digit in "0123456789":
    VK_BY_NAME[_digit] = ord(_digit)

SUPPORTED_CHORDS = {
    "ctrl+0",
    "ctrl+a",
    "ctrl+c",
    "ctrl+enter",
    "ctrl+f",
    "ctrl+f4",
    "ctrl+k",
    "ctrl+l",
    "ctrl+n",
    "ctrl+o",
    "ctrl+p",
    "ctrl+r",
    "ctrl+s",
    "ctrl+shift+c",
    "ctrl+shift+i",
    "ctrl+shift+r",
    "ctrl+shift+s",
    "ctrl+shift+t",
    "ctrl+shift+tab",
    "ctrl+shift+v",
    "ctrl+shift+z",
    "ctrl+t",
    "ctrl+tab",
    "ctrl+v",
    "ctrl+w",
    "ctrl+win+a",
    "ctrl+win+x",
    "ctrl+x",
    "ctrl+y",
    "ctrl+z",
    "alt+f4",
    "alt+tab",
    "shift+enter",
    "shift+f10",
    "shift+tab",
    "enter",
    "esc",
    "tab",
    "space",
    "f5",
    "f12",
    "up",
    "down",
    "left",
    "right",
    "home",
    "end",
    "pageup",
    "pagedown",
    "delete",
    "backspace",
}

_KEY_ALIASES = {"control": "ctrl", "return": "enter", "escape": "esc"}
_MODIFIER_ORDER = {"ctrl": 0, "alt": 1, "shift": 2, "win": 3}


def parse_chord(parts: tuple[str, ...] | list[str]) -> list[int]:
    if not parts:
        raise DriverError("hotkey requires at least one key")
    names = [_KEY_ALIASES.get(str(part).strip().lower(), str(part).strip().lower()) for part in parts]
    modifiers = [name for name in names[:-1] if name in _MODIFIER_ORDER]
    if len(modifiers) == len(names) - 1 and len(set(modifiers)) == len(modifiers):
        canonical = [*sorted(modifiers, key=_MODIFIER_ORDER.__getitem__), names[-1]]
    else:
        canonical = names
    single = "+".join(canonical)
    if single not in SUPPORTED_CHORDS:
        raise Pause(Reason.UNSUPPORTED_CONTROL, {"hotkey": single, "supported": sorted(SUPPORTED_CHORDS)})
    codes: list[int] = []
    for name in canonical:
        code = VK_BY_NAME.get(name)
        if code is None:
            raise Pause(Reason.UNSUPPORTED_CONTROL, {"hotkey": name})
        codes.append(code)
    if len(codes) > 1 and codes[-1] in {VK_BY_NAME["ctrl"], VK_BY_NAME["shift"], VK_BY_NAME["alt"]}:
        raise DriverError("modifier cannot be the final key of a chord")
    return codes


# --------------------------------------------------------------------------------------
# Live validation
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LiveState:
    rect: Rect
    enabled: bool
    offscreen: bool
    focused: bool
    window_hwnd: int
    window_enabled: bool
    foreground_root: int

    @property
    def root(self) -> int:
        return win32.root_window(self.window_hwnd)


# 0x80040201. Windows formats it as an unrelated COM+ event error ("unable to invoke any of the
# subscribers"); from UI Automation it means the provider discarded the element.
UIA_E_ELEMENTNOTAVAILABLE = -2147220991


def live_state(worker: uia.UiaWorker, handle: uia.ElementHandle) -> LiveState:
    def _read(_worker: uia.UiaWorker) -> LiveState:
        element = handle.element
        rect = uia._rect_of(element.GetCurrentPropertyValue(uia.PROP_BOUNDS))
        enabled = bool(element.GetCurrentPropertyValue(uia.PROP_ENABLED))
        offscreen = bool(element.GetCurrentPropertyValue(uia.PROP_OFFSCREEN))
        if offscreen and handle.role in uia.ROW_ROLES and not rect.is_empty:
            offscreen = not uia.point_hits_element(worker, element, *rect.center())
        focused = bool(element.GetCurrentPropertyValue(uia.PROP_FOCUSED))
        hwnd = handle.hwnd if win32.user32.IsWindow(handle.hwnd) else 0
        # A modal dialog disables the owner window: the child control keeps its own
        # WS_DISABLED clear, so the top-level window's state is what decides.
        root = win32.root_window(hwnd) if hwnd else 0
        root_enabled = bool(root) and bool(win32.user32.IsWindowEnabled(root))
        return LiveState(
            rect=rect,
            enabled=enabled and bool(hwnd) and bool(win32.user32.IsWindowEnabled(hwnd)) and root_enabled,
            offscreen=offscreen,
            focused=focused,
            window_hwnd=hwnd,
            window_enabled=root_enabled,
            foreground_root=win32.root_window(win32.foreground_window()) if win32.foreground_window() else 0,
        )

    try:
        return worker.submit(_read, timeout=10.0)
    except comtypes.COMError as exc:
        # Browsers rebuild accessibility nodes on re-render. Nothing has been sent yet, so the
        # caller can observe again instead of failing the run.
        if exc.hresult != UIA_E_ELEMENTNOTAVAILABLE:
            raise
        raise Pause(
            Reason.STALE_OBSERVATION, {"reason": "the target element no longer exists", "element": handle.element_id}
        ) from exc


def _typing_state(worker: uia.UiaWorker, handle: uia.ElementHandle) -> LiveState:
    """Live state whose `focused` also counts UIA focus inside an element the target controls."""
    state = live_state(worker, handle)
    if state.focused or not uia.focus_in_controlled(worker, handle):
        return state
    return replace(state, focused=True)


def _geometry_ok(cached: Rect, live: Rect, tolerance: int = 4) -> bool:
    return (
        not live.is_empty
        and abs(live.left - cached.left) <= tolerance
        and abs(live.top - cached.top) <= tolerance
        and abs(live.right - cached.right) <= tolerance
        and abs(live.bottom - cached.bottom) <= tolerance
    )


def _settle_geometry(
    worker: uia.UiaWorker,
    handle: uia.ElementHandle,
    state: LiveState,
    guard: Any,
    deadline_s: float,
) -> LiveState:
    """Wait briefly when an element is resizing in place (e.g. a composer settling after mount).

    Only accepts a settled rect that still overlaps the observed rect and stabilizes across two
    consecutive reads; a control that moved away or vanished still fails STALE_OBSERVATION.
    """
    if _geometry_ok(handle.rect, state.rect):
        return state
    if not state.enabled or state.offscreen or state.rect.is_empty or handle.rect.intersect(state.rect).is_empty:
        raise Pause(
            Reason.STALE_OBSERVATION,
            {"element": handle.element_id, "cached": handle.rect.to_json(), "live": state.rect.to_json()},
        )
    settle_deadline = time.monotonic() + min(0.3, max(0.0, deadline_s))
    previous = state
    while time.monotonic() < settle_deadline:
        guard()
        time.sleep(0.04)
        current = live_state(worker, handle)
        if not current.enabled or current.offscreen or current.rect.is_empty:
            previous = current
            break
        if handle.rect.intersect(current.rect).is_empty:
            previous = current
            break
        if _geometry_ok(previous.rect, current.rect):
            return current
        previous = current
    raise Pause(
        Reason.STALE_OBSERVATION,
        {"element": handle.element_id, "cached": handle.rect.to_json(), "live": previous.rect.to_json()},
    )


def _describe_hit(worker: uia.UiaWorker, x: int, y: int) -> dict[str, Any] | None:
    """Best-effort description of the control actually hit at (x, y) for occlusion diagnostics."""
    if worker is None or not hasattr(worker, "submit"):
        return None

    def _read(_worker: uia.UiaWorker) -> dict[str, Any] | None:
        element_at_point = getattr(worker, "element_at_point", None)
        if element_at_point is None:
            return None
        hit = element_at_point(x, y)
        if hit is None:
            return None
        info: dict[str, Any] = {}
        try:
            role = uia._control_type(hit)
            if role and role != "unknown":
                info["role"] = role
        except Exception:
            pass
        try:
            name = hit.GetCurrentPropertyValue(uia.PROP_NAME)
            if isinstance(name, str) and name:
                info["name"] = uia.sanitize_url_secrets(name)[:120]
        except Exception:
            pass
        try:
            cls = hit.GetCurrentPropertyValue(uia.PROP_CLASSNAME)
            if isinstance(cls, str) and cls:
                info["class"] = cls[:120]
        except Exception:
            pass
        try:
            rect = uia._rect_of(hit.GetCurrentPropertyValue(uia.PROP_BOUNDS))
            if not rect.is_empty:
                info["rect"] = rect.to_json()
        except Exception:
            pass
        return info or None

    try:
        return worker.submit(_read, timeout=3.0)
    except Exception:
        return None


SCROLL_EDGE = 8


def _scroll_points(rect: Rect, screen: Rect) -> list[tuple[int, int]]:
    """Center, interior quadrants, then edges, to get past a header, overlay, or nested scroller at center."""
    cx, cy = rect.center()
    candidates = [
        (cx, cy),
        (rect.left + max(1, rect.width // 4), rect.top + max(1, rect.height // 4)),
        (rect.left + max(1, (rect.width * 3) // 4), rect.top + max(1, rect.height // 4)),
        (rect.left + max(1, rect.width // 4), rect.top + max(1, (rect.height * 3) // 4)),
        (rect.left + max(1, (rect.width * 3) // 4), rect.top + max(1, (rect.height * 3) // 4)),
        (rect.left + SCROLL_EDGE, cy),
        (rect.right - 1 - SCROLL_EDGE, cy),
        (cx, rect.top + SCROLL_EDGE),
        (cx, rect.bottom - 1 - SCROLL_EDGE),
    ]
    seen: set[tuple[int, int]] = set()
    points: list[tuple[int, int]] = []
    for px, py in candidates:
        if (px, py) not in seen and rect.contains(px, py) and screen.contains(px, py):
            seen.add((px, py))
            points.append((px, py))
    return points


CAPTION_HIT_CODES = {8, 9, 20}  # HTMINBUTTON, HTMAXBUTTON, HTCLOSE


def _hit_ok(worker: uia.UiaWorker, handle: uia.ElementHandle, x: int, y: int) -> bool:
    return uia.hit_is_descendant_or_self(worker, handle, x, y) or _caption_button_hit(worker, handle, x, y)


def _caption_button_hit(worker: uia.UiaWorker, handle: uia.ElementHandle, x: int, y: int) -> bool:
    # Electron titleBarOverlay caption buttons are native views that a UIA point query sees
    # through to the web page beneath; the top-level window's non-client hit test is what
    # routes a click there.
    class_name = worker.submit(lambda _: uia._cached(handle.element, uia.PROP_CLASSNAME), timeout=10.0)
    if class_name != "WinCaptionButton":
        return False
    root = win32.root_window(handle.hwnd)
    return (
        win32.root_window(win32.window_from_point(x, y)) == root and win32.nc_hit_test(root, x, y) in CAPTION_HIT_CODES
    )


def require_user_path_ready(
    handle: uia.ElementHandle, state: LiveState, *, needs_keyboard: bool = False
) -> tuple[int, int]:
    """Read-only pre-dispatch guards for the user path.

    Mouse routing is proven by the hit test under the intended point (see `_hit_ok`): the
    input can only reach the intended control if that control, or its descendant, is what
    the desktop resolves at those coordinates. Keyboard routing is a different mechanism, since
    keystrokes follow the focus, so keyboard input additionally requires the target's top-level
    window to be the foreground window.
    """
    if not handle.operations:
        raise Pause(Reason.UNSUPPORTED_CONTROL, {"role": handle.role, "element": handle.element_id})
    if not state.window_hwnd:
        raise Pause(Reason.STALE_OBSERVATION, {"reason": "window is gone"})
    if not state.window_enabled:
        raise Pause(
            Reason.PERMISSION_BOUNDARY,
            {"reason": "target window is disabled (a modal dialog is likely active)"},
        )
    if not state.enabled or state.offscreen:
        raise Pause(Reason.UNSUPPORTED_CONTROL, {"reason": "target control is disabled or offscreen"})
    if needs_keyboard and state.root != state.foreground_root:
        raise Pause(
            Reason.USER_TAKEOVER,
            {"reason": "target window does not hold the keyboard focus", "foreground_root": state.foreground_root},
        )
    if not state.rect.width or not state.rect.height:
        raise Pause(Reason.STALE_OBSERVATION, {"reason": "target has no geometry"})
    screen = win32.virtual_screen()
    if not screen.contains(*state.rect.center()):
        raise Pause(Reason.STALE_OBSERVATION, {"reason": "target is off the virtual desktop"})
    return state.rect.center()


# --------------------------------------------------------------------------------------
# Patterns (semantic mode)
# --------------------------------------------------------------------------------------


PATTERN_INTERFACES: dict[str, str] = {
    "UIA_InvokePatternId": "IUIAutomationInvokePattern",
    "UIA_ValuePatternId": "IUIAutomationValuePattern",
    "UIA_TogglePatternId": "IUIAutomationTogglePattern",
    "UIA_SelectionItemPatternId": "IUIAutomationSelectionItemPattern",
    "UIA_SelectionPatternId": "IUIAutomationSelectionPattern",
    "UIA_ScrollPatternId": "IUIAutomationScrollPattern",
    "UIA_ExpandCollapsePatternId": "IUIAutomationExpandCollapsePattern",
    "UIA_TextPatternId": "IUIAutomationTextPattern",
    "UIA_WindowPatternId": "IUIAutomationWindowPattern",
}


def _pattern(element: Any, name: str, fallback: int) -> Any | None:
    """Fetch a typed control pattern; the untyped COM result has no usable methods."""
    UIA = uia.uia_module()
    pattern_id = uia.pattern_id(name, fallback)
    try:
        raw = element.GetCurrentPattern(pattern_id)
    except Exception:
        return None
    if raw is None:
        return None
    interface = getattr(UIA, PATTERN_INTERFACES[name], None)
    if interface is None:
        return raw
    try:
        return raw.QueryInterface(interface)
    except Exception:
        return None


def invoke_semantic(handle: uia.ElementHandle, request: ActionRequest) -> tuple[Any, str]:
    """Dispatch through control patterns only. Returns (pattern_name, element)."""
    element = handle.element
    if request.operation is Operation.CLICK:
        pattern = _pattern(element, "UIA_InvokePatternId", 10000)
        if pattern is not None:
            pattern.Invoke()
            return "invoke", element
        if handle.role in {"checkbox", "radiobutton"}:
            toggle = _pattern(element, "UIA_TogglePatternId", 10015)
            if toggle is not None:
                toggle.Toggle()
                return "toggle", element
        selection = _pattern(element, "UIA_SelectionItemPatternId", 10010)
        if selection is not None:
            selection.Select()
            return "selection_item", element
        raise Pause(Reason.UNSUPPORTED_CONTROL, {"reason": "no invoke-compatible pattern"})

    if request.operation is Operation.TOGGLE:
        toggle = _pattern(element, "UIA_TogglePatternId", 10015)
        if toggle is not None:
            toggle.Toggle()
            return "toggle", element
        selection = _pattern(element, "UIA_SelectionItemPatternId", 10010)
        if selection is not None:
            selection.Select()
            return "selection_item", element
        raise Pause(Reason.UNSUPPORTED_CONTROL, {"reason": "no toggle-compatible pattern"})

    if request.operation is Operation.SELECT:
        if not request.option_label:
            raise DriverError("SELECT requires an observed option label")
        selection = _pattern(element, "UIA_SelectionItemPatternId", 10010)
        if selection is not None and handle.name.strip().lower() == request.option_label.strip().lower():
            selection.Select()
            return "selection_item", element
        raise Pause(Reason.UNSUPPORTED_CONTROL, {"reason": "no selection-compatible pattern"})

    if request.operation is Operation.TYPE_TEXT:
        if request.text is None:
            raise DriverError("TYPE_TEXT requires fixture text")
        value = _pattern(element, "UIA_ValuePatternId", 10002)
        if value is None:
            raise Pause(Reason.UNSUPPORTED_CONTROL, {"reason": "no value pattern for text entry"})
        readonly = uia._cached(element, uia.PROP_VALUE_READONLY)
        if readonly:
            raise Pause(Reason.UNSUPPORTED_CONTROL, {"reason": "control is read-only"})
        text = request.text
        if not request.replace_existing:
            previous = element.GetCurrentPropertyValue(uia.PROP_VALUE)
            if not isinstance(previous, str):
                raise Pause(Reason.UNSUPPORTED_CONTROL, {"reason": "cannot append without an observed value"})
            text = previous + text
        value.SetValue(text)
        return "value", element

    if request.operation is Operation.SCROLL:
        scroll = _pattern(element, "UIA_ScrollPatternId", 10004)
        if scroll is None:
            raise Pause(Reason.UNSUPPORTED_CONTROL, {"reason": "no scroll pattern"})
        notches = _scroll_notches(request)
        horizontal = bool(request.scroll.get("horizontal"))
        UIA = uia.uia_module()
        # Same convention as the wheel: positive is up or right. A UIA increment moves down
        # (vertical) or right (horizontal), so only the vertical axis flips.
        forward = notches > 0 if horizontal else notches < 0
        step = UIA.ScrollAmount_SmallIncrement if forward else UIA.ScrollAmount_SmallDecrement
        none = UIA.ScrollAmount_NoAmount
        for _ in range(abs(notches)):
            if horizontal:
                scroll.Scroll(step, none)
            else:
                scroll.Scroll(none, step)
        return "scroll", element

    raise Pause(Reason.UNSUPPORTED_CONTROL, {"operation": request.operation.value, "mode": "semantic"})


def _scroll_notches(request: ActionRequest) -> int:
    """Wheel notches: positive scrolls up (vertical) or right (horizontal)."""
    return int(request.scroll.get("notches", request.scroll.get("amount", 3)) or 3)


# --------------------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------------------


def execute(
    driver: Any,
    request: ActionRequest,
    guard: Any,
    snapshot: Snapshot | None,
) -> Receipt:
    """Dispatch exactly one bounded action. See the module docstring for failure semantics."""
    if request.operation in {Operation.WAIT, Operation.DONE, Operation.ESCALATE}:
        raise DriverError(f"{request.operation.value} is not a native action")
    if request.operation is Operation.LAUNCH_APP:
        raise DriverError("LAUNCH_APP is executed by the broker, not the input driver")

    started = time.time()
    worker = driver.worker
    registry = driver.registry

    if request.operation is Operation.HOTKEY:
        _guard_foreground_app(driver, request, snapshot)
        codes = parse_chord(request.hotkey)
        guard()
        inserted = win32.key_chord(codes)
        return _receipt(request, DispatchMechanism.SEND_INPUT_KEYBOARD, inserted, started)

    if request.operation is Operation.FOCUS_WINDOW:
        return _focus_window(driver, request, guard, started)

    if request.point is not None:
        if snapshot is None or request.mode is not InputMode.USER_PATH or request.element_id is not None:
            raise DriverError("coordinate input requires a snapshot, user_path mode, and no element_id")
        if request.operation not in {Operation.CLICK, Operation.TOGGLE, Operation.SCROLL}:
            raise Pause(Reason.UNSUPPORTED_CONTROL, {"reason": "coordinates support click, toggle, and scroll"})
        _guard_foreground_app(driver, request, snapshot)
        x, y = driver.resolve_point(request, snapshot)
        guard()
        previous = win32.cursor_position()
        try:
            if request.operation is Operation.SCROLL:
                inserted = win32.scroll_wheel(
                    x,
                    y,
                    notches=_scroll_notches(request),
                    horizontal=bool(request.scroll.get("horizontal", False)),
                )
            else:
                inserted = win32.click_at(x, y)
        finally:
            _restore_cursor(previous, (x, y))
        return _receipt(
            request,
            DispatchMechanism.SEND_INPUT_MOUSE,
            inserted,
            started,
            notes=(f"evidence={request.point.evidence_id}", f"point={x},{y}"),
        )

    if snapshot is None:
        raise DriverError("element operations require the snapshot they were observed in")
    if not request.element_id:
        raise DriverError(f"{request.operation.value} requires an observed element")

    handle = uia.resolve_element(registry, request.element_id, request.snapshot_id, snapshot.app_ref)
    if request.operation.value not in handle.operations:
        raise Pause(
            Reason.UNSUPPORTED_CONTROL,
            {"operation": request.operation.value, "role": handle.role, "supported": list(handle.operations)},
        )

    state = live_state(worker, handle)
    if not _geometry_ok(handle.rect, state.rect):
        if request.mode is InputMode.USER_PATH and request.operation in {
            Operation.TYPE_TEXT,
            Operation.CLICK,
            Operation.TOGGLE,
            Operation.SCROLL,
        }:
            state = _settle_geometry(worker, handle, state, guard, getattr(request, "deadline_s", 1.0))
        else:
            raise Pause(
                Reason.STALE_OBSERVATION,
                {"element": handle.element_id, "cached": handle.rect.to_json(), "live": state.rect.to_json()},
            )

    if request.mode is InputMode.SEMANTIC:
        if not state.enabled or state.offscreen or not state.window_enabled:
            raise Pause(Reason.PERMISSION_BOUNDARY, {"reason": "semantic target is disabled or offscreen"})

        def dispatch_pattern(_worker):
            guard()
            return invoke_semantic(handle, request)[0]

        try:
            pattern_name = worker.submit(dispatch_pattern, timeout=request.deadline_s)
        except Pause:
            raise
        except Exception as exc:
            raise UncertainEffect(
                f"control pattern failed after dispatch boundary: {exc}", mechanism=DispatchMechanism.UIA_PATTERN
            ) from exc
        return _receipt(
            request,
            DispatchMechanism.UIA_PATTERN,
            1,
            started,
            notes=(f"pattern={pattern_name}", f"role={handle.role}"),
        )

    x, y = require_user_path_ready(handle, state)
    if request.operation is Operation.SCROLL:
        screen = win32.virtual_screen()
        horizontal = bool(request.scroll.get("horizontal"))
        hits = (pt for pt in _scroll_points(state.rect, screen) if _hit_ok(worker, handle, *pt))
        hit_point = next(hits, None)
        if hit_point is not None and not uia.wheel_reaches(worker, handle, *hit_point, horizontal=horizontal):
            hit_point = next(
                (pt for pt in hits if uia.wheel_reaches(worker, handle, *pt, horizontal=horizontal)), hit_point
            )
        if hit_point is None:
            detail: dict[str, Any] = {
                "reason": "the point under the target is covered by a different control",
                "point": [x, y],
            }
            covered_by = _describe_hit(worker, x, y)
            if covered_by:
                detail["covered_by"] = covered_by
            raise Pause(Reason.STALE_OBSERVATION, detail)
        x, y = hit_point
    elif not _hit_ok(worker, handle, x, y):
        detail = {
            "reason": "the point under the target is covered by a different control",
            "point": [x, y],
        }
        covered_by = _describe_hit(worker, x, y)
        if covered_by:
            detail["covered_by"] = covered_by
        raise Pause(Reason.STALE_OBSERVATION, detail)

    if request.operation in {Operation.CLICK, Operation.TOGGLE}:
        guard()
        previous = win32.cursor_position()
        try:
            inserted = win32.click_at(x, y)
        except DriverError as exc:
            raise UncertainEffect(
                f"mouse dispatch failed: {exc}", mechanism=DispatchMechanism.SEND_INPUT_MOUSE
            ) from exc
        finally:
            _restore_cursor(previous, (x, y))
        return _receipt(request, DispatchMechanism.SEND_INPUT_MOUSE, inserted, started, notes=(f"point={x},{y}",))

    if request.operation is Operation.SCROLL:
        notches = _scroll_notches(request)
        # A provider that hangs here raises before any input.
        before = uia.scroll_percent(worker, handle, horizontal=horizontal)
        guard()
        previous = win32.cursor_position()
        try:
            inserted = win32.scroll_wheel(x, y, notches=notches, horizontal=horizontal)
        except DriverError as exc:
            raise UncertainEffect(
                f"wheel dispatch failed: {exc}", mechanism=DispatchMechanism.SEND_INPUT_MOUSE
            ) from exc
        finally:
            _restore_cursor(previous, (x, y))
        scroll_notes = [f"point={x},{y}", f"notches={notches}"]
        if before is not None and (problem := _scroll_problem(worker, handle, before, horizontal=horizontal)):
            scroll_notes.append(problem)
        return _receipt(request, DispatchMechanism.SEND_INPUT_MOUSE, inserted, started, notes=tuple(scroll_notes))

    if request.operation is Operation.SELECT:
        if not request.option_label:
            raise DriverError("SELECT requires an observed option label")
        option = _observed_option(driver, snapshot, handle, request.option_label)
        if option is None:
            raise Pause(
                Reason.UNSUPPORTED_CONTROL,
                {"reason": "no enabled observed option with this label belongs to the control"},
            )
        option_handle, option_state, reachable = option
        if not reachable:
            return _select_by_pattern(worker, handle, option_handle, request, guard, started)
        select_notes: tuple[str, ...]
        ox, oy = option_state.rect.center()
        guard()
        previous = win32.cursor_position()
        try:
            if not option_state.enabled or option_state.offscreen:
                raise Pause(Reason.UNSUPPORTED_CONTROL, {"reason": "option is not selectable"})
            inserted = win32.click_at(ox, oy)
            select_notes = ("observed option selected", f"point={ox},{oy}")
        except DriverError as exc:
            raise UncertainEffect(
                f"selection dispatch failed: {exc}", mechanism=DispatchMechanism.SEND_INPUT_MOUSE
            ) from exc
        finally:
            _restore_cursor(previous, (ox, oy))
        _verify_selection(worker, handle, request, guard, started, DispatchMechanism.SEND_INPUT_MOUSE)
        return _receipt(request, DispatchMechanism.SEND_INPUT_MOUSE, inserted, started, notes=select_notes)

    if request.operation is Operation.TYPE_TEXT:
        if request.text is None:
            raise DriverError("TYPE_TEXT requires fixture text")
        # Multi-line Win32 edits read back CRLF for every typed "\n".
        expected = _newlines(request.text)
        value_pattern = _line_break_pattern(worker, handle, request) if "\n" in expected else None
        mechanism = DispatchMechanism.SEND_INPUT_KEYBOARD
        guard()
        previous = win32.cursor_position()
        try:
            inserted = win32.click_at(x, y)
        except DriverError as exc:
            raise UncertainEffect(f"focus click failed: {exc}", mechanism=DispatchMechanism.SEND_INPUT_MOUSE) from exc
        try:
            focus = _typing_state(worker, handle)
            focus_deadline = time.monotonic() + min(0.5, max(0.0, request.deadline_s))
            while not focus.focused and time.monotonic() < focus_deadline:
                guard()
                time.sleep(0.025)
                focus = _typing_state(worker, handle)
            if not focus.focused:
                raise UncertainEffect(
                    "click was dispatched but the control did not take focus; no text was typed",
                    mechanism=DispatchMechanism.SEND_INPUT_MOUSE,
                )
            if focus.root != focus.foreground_root:
                raise UncertainEffect(
                    "focus changed after the click; no text was typed",
                    mechanism=DispatchMechanism.SEND_INPUT_MOUSE,
                )
            guard()
            if request.replace_existing and value_pattern is None:
                # Real fields arrive prefilled or with placeholder text selected. Typing over
                # the selection is what a person does; appending silently produces values like
                # "*.txtC:\\path\\file.txt" that no dialog accepts.
                inserted += win32.key_chord([VK_BY_NAME["ctrl"], VK_BY_NAME["home"]])
                inserted += win32.key_chord([VK_BY_NAME["ctrl"], VK_BY_NAME["shift"], VK_BY_NAME["end"]])
            guard()
            if request.replace_existing and not request.text:
                inserted += win32.key_chord([VK_BY_NAME["delete"]])
            elif value_pattern is not None:
                mechanism = DispatchMechanism.UIA_PATTERN
                worker.submit(lambda _: value_pattern.SetValue(expected), timeout=request.deadline_s)
                inserted += 1
            else:
                inserted += win32.type_unicode(request.text)
        except UncertainEffect:
            raise
        except BaseException as exc:
            raise UncertainEffect(f"text dispatch failed: {exc}", mechanism=mechanism) from exc
        finally:
            _restore_cursor(previous, (x, y))
        type_notes = [f"chars={len(request.text)}"]
        approved_window = registry.windows.get(handle.window_ref) if registry is not None else None
        mono_deadline = time.monotonic() + max(0.0, request.deadline_s - max(0.0, time.time() - started))
        poll_s = 0.01
        confirm = request.replace_existing or value_pattern is not None
        try:
            observed = _typing_value(worker, handle, approved_window)
            if observed is None and confirm:
                raise UncertainEffect(
                    "text was dispatched but the field has no readable confirmation; inspect before retrying",
                    mechanism=mechanism,
                )
            while confirm and observed is not None and not _confirmed(worker, handle, observed, expected):
                if time.monotonic() >= mono_deadline:
                    raise UncertainEffect(
                        "text was dispatched but the field has not confirmed it; inspect before retrying",
                        mechanism=mechanism,
                    )
                guard()
                time.sleep(poll_s)
                poll_s = min(0.04, poll_s * 1.5)
                observed = _typing_value(worker, handle, approved_window)
                if observed is None:
                    raise UncertainEffect(
                        "text was dispatched but readback became unavailable; inspect before retrying",
                        mechanism=mechanism,
                    )
        except UncertainEffect:
            raise
        except BaseException as exc:
            raise UncertainEffect(
                f"text was dispatched but readback failed: {exc}",
                mechanism=mechanism,
            ) from exc
        if observed is not None and not _confirmed(worker, handle, observed, expected):
            type_notes.append("observed value differs from dispatched text")
        return _receipt(request, mechanism, inserted, started, notes=tuple(type_notes))

    raise Pause(Reason.UNSUPPORTED_CONTROL, {"operation": request.operation.value})


def _restore_cursor(previous: tuple[int, int], placed: tuple[int, int]) -> None:
    """Put the pointer back only if it is still where the injected input left it.

    A person who moved the mouse meanwhile keeps the pointer where they put it.
    """
    try:
        if win32.cursor_position() == placed:
            win32.set_cursor_position(*previous)
    except DriverError:  # no readable cursor (another desktop has the input): leave it
        pass


def _scroll_problem(worker: uia.UiaWorker, handle: uia.ElementHandle, before: float, *, horizontal: bool) -> str | None:
    """Wait briefly for the scroll position to leave `before`; the wheel was already sent, so never raise."""
    deadline = time.monotonic() + 0.5
    while True:
        try:
            position = uia.scroll_percent(worker, handle, horizontal=horizontal)
        except DriverError:
            position = None
        if position is None:
            return "scroll position could not be read"
        if position != before:
            return None
        if time.monotonic() >= deadline:
            return "scroll position did not change"
        time.sleep(0.04)


def _line_break_pattern(worker: uia.UiaWorker, handle: uia.ElementHandle, request: ActionRequest) -> Any | None:
    """The value pattern that enters line breaks in a Chromium field; None for other frameworks.

    Chromium discards a typed line feed, and any Enter chord can submit: an editor is free to bind
    Shift+Enter to send or run. Setting the value fires no key events.
    """
    multiline = uia.chromium_multiline(worker, handle)
    if multiline is None:
        return None
    if not multiline:
        raise Pause(
            Reason.UNSUPPORTED_CONTROL, {"reason": "the text has line breaks but the field takes a single line"}
        )

    def read(_worker: uia.UiaWorker) -> tuple[Any | None, Any]:
        pattern = _pattern(handle.element, "UIA_ValuePatternId", 10002)
        if pattern is None or pattern.CurrentIsReadOnly:
            return None, None
        return pattern, handle.element.GetCurrentPropertyValue(uia.PROP_VALUE)

    pattern, current = worker.submit(read, timeout=10.0)
    if pattern is None:
        raise Pause(Reason.UNSUPPORTED_CONTROL, {"reason": "the field does not accept text with line breaks"})
    # An empty rich editor still reports the line break of its one blank paragraph.
    if not request.replace_existing and (not isinstance(current, str) or current.strip("\n")):
        # Rewriting the existing text to append to it would drop its formatting and mentions.
        raise Pause(
            Reason.UNSUPPORTED_CONTROL,
            {"reason": "text with line breaks cannot be appended to existing text; replace the whole text"},
        )
    return pattern


def _newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _confirmed(worker: uia.UiaWorker, handle: uia.ElementHandle, observed: str, expected: str) -> bool:
    return _newlines(observed) == expected or (not expected and _chromium_empty(worker, handle))


def _chromium_empty(worker: uia.UiaWorker, handle: uia.ElementHandle) -> bool:
    """Whether a Chromium field is empty, which its text cannot show.

    The text pattern of an empty field returns its placeholder or accessible name. The value
    pattern returns nothing, or the line break of a rich editor's one blank paragraph. Reading
    the pattern, not the property, makes a failed read raise instead of looking empty.
    """

    def read(_worker: uia.UiaWorker) -> bool:
        if handle.element.GetCurrentPropertyValue(uia.PROP_FRAMEWORK) != "Chrome":
            return False
        pattern = _pattern(handle.element, "UIA_ValuePatternId", 10002)
        return pattern is not None and pattern.CurrentValue in ("", "\n")

    try:
        return worker.submit(read, timeout=10.0)
    except Exception:
        return False


def _receipt(
    request: ActionRequest,
    mechanism: DispatchMechanism,
    inserted: int,
    started: float,
    notes: tuple[str, ...] = (),
) -> Receipt:
    return Receipt(
        action_id=request.action_id,
        dispatch_state=DispatchState.DISPATCHED,
        mechanism=mechanism,
        inserted_events=int(inserted),
        started_at=started,
        finished_at=time.time(),
        target={"element_id": request.element_id, "window_ref": request.window_ref},
        notes=notes,
    )


def _guard_foreground_app(driver: Any, request: ActionRequest, snapshot: Snapshot | None) -> None:
    """A chord must never leak into an application outside the approved scope."""
    foreground = win32.foreground_window()
    if not foreground:
        raise Pause(Reason.USER_TAKEOVER, {"reason": "no foreground window"})
    root = win32.root_window(foreground)
    handle = driver.registry.windows.get(request.window_ref or "")
    if (
        handle is None
        or root != win32.root_window(handle.hwnd)
        or snapshot is None
        or handle.app_ref != snapshot.app_ref
        or request.window_ref not in {window.window_ref for window in snapshot.windows}
    ):
        raise Pause(
            Reason.USER_TAKEOVER,
            {"reason": "foreground window is outside the approved application", "root": root},
        )


def _focus_window(driver: Any, request: ActionRequest, guard: Any, started: float) -> Receipt:
    handle = driver.registry.windows.get(request.window_ref or "")
    if handle is None:
        raise Pause(Reason.STALE_OBSERVATION, {"reason": "unknown window reference"})
    if not win32.user32.IsWindow(handle.hwnd):
        raise Pause(Reason.STALE_OBSERVATION, {"reason": "window no longer exists"})
    if not win32.user32.IsWindowEnabled(handle.hwnd):
        raise Pause(Reason.PERMISSION_BOUNDARY, {"reason": "window is disabled"})
    guard()
    activated = win32.activate_window(handle.hwnd)
    if not activated:
        # Windows refuses SetForegroundWindow to a background process while another application
        # owns the foreground. No input was sent, so trying again later is safe.
        raise Pause(
            Reason.USER_TAKEOVER,
            {
                "reason": "Windows kept another window in the foreground; no input was sent",
                "foreground_process": _foreground_process(),
                "resumable": True,
            },
        )
    return _receipt(
        request,
        DispatchMechanism.NONE,
        int(activated),
        started,
        notes=("window activation, no synthetic input",),
    )


def _foreground_process() -> str | None:
    foreground = win32.foreground_window()
    if not foreground:
        return None
    try:
        return win32.process_image_path(win32.window_process_id(foreground)).rsplit("\\", 1)[-1]
    except DriverError:  # elevated or protected processes refuse the query
        return None


def _observed_option(
    driver: Any, snapshot: Snapshot, handle: uia.ElementHandle, label: str
) -> tuple[uia.ElementHandle, LiveState, bool] | None:
    """Select only an unambiguous option belonging to the requested container.

    The flag says whether the pointer route to the option is proven; an option with a proven
    route is preferred over one that only its selection pattern can reach.
    """
    wanted = label.strip().lower()
    reachable: list[tuple[uia.ElementHandle, LiveState, bool]] = []
    unreachable: list[tuple[uia.ElementHandle, LiveState, bool]] = []
    for element in snapshot.elements:
        if not element.name:
            continue
        if element.name.strip().lower() != wanted:
            continue
        candidate = driver.registry.elements.get(element.element_id)
        if (
            candidate is None
            or not candidate.visible
            or element.role not in {"listitem", "treeitem", "tabitem", "dataitem", "radiobutton"}
        ):
            continue
        try:
            if not uia.selection_belongs_to(driver.worker, candidate, handle):
                continue
            state = live_state(driver.worker, candidate)
        except Exception:
            continue
        if not state.enabled:
            continue
        if (
            not state.rect.is_empty
            and not state.offscreen
            and _geometry_ok(candidate.rect, state.rect)
            and _hit_ok(driver.worker, candidate, *state.rect.center())
        ):
            reachable.append((candidate, state, True))
        else:
            unreachable.append((candidate, state, False))
    for options in (reachable, unreachable):
        if len(options) > 1:
            raise Pause(Reason.NO_APPROPRIATE_TARGET, {"detail": "ambiguous options in selection container"})
        if options:
            return options[0]
    return None


def _select_by_pattern(
    worker: uia.UiaWorker,
    container: uia.ElementHandle,
    option: uia.ElementHandle,
    request: ActionRequest,
    guard: Any,
    started: float,
) -> Receipt:
    """Choose an option the pointer cannot be proven to reach, then verify the container's value.

    Chromium's native select options report the select's own bounds or live in a separate
    popup window, so no hit test can prove a click on them.
    """
    selection = worker.submit(lambda _: _pattern(option.element, "UIA_SelectionItemPatternId", 10010), timeout=10.0)
    if selection is None:
        raise Pause(Reason.UNSUPPORTED_CONTROL, {"reason": "the option has no selection pattern"})
    guard()
    try:
        worker.submit(lambda _: selection.Select(), timeout=request.deadline_s)
    except Exception as exc:
        raise UncertainEffect(
            f"selection pattern failed after dispatch boundary: {exc}", mechanism=DispatchMechanism.UIA_PATTERN
        ) from exc
    _verify_selection(worker, container, request, guard, started, DispatchMechanism.UIA_PATTERN)
    return _receipt(
        request,
        DispatchMechanism.UIA_PATTERN,
        1,
        started,
        notes=("pattern=selection_item", "option pointer route unproven"),
    )


def _verify_selection(
    worker: uia.UiaWorker,
    handle: uia.ElementHandle,
    request: ActionRequest,
    guard: Any,
    started: float,
    mechanism: DispatchMechanism,
) -> None:
    # Web selects commit asynchronously, so the first read can still hold the previous value.
    expected = (request.option_label or "").strip().lower()
    deadline = time.monotonic() + max(0.0, request.deadline_s - (time.time() - started))
    value = _live_value(worker, handle)
    while value is not None and value.strip().lower() != expected:
        if time.monotonic() >= deadline:
            raise UncertainEffect("selection was dispatched but the observed value does not match", mechanism=mechanism)
        guard()
        time.sleep(0.01)
        value = _live_value(worker, handle)


def _typing_value(
    worker: uia.UiaWorker, handle: uia.ElementHandle, approved_window: uia.WindowHandle | None
) -> str | None:
    def _read(_worker: uia.UiaWorker) -> str | None:
        element = handle.element
        # Never ask either a text pattern or the native control for password contents.
        if element.GetCurrentPropertyValue(uia.PROP_PASSWORD) is not False:
            return None
        pattern = _pattern(element, "UIA_TextPatternId", 10014)
        if pattern is not None:
            try:
                text = pattern.DocumentRange.GetText(-1)
                if isinstance(text, str):
                    return text
            except Exception:
                pass

        def _native_target() -> int | None:
            if approved_window is None:
                return None
            hwnd = element.GetCurrentPropertyValue(uia.PROP_NATIVE_HANDLE)
            if not isinstance(hwnd, int) or not hwnd or hwnd != handle.hwnd or not win32.user32.IsWindow(hwnd):
                return None
            if not win32.user32.IsWindow(approved_window.hwnd):
                return None
            if (
                win32.root_window(hwnd) != approved_window.hwnd
                or win32.root_window(approved_window.hwnd) != approved_window.hwnd
            ):
                return None
            pid = approved_window.process_id
            if (
                element.GetCurrentPropertyValue(uia.PROP_PROCESS_ID) != pid
                or win32.window_process_id(hwnd) != pid
                or win32.window_process_id(approved_window.hwnd) != pid
            ):
                return None
            name = win32.window_class(hwnd)
            if name != "Edit" and not name.startswith("WindowsForms10.EDIT."):
                return None
            return hwnd

        hwnd = _native_target()
        if hwnd is not None:
            text = win32.edit_text(hwnd)
            if text is not None and _native_target() == hwnd:
                return text
        value = element.GetCurrentPropertyValue(uia.PROP_VALUE)
        if not isinstance(value, str) or not value:
            value = element.GetCurrentPropertyValue(uia.PROP_LEGACY_VALUE)
        return value if isinstance(value, str) else None

    try:
        return worker.submit(_read, timeout=10.0)
    except Exception:
        return None


def _live_value(worker: uia.UiaWorker, handle: uia.ElementHandle) -> str | None:
    def _read(_worker: uia.UiaWorker) -> str | None:
        try:
            value = handle.element.GetCurrentPropertyValue(uia.PROP_VALUE)
            if not isinstance(value, str) or not value:
                value = handle.element.GetCurrentPropertyValue(uia.PROP_LEGACY_VALUE)
        except Exception:
            return None
        return value if isinstance(value, str) else None

    try:
        return worker.submit(_read, timeout=10.0)
    except Exception:
        return None
