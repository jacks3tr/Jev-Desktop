"""Regressions for defects reported from Unbound: JD-47, JD-48, JD-51, JD-56, and JD-57."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from jev_desktop.contracts import Coverage, DriverError, Geometry, InputMode, Operation, Pause, Reason, Rect
from jev_desktop.drivers.windows import input as native_input
from jev_desktop.drivers.windows import uia, win32
from jev_desktop.drivers.windows.native import NativeWindowsDriver
from jev_desktop.transports import mcp_stdio

# --------------------------------------------------------------------------------------
# JD-47: line breaks in Chromium fields
# --------------------------------------------------------------------------------------


class Field:
    """A text field that, like Chromium, drops a typed line feed and breaks lines on Shift+Enter."""

    def __init__(self, framework="Chrome", multiline=True):
        self.properties = {
            uia.PROP_FRAMEWORK: framework,
            uia.PROP_ARIA_PROPERTIES: f"expanded=false;multiline={str(multiline).lower()};required=false",
        }
        self.value = ""
        self.sent: list[object] = []

    def GetCurrentPropertyValue(self, prop):
        return self.properties.get(prop)

    def type(self, text):
        self.sent.append(text)
        self.value += text.replace("\n", "") if self.properties[uia.PROP_FRAMEWORK] == "Chrome" else text
        return len(text)

    def chord(self, codes):
        self.sent.append(tuple(codes))
        if codes == [0x10, 0x0D]:
            self.value += "\n"
        return 2


def native_action(monkeypatch, element, operation, worker=None, **request):
    rect = Rect(0, 0, 400, 400)
    handle = NS(
        element_id="el:1", element=element, operations=(operation.value,), rect=rect, hwnd=1, window_ref="win:1"
    )
    state = NS(rect=rect, focused=True, root=1, foreground_root=1)
    worker = worker or NS(submit=lambda fn, **_: fn(None))
    monkeypatch.setattr(uia, "resolve_element", lambda *_: handle)
    monkeypatch.setattr(native_input, "live_state", lambda *_: state)
    monkeypatch.setattr(native_input, "require_user_path_ready", lambda *_: rect.center())
    monkeypatch.setattr(native_input, "_hit_ok", lambda *_: True)
    monkeypatch.setattr(win32, "virtual_screen", lambda: Rect(0, 0, 1000, 1000))
    monkeypatch.setattr(win32, "cursor_position", lambda: (0, 0))
    monkeypatch.setattr(win32, "set_cursor_position", lambda *_: None)
    action = NS(
        operation=operation,
        point=None,
        element_id="el:1",
        snapshot_id="snap:1",
        mode=InputMode.USER_PATH,
        deadline_s=0.2,
        action_id="act:1",
        window_ref="win:1",
        **request,
    )
    return lambda: native_input.execute(NS(worker=worker, registry=None), action, lambda: None, NS(app_ref="app:1"))


def typing(monkeypatch, field, text):
    clicks = []
    act = native_action(monkeypatch, field, Operation.TYPE_TEXT, text=text, replace_existing=True)
    monkeypatch.setattr(native_input, "_typing_value", lambda *_: field.value)
    monkeypatch.setattr(win32, "click_at", lambda *_: clicks.append(1) or 3)
    monkeypatch.setattr(win32, "type_unicode", field.type)
    monkeypatch.setattr(win32, "key_chord", field.chord)
    return act, clicks


def test_line_breaks_survive_in_a_chromium_composer_without_a_bare_enter(monkeypatch):
    field = Field()
    act, _ = typing(monkeypatch, field, "one\r\ntwo\n\nthree")
    assert act().dispatch_state.value == "dispatched"
    assert field.value == "one\ntwo\n\nthree"
    assert (0x0D,) not in field.sent, "a bare Enter would send the draft"


def test_line_breaks_are_refused_before_input_for_a_single_line_chromium_field(monkeypatch):
    field = Field(multiline=False)
    act, clicks = typing(monkeypatch, field, "one\ntwo")
    with pytest.raises(Pause) as paused:
        act()
    assert paused.value.reason is Reason.UNSUPPORTED_CONTROL
    assert not clicks and not field.sent


def test_other_frameworks_still_receive_the_text_as_typed(monkeypatch):
    field = Field(framework="Win32")
    act, _ = typing(monkeypatch, field, "one\ntwo")
    act()
    assert field.sent[-1] == "one\ntwo"


# --------------------------------------------------------------------------------------
# JD-48: a nested scroller takes the wheel
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("nested", "moves", "point", "unchanged"),
    [
        (Rect(0, 60, 400, 400), True, (200, 8), False),  # covers every interior point; the top strip is free
        (Rect(0, 0, 400, 400), False, (200, 200), True),  # covers the whole target
        (Rect(0, 0, 0, 0), True, (200, 200), False),
    ],
)
def test_scroll_aims_past_a_nested_scroller_and_reports_no_movement(monkeypatch, nested, moves, point, unchanged):
    percent = [0.0]
    pane = NS(GetCurrentPropertyValue=lambda prop: percent[0] if prop == uia.PROP_SCROLL_Y else True)
    inner = NS(GetCurrentPropertyValue=lambda prop: prop == uia.PROP_SCROLLABLE_Y)
    worker = NS(
        submit=lambda fn, **_: fn(worker),
        element_at_point=lambda x, y: inner if nested.contains(x, y) else pane,
        automation=NS(
            CompareElements=lambda a, b: a is b,
            RawViewWalker=NS(GetParentElement=lambda element: pane if element is inner else None),
        ),
    )
    wheels = []

    def wheel(x, y, **_):
        wheels.append((x, y))
        percent[0] += 10.0 if moves else 0.0
        return 2

    monkeypatch.setattr(win32, "scroll_wheel", wheel)
    act = native_action(monkeypatch, pane, Operation.SCROLL, worker, scroll={"notches": -4})
    receipt = act()
    assert wheels == [point]
    assert ("scroll position did not change" in receipt.notes) is unchanged


# --------------------------------------------------------------------------------------
# JD-51: JSON-looking text through the MCP SDK
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ['{"a": 1}', "[1, 2]", "null", "plain", None])
def test_mcp_text_arguments_arrive_exactly_as_sent(monkeypatch, text):
    calls = []
    monkeypatch.setattr(mcp_stdio, "_call", lambda _method, params, **_: calls.append(params) or {"ok": True})
    arguments = {"operation": "TYPE_TEXT", "snapshot_id": "snap:1", "text": text, "target_description": text}
    asyncio.run(mcp_stdio.server.call_tool("desktop_act", arguments))
    assert calls[0]["action"]["text"] == text
    assert calls[0]["target_description"] == text


# --------------------------------------------------------------------------------------
# JD-56: a Chromium window before its page is exposed
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ready_after", "owner", "complete"),
    [(0, 0, True), (2, 0, True), (None, 0, False), (None, 5, True)],
    ids=["ready", "late", "never", "owned-bubble"],
)
def test_a_chromium_window_without_its_page_is_not_complete(monkeypatch, ready_after, owner, complete):
    class Node:
        def __init__(self, identity, role, name, children=()):
            self.children = children
            self.properties = {
                uia.PROP_RUNTIME_ID: [identity],
                uia.PROP_CONTROL_TYPE: role,
                uia.PROP_NAME: name,
                uia.PROP_BOUNDS: [0, 0, 100, 100],
                uia.PROP_ENABLED: True,
                uia.PROP_OFFSCREEN: False,
            }

        def GetCachedPropertyValue(self, prop):
            return self.properties.get(prop)

        GetCurrentPropertyValue = GetCachedPropertyValue

    frame = Node(2, 50000, "Close")
    root = Node(1, 50032, "App", [frame])
    asked = []

    def has_document(_root):
        asked.append(1)
        if ready_after is None or len(asked) <= ready_after:
            return False
        root.children = [frame, Node(3, 50030, "Board", [Node(4, 50000, "Main menu")])]
        return True

    worker = NS(
        has_cached_walker=True,
        element_from_handle=lambda _hwnd: root,
        children=lambda element: iter(element.children),
        has_document=has_document,
    )
    worker.submit = lambda fn, **_: fn(worker)
    monkeypatch.setattr(uia, "PAGE_SECONDS", 1.0 if ready_after is not None else 0.0)
    monkeypatch.setattr(win32, "window_rect", lambda _hwnd: Rect(0, 0, 100, 100))
    monkeypatch.setattr(win32, "window_title", lambda _hwnd: "App")
    monkeypatch.setattr(win32, "window_class", lambda _hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(win32, "window_process_id", lambda _hwnd: 7)
    monkeypatch.setattr(win32, "owner_window", lambda _hwnd: owner)
    monkeypatch.setattr(win32, "foreground_window", lambda: 1)
    monkeypatch.setattr(win32, "dpi_for_window", lambda _hwnd: 96)
    monkeypatch.setattr(win32.user32, "IsWindowVisible", lambda _hwnd: True)
    monkeypatch.setattr(win32.user32, "IsWindowEnabled", lambda _hwnd: True)
    snapshot = uia.observe(
        worker,
        uia.Registry(),
        app_ref="app:1",
        process_id=7,
        scope_windows=[("win:1", 1)],
        max_elements=50,
        max_depth=8,
        text_limit=100,
        include_invisible=False,
        geometry=Geometry(1, 0, 0, 100, 100, 96, 1.0),
    )
    assert snapshot.coverage is (Coverage.COMPLETE if complete else Coverage.PARTIAL)
    assert any("no page content is exposed" in note for note in snapshot.truncation) is not complete
    assert ("Main menu" in {element.name for element in snapshot.elements}) is (ready_after is not None)


# --------------------------------------------------------------------------------------
# JD-57: windows excluded from capture
# --------------------------------------------------------------------------------------


def test_a_window_excluded_from_capture_is_refused_not_captured(monkeypatch, tmp_path):
    rect, geometry = Rect(0, 0, 100, 100), Geometry(1, 0, 0, 100, 100, 96, 1.0)
    window = NS(window_ref="win:1", rect=rect)
    driver = NativeWindowsDriver(evidence_dir=tmp_path)
    driver._started = True
    driver.screen = NS(geometry=lambda: geometry, capture_to=lambda *_a, **_k: pytest.fail("pixels were captured"))
    monkeypatch.setattr(driver, "snapshot", lambda *_: NS(elements=[], geometry=geometry, windows=[window]))
    monkeypatch.setattr(driver, "_observe_windows", lambda _app: [window])
    monkeypatch.setattr(driver, "_scoped_windows", lambda _scope, windows: windows)
    monkeypatch.setattr(driver, "window_handle", lambda _ref: 1)
    monkeypatch.setattr(win32, "root_window", lambda hwnd: hwnd)
    monkeypatch.setattr(win32, "foreground_window", lambda: 1)
    monkeypatch.setattr(win32, "frame_rect", lambda _hwnd: rect)
    monkeypatch.setattr(win32, "enum_top_level_windows", lambda: [1])

    def excluded(_hwnd, affinity):
        affinity._obj.value = 0x11  # WDA_EXCLUDEFROMCAPTURE
        return 1

    monkeypatch.setattr(win32.user32, "GetWindowDisplayAffinity", excluded)
    with pytest.raises(DriverError, match="excludes this window from screen capture"):
        driver.capture(scope=NS(app_ref="app:1"), snapshot_id="snap:1", run_id="run:1")
