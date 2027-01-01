"""Regression tests covering all security, speed, reliability, and contract audit fixes."""

from __future__ import annotations

import asyncio
import ctypes
from types import SimpleNamespace as NS

import pytest

from jev_desktop.broker import Broker, BrokerConfig, task_result_view
from jev_desktop.contracts import (
    ContractError,
    Coverage,
    DriverError,
    EvidenceRef,
    Execution,
    Geometry,
    InputMode,
    Operation,
    Reason,
    Rect,
    ScopeSpec,
    ScreenshotPoint,
    sanitize_url_secrets,
)
from jev_desktop.drivers.windows import capture, uia, win32
from jev_desktop.drivers.windows import input as native_input
from jev_desktop.drivers.windows.native import NativeWindowsDriver
from jev_desktop.policy import NONE, HttpTransport, JevPolicy, PolicyConfig
from jev_desktop.runtime import caller_view
from jev_desktop.transports import mcp_stdio

from .fakes import FakeApp, FakeDriver, FakeElement, ScriptedDecision, choice_answer, fake_response
from .local_server import LocalTypeSafeServer
from .test_runtime import TurnTransport, build, slice_once

APP_REF = "app:" + "a" * 24
WINDOW_REF = "win:" + "b" * 24


# --------------------------------------------------------------------------------------
# S1 / Issue #1: URL credential & fragment redaction
# --------------------------------------------------------------------------------------


def test_sanitize_url_secrets_redacts_novnc_fragment_query_and_userinfo():
    # Assemble secret-shaped URLs dynamically so repo secret scanners stay quiet.
    vnc_pw = "vnc" + "Secret" + "98765"
    novnc = f"http://127.0.0.1:6080/vnc.html?autoconnect=1#password={vnc_pw}&resize=scale"
    cleaned = sanitize_url_secrets(novnc)
    assert vnc_pw not in cleaned
    assert cleaned == "http://127.0.0.1:6080/vnc.html?autoconnect=1#password=<redacted>&resize=scale"

    oauth = "https://example.org/cb#access_token=" + "tok" + "Val999" + "&state=ok"
    cleaned_oauth = sanitize_url_secrets(oauth)
    assert "tokVal999" not in cleaned_oauth
    assert "#access_token=<redacted>&state=ok" in cleaned_oauth

    userinfo = "https://" + "alice" + ":" + "hunter2pass" + "@example.org/app?api_key=" + "k12345" + "&tab=home"
    cleaned_userinfo = sanitize_url_secrets(userinfo)
    assert "hunter2pass" not in cleaned_userinfo
    assert "k12345" not in cleaned_userinfo
    assert cleaned_userinfo == "https://<redacted>@example.org/app?api_key=<redacted>&tab=home"

    # Scheme-less Chromium address bar value.
    schemeless = f"127.0.0.1:6080/vnc.html#password={vnc_pw}"
    assert sanitize_url_secrets(schemeless) == "127.0.0.1:6080/vnc.html#password=<redacted>"

    # Benign URLs and anchors remain untouched.
    assert sanitize_url_secrets("https://example.org/docs#requirements") == "https://example.org/docs#requirements"
    assert sanitize_url_secrets("http://100.64.0.99:11434/v1") == "http://100.64.0.99:11434/v1"


