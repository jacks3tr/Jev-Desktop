"""Windows driver edge cases exercised with fakes: no desktop input, COM, or system settings."""

import multiprocessing
import multiprocessing.spawn
import os
import sys
from types import SimpleNamespace as NS

import pytest

from jev_desktop.contracts import (
    Capture,
    ContractError,
    Coverage,
    DispatchMechanism,
    DriverError,
    EvidenceRef,
    Geometry,
    InputMode,
    Operation,
    Pause,
    Reason,
    Rect,
    ScreenshotPoint,
    UncertainEffect,
)
from jev_desktop.drivers import windows as windows_driver
from jev_desktop.drivers.windows import capture, identity, uia, win32
from jev_desktop.drivers.windows import input as native_input
from jev_desktop.drivers.windows.native import NativeWindowsDriver


@pytest.fixture
def no_send_input(monkeypatch):
    def refuse(*_args):
        raise AssertionError("SendInput must not be reached")

    monkeypatch.setattr(win32.user32, "SendInput", refuse)


def _click_flags(monkeypatch, *, swapped, button="left"):
    sent = []
    monkeypatch.setattr(win32.user32, "GetSystemMetrics", lambda index: int(swapped) if index == 23 else 0)
    monkeypatch.setattr(win32, "normalize_absolute", lambda x, y: (x, y))
    monkeypatch.setattr(win32, "_send", lambda events: sent.extend(events) or len(events))
    win32.click_at(1, 2, button=button)
    return [event.mi.dwFlags for event in sent[1:]]


def test_click_maps_logical_buttons_through_swapped_mouse_buttons(monkeypatch, no_send_input):
    left = [win32.MOUSEEVENTF_LEFTDOWN, win32.MOUSEEVENTF_LEFTUP]
    right = [win32.MOUSEEVENTF_RIGHTDOWN, win32.MOUSEEVENTF_RIGHTUP]
    assert _click_flags(monkeypatch, swapped=False) == left
    assert _click_flags(monkeypatch, swapped=True) == right
    assert _click_flags(monkeypatch, swapped=True, button="right") == left
    assert _click_flags(monkeypatch, swapped=True, button="middle") == [
        win32.MOUSEEVENTF_MIDDLEDOWN,
        win32.MOUSEEVENTF_MIDDLEUP,
    ]


@pytest.mark.parametrize("flags", [win32.MOUSEEVENTF_LEFTDOWN, win32.MOUSEEVENTF_WHEEL])
def test_held_modifier_blocks_mouse_batches(monkeypatch, no_send_input, flags):
    monkeypatch.setattr(win32, "key_down", lambda vk: vk == 0x11)
    monkeypatch.setattr(win32, "normalize_absolute", lambda x, y: (x, y))
    with pytest.raises(Pause) as paused:
        win32._send_batch([win32._mouse_input(flags, 1, 1)])
    assert paused.value.reason is Reason.USER_TAKEOVER


def test_wheel_positive_notches_scroll_up_and_right(monkeypatch, no_send_input):
    sent = []
    monkeypatch.setattr(win32, "normalize_absolute", lambda x, y: (x, y))
    monkeypatch.setattr(win32, "_send", lambda events: sent.extend(events) or len(events))
    win32.scroll_wheel(0, 0, notches=3)
    win32.scroll_wheel(0, 0, notches=-1, horizontal=True)
    assert (sent[1].mi.dwFlags, sent[1].mi.mouseData) == (win32.MOUSEEVENTF_WHEEL, 360)
    assert (sent[3].mi.dwFlags, sent[3].mi.mouseData) == (win32.MOUSEEVENTF_HWHEEL, (-120) & 0xFFFFFFFF)


def test_destroyed_window_is_not_top_level(monkeypatch):
    monkeypatch.setattr(win32.user32, "GetAncestor", lambda *_: None)
    assert win32.is_top_level(1234) is False


def _stable_windows(monkeypatch, vanished):
    def rect(hwnd):
        if hwnd in vanished:
            raise DriverError("GetWindowRect failed (1400)")
        return Rect(0, 0, 100, 100)

    monkeypatch.setattr(win32, "window_rect", rect)
    monkeypatch.setattr(win32, "window_process_id", lambda _hwnd: 7)
    monkeypatch.setattr(win32, "is_top_level", lambda _hwnd: True)
    monkeypatch.setattr(win32, "is_owned_popup", lambda _hwnd: False)
    monkeypatch.setattr(win32, "is_cloaked", lambda _hwnd: False)
    monkeypatch.setattr(win32, "owner_window", lambda _hwnd: 0)
    monkeypatch.setattr(win32, "foreground_window", lambda: 0)
    monkeypatch.setattr(win32, "window_title", lambda _hwnd: "title")
    monkeypatch.setattr(win32, "window_class", lambda _hwnd: "class")
    monkeypatch.setattr(win32, "dpi_for_window", lambda _hwnd: 96)
    monkeypatch.setattr(win32.user32, "IsWindowVisible", lambda _hwnd: True)
    monkeypatch.setattr(win32.user32, "IsWindowEnabled", lambda _hwnd: True)


