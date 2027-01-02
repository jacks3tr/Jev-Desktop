"""Regressions for defects reported from Unbound: JD-47, JD-48, JD-51, JD-56, and JD-57."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from jev_desktop.contracts import (
    Coverage,
    DispatchMechanism,
    DriverError,
    Geometry,
    InputMode,
    Operation,
    Pause,
    Reason,
    Rect,
    UncertainEffect,
)
from jev_desktop.drivers.windows import input as native_input
from jev_desktop.drivers.windows import uia, win32
from jev_desktop.drivers.windows.native import NativeWindowsDriver
from jev_desktop.transports import mcp_stdio

# --------------------------------------------------------------------------------------
# JD-47: line breaks in Chromium fields
# --------------------------------------------------------------------------------------


class Field:
    """A text field that, like Chromium, drops a typed line feed but takes one in a set value."""

    CurrentIsReadOnly = False

    def __init__(self, framework="Chrome", multiline=True, value=""):
        self.properties = {
            uia.PROP_FRAMEWORK: framework,
            uia.PROP_ARIA_PROPERTIES: f"expanded=false;multiline={str(multiline).lower()};required=false",
        }
        self.value = value
        self.sent: list[object] = []

    def GetCurrentPropertyValue(self, prop):
        return self.value if prop == uia.PROP_VALUE else self.properties.get(prop)

    @property
    def CurrentValue(self):
        if self.value is None:
            raise OSError("value read failed")
        return self.value

    def SetValue(self, text):
        self.value = text

    def type(self, text):
        self.sent.append(text)
        self.value += text.replace("\n", "") if self.properties[uia.PROP_FRAMEWORK] == "Chrome" else text
        return len(text)

    def chord(self, codes):
        self.sent.append(tuple(codes))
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


def typing(monkeypatch, field, text, replace_existing=True):
    clicks = []
    act = native_action(monkeypatch, field, Operation.TYPE_TEXT, text=text, replace_existing=replace_existing)
    monkeypatch.setattr(native_input, "_pattern", lambda element, *_: element)
    monkeypatch.setattr(native_input, "_typing_value", lambda *_: field.value)
    monkeypatch.setattr(win32, "click_at", lambda *_: clicks.append(1) or 3)
    monkeypatch.setattr(win32, "type_unicode", field.type)
    monkeypatch.setattr(win32, "key_chord", field.chord)
    return act, clicks


@pytest.mark.parametrize("existing", ["", "old draft"])
def test_line_breaks_reach_a_chromium_composer_without_any_key_press(monkeypatch, existing):
    field = Field(value=existing)
    act, _ = typing(monkeypatch, field, "one\r\ntwo\n\nthree")
    receipt = act()
    assert receipt.dispatch_state.value == "dispatched"
    assert receipt.mechanism is DispatchMechanism.UIA_PATTERN
    assert field.value == "one\ntwo\n\nthree"
    assert not field.sent, "an editor can bind any Enter chord, Shift+Enter included, to send the draft"


@pytest.mark.parametrize(
    ("framework", "value", "value_pattern", "confirmed"),
    [
        ("Chrome", "", True, True),
        ("Chrome", "\n", True, True),
        ("Chrome", "\n\n", True, False),
        ("Chrome", "old draft", True, False),
        ("Chrome", None, True, False),
        ("Chrome", "", False, False),
        ("WPF", "", True, False),
        ("Win32", "\n", True, False),
    ],
)
def test_clearing_is_confirmed_only_by_an_empty_chromium_value(monkeypatch, framework, value, value_pattern, confirmed):
    act, _ = typing(monkeypatch, Field(framework, value=value), "")
    # An empty Chromium field's text reads as its placeholder or accessible name.
    monkeypatch.setattr(native_input, "_typing_value", lambda *_: "Message")
    if not value_pattern:
        monkeypatch.setattr(native_input, "_pattern", lambda *_: None)
    if confirmed:
        assert act().notes == ("chars=0",)
    else:
        with pytest.raises(UncertainEffect, match="has not confirmed"):
            act()


def test_clearing_is_not_confirmed_while_an_image_is_left(monkeypatch):
    act, _ = typing(monkeypatch, Field(value="\n"), "")
    monkeypatch.setattr(native_input, "_typing_value", lambda *_: "\ufffc\n")
    with pytest.raises(UncertainEffect, match="has not confirmed"):
        act()


def test_typed_text_is_never_confirmed_by_an_empty_value(monkeypatch):
    act, _ = typing(monkeypatch, Field(), "text")
    monkeypatch.setattr(native_input, "_typing_value", lambda *_: "Message")
    monkeypatch.setattr(win32, "type_unicode", len)
    with pytest.raises(UncertainEffect, match="has not confirmed"):
        act()


@pytest.mark.parametrize("empty", ["", "\n"])
def test_appended_line_breaks_fill_an_empty_chromium_field(monkeypatch, empty):
    field = Field(value=empty)
    typing(monkeypatch, field, "one\ntwo", replace_existing=False)[0]()
    assert field.value == "one\ntwo"


@pytest.mark.parametrize(
    ("field", "replace_existing"),
    [(Field(multiline=False), True), (Field(value="rich draft"), False), (None, True)],
    ids=["single-line", "append", "no-value-pattern"],
)
def test_line_breaks_are_refused_before_input_when_they_cannot_be_entered(monkeypatch, field, replace_existing):
    settable, field = field is not None, field or Field()
    before = field.value
    act, clicks = typing(monkeypatch, field, "one\ntwo", replace_existing)
    if not settable:
        monkeypatch.setattr(native_input, "_pattern", lambda *_: None)
    with pytest.raises(Pause) as paused:
        act()
    assert paused.value.reason is Reason.UNSUPPORTED_CONTROL
    assert not clicks and not field.sent and field.value == before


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


@pytest.mark.parametrize("hangs_on_read", [1, 2])
def test_a_hung_scroll_read_stops_the_wheel_or_is_reported_after_it(monkeypatch, hangs_on_read):
    reads, wheels = [], []

    def submit(_fn, **_):
        reads.append(1)
        if len(reads) >= hangs_on_read:
            raise DriverError("UI Automation call timed out; worker state unknown")
        return 0.0

    monkeypatch.setattr(uia, "wheel_reaches", lambda *_a, **_k: True)
    monkeypatch.setattr(win32, "scroll_wheel", lambda *_a, **_k: wheels.append(1) or 2)
    act = native_action(monkeypatch, None, Operation.SCROLL, NS(submit=submit), scroll={"notches": -4})
    if hangs_on_read == 1:
        with pytest.raises(DriverError, match="timed out"):
            act()
        assert not wheels
    else:
        assert "scroll position could not be read" in act().notes
        assert wheels == [1]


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
    ("ready_after", "owner", "complete", "spent"),
    [(0, 0, True, False), (2, 0, True, False), (None, 0, False, False), (None, 5, True, False), (0, 0, False, True)],
    ids=["ready", "late", "never", "owned-bubble", "query-budget-spent"],
)
def test_a_chromium_window_without_its_page_is_not_complete(monkeypatch, ready_after, owner, complete, spent):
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
    if spent:
        monkeypatch.setattr(uia, "QUERY_SECONDS", 0.0)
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
        query="menu" if spent else "",
    )
    if spent:
        assert not asked, "a page probe started after the query budget ran out"
        assert "query search time limit reached" in snapshot.truncation
        assert snapshot.coverage is Coverage.PARTIAL
        return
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