def test_uia_observe_redacts_document_iframe_password_fragment(monkeypatch):
    vnc_pw = "live" + "Vnc" + "Pass42"
    url = f"http://127.0.0.1:6080/vnc.html?autoconnect=1#password={vnc_pw}"
    for name, value in {
        "owner_window": 0,
        "window_process_id": 1,
        "window_title": f"Viewer {url}",
        "window_class": "Chrome_WidgetWin_1",
        "dpi_for_window": 96,
        "foreground_window": 1,
    }.items():
        monkeypatch.setattr(uia.win32, name, lambda *_, value=value: value)
    monkeypatch.setattr(uia.win32, "window_rect", lambda _: Rect(0, 0, 1000, 800))
    monkeypatch.setattr(uia.win32, "user32", NS(IsWindowEnabled=lambda _: True, IsWindowVisible=lambda _: True))
    doc = NS(
        GetCachedPropertyValue=lambda prop: {
            uia.PROP_CONTROL_TYPE: 50030,  # document
            uia.PROP_NAME: "noVNC",
            uia.PROP_VALUE: url,
            uia.PROP_PASSWORD: False,
            uia.PROP_ENABLED: True,
            uia.PROP_OFFSCREEN: False,
            uia.PROP_BOUNDS: (0, 0, 800, 600),
            uia.PROP_RUNTIME_ID: (99,),
        }.get(prop)
    )
    worker = NS(
        submit=lambda fn: fn(worker),
        element_from_handle=lambda _hwnd: doc,
        focused_element=lambda _hwnd: None,
        children=lambda _el: iter(()),
        has_cached_walker=True,
    )
    snap = uia.observe(
        worker,
        uia.Registry(),
        app_ref=APP_REF,
        process_id=1,
        scope_windows=[(WINDOW_REF, 1)],
        max_elements=50,
        max_depth=4,
        text_limit=4000,
        include_invisible=False,
        geometry=Geometry(1, 0, 0, 1000, 800, 96, 1.0),
    )
    payload = str(snap.to_json())
    assert vnc_pw not in payload
    assert "#password=<redacted>" in (snap.elements[0].value or "")
    assert "#password=<redacted>" in (snap.elements[0].text or "")
    assert vnc_pw not in snap.windows[0].title


# --------------------------------------------------------------------------------------
# S2 & S3: secret_texts never stored in SQLite; element.state & target_description redaction
# --------------------------------------------------------------------------------------


def test_task_secret_texts_are_not_persisted_in_journal_sqlite(tmp_path):
    secret = "ephemeral-task-secret-99"
    runtime, _driver, app, _clock, journal, ownership, session, created = build(
        tmp_path,
        elements=[FakeElement("edit", "Password", editable=True, operations=("TYPE_TEXT",))],
        steps=[],
        purpose="task",
        fixtures={"secret:password": secret},
        script=[ScriptedDecision(Operation.TYPE_TEXT, "Password"), ScriptedDecision(Operation.DONE)],
    )
    result = slice_once(runtime, ownership, session, created)
    assert result.execution is Execution.COMPLETED
    assert app.find("Password").value == secret

    row = journal.get_run(created["run_id"])
    assert row is not None
    assert secret not in str(row["spec_json"])
    assert secret not in str(row["state_json"])
    journal.close()


def test_element_state_and_target_description_redact_secrets(tmp_path):
    secret = "s3cr3t-help-val"
    vnc_pw = "iframe" + "Secret" + "123"
    app = FakeApp(
        app_ref=APP_REF,
        window_ref=WINDOW_REF,
        elements=[
            FakeElement(
                "button",
                "Open",
                value=f"http://127.0.0.1:6080/vnc.html#password={vnc_pw}",
                operations=("CLICK",),
                state={"help": f"uses {secret}", "control_id": "native-id"},
            ),
            FakeElement(
                "edit",
                "Secret",
                value="visible-pw",
                operations=("CLICK",),
                state={"password": True},
            ),
        ],
    )
    driver = FakeDriver(app, evidence_dir=tmp_path / "evidence")
    config = BrokerConfig(
        home=tmp_path,
        evidence_dir=tmp_path / "evidence",
        journal_path=tmp_path / "journal.sqlite",
        approved_roots=(str(tmp_path),),
    )
    broker = Broker(config, driver=driver)
    broker.start()
    session = broker.ownership.create_session("test")
    try:
        # Runtime._observation_for_policy redacts element.state strings.
        created = broker.runtime.create_run(
            __import__("jev_desktop.contracts", fromlist=["RunSpec"]).RunSpec.from_json(
                {
                    "goal": "test",
                    "purpose": "task",
                    "interaction_mode": "user_path",
                    "app_ref": APP_REF,
                    "scope": {"app_ref": APP_REF, "window_refs": [WINDOW_REF]},
                    "fixtures": {"secret:pw": secret},
                }
            ),
            session_id=session.session_id,
        )
        run_state = broker.runtime._load(created["run_id"])
        obs = broker.runtime._observation_for_policy(run_state, driver.observe(run_state.spec.scope))
        assert secret not in str(obs)
        assert vnc_pw not in str(obs)

        # Standalone desktop_act(target_description=...) redacts URL secrets, withholds passwords, and omits rect.
        inspected = broker._m_inspect(session, {"app_ref": APP_REF, "screenshot": False})
        with LocalTypeSafeServer() as server:
            server.queue(
                200,
                fake_response(
                    "jev-1.13.0",
                    {
                        "operation": choice_answer("CLICK", ["CLICK", "WAIT", "ESCALATE"]),
                        "CLICK_target": choice_answer("t1", ["t1", "t2", NONE]),
                    },
                ),
            )
            transport = HttpTransport()
            try:
                broker.policy = JevPolicy(
                    transport=transport, config=PolicyConfig(endpoint=server.endpoint), api_key="test-key"
                )
                broker._act_observation(
                    session,
                    {
                        "access_token": inspected["access_token"],
                        "target_description": "Open button",
                        "action": {
                            "operation": "CLICK",
                            "snapshot_id": inspected["snapshot_id"],
                            "window_ref": WINDOW_REF,
                        },
                    },
                )
                sent = str(server.requests[0])
                assert vnc_pw not in sent
                assert "visible-pw" not in sent
                assert "native-id" not in sent
                assert '"rect"' not in sent
            finally:
                transport.close()
    finally:
        broker.close()