def test_discovery_skips_a_window_that_closes_mid_enumeration(monkeypatch):
    _stable_windows(monkeypatch, vanished={2})
    registry = uia.Registry()
    windows = uia.discover_windows(registry, app_ref="app", process_ids={7}, handles=[1, 2])
    assert [registry.windows[window.window_ref].hwnd for window in windows] == [1]


class _Element:
    def __init__(self, name):
        self.values = {uia.PROP_CONTROL_TYPE: 50000, uia.PROP_NAME: name, uia.PROP_BOUNDS: (0, 0, 10, 10)}

    def GetCachedPropertyValue(self, prop):
        return self.values.get(prop)


class _ObservedElement:
    def __init__(self, runtime_id, role, name, rect, *, parent=None, props=None):
        self.parent = parent
        self.values = {
            uia.PROP_RUNTIME_ID: [runtime_id],
            uia.PROP_CONTROL_TYPE: role,
            uia.PROP_NAME: name,
            uia.PROP_BOUNDS: [rect.left, rect.top, rect.width, rect.height],
            uia.PROP_ENABLED: True,
            uia.PROP_OFFSCREEN: False,
            **(props or {}),
        }

    def GetCachedPropertyValue(self, prop):
        return self.values.get(prop)

    def GetCurrentPropertyValue(self, prop):
        return self.values.get(prop)


def _observation_worker(root, control_children):
    raw = NS(GetParentElement=lambda element: element.parent)
    worker = NS(
        automation=NS(RawViewWalker=raw, CompareElements=lambda left, right: left is right),
        has_cached_walker=True,
        element_from_handle=lambda _hwnd: root,
        focused_element=lambda _hwnd: None,
        children=lambda element: iter(control_children.get(element, ())),
    )
    worker.submit = lambda fn, **_: fn(worker)
    return worker


def _observe_fake_tree(monkeypatch, worker):
    _stable_windows(monkeypatch, vanished=set())
    monkeypatch.setattr(win32, "foreground_window", lambda: 1)
    return uia.observe(
        worker,
        uia.Registry(),
        app_ref="app",
        process_id=7,
        scope_windows=[("win:1", 1)],
        max_elements=50,
        max_depth=8,
        text_limit=100,
        include_invisible=False,
        geometry=Geometry(1, 0, 0, 100, 100, 96, 1.0),
    )


def test_observation_surfaces_a_raw_scroll_ancestor_once(monkeypatch):
    def refuse_selection_lookup(*_args):
        raise AssertionError("ordinary controls must not resolve a selection container")

    monkeypatch.setattr(uia, "_selection_container_id", refuse_selection_lookup)
    root = _ObservedElement(1, 50026, "root", Rect(0, 0, 100, 100))
    sidebar = _ObservedElement(
        2,
        50026,
        "",
        Rect(0, 10, 30, 90),
        parent=root,
        props={uia.AVAILABILITY["scroll"]: True},
    )
    scroll_item = {uia.AVAILABILITY["scrollitem"]: True}
    first = _ObservedElement(3, 50000, "First room", Rect(1, 12, 29, 30), parent=sidebar, props=scroll_item)
    second = _ObservedElement(4, 50000, "Second room", Rect(1, 31, 29, 49), parent=sidebar, props=scroll_item)
    snapshot = _observe_fake_tree(monkeypatch, _observation_worker(root, {root: (first, second)}))

    scroll_targets = [element for element in snapshot.elements if "SCROLL" in element.operations]
    assert [(element.role, element.name, element.rect) for element in scroll_targets] == [
        ("group", "", Rect(0, 10, 30, 90))
    ]


def test_observation_links_an_option_to_its_selection_container(monkeypatch):
    root = _ObservedElement(1, 50026, "root", Rect(0, 0, 100, 100))
    combo = _ObservedElement(
        2,
        50003,
        "Shell commands policy",
        Rect(10, 10, 80, 30),
        parent=root,
        props={uia.AVAILABILITY["selection"]: True, uia.AVAILABILITY["expandcollapse"]: True},
    )
    popup = _ObservedElement(4, 50008, "", Rect(10, 31, 80, 70), parent=combo)
    unknown_owner = NS(QueryInterface=lambda _interface: popup)
    option = _ObservedElement(
        3,
        50007,
        "Ask every time",
        Rect(10, 31, 80, 50),
        parent=popup,
        props={uia.AVAILABILITY["selectionitem"]: True, uia.PROP_SELECTED: False, 30080: unknown_owner},
    )
    monkeypatch.setattr(uia, "uia_module", lambda: NS(IUIAutomationElement=object()))
    snapshot = _observe_fake_tree(monkeypatch, _observation_worker(root, {root: (combo, option)}))

    observed_combo = next(element for element in snapshot.elements if element.name == combo.values[uia.PROP_NAME])
    observed_option = next(element for element in snapshot.elements if element.name == option.values[uia.PROP_NAME])
    assert observed_option.state["selection_container_id"] == observed_combo.element_id
    repeated = _observe_fake_tree(monkeypatch, _observation_worker(root, {root: (combo, option)}))
    repeated_option = next(element for element in repeated.elements if element.name == option.values[uia.PROP_NAME])
    assert observed_option.state["control_id"] == repeated_option.state["control_id"]
    assert observed_option.state["selection_container_control_id"] == observed_combo.state["control_id"]
    assert snapshot.fingerprint == repeated.fingerprint

    option.values[uia.PROP_SELECTED] = True
    changed = _observe_fake_tree(monkeypatch, _observation_worker(root, {root: (combo, option)}))
    assert changed.fingerprint != snapshot.fingerprint