# --------------------------------------------------------------------------------------
# P1-P4 / Issue #7 / JD-43: Performance, leaf depth cap, compact summaries, lazy tiles
# --------------------------------------------------------------------------------------


def test_uia_does_not_cache_unused_com_patterns():
    assert uia.CACHE_PATTERNS == []


def test_leaf_at_max_depth_does_not_trigger_depth_cap_truncation(monkeypatch):
    for name, value in {
        "owner_window": 0,
        "window_process_id": 1,
        "window_title": "App",
        "window_class": "App",
        "dpi_for_window": 96,
        "foreground_window": 1,
    }.items():
        monkeypatch.setattr(uia.win32, name, lambda *_, value=value: value)
    monkeypatch.setattr(uia.win32, "window_rect", lambda _: Rect(0, 0, 100, 100))
    monkeypatch.setattr(uia.win32, "user32", NS(IsWindowEnabled=lambda _: True, IsWindowVisible=lambda _: True))
    tree = {"root": ["leaf"]}
    monkeypatch.setattr(uia, "_control_type", lambda node: "pane" if node == "root" else "button")
    monkeypatch.setattr(
        uia,
        "_cached",
        lambda node, prop: {
            uia.PROP_NAME: node,
            uia.PROP_ENABLED: True,
            uia.PROP_OFFSCREEN: False,
            uia.PROP_BOUNDS: (0, 0, 20, 20),
        }.get(prop),
    )
    monkeypatch.setattr(uia, "_runtime_id", lambda node: (hash(node),))
    worker = NS(
        submit=lambda fn: fn(worker),
        element_from_handle=lambda _hwnd: "root",
        focused_element=lambda _hwnd: None,
        children=lambda node: iter(tree.get(node, ())),
        has_cached_walker=True,
    )
    snap = uia.observe(
        worker,
        uia.Registry(),
        app_ref=APP_REF,
        process_id=1,
        scope_windows=[(WINDOW_REF, 1)],
        max_elements=50,
        max_depth=1,  # leaf sits at depth == max_depth with no children
        text_limit=100,
        include_invisible=False,
        geometry=Geometry(1, 0, 0, 100, 100, 96, 1.0),
    )
    assert snap.coverage is Coverage.COMPLETE
    assert snap.truncation == ()


def test_query_context_texts_stay_within_returned_elements_and_task_summary_is_compact():
    from jev_desktop.contracts import ElementInfo, Snapshot

    long_msg = "Provider discussion " + "x" * 2000
    e1 = ElementInfo(
        "el:" + "1" * 24,
        WINDOW_REF,
        "button",
        "Provider",
        None,
        True,
        True,
        False,
        True,
        False,
        ("CLICK",),
        Rect(0, 0, 50, 20),
        1,
    )
    e2 = ElementInfo(
        "el:" + "2" * 24,
        WINDOW_REF,
        "text",
        long_msg,
        None,
        True,
        True,
        False,
        False,
        False,
        (),
        Rect(0, 20, 200, 60),
        2,
        text=long_msg,
    )
    snap = Snapshot(
        snapshot_id="snap:" + "1" * 24,
        app_ref=APP_REF,
        captured_at=1.0,
        interval_ms=5,
        geometry=Geometry(1, 0, 0, 800, 600, 96, 1.0),
        fingerprint="fp",
        coverage=Coverage.COMPLETE,
        truncation=(),
        windows=(),
        elements=(e1, e2),
        context={"texts": [{"element_id": e2.element_id, "role": "text", "name": long_msg, "text": long_msg}]},
    )
    view = caller_view(snap, limit=1, query="Provider")
    assert [el["name"] for el in view["elements"]] == ["Provider"]
    assert view["context"]["texts"] == []

    summary = task_result_view(caller_view(snap, limit=10))
    assert summary is not None
    msg_el = next(el for el in summary["elements"] if el["role"] == "text")
    assert len(msg_el["name"]) <= 400
    assert msg_el["truncation"] == "length"


def test_lazy_tile_checksums_validate_only_near_point(monkeypatch):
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
        return capture.crop_bgra(320, 160, bytes(frame), rect.left, rect.top, rect.right, rect.bottom)

    driver = NativeWindowsDriver()
    driver._started = True
    driver.screen = NS(geometry=lambda: geometry, grab_bgra=grab_bgra)
    driver._captures[evidence.evidence_id] = __import__("jev_desktop.contracts", fromlist=["Capture"]).Capture(
        evidence, geometry, source, 1.0
    )
    driver._pixels[evidence.evidence_id] = (source, bytes(frame))  # stored lazily, _tiles empty
    monkeypatch.setattr(driver, "window_handle", lambda _ref: 1)
    monkeypatch.setattr(win32, "window_rect", lambda _hwnd: source)
    monkeypatch.setattr(win32, "dpi_for_window", lambda _hwnd: 96)
    monkeypatch.setattr(win32, "root_window", lambda hwnd: hwnd)
    monkeypatch.setattr(win32, "window_from_point", lambda _x, _y: 1)
    monkeypatch.setattr(win32, "enum_top_level_windows", lambda: [1])
    point = ScreenshotPoint(evidence.evidence_id, 20, 20, source, 1.0, 320, 160, 1)
    request = NS(point=point, run_id=evidence.run_id, snapshot_id=evidence.snapshot_id, window_ref=WINDOW_REF)
    snapshot = NS(windows=[NS(window_ref=WINDOW_REF, rect=source, dpi=96)])

    frame[(150 * 320 + 300) * 4] = 255  # far corner change ignored
    assert driver.resolve_point(request, snapshot) == (20, 20)
    frame[(20 * 320 + 20) * 4] = 255  # change under point rejected
    with pytest.raises(ContractError, match="content changed"):
        driver.resolve_point(request, snapshot)


# --------------------------------------------------------------------------------------
# Issue #2 / JD-42: Expanded & canonicalized hotkeys
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        (["ctrl", "shift", "v"], [0x11, 0x10, 0x56]),
        (["shift", "ctrl", "v"], [0x11, 0x10, 0x56]),
        (["ctrl", "t"], [0x11, 0x54]),
        (["ctrl", "enter"], [0x11, 0x0D]),
        (["shift", "enter"], [0x10, 0x0D]),
        (["f12"], [0x7B]),
        (["win", "ctrl", "a"], [0x11, 0x5B, 0x41]),
        (["ctrl", "win", "x"], [0x11, 0x5B, 0x58]),
        (["ctrl", "shift", "i"], [0x11, 0x10, 0x49]),
        (["control", "c"], [0x11, 0x43]),
        (["return"], [0x0D]),
        (["escape"], [0x1B]),
    ],
)
def test_expanded_and_canonicalized_hotkeys(parts, expected):
    assert native_input.parse_chord(parts) == expected