def test_observation_fingerprint_ignores_remounted_control_identity(monkeypatch):
    def observe(runtime_offset):
        root = _ObservedElement(runtime_offset + 1, 50026, "root", Rect(0, 0, 100, 100))
        combo = _ObservedElement(
            runtime_offset + 2,
            50003,
            "Shell commands policy",
            Rect(10, 10, 80, 30),
            parent=root,
            props={uia.AVAILABILITY["selection"]: True, uia.AVAILABILITY["expandcollapse"]: True},
        )
        popup = _ObservedElement(runtime_offset + 4, 50008, "", Rect(10, 31, 80, 70), parent=combo)
        unknown_owner = NS(QueryInterface=lambda _interface: popup)
        option = _ObservedElement(
            runtime_offset + 3,
            50007,
            "Ask every time",
            Rect(10, 31, 80, 50),
            parent=popup,
            props={uia.AVAILABILITY["selectionitem"]: True, uia.PROP_SELECTED: False, 30080: unknown_owner},
        )
        return _observe_fake_tree(monkeypatch, _observation_worker(root, {root: (combo, option)}))

    monkeypatch.setattr(uia, "uia_module", lambda: NS(IUIAutomationElement=object()))
    before = observe(0)
    remounted = observe(100)
    before_option = next(element for element in before.elements if element.name == "Ask every time")
    remounted_option = next(element for element in remounted.elements if element.name == "Ask every time")

    assert before_option.state["control_id"] != remounted_option.state["control_id"]
    assert (
        before_option.state["selection_container_control_id"]
        != remounted_option.state["selection_container_control_id"]
    )
    assert before.fingerprint == remounted.fingerprint


def test_observation_marks_only_native_caption_buttons_as_titlebar(monkeypatch):
    root = _ObservedElement(1, 50026, "root", Rect(0, 0, 100, 100))
    native_close = _ObservedElement(
        2,
        50000,
        "Close",
        Rect(80, 0, 100, 10),
        parent=root,
        props={uia.PROP_CLASSNAME: "WinCaptionButton"},
    )
    dialog_close = _ObservedElement(
        3,
        50000,
        "Close",
        Rect(70, 20, 90, 40),
        parent=root,
        props={uia.PROP_CLASSNAME: "op-plugin-close op-icon-button"},
    )
    snapshot = _observe_fake_tree(
        monkeypatch,
        _observation_worker(root, {root: (native_close, dialog_close)}),
    )

    native, dialog = [element for element in snapshot.elements if element.name == "Close"]
    assert native.path[-1] == "titlebar"
    assert "titlebar" not in dialog.path


def test_vanished_subtree_and_window_leave_a_partial_snapshot(monkeypatch):
    _stable_windows(monkeypatch, vanished={2})
    root, child = _Element("root"), _Element("child")

    def children(element):
        if element is root:
            yield child
            raise DriverError("cached traversal failed: UIA_E_ELEMENTNOTAVAILABLE")

    worker = NS(
        children=children,
        element_from_handle=lambda _hwnd: root,
        has_cached_walker=True,
        focused_element=lambda _hwnd: None,
    )
    worker.submit = lambda fn, **_: fn(worker)
    snapshot = uia.observe(
        worker,
        uia.Registry(),
        app_ref="app",
        process_id=7,
        scope_windows=[("win:1", 1), ("win:2", 2)],
        max_elements=50,
        max_depth=4,
        text_limit=100,
        include_invisible=False,
        geometry=Geometry(1, 0, 0, 100, 100, 96, 1.0),
    )
    assert snapshot.coverage is Coverage.PARTIAL
    assert [window.window_ref for window in snapshot.windows] == ["win:1"]
    assert [element.name for element in snapshot.elements] == ["root", "child"]
    assert any("closed during observation" in note for note in snapshot.truncation)
    assert any("became unavailable" in note for note in snapshot.truncation)