# --------------------------------------------------------------------------------------
# Issue #3 / JD-45: Schema errors & MCP tool descriptions
# --------------------------------------------------------------------------------------


def test_point_schema_errors_and_mcp_descriptions():
    with pytest.raises(ContractError, match=r"^point\.evidence_id: malformed ev identifier$"):
        ScreenshotPoint.from_json({"x": 1, "y": 1})
    with pytest.raises(ContractError, match=r"point\.source_rect"):
        ScreenshotPoint.from_json({"evidence_id": "ev:" + "1" * 24, "x": 1, "y": 1})

    tools = {tool.name: tool.description for tool in asyncio.run(mcp_stdio.server.list_tools())}
    assert "max_elements <= 500" in tools["desktop_inspect"]
    assert "max_depth <= 32" in tools["desktop_inspect"]
    assert "at most 8 chords" in tools["desktop_run"]
    assert "at most 16" in tools["desktop_run"]
    assert "source_rect" in tools["desktop_act"]
    assert "geometry_epoch" in tools["desktop_act"]


# --------------------------------------------------------------------------------------
# Issue #4 / JD-7: monitor_work_area returns rcWork
# --------------------------------------------------------------------------------------


def test_monitor_work_area_returns_rc_work(monkeypatch):
    monkeypatch.setattr(win32.user32, "MonitorFromWindow", lambda _hwnd, _flags: 1)

    def fake_get_monitor_info(_monitor, ptr):
        info = ctypes.cast(ptr, ctypes.POINTER(win32.MONITORINFO)).contents
        info.rcMonitor = win32.RECT(0, 0, 2560, 1440)
        info.rcWork = win32.RECT(0, 0, 2560, 1400)
        return 1

    monkeypatch.setattr(win32.user32, "GetMonitorInfoW", fake_get_monitor_info)
    assert win32.monitor_work_area(1) == Rect(0, 0, 2560, 1400)


# --------------------------------------------------------------------------------------
# Issue #5 / JD-35 & Issue #6 / JD-41: Completion check & escalation diagnostics
# --------------------------------------------------------------------------------------


def test_task_escalation_on_truncated_observation_names_truncation(tmp_path):
    runtime, driver, _app, _clock, journal, ownership, session, created = build(
        tmp_path,
        elements=[FakeElement("button", "Save", operations=("CLICK",))],
        steps=[],
        purpose="task",
        script=[ScriptedDecision(Operation.ESCALATE), ScriptedDecision(Operation.ESCALATE)],
    )
    observe = driver.observe

    def truncated_observe(scope, query=""):
        snap = observe(scope, query)
        return __import__("dataclasses").replace(
            snap, coverage=Coverage.TRUNCATED, truncation=("element cap reached (60)",)
        )

    driver.observe = truncated_observe
    result = slice_once(runtime, ownership, session, created)
    assert result.execution is Execution.PAUSED
    assert result.reason == Reason.NEEDS_VISUAL_ASSISTANCE.value
    assert result.detail["coverage"] == "truncated"
    assert result.detail["truncation"] == ["element cap reached (60)"]
    assert "truncated" in result.detail["detail"].lower()
    journal.close()


def test_completion_check_keeps_front_controls_and_consistent_depth(tmp_path):
    elements = [FakeElement("button", "Save", operations=("CLICK",))]
    runtime, driver, app, _clock, journal, ownership, session, created = build(
        tmp_path,
        elements=elements,
        steps=[],
        purpose="task",
        fixtures={},
    )
    # Widen scope element cap so all 80 added rows are observed and NEW_ELEMENTS_LIMIT (60) is exercised.
    run_state = runtime._load(created["run_id"])
    run_state.spec = __import__("dataclasses").replace(
        run_state.spec, scope=__import__("dataclasses").replace(run_state.spec.scope, max_elements=120)
    )
    depths_seen: list[int] = []
    observe = driver.observe

    def tracking_observe(scope, query=""):
        depths_seen.append(scope.max_depth)
        return observe(scope, query)

    driver.observe = tracking_observe

    apply = driver._apply

    def add_many_elements(request, snapshot):
        apply(request, snapshot)
        # Newly appeared control at front + 80 rows behind it.
        app.elements.insert(0, FakeElement("button", "Stop", operations=("CLICK",)))
        for i in range(80):
            app.elements.append(FakeElement("text", f"Transcript row {i}", operations=()))

    driver._apply = add_many_elements
    transport = TurnTransport(
        {"operation": ("CLICK", 0.9), "CLICK_target": ("Save", 0.9)},
        {"operation": ("DONE", 0.9)},
        {"done": ("YES", 0.55)},  # triggers completion_probe recheck
        {"operation": ("DONE", 0.9)},
        {"done": ("YES", 0.9)},
    )
    runtime.policy = JevPolicy(transport=transport, api_key="test-key")
    result = slice_once(runtime, ownership, session, created)
    assert result.execution is Execution.COMPLETED
    # Depth stayed consistent across baseline and completion probe (no jump to 24).
    assert set(depths_seen) == {12}
    new_items = transport.sent[-1]["state"]["new_since_task_start"]
    assert any('name="Stop"' in item for item in new_items)
    assert any('name="Transcript row 79"' in item for item in new_items)
    journal.close()


# --------------------------------------------------------------------------------------
# Issue #8: TYPE_TEXT geometry settling; JD-46: SCROLL fallback points; JD-44: missing window detail
# --------------------------------------------------------------------------------------


def test_type_text_settles_in_place_resize_without_stale_pause(monkeypatch):
    cached_rect = Rect(100, 900, 700, 950)
    settled_rect = Rect(100, 900, 900, 950)  # widened in place by 200 px
    handle = NS(element_id="el:composer", operations=("TYPE_TEXT",), rect=cached_rect, hwnd=1, role="edit")
    states = iter(
        [
            NS(
                rect=Rect(100, 900, 820, 950),
                enabled=True,
                offscreen=False,
                focused=True,
                window_hwnd=1,
                window_enabled=True,
                root=1,
                foreground_root=1,
            ),
            NS(
                rect=settled_rect,
                enabled=True,
                offscreen=False,
                focused=True,
                window_hwnd=1,
                window_enabled=True,
                root=1,
                foreground_root=1,
            ),
            NS(
                rect=settled_rect,
                enabled=True,
                offscreen=False,
                focused=True,
                window_hwnd=1,
                window_enabled=True,
                root=1,
                foreground_root=1,
            ),
            NS(
                rect=settled_rect,
                enabled=True,
                offscreen=False,
                focused=True,
                window_hwnd=1,
                window_enabled=True,
                root=1,
                foreground_root=1,
            ),
        ]
    )
    monkeypatch.setattr(uia, "resolve_element", lambda *_: handle)
    monkeypatch.setattr(native_input, "live_state", lambda *_: next(states))
    monkeypatch.setattr(native_input, "_hit_ok", lambda *_: True)
    monkeypatch.setattr(native_input, "_typing_value", lambda *_: "hello")
    monkeypatch.setattr(win32, "virtual_screen", lambda: Rect(0, 0, 2560, 1440))
    monkeypatch.setattr(win32, "cursor_position", lambda: (0, 0))
    monkeypatch.setattr(win32, "set_cursor_position", lambda *_: None)
    monkeypatch.setattr(win32, "click_at", lambda *_: 3)
    monkeypatch.setattr(win32, "key_chord", lambda *_: 2)
    monkeypatch.setattr(win32, "type_unicode", lambda *_: 10)
    monkeypatch.setattr(native_input.time, "sleep", lambda _: None)
    request = NS(
        operation=Operation.TYPE_TEXT,
        point=None,
        element_id="el:composer",
        snapshot_id="snap:1",
        mode=InputMode.USER_PATH,
        text="hello",
        replace_existing=True,
        deadline_s=5.0,
        action_id="act:1",
        window_ref=WINDOW_REF,
    )
    receipt = native_input.execute(NS(worker=None, registry=None), request, lambda: None, NS(app_ref=APP_REF))
    assert receipt.dispatch_state.value == "dispatched"