@pytest.mark.parametrize(
    "case",
    ["taskbar-under-invisible-border", "taskbar-overlap", "real-cover"],
)
def test_maximized_window_capture_ignores_invisible_resize_borders(monkeypatch, tmp_path, case):
    edge, other = 1, 2
    geometry = Geometry(1, 0, 0, 2560, 1440, 96, 1.0)
    maximized = Rect(-8, -8, 2568, 1408)  # GetWindowRect of a maximized window
    frames = {
        edge: Rect(0, 0, 2560, 1400),
        other: Rect(0, 1400 if case == "taskbar-under-invisible-border" else 1390, 2560, 1440),
    }
    window = NS(window_ref="win:1", rect=maximized)
    captured = []
    driver = NativeWindowsDriver(evidence_dir=tmp_path)
    driver._started = True
    driver.screen = NS(
        geometry=lambda: geometry,
        capture_to=lambda _path, **kwargs: (
            captured.append(kwargs["region"])
            or (
                NS(evidence=NS(evidence_id="ev:1"), source_rect=kwargs["region"]),
                bytes(kwargs["region"].width * kwargs["region"].height * 4),
            )
        ),
    )
    monkeypatch.setattr(driver, "snapshot", lambda *_: NS(elements=[], geometry=geometry, windows=[window]))
    monkeypatch.setattr(driver, "_observe_windows", lambda _app: [window])
    monkeypatch.setattr(driver, "_scoped_windows", lambda _scope, windows: windows)
    monkeypatch.setattr(driver, "window_handle", lambda _ref: edge)
    monkeypatch.setattr(win32, "root_window", lambda hwnd: hwnd)
    monkeypatch.setattr(win32, "foreground_window", lambda: edge)
    monkeypatch.setattr(win32, "window_rect", lambda hwnd: maximized if hwnd == edge else frames[other])
    monkeypatch.setattr(win32, "frame_rect", frames.__getitem__, raising=False)
    monkeypatch.setattr(win32, "enum_top_level_windows", lambda: [other, edge])
    other_class = "OtherAppWindow" if case == "real-cover" else "Shell_TrayWnd"
    monkeypatch.setattr(win32, "window_class", lambda hwnd: other_class if hwnd == other else "Edge")
    monkeypatch.setattr(win32, "is_cloaked", lambda _hwnd: False)
    monkeypatch.setattr(win32.user32, "IsWindowVisible", lambda _hwnd: True)
    scope = NS(app_ref="app:1")
    if case == "real-cover":
        with pytest.raises(DriverError, match="covers the approved capture region") as refused:
            driver.capture(scope=scope, snapshot_id="snap:1", run_id="run:1")
        assert "hwnd=2" in str(refused.value)
        assert "class=OtherAppWindow" in str(refused.value)
        assert f"rect={frames[other].to_json()}" in str(refused.value)
        assert f"intersection={frames[other].intersect(frames[edge]).to_json()}" in str(refused.value)
    elif case == "taskbar-overlap":
        driver.capture(scope=scope, snapshot_id="snap:1", run_id="run:1")
        assert captured == [Rect(0, 0, 2560, 1390)]
    else:
        driver.capture(scope=scope, snapshot_id="snap:1", run_id="run:1")
        assert captured == [frames[edge]]


@pytest.mark.parametrize(
    ("mode", "operation"),
    [(InputMode.USER_PATH, Operation.CLICK), (InputMode.SEMANTIC, Operation.HOTKEY)],
)
def test_live_target_checks_follow_authorization_immediately_before_input(monkeypatch, mode, operation):
    events = []
    driver = NativeWindowsDriver()
    driver._started = True
    monkeypatch.setattr(driver, "process_id_for", lambda _app: events.append("process") or 7)
    monkeypatch.setattr(driver, "window_handle", lambda _ref: 1)
    monkeypatch.setattr(win32, "window_process_id", lambda _hwnd: 7)
    monkeypatch.setattr(native_input, "_guard_foreground_app", lambda *_: events.append("foreground"))

    def execute(_driver, _request, guard, _snapshot):
        guard()
        events.append("|")
        win32._dispatch_guard()
        return "receipt"

    monkeypatch.setattr(native_input, "execute", execute)
    request = NS(mode=mode, operation=operation, window_ref="win:1")
    assert driver.execute(request, lambda: events.append("authorize"), NS(app_ref="app")) == "receipt"
    explicit = ["authorize", "process", "foreground"] if mode is InputMode.USER_PATH else ["authorize", "process"]
    assert events == [*explicit, "|", "authorize", "process", "foreground"]