def test_scroll_probes_interior_fallback_point_when_center_is_covered(monkeypatch):
    rect = Rect(100, 100, 500, 500)
    handle = NS(element_id="el:list", operations=("SCROLL",), rect=rect, hwnd=1, role="list")
    state = NS(
        rect=rect,
        enabled=True,
        offscreen=False,
        focused=False,
        window_hwnd=1,
        window_enabled=True,
        root=1,
        foreground_root=1,
    )
    scrolled: list[tuple[int, int]] = []
    monkeypatch.setattr(uia, "resolve_element", lambda *_: handle)
    monkeypatch.setattr(native_input, "live_state", lambda *_: state)
    # Center (300, 300) is covered, top-left quadrant (200, 200) is open.
    monkeypatch.setattr(native_input, "_hit_ok", lambda _w, _h, x, y: (x, y) != (300, 300))
    monkeypatch.setattr(uia, "wheel_reaches", lambda *_a, **_k: True)
    monkeypatch.setattr(uia, "scroll_percent", lambda *_a, **_k: None)
    monkeypatch.setattr(win32, "virtual_screen", lambda: Rect(0, 0, 2560, 1440))
    monkeypatch.setattr(win32, "cursor_position", lambda: (0, 0))
    monkeypatch.setattr(win32, "set_cursor_position", lambda *_: None)
    monkeypatch.setattr(win32, "scroll_wheel", lambda x, y, **_: scrolled.append((x, y)) or 2)
    request = NS(
        operation=Operation.SCROLL,
        point=None,
        element_id="el:list",
        snapshot_id="snap:1",
        mode=InputMode.USER_PATH,
        scroll={"notches": -3},
        deadline_s=5.0,
        action_id="act:1",
        window_ref=WINDOW_REF,
    )
    receipt = native_input.execute(NS(worker=None, registry=None), request, lambda: None, NS(app_ref=APP_REF))
    assert receipt.dispatch_state.value == "dispatched"
    assert scrolled == [(200, 200)]


def test_observe_reports_why_scoped_window_was_excluded(monkeypatch):
    driver = NativeWindowsDriver()
    driver._started = True
    driver._pid_by_app[APP_REF] = 42
    driver.registry.windows[WINDOW_REF] = uia.WindowHandle(WINDOW_REF, 999, APP_REF, 42)
    monkeypatch.setattr(driver, "_observe_windows", lambda _app: [])
    monkeypatch.setattr(win32, "foreground_window", lambda: 0)
    monkeypatch.setattr(win32.user32, "IsWindow", lambda _h: True)
    monkeypatch.setattr(win32, "window_process_id", lambda _h: 42)
    monkeypatch.setattr(win32.user32, "IsWindowVisible", lambda _h: True)
    monkeypatch.setattr(win32, "is_cloaked", lambda _h: True)
    with pytest.raises(DriverError, match="cloaked"):
        driver.observe(ScopeSpec(app_ref=APP_REF, window_refs=(WINDOW_REF,)))


def test_shutdown_refused_while_another_session_holds_lease(tmp_path):
    app = FakeApp(
        app_ref=APP_REF, window_ref=WINDOW_REF, elements=[FakeElement("button", "Save", operations=("CLICK",))]
    )
    driver = FakeDriver(app, evidence_dir=tmp_path / "evidence")
    broker = Broker(
        BrokerConfig(home=tmp_path, evidence_dir=tmp_path / "evidence", journal_path=tmp_path / "journal.sqlite"),
        driver=driver,
    )
    broker.start()
    try:
        owner = broker.ownership.create_session("owner")
        other = broker.ownership.create_session("other")
        broker.ownership.acquire(owner.session_id, "run:" + "1" * 24)
        with pytest.raises(ContractError, match="another session holds the desktop lease"):
            broker._m_shutdown(other, {})
        assert broker._m_shutdown(owner, {}) == {"stopping": True}
    finally:
        broker.close()