def test_coordinate_input_tolerates_change_away_from_the_point(monkeypatch):
    geometry = Geometry(1, 0, 0, 1920, 1080, 96, 1.0)
    source = Rect(0, 0, 320, 160)
    evidence = EvidenceRef(
        "ev:" + "1" * 24,
        "run:" + "2" * 24,
        "screenshot",
        "unused.png",
        "image/png",
        "unused",
        0,
        1.0,
        snapshot_id="snap:" + "3" * 24,
        geometry=geometry,
        source_rect=source,
        scale=1.0,
        image_width=320,
        image_height=160,
    )
    frame = bytearray(source.width * source.height * 4)

    def grab_bgra(rect):
        return b"".join(
            frame[(y * 320 + rect.left) * 4 : (y * 320 + rect.right) * 4] for y in range(rect.top, rect.bottom)
        )

    driver = NativeWindowsDriver()
    driver._started = True
    driver.screen = NS(geometry=lambda: geometry, grab_bgra=grab_bgra)
    driver._captures[evidence.evidence_id] = Capture(evidence, geometry, source, 1.0)
    driver._tiles[evidence.evidence_id] = capture.tile_checksums(320, 160, bytes(frame))
    monkeypatch.setattr(driver, "window_handle", lambda _ref: 1)
    monkeypatch.setattr(win32, "window_rect", lambda _hwnd: source)
    monkeypatch.setattr(win32, "dpi_for_window", lambda _hwnd: 96)
    monkeypatch.setattr(win32, "root_window", lambda hwnd: hwnd)
    monkeypatch.setattr(win32, "window_from_point", lambda _x, _y: 1)
    monkeypatch.setattr(win32, "enum_top_level_windows", lambda: [1])
    point = ScreenshotPoint(evidence.evidence_id, 20, 20, source, 1.0, 320, 160, 1)
    request = NS(point=point, run_id=evidence.run_id, snapshot_id=evidence.snapshot_id, window_ref="win:1")
    snapshot = NS(windows=[NS(window_ref="win:1", rect=source, dpi=96)])

    frame[(150 * 320 + 300) * 4] = 255  # a spinner in the far corner
    assert driver.resolve_point(request, snapshot) == (20, 20)
    frame[(25 * 320 + 25) * 4] = 255  # under the point
    with pytest.raises(ContractError, match="content changed"):
        driver.resolve_point(request, snapshot)


def test_worker_is_the_tracked_process_inside_a_venv(monkeypatch, tmp_path):
    base = tmp_path / "base"
    scripts = tmp_path / "venv" / "Scripts"
    base.mkdir()
    (base / "pythonw.exe").write_bytes(b"")
    monkeypatch.setattr(multiprocessing.spawn, "_python_exe", multiprocessing.spawn.get_executable())
    monkeypatch.setattr(sys, "executable", str(scripts / "python.exe"))
    monkeypatch.setattr(sys, "_base_executable", str(base / "python.exe"), raising=False)
    monkeypatch.delenv("__PYVENV_LAUNCHER__", raising=False)
    started = []
    process = NS(
        start=lambda: started.append((multiprocessing.spawn.get_executable(), os.environ.get("__PYVENV_LAUNCHER__")))
    )
    windows_driver._start_worker_process(process)
    assert started == [(str(base / "pythonw.exe"), str(scripts / "pythonw.exe"))]
    assert "__PYVENV_LAUNCHER__" not in os.environ

    started.clear()
    monkeypatch.setattr(sys, "executable", str(base / "python.exe"))
    windows_driver._start_worker_process(process)
    assert started == [(str(base / "pythonw.exe"), None)]


def test_exe_hash_is_not_served_from_a_stale_cache(tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(b"build-1")
    stamp = os.stat(exe).st_mtime_ns
    first = identity.sha256_file(str(exe))
    exe.write_bytes(b"build-2")
    os.utime(exe, ns=(stamp, stamp))
    assert identity.sha256_file(str(exe)) != first


def _user_path_click(monkeypatch, cursor_after):
    rect = Rect(0, 0, 20, 20)
    handle = NS(operations=("CLICK",), rect=rect)
    state = NS(rect=rect)
    monkeypatch.setattr(uia, "resolve_element", lambda *_: handle)
    monkeypatch.setattr(native_input, "live_state", lambda *_: state)
    monkeypatch.setattr(native_input, "require_user_path_ready", lambda *_: (10, 10))
    monkeypatch.setattr(native_input, "_hit_ok", lambda *_: True)
    monkeypatch.setattr(win32, "click_at", lambda *_: 3)
    positions = iter([(500, 400), cursor_after])
    monkeypatch.setattr(win32, "cursor_position", lambda: next(positions))
    restored = []
    monkeypatch.setattr(win32, "set_cursor_position", lambda *point: restored.append(point))
    request = NS(
        operation=Operation.CLICK,
        point=None,
        element_id="button",
        snapshot_id="snapshot",
        mode=InputMode.USER_PATH,
        action_id="action",
        window_ref="window",
    )
    native_input.execute(NS(worker=None, registry=None), request, lambda: None, NS(app_ref="app"))
    return restored


def test_cursor_returns_only_if_still_where_the_click_left_it(monkeypatch, no_send_input):
    assert _user_path_click(monkeypatch, (10, 10)) == [(500, 400)]
    # The person moved the mouse during the action: their position wins.
    assert _user_path_click(monkeypatch, (730, 90)) == []


def test_unreadable_cursor_is_left_alone(monkeypatch):
    def unreadable():
        raise DriverError("GetCursorPos failed (5)")

    monkeypatch.setattr(win32, "cursor_position", unreadable)
    monkeypatch.setattr(win32, "set_cursor_position", lambda *_: pytest.fail("cursor must not move"))
    native_input._restore_cursor((1, 2), (3, 4))


def test_refused_activation_pauses_resumably_naming_the_foreground_app(monkeypatch, no_send_input):
    target, other = 101, 202
    monkeypatch.setattr(win32.user32, "IsWindow", lambda _h: True)
    monkeypatch.setattr(win32.user32, "IsWindowEnabled", lambda _h: True)
    monkeypatch.setattr(win32, "activate_window", lambda _h: False)
    monkeypatch.setattr(win32, "foreground_window", lambda: other)
    monkeypatch.setattr(win32, "window_process_id", lambda hwnd: {other: 4242}[hwnd])
    monkeypatch.setattr(win32, "process_image_path", lambda pid: {4242: r"C:\Windows\ApplicationFrameHost.exe"}[pid])
    driver = NS(worker=None, registry=NS(windows={"win:1": NS(hwnd=target)}))
    request = NS(operation=Operation.FOCUS_WINDOW, window_ref="win:1", action_id="act", element_id=None)
    guarded = []

    with pytest.raises(Pause) as paused:
        native_input.execute(driver, request, lambda: guarded.append(True), NS(app_ref="app"))

    assert guarded == [True]
    assert paused.value.reason is Reason.USER_TAKEOVER
    assert paused.value.detail == {
        "reason": "Windows kept another window in the foreground; no input was sent",
        "foreground_process": "ApplicationFrameHost.exe",
        "resumable": True,
    }


def test_ctrl_w_is_a_supported_chord():
    assert native_input.parse_chord(["Ctrl", "W"]) == [0x11, 0x57]


def test_ctrl_k_is_a_supported_chord():
    assert native_input.parse_chord(["ctrl", "k"]) == [0x11, 0x4B]


def test_shift_f10_opens_a_context_menu_without_a_right_click():
    assert native_input.parse_chord(["shift", "f10"]) == [0x10, 0x79]


def test_every_input_the_plugin_sends_carries_the_jev_tag(monkeypatch):
    sent = []

    def record(count, events, _size):
        sent.extend((events[i].type, events[i].mi.dwExtraInfo, events[i].ki.dwExtraInfo) for i in range(count))
        return count

    monkeypatch.setattr(win32.user32, "SendInput", record)  # never the real SendInput
    monkeypatch.setattr(win32, "key_down", lambda _vk: False)
    monkeypatch.setattr(win32, "_dispatch_guard", None)
    context = multiprocessing.get_context("spawn")
    buffer, count = context.RawArray("B", 8192), context.RawValue("i", 0)
    monkeypatch.setattr(win32, "_pending_inputs", buffer)
    monkeypatch.setattr(win32, "_pending_count", count)
    win32.move_mouse(5, 5)
    win32.click_at(5, 5, double=True, button="right")
    win32.scroll_wheel(5, 5, notches=-2, horizontal=True)
    win32.type_unicode("a\U0001f600")
    win32.key_chord([0x11, 0x10, 0x53])
    produced = len(sent)
    # The cleanup batch replays recorded releases, which were built by the same helpers.
    pending = [win32._key_input(0x11, win32.KEYEVENTF_KEYUP), win32._mouse_input(win32.MOUSEEVENTF_LEFTUP, 1, 1)]
    payload = bytes((win32.INPUT * 2)(*pending))
    buffer[: len(payload)] = payload
    count.value = 2
    win32.release_pending(buffer, count)
    assert produced == 1 + 5 + 2 + 6 + 6 and len(sent) == produced + 2
    for kind, mouse_extra, key_extra in sent:
        extra = mouse_extra if kind == win32.INPUT_MOUSE else key_extra
        assert extra == win32.JEV_INPUT_TAG


# --------------------------------------------------------------------------------------
# Element dispatch against fake UI Automation trees
# --------------------------------------------------------------------------------------

HWND = 786718


class _Uia:
    """A live UIA element: compared by identity, with a parent link and current properties."""

    def __init__(self, name, parent=None, rect=None, focused=lambda: False, props=None):
        self.name, self.parent, self._focused, self.props = name, parent, focused, props or {}
        self.rect = rect or Rect(0, 0, 0, 0)

    def GetCurrentPropertyValue(self, prop):
        if prop == uia.PROP_BOUNDS:
            return [self.rect.left, self.rect.top, self.rect.width, self.rect.height]
        if prop == uia.PROP_ENABLED:
            return True
        if prop == uia.PROP_OFFSCREEN:
            return False
        if prop == uia.PROP_FOCUSED:
            return self._focused()
        return self.props.get(prop)


def _uia_worker(element_at_point, **automation):
    worker = NS(
        automation=NS(
            CompareElements=lambda a, b: a is b,
            RawViewWalker=NS(GetParentElement=lambda element: element.parent),
            **automation,
        ),
        element_at_point=element_at_point,
    )
    worker.submit = lambda fn, **_: fn(worker)
    return worker


def _element_handle(element, element_id, role, operations):
    return NS(
        element=element,
        element_id=element_id,
        role=role,
        operations=operations,
        rect=element.rect,
        hwnd=HWND,
        name=element.name,
        visible=True,
        snapshot_id="snap",
    )


def _element_request(operation, element_id, text=None, option_label=None):
    return NS(
        operation=operation,
        point=None,
        element_id=element_id,
        snapshot_id="snap",
        mode=InputMode.USER_PATH,
        text=text,
        option_label=option_label,
        replace_existing=True,
        deadline_s=1.0,
        action_id="act",
        window_ref="win",
    )


@pytest.fixture
def desktop(monkeypatch, no_send_input):
    """An enabled foreground window. Returns the points clicked; typing fails the test."""
    monkeypatch.setattr(win32.user32, "IsWindow", lambda _h: True)
    monkeypatch.setattr(win32.user32, "IsWindowEnabled", lambda _h: True)
    monkeypatch.setattr(win32, "root_window", lambda hwnd: hwnd)
    monkeypatch.setattr(win32, "foreground_window", lambda: HWND)
    monkeypatch.setattr(win32, "virtual_screen", lambda: Rect(0, 0, 2560, 1440))
    monkeypatch.setattr(win32, "cursor_position", lambda: (0, 0))
    monkeypatch.setattr(win32, "set_cursor_position", lambda *_: None)
    clicks = []
    monkeypatch.setattr(win32, "click_at", lambda x, y: clicks.append((x, y)) or 3)
    monkeypatch.setattr(win32, "type_unicode", lambda _text: pytest.fail("text was typed"))
    monkeypatch.setattr(win32, "key_chord", lambda _codes: 2)
    monkeypatch.setattr(native_input.time, "sleep", lambda _s: None)
    return clicks


@pytest.mark.parametrize(("nc_hit", "clicked"), [(20, True), (1, False)], ids=["htclose", "htclient"])
def test_caption_button_click_is_proven_by_the_window_hit_test(monkeypatch, desktop, nc_hit, clicked):
    # Electron titleBarOverlay: the caption buttons are native views, and a UIA point query over
    # them resolves into the web document beneath the overlay.
    window = _Uia("window")
    frame = _Uia("WinFrameView", window)
    buttons = _Uia("WinCaptionButtonContainer", frame)
    close = _Uia("Close", buttons, rect=Rect(1928, 1, 1986, 45), props={uia.PROP_CLASSNAME: "WinCaptionButton"})
    page = _Uia("header group", _Uia("Document", _Uia("Chrome Legacy Window", frame)))
    render_widget = 900
    monkeypatch.setattr(win32, "root_window", lambda hwnd: HWND if hwnd == render_widget else hwnd)
    monkeypatch.setattr(win32, "window_from_point", lambda x, y: render_widget)
    queried = []

    def send_message_timeout(hwnd, message, wparam, lparam, flags, timeout_ms, result):
        queried.append((hwnd, message, lparam))
        result._obj.value = nc_hit
        return 1

    monkeypatch.setattr(win32.user32, "SendMessageTimeoutW", send_message_timeout)
    monkeypatch.setattr(uia, "resolve_element", lambda *_: _element_handle(close, "el:close", "button", ("CLICK",)))
    driver = NS(worker=_uia_worker(lambda _x, _y: page), registry=None)
    request = _element_request(Operation.CLICK, "el:close")

    if clicked:
        receipt = native_input.execute(driver, request, lambda: None, NS(app_ref="app"))
        assert receipt.notes == ("point=1957,23",)
    else:
        with pytest.raises(Pause) as paused:
            native_input.execute(driver, request, lambda: None, NS(app_ref="app"))
        assert paused.value.reason is Reason.STALE_OBSERVATION
    assert queried == [(HWND, 0x84, (23 << 16) | 1957)]
    assert desktop == ([(1957, 23)] if clicked else [])


@pytest.mark.parametrize("controls_list", [True, False], ids=["aria-controls", "unrelated-focus"])
def test_combobox_types_while_focus_reports_its_active_option(monkeypatch, desktop, controls_list):
    # Chromium reports UIA focus on a combobox's aria-activedescendant option, while DOM focus,
    # and the keys, stay in the input.
    dialog = _Uia("Command palette")
    field = _Uia("Command palette search", dialog, rect=Rect(700, 200, 1200, 240), props={uia.PROP_PASSWORD: False})
    results = _Uia("Commands and search results", dialog)
    option = _Uia("New agent", results, rect=Rect(700, 260, 1200, 290))
    controlled = [results] if controls_list else []
    field.CurrentControllerFor = NS(Length=len(controlled), GetElement=controlled.__getitem__)
    typed = []

    def type_unicode(text):
        typed.append(text)
        field.props[uia.PROP_VALUE] = text
        return 2 * len(text)

    monkeypatch.setattr(win32, "type_unicode", type_unicode)
    monkeypatch.setattr(
        uia, "resolve_element", lambda *_: _element_handle(field, "el:field", "combobox", ("TYPE_TEXT",))
    )
    driver = NS(worker=_uia_worker(lambda _x, _y: field, GetFocusedElement=lambda: option), registry=None)
    request = _element_request(Operation.TYPE_TEXT, "el:field", text="UI Navigator")

    if controls_list:
        receipt = native_input.execute(driver, request, lambda: None, NS(app_ref="app"))
        assert receipt.mechanism.value == "send_input_keyboard"
        assert typed == ["UI Navigator"]
    else:
        with pytest.raises(UncertainEffect, match="did not take focus"):
            native_input.execute(driver, request, lambda: None, NS(app_ref="app"))
        assert typed == []
    assert desktop == [(950, 220)]


@pytest.mark.parametrize("option_bounds", ["select", "popup"])
def test_native_select_chooses_an_unreachable_option_through_its_pattern(monkeypatch, desktop, option_bounds):
    # Chromium's native <select>: options report the select's own bounds, or sit in a separate
    # popup window, so a pointer route to them can never be proven.
    combo = _Uia("Shell commands policy", _Uia("Document"), rect=Rect(1400, 330, 1560, 364))
    popup = Rect(1400, 364, 1560, 440)
    option = _Uia(
        "Always allow",
        _Uia("menulist popup", combo),
        rect=combo.rect if option_bounds == "select" else Rect(1400, 400, 1560, 420),
        props={uia.AVAILABILITY["selectionitem"]: True, 30080: combo},
    )
    selected = []

    def select():
        selected.append(option.name)
        combo.props[uia.PROP_VALUE] = option.name

    option.GetCurrentPattern = lambda _id: NS(QueryInterface=lambda _interface: NS(Select=select))
    popup_page = _Uia("popup page", _Uia("popup window"))
    worker = _uia_worker(lambda x, y: popup_page if popup.contains(x, y) else combo)
    handles = {
        "el:combo": _element_handle(combo, "el:combo", "combobox", ("CLICK", "SELECT")),
        "el:option": _element_handle(option, "el:option", "listitem", ("CLICK", "SELECT")),
    }
    monkeypatch.setattr(uia, "resolve_element", lambda _registry, element_id, *_: handles[element_id])
    driver = NS(worker=worker, registry=NS(elements=handles))
    snapshot = NS(
        app_ref="app",
        elements=[
            NS(element_id="el:combo", name=combo.name, role="combobox"),
            NS(element_id="el:option", name=option.name, role="listitem"),
        ],
    )

    receipt = native_input.execute(
        driver, _element_request(Operation.SELECT, "el:combo", option_label="Always allow"), lambda: None, snapshot
    )
    assert receipt.mechanism is DispatchMechanism.UIA_PATTERN
    assert receipt.notes == ("pattern=selection_item", "option pointer route unproven")
    assert selected == ["Always allow"]

    # Clicking the option itself is still refused: its pointer route is unproven.
    with pytest.raises(Pause) as paused:
        native_input.execute(driver, _element_request(Operation.CLICK, "el:option"), lambda: None, snapshot)
    assert paused.value.reason is Reason.STALE_OBSERVATION
    assert desktop == []


class _LaggingValue(dict):
    """A control whose reported value catches up with a selection only after a few reads."""

    def __init__(self, old, new, stale_reads):
        super().__init__()
        self.old, self.new, self.stale_reads = old, new, stale_reads

    def get(self, prop, default=None):
        if prop != uia.PROP_VALUE:
            return default
        if self.stale_reads:
            self.stale_reads -= 1
            return self.old
        return self.new


@pytest.mark.parametrize(("stale_reads", "confirmed"), [(3, True), (10_000, False)], ids=["lagging", "unchanged"])
def test_select_waits_for_the_control_to_report_the_chosen_option(monkeypatch, desktop, stale_reads, confirmed):
    # Unbound's native select committed "Ask every time" but still reported the old value on the
    # first read after the selection.
    combo = _Uia("Shell commands policy", _Uia("Document"), rect=Rect(1400, 330, 1560, 364))
    combo.props = {uia.PROP_VALUE: "Always allow"}
    option = _Uia(
        "Ask every time",
        _Uia("menulist popup", combo),
        rect=combo.rect,
        props={uia.AVAILABILITY["selectionitem"]: True, 30080: combo},
    )

    def select():
        combo.props = _LaggingValue("Always allow", option.name, stale_reads)

    option.GetCurrentPattern = lambda _id: NS(QueryInterface=lambda _interface: NS(Select=select))
    handles = {
        "el:combo": _element_handle(combo, "el:combo", "combobox", ("CLICK", "SELECT")),
        "el:option": _element_handle(option, "el:option", "listitem", ("CLICK", "SELECT")),
    }
    monkeypatch.setattr(uia, "resolve_element", lambda _registry, element_id, *_: handles[element_id])
    clock = iter(range(1_000_000))
    monkeypatch.setattr(native_input.time, "monotonic", lambda: next(clock) * 0.01)
    driver = NS(worker=_uia_worker(lambda _x, _y: combo), registry=NS(elements=handles))
    snapshot = NS(
        app_ref="app",
        elements=[
            NS(element_id="el:combo", name=combo.name, role="combobox"),
            NS(element_id="el:option", name=option.name, role="listitem"),
        ],
    )
    request = _element_request(Operation.SELECT, "el:combo", option_label="Ask every time")

    if confirmed:
        receipt = native_input.execute(driver, request, lambda: None, snapshot)
        assert receipt.mechanism is DispatchMechanism.UIA_PATTERN
    else:
        with pytest.raises(UncertainEffect, match="observed value does not match"):
            native_input.execute(driver, request, lambda: None, snapshot)
