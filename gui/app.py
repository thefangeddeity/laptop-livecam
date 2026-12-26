"""
camdash-gui — macOS operator GUI for hls-livecam-server.

A client, not a supervisor (run-2 §5, unchanged in run-3). `com.livecam.autostart`
and the `livecam` CLI own the pipeline's lifecycle; this window can be quit and
reopened while the stream keeps running. It ships alongside camdash, which keeps
working headless over SSH.

Layout follows run-3: three columns, the centre one owned by the feed. Side
columns are content-height and stack to the top, so the feed takes every pixel
they aren't using. Feed-mode controls sit directly under the video; supervision
actions live in the bottom toolbar. Those are different classes of action and the
layout says so.

Threading: the render thread does no probing, no process scans, no shell-outs.
FastWorker/SlowWorker own those; control actions run via probes.run_async.
"""

# NO BYTECODE NEXT TO THE SOURCE -- see bin/broadcast-api for the full
# reasoning. Short version: this package lives inside the .app, a .pyc
# written beside it breaks the bundle's seal, and TCC drops the camera grant
# when the seal is repaired. Set in code because not every process that
# imports this comes through the launcher that exports the variable.
import sys
sys.dont_write_bytecode = True

import os
import sys
import time

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QFont, QGuiApplication, QIcon
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from . import probes, tokens as T
from .video import VideoWorker
from .widgets import (
    Chip, Divider, FeedView, Meter, Panel, StatRow, StatusPill, StatusRow,
    _font, tabular,
)

cd = probes.cd


def _toggle_style(btn, on):
    """Apply §5 toggle-on state via a QSS property; repolish to make it take.

    Skips when unchanged — a repolish is a full style recompute, and this runs on
    every snapshot.
    """
    want = "true" if on else "false"
    if btn.property("toggled") == want:
        return
    btn.setProperty("toggled", want)
    btn.style().unpolish(btn)
    btn.style().polish(btn)


def confirm(parent, title, text):
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    box.setIcon(QMessageBox.NoIcon)
    box.setStandardButtons(QMessageBox.Yes | QMessageBox.Cancel)
    box.setDefaultButton(QMessageBox.Cancel)
    box.setStyleSheet(T.QSS)
    return box.exec() == QMessageBox.Yes


# ── Left column ──────────────────────────────────────────────────
class SystemPanel(Panel):
    """Row labels are Title Case, matching the Windows node. Only section titles
    are uppercase (§3); shouting every label costs legibility for nothing."""

    def __init__(self):
        super().__init__("System")
        self.cpu = Meter("CPU")
        self.mem = Meter("Memory")
        self.swap = Meter("Swap")
        self.load = Meter("Load")
        for m in (self.cpu, self.mem, self.swap, self.load):
            self.add(m)
        self.ram = StatRow("RAM free")
        self.add(self.ram)
        # CPU temp is only a row where it can be read: macOS has no sensor
        # API without root, and a row that reads "—" forever is a lamp that
        # cannot light. Same reason the SMART panel went (internal SSDs give
        # smartctl nothing): its slot is Detection now. Disk write is the one
        # disk fact that changes.
        self.temp = StatRow("CPU temp")
        if cd._cpu_temp() != "?":
            self.add(self.temp)
        self.write = StatRow("Disk write")
        self.add(self.write)

    def update_from(self, snap):
        cores = snap.get("cores", 1) or 1
        self.cpu.set(snap.get("c", 0.0))
        self.mem.set(snap.get("m", 0.0))
        swap = snap.get("swap")
        spct = getattr(swap, "percent", 0.0)
        self.swap.set(spct, text=f"{spct:.1f}% [{snap.get('stype', '?').lower()}]")
        l = snap.get("l", 0.0)
        self.load.set(min(l / cores * 100, 100), text=f"{l:.2f}/{cores}")
        self.ram.set(f"{snap.get('avail', 0)} MB")
        t = snap.get("cputemp", "?")
        # No SMC access on macOS without extra tooling — shown as unavailable,
        # not faked.
        self.temp.set("—" if t == "?" else f"{t}°C",
                      T.TEXT_MUTED if t == "?" else T.TEXT)
        self.write.set(f"{snap.get('disk', 0.0):.2f} MB/s")


# Words for the stored alert classes. The server keeps them unexpanded
# ('living' = every animate class the model emits), so this reads the same
# keys the viewer's checkboxes write.
_CLASS_WORDS = {"living": "everything alive", "human": "people", "cat": "cats",
                "dog": "dogs", "bird": "birds", "other": "other animals",
                "plant": "plants", "motion": "any motion"}


def _classes_text(raw):
    keys = [k.strip() for k in (raw or "").split(",") if k.strip()]
    if not keys:
        return "nothing"
    if "living" in keys:
        keys = ["living"] + [k for k in keys if k not in
                             ("living", "human", "cat", "dog", "bird", "other")]
    return ", ".join(_CLASS_WORDS.get(k, k) for k in keys)


class DetectionPanel(Panel):
    """What the camera is watching for, and how hard it can afford to look.

    Every value comes from the server's own answers (/api/pipeline,
    /api/detect-always, /api/notify-classes, /api/low-power) -- the GUI never
    guesses the detector's state from which processes happen to exist.
    """

    def __init__(self, win):
        super().__init__("Detection")
        self.win = win
        self.state = StatusRow("Detection")
        self.classes = StatRow("Alerts for")
        self.rate = StatRow("Rate")
        self.cv = StatusRow("CV render")
        self.lowp = StatusRow("Low power")
        for w in (self.state, self.classes, self.rate, self.cv, self.lowp):
            self.add(w)
        self.why = QLabel("")
        self.why.setObjectName("Hint")
        self.why.setFont(_font(T.T_HINT))
        self.why.setWordWrap(True)
        self.why.hide()      # only takes a line when it has something to say
        self.add(self.why)

        row = QHBoxLayout()
        row.setSpacing(4)
        self.b_detect = QPushButton("Detection")
        self.b_detect.setProperty("density", "compact")
        self.b_detect.setToolTip("Turn detection and alerts on or off for this node")
        self.b_detect.clicked.connect(self._toggle_detect)
        self.b_low = QPushButton("Low power")
        self.b_low.setProperty("density", "compact")
        self.b_low.setToolTip("Stop the CV render, detection, the recorder and room audio "
                              "on a machine that cannot keep up")
        self.b_low.clicked.connect(self._toggle_low)
        self.b_snap = QPushButton("Snapshot to chat")
        self.b_snap.setProperty("density", "compact")
        self.b_snap.setToolTip("Send the detector's current picture to the alert chat now")
        self.b_snap.clicked.connect(self._snapshot)
        for b in (self.b_detect, self.b_low, self.b_snap):
            row.addWidget(b)
        row.addStretch(1)
        self.add_layout(row)
        self._note = ""

    def _refresh(self, _=None):
        self.win.slow.refresh_now()

    def _toggle_detect(self):
        on = self.win.last.get("detect_always") == "true"
        probes.run_async(probes.set_detect, not on, done=self._refresh)

    def _toggle_low(self):
        pipe = self.win.last.get("pipeline") or {}
        on = bool(pipe.get("low_power"))
        if not on and not confirm(self.win, "Low power",
                                  "Low power stops the CV render, detection (so alerts), "
                                  "the evidence recorder and room audio.\nTurn it on?"):
            return
        probes.run_async(probes.set_low_power, not on, done=self._refresh)

    def _snapshot(self):
        self._note = "sending…"
        self.why.setText(self._note)
        self.why.show()

        def done(res):
            code, text = res if isinstance(res, tuple) else (None, "")
            self._note = ("sent to the chat" if code == 200 else
                          "notifications are not set up on this node" if code == 409 else
                          f"not sent: {text or code}")
            self._refresh()
        probes.run_async(probes.send_snapshot, done=done)

    def update_from(self, snap):
        pipe = snap.get("pipeline")
        det = snap.get("detect_always", "?")
        svc = snap.get("svc", False)
        if pipe is None or det == "?":
            for r in (self.state, self.cv, self.lowp):
                r.set("unknown", "UNKNOWN")
            self.rate.set("—", T.TEXT_MUTED)
            self.classes.set("—", T.TEXT_MUTED)
            self.why.setText("the server is not answering")
            self.why.show()
            for b in (self.b_detect, self.b_low, self.b_snap):
                b.setEnabled(False)
            return
        low = bool(pipe.get("low_power"))
        on = det == "true" and not low
        self.state.set("on" if on else "off", "UP" if on else "OFF")
        self.classes.set(_classes_text(snap.get("notify_classes")))
        reason = pipe.get("detect_gate_reason") or ""
        if not on:
            self.rate.set("off (low power)" if low else "off", T.TEXT_MUTED)
        elif reason.startswith("alerts on"):
            self.rate.set("~1/s (older CPU)", T.WARN)
        else:
            self.rate.set("full")
        cap = pipe.get("cv_capable", "unknown")
        self.cv.set({"ok": "available", "unfit": "not on this CPU"}.get(cap, "unknown"),
                    {"ok": "OK", "unfit": "OFF"}.get(cap, "UNKNOWN"))
        self.lowp.set("on" if low else "off", "WARN" if low else "OFF")
        hint = self._note or (reason if on and reason else "")
        self.why.setText(hint)
        self.why.setVisible(bool(hint))
        self._note = ""
        _toggle_style(self.b_detect, on)
        _toggle_style(self.b_low, low)
        self.b_detect.setEnabled(svc and not low)
        self.b_low.setEnabled(svc)
        self.b_snap.setEnabled(svc and on)


class ProcessPanel(Panel):
    """As many process rows as the column has room for, never a fixed count.

    This was a fixed 24 rows sized to a 900px window -- and a fixed list sets
    the WINDOW's minimum height: 939px once the pipeline panel grew, on a
    fleet with an 800px-tall screen (amira), so the bottom bar sat off-screen.
    Rows now live in a box that claims no height of its own; on every resize
    the panel shows only the rows that fit. The busiest processes are at the
    top, so a short column loses the idle tail first.
    """

    MAX_ROWS = 24

    def __init__(self):
        super().__init__("Processes")
        self.rows = []
        box = QWidget()
        # Ignored: the layout never sizes the column from the list, which is
        # what lets the window shrink to the screen.
        box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Ignored)
        box.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        for _ in range(self.MAX_ROWS):
            r = StatRow("—")
            lay.addWidget(r)
            self.rows.append(r)
        lay.addStretch(1)
        self._box = box
        self.body.addWidget(box, 1)
        self._fit()

    def _fit(self):
        row_h = max(1, self.rows[0].sizeHint().height() + 6)
        n = max(3, min(self.MAX_ROWS, self._box.height() // row_h))
        for i, r in enumerate(self.rows):
            r.setVisible(i < n)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def update_from(self, snap):
        procs = snap.get("procs", [])
        for i, row in enumerate(self.rows):
            if i < len(procs):
                name, cpu = procs[i]
                row.k.setText(name[:22])
                color = (T.CRITICAL if cpu > 30 else
                         T.WARN if cpu > 10 else
                         T.TEXT if cpu > 2 else T.TEXT_MUTED)
                row.set(f"{cpu:5.1f}%", color)
            else:
                row.k.setText("")
                row.set("")


# ── Centre column: the feed is the hero ──────────────────────────
class FeedPanel(Panel):
    """Video, then the feed-mode strip directly beneath it (run-3 §2).

    Mode buttons sit where the operator's eye already is. Buzz is fenced off
    behind a divider and right-aligned: it makes a noise in someone's living
    room and must not read as the sixth item in a button block.
    """

    def __init__(self, win):
        super().__init__("Feed")
        self.win = win

        self.view = FeedView()
        self.body.addWidget(self.view, 1)

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        self.mode = QLabel("—")
        self.mode.setFont(_font(T.T_BADGE))
        self.mode.setStyleSheet(f"color: {T.TEXT_DIM}; font-weight: 600;")
        # Kept verbatim per run-3 §5 — macOS-only, and flagged for backport to
        # the Windows node.
        self.delay = Chip("PREVIEW ~1s  ·  VIEWERS ~4–7s")
        foot.addWidget(self.mode)
        foot.addStretch(1)
        foot.addWidget(self.delay)
        self.add_layout(foot)

        self.add(Divider())

        # Toolbar density: this row packs six buttons, a checkbox, and Buzz
        # into one line -- the panel's normal 6px/10px button padding only
        # fits that comfortably at the widest window sizes. Every control
        # below gets density="compact" (tighter QSS padding, see tokens.py)
        # rather than shrinking the window's other buttons.
        GUTTER = 10  # consistent gap between logical groups, was 4/6/10 mixed

        def _compact(w):
            w.setProperty("density", "compact")
            return w

        strip = QHBoxLayout()
        strip.setSpacing(4)
        # Feed toggle owns the decoder, not just the picture. Off by default.
        self.b_feed = _compact(QPushButton("Feed"))
        self.b_feed.setToolTip("Show the preview and start the decoder")
        self.b_feed.clicked.connect(lambda: self.win.toggle_feed())
        strip.addWidget(self.b_feed)

        # run-8 §3 put Pause here too; run-11 §1 corrects that -- Pause is a
        # server control (mediamtx/broadcast-api on/off), not a feed-mode
        # action, and now lives in the footer next to Stop server. Repair
        # stays: it genuinely reconverges the feed pipeline.
        strip.addWidget(Divider(vertical=True))
        strip.addSpacing(GUTTER)
        self.b_repair = _compact(QPushButton("Repair"))
        self.b_repair.clicked.connect(self._repair)
        strip.addWidget(self.b_repair)

        strip.addSpacing(GUTTER)
        strip.addWidget(Divider(vertical=True))
        strip.addSpacing(GUTTER)
        # The server's modes, the viewer's words: Show / CV / Hide. Blur is a
        # separate latching switch (/api/blur-mode), not a mode. This strip
        # used to send `cloak` for Blur -- which the server now maps to CV --
        # and B&W posted to /api/bw-mode, now an alias of Blur, while only
        # enabling itself in a mode the server no longer reports.
        self.b_show = _compact(QPushButton("Show"))
        self.b_cv = _compact(QPushButton("CV"))
        self.b_hide = _compact(QPushButton("Hide"))
        self.b_hide.setObjectName("Guarded")
        for b, m in ((self.b_show, "show"), (self.b_cv, "cv"), (self.b_hide, "hide")):
            b.clicked.connect(lambda _=False, mode=m: self._set_mode(mode))
            strip.addWidget(b)

        self.b_blur = _compact(QPushButton("Blur"))
        self.b_blur.setCheckable(True)
        self.b_blur.setToolTip("Blur the picture for every viewer (the detector still sees it)")
        self.b_blur.clicked.connect(self._toggle_blur)
        strip.addSpacing(GUTTER)
        strip.addWidget(self.b_blur)

        self.sup_status = QLabel("")
        self.sup_status.setObjectName("Hint")
        self.sup_status.setFont(_font(T.T_HINT))
        strip.addSpacing(6)
        strip.addWidget(self.sup_status)

        strip.addStretch(1)
        strip.addWidget(Divider(vertical=True))
        strip.addSpacing(GUTTER)
        # Call is gone until RTC calls exist: a disabled key with "not wired
        # yet" on it was a promise on the panel, not a control.
        self.b_buzz = _compact(QPushButton("Buzz"))
        self.b_buzz.setObjectName("Buzz")
        self.b_buzz.clicked.connect(self._buzz)
        strip.addWidget(self.b_buzz)
        self.add_layout(strip)

    def _refresh(self, _=None):
        self.win.slow.refresh_now()

    def _set_mode(self, mode):
        probes.run_async(probes.set_feed_mode, mode, done=self._refresh)

    def _toggle_blur(self):
        probes.run_async(probes.set_blur, not self.win.last.get("blur", False),
                         done=self._refresh)

    def _buzz(self):
        QGuiApplication.beep()
        probes.run_async(probes.buzz)

    # -- supervision actions (moved from the footer, run-8 §3) --
    def _repair(self):
        if not confirm(self.win, "Repair",
                       "Kill stray ffmpeg and reconverge the pipeline?\n"
                       "The stream will drop for about 15 seconds."):
            return
        self.win.set_action_busy(True, "Repairing…")
        probes.run_async(cd._livecam, "repair",
                         done=lambda _: self.win.set_action_busy(False))

    def update_from(self, snap):
        mode = snap.get("feed_mode", "show")
        blur = bool(snap.get("blur", False))
        svc = snap.get("svc", False)
        pipe = snap.get("pipeline") or {}
        eff = pipe.get("mode_effective") or mode

        label = {"show": "SHOW", "cv": "CV", "hide": "HIDE"}.get(eff, eff.upper())
        if blur and eff != "hide":
            label += " · BLUR"
        if pipe.get("low_power") and mode == "cv" and eff != "cv":
            label += "  (CV paused: low power)"
        self.mode.setText(label)

        _toggle_style(self.b_show, svc and mode == "show")
        _toggle_style(self.b_cv, svc and mode == "cv")
        _toggle_style(self.b_hide, svc and mode == "hide")

        self.b_blur.blockSignals(True)
        self.b_blur.setChecked(blur)
        self.b_blur.blockSignals(False)
        _toggle_style(self.b_blur, svc and blur)

        for b in (self.b_show, self.b_hide, self.b_blur, self.b_buzz):
            b.setEnabled(svc)
        # CV is the costly render: say why it is unavailable rather than
        # leaving a key that silently does nothing.
        cap = pipe.get("cv_capable")
        cv_ok = svc and cap != "unfit" and not pipe.get("low_power")
        self.b_cv.setEnabled(cv_ok)
        self.b_cv.setToolTip("CV render" if cv_ok else
                             "CV is not available on this CPU" if cap == "unfit" else
                             "CV is paused while Low power is on" if pipe.get("low_power") else
                             "CV render")
        _toggle_style(self.b_feed, self.win.feed_on)

        busy = self.win.action_busy
        self.b_repair.setEnabled(svc and not busy)
        self.sup_status.setText(self.win.action_label if busy else "")
        self.sup_status.setStyleSheet(f"color: {T.WARN if busy else T.TEXT_MUTED};")


# ── Right column ─────────────────────────────────────────────────
class NodePanel(Panel):
    """Where this node is and how to reach it (run-3 §4a)."""

    def __init__(self):
        super().__init__("Node")
        # Field order matches the Windows node.
        self.ts = StatRow("Tailscale")
        self.lan = StatRow("Local IP")
        self.host = StatRow("Hostname")
        self.http = StatRow("HTTP")
        self.hls = StatRow("HLS")
        self.server = StatusRow("Server")
        for w in (self.ts, self.lan, self.host, self.http, self.hls, self.server):
            self.add(w)

    def update_from(self, snap):
        node = snap.get("node") or {}
        self.host.set(node.get("hostname", "—"))
        self.lan.set(snap.get("lan_ip", "—"))

        ts = node.get("tailscale", "")
        if ts:
            self.ts.set(ts)
        else:
            # §7 'Pending' rather than omitting the row — an absent field and an
            # unconfigured one are different facts.
            self.ts.set("Pending", T.TEXT_MUTED)

        self.http.set(f":{cd.API_PORT}")
        self.hls.set(f":{cd.HLS_PORT}/cam")
        self.server.set("running" if snap.get("svc") else "stopped",
                        "UP" if snap.get("svc") else "DOWN")


class StackPanel(Panel):
    """The pipeline, stage by stage, as the server MEASURED it (/api/pipeline).

    This used to read process liveness -- "ffmpeg is a process, so up" -- and
    a capture wedged in avformat_open_input is a process too: alive, burning
    CPU, producing nothing. /api/pipeline reports each stage from evidence
    (frames, segments, the RTSP session), so that is what these rows show.
    LIVE stays reserved for on-air facts (camera, HLS); background stages read
    `up`. A stage the server could not measure reads unknown, never DOWN.
    """

    _WORDS = {"ok": None, "fail": ("DOWN", "DOWN"), "pending": ("starting", "PENDING"),
              "disabled": ("off", "OFF"), "off": ("off", "OFF")}

    def __init__(self):
        super().__init__("Pipeline")
        self.cam = StatusRow("Camera")
        self.mediamtx = StatusRow("MediaMTX")
        self.rtsp = StatusRow("RTSP")
        self.hls = StatusRow("HLS")
        self.mic = StatusRow("Mic")
        self.rec = StatusRow("Recording")
        self.web = StatusRow("HTTP")
        for w in (self.cam, self.mediamtx, self.rtsp, self.hls, self.mic, self.rec, self.web):
            self.add(w)
        self.fps = StatRow("FPS")
        self.add(self.fps)
        self.detail = QLabel("")
        self.detail.setObjectName("Hint")
        self.detail.setFont(_font(T.T_HINT))
        self.detail.setWordWrap(True)
        self.detail.hide()
        self.add(self.detail)

    def _stage(self, row, value, on_air):
        if value is None:
            row.set("unknown", "UNKNOWN")
            return
        w = self._WORDS.get(str(value).lower())
        if w is None:
            row.set("LIVE" if on_air else "up", "LIVE" if on_air else "UP")
        else:
            row.set(*w)

    def update_from(self, snap):
        svc = snap.get("svc", False)
        pipe = snap.get("pipeline")
        if pipe is None:
            for r in (self.cam, self.mediamtx, self.rtsp, self.hls, self.mic, self.rec):
                r.set("unknown", "UNKNOWN")
            self.web.set("DOWN" if not snap.get("api") else "no answer",
                         "DOWN" if not snap.get("api") else "WARN")
            self.fps.set("N/A")
            msg = "" if not svc else "the server is not answering /api/pipeline"
            self.detail.setText(msg)
            self.detail.setVisible(bool(msg))
            return
        cam = pipe.get("camera")
        if cam == "fail" and not snap.get("v4l2"):
            self.cam.set("NO CAMERA", "NO CAMERA")
        else:
            self._stage(self.cam, cam, True)
        self._stage(self.mediamtx, pipe.get("mediamtx"), False)
        self._stage(self.rtsp, pipe.get("rtsp"), False)
        self._stage(self.hls, pipe.get("hls"), True)
        self._stage(self.mic, pipe.get("mic"), False)
        self.rec.set("on" if pipe.get("recording") else "off",
                     "UP" if pipe.get("recording") else "OFF")
        self.web.set("LIVE", "LIVE")
        self.fps.set(cd.read_device_env().get("FRAMERATE", "?") if svc else "N/A")
        bad = cam not in ("ok", None) or pipe.get("rtsp") not in ("ok", None)
        msg = (pipe.get("detail") or "") if bad else ""
        self.detail.setText(msg)
        self.detail.setVisible(bool(msg))


class MessagePanel(Panel):
    def __init__(self, win):
        super().__init__("Message")
        self.win = win

        head = QHBoxLayout()
        hint = QLabel("Leave a note for viewers")
        hint.setObjectName("Hint")
        hint.setFont(_font(T.T_HINT))
        self.count = QLabel("0/120")
        self.count.setObjectName("Hint")
        self.count.setFont(_font(T.T_HINT))
        tabular(self.count)
        head.addWidget(hint)
        head.addStretch(1)
        head.addWidget(self.count)
        self.add_layout(head)

        self.box = QPlainTextEdit()
        self.box.setObjectName("MsgBox")
        self.box.setFont(_font(T.T_BODY))
        self.box.setPlaceholderText("(no message)")
        self.box.setMinimumHeight(96)
        # ClickFocus, not the default StrongFocus: otherwise this is the first
        # focusable widget in the window and silently swallows keystrokes aimed
        # at the dashboard the moment it opens.
        self.box.setFocusPolicy(Qt.ClickFocus)
        self.box.textChanged.connect(self._on_change)
        self.add(self.box)

        btns = QHBoxLayout()
        btns.setSpacing(6)
        self.b_save = QPushButton("Save")
        self.b_save.setObjectName("Primary")
        self.b_save.clicked.connect(self._save)
        self.b_clear = QPushButton("Clear")
        self.b_clear.clicked.connect(self._clear)
        # run-3 §4d: editing with no way to abandon changes is a real gap.
        self.b_cancel = QPushButton("Cancel")
        self.b_cancel.clicked.connect(self._cancel)
        for b in (self.b_save, self.b_clear, self.b_cancel):
            btns.addWidget(b)
        btns.addStretch(1)
        self.add_layout(btns)

        # Lock and the API health share a row, as on Windows — the API state is a
        # one-word reassurance, not a headline that needs its own line.
        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        self.lock = QCheckBox("Lock message")
        self.lock.clicked.connect(self._toggle_lock)
        self.api = QLabel("API —")
        self.api.setObjectName("Hint")
        self.api.setFont(_font(T.T_HINT))
        foot.addWidget(self.lock)
        foot.addStretch(1)
        foot.addWidget(self.api)
        self.add_layout(foot)

        self._server_text = ""
        self._locked = False

    def _on_change(self):
        text = self.box.toPlainText()
        if len(text) > probes.MAX_MSG:
            # Enforce the 120-char contract at the widget, not just server-side.
            cur = self.box.textCursor()
            pos = cur.position()
            self.box.blockSignals(True)
            self.box.setPlainText(text[:probes.MAX_MSG])
            cur.setPosition(min(pos, probes.MAX_MSG))
            self.box.setTextCursor(cur)
            self.box.blockSignals(False)
            text = self.box.toPlainText()
        n = len(text)
        remaining = probes.MAX_MSG - n
        color = (T.HEALTHY if remaining > 20 else
                 T.WARN if remaining > 0 else T.CRITICAL)
        self.count.setText(f"{n}/{probes.MAX_MSG}")
        self.count.setStyleSheet(f"color: {color};")
        self._sync_buttons()

    def _sync_buttons(self):
        dirty = self.box.toPlainText() != self._server_text
        self.b_save.setEnabled(not self._locked and dirty)
        self.b_clear.setEnabled(not self._locked and bool(self.box.toPlainText()))
        self.b_cancel.setEnabled(not self._locked and dirty)

    def _save(self):
        text = self.box.toPlainText()[:probes.MAX_MSG]

        def done(_):
            self._server_text = text

        probes.run_async(cd.write_broadcast, text, done=done)

    def _clear(self):
        if not confirm(self.win, "Clear message", "Clear the viewer message?"):
            return
        self.box.setPlainText("")
        probes.run_async(cd.write_broadcast, "")

    def _cancel(self):
        """Abandon unsaved edits — revert to what the server currently holds."""
        self.box.blockSignals(True)
        self.box.setPlainText(self._server_text)
        self.box.blockSignals(False)
        self._on_change()

    def _toggle_lock(self):
        probes.run_async(probes.toggle_msg_lock,
                         done=lambda _: self.win.slow.refresh_now())

    def update_from(self, snap):
        self._locked = snap.get("msg_lock", "false") == "true"
        self.lock.blockSignals(True)
        self.lock.setChecked(self._locked)
        self.lock.blockSignals(False)

        server = snap.get("broadcast", "")
        self._server_text = server
        # Never clobber an in-progress edit: only adopt the server's text when
        # the operator isn't typing and hasn't got unsaved changes.
        if not self.box.hasFocus() and self.box.toPlainText() != server:
            self.box.blockSignals(True)
            self.box.setPlainText(server)
            self.box.blockSignals(False)
            self._on_change()

        self.box.setReadOnly(self._locked)
        self._sync_buttons()
        up = snap.get("api")
        self.api.setText("API up" if up else "API down")
        self.api.setStyleSheet(f"color: {T.HEALTHY if up else T.CRITICAL};")


# ── CamHub (run-3 §4c) ───────────────────────────────────────────
class CamHubDialog(QDialog):
    """Edit the /cams grid slots. Backed by camdash's read_cams/write_cams.

    Matches camdash's scope deliberately: label and ip are editable, pinned is a
    toggle, and `stream_path`/`api_port` stay hand-edited in cams.json — same as
    upstream, so the two front-ends can't disagree about what they own.
    """

    SLOTS = 4

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Cam IPs")
        self.setStyleSheet(T.QSS)
        self.setMinimumWidth(440)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(T.GAP_REGION, T.GAP_REGION, T.GAP_REGION, T.GAP_REGION)
        lay.setSpacing(T.GAP_INTERNAL)

        title = QLabel("Cams")
        title.setObjectName("SectionTitle")
        title.setFont(_font(T.T_SECTION, upper=True))
        lay.addWidget(title)

        hint = QLabel("Slots shown in the /cams grid. stream_path and api_port "
                      "stay hand-edited in cams.json.")
        hint.setObjectName("Hint")
        hint.setFont(_font(T.T_HINT))
        hint.setWordWrap(True)
        lay.addWidget(hint)

        self.slots = cd.read_cams() or []
        while len(self.slots) < self.SLOTS:
            self.slots.append({"label": "", "ip": "", "stream_path": "", "pinned": False})

        self.rows = []
        for i in range(self.SLOTS):
            row = QHBoxLayout()
            row.setSpacing(6)
            pin = QCheckBox()
            pin.setChecked(bool(self.slots[i].get("pinned")))
            pin.setToolTip("Pinned")
            label = QLineEdit(self.slots[i].get("label", ""))
            label.setPlaceholderText("label")
            label.setMaxLength(12)
            ip = QLineEdit(self.slots[i].get("ip", ""))
            ip.setPlaceholderText("ip")
            ip.setMaxLength(15)
            up = QPushButton("↑")
            up.setFixedWidth(30)
            up.clicked.connect(lambda _=False, idx=i: self._move(idx, -1))
            down = QPushButton("↓")
            down.setFixedWidth(30)
            down.clicked.connect(lambda _=False, idx=i: self._move(idx, +1))
            clear = QPushButton("✕")
            clear.setFixedWidth(30)
            clear.clicked.connect(lambda _=False, idx=i: self._clear(idx))
            for w in (pin, label, ip, up, down, clear):
                row.addWidget(w)
            row.setStretch(1, 2)
            row.setStretch(2, 3)
            lay.addLayout(row)
            self.rows.append((pin, label, ip))

        lay.addWidget(Divider())
        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        save = QPushButton("Save")
        save.setObjectName("Primary")
        save.clicked.connect(self._save)
        btns.addWidget(cancel)
        btns.addWidget(save)
        lay.addLayout(btns)

    def _harvest(self):
        for i, (pin, label, ip) in enumerate(self.rows):
            self.slots[i]["pinned"] = pin.isChecked()
            self.slots[i]["label"] = label.text().strip()
            self.slots[i]["ip"] = ip.text().strip()

    def _repaint_rows(self):
        for i, (pin, label, ip) in enumerate(self.rows):
            pin.setChecked(bool(self.slots[i].get("pinned")))
            label.setText(self.slots[i].get("label", ""))
            ip.setText(self.slots[i].get("ip", ""))

    def _move(self, idx, delta):
        j = idx + delta
        if not (0 <= j < self.SLOTS):
            return
        self._harvest()
        self.slots[idx], self.slots[j] = self.slots[j], self.slots[idx]
        self._repaint_rows()

    def _clear(self, idx):
        self._harvest()
        self.slots[idx] = {"label": "", "ip": "", "stream_path": "", "pinned": False}
        self._repaint_rows()

    def _save(self):
        self._harvest()
        err = cd.write_cams(self.slots)
        if err:
            QMessageBox.warning(self, "Cam IPs", f"Could not save: {err}")
            return
        self.accept()


# ── Bottom action toolbar (run-3 §4b) ────────────────────────────
class BottomBar(QFrame):
    """Node-level actions + status readout.

    run-11 §1: Pause server moved here from the feed strip -- it toggles
    mediamtx/broadcast-api, the server function, and has nothing to do with
    the feed's visual mode; it sits next to Stop server, the other control
    on this same layer. Repair stayed under the feed (run-8 §3 was right
    about that one): it's a genuine pipeline-reconvergence action. Cam IPs
    is node-level too (Dark went: Hide is the privacy control now, and it
    renders server-side for every consumer) -- no obvious feed-adjacent home -- and On/Off
    toggles the launchd login agent, which outlives any single feed session.
    """

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.setObjectName("Panel")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(T.PANEL_PAD, 8, T.PANEL_PAD, 8)
        lay.setSpacing(6)

        self.b_onoff = QPushButton("Stop server")
        self.b_onoff.clicked.connect(self._onoff)
        self.b_pause = QPushButton("Pause server")
        self.b_pause.clicked.connect(self._pause)
        self.b_cams = QPushButton("Cam IPs")
        self.b_cams.clicked.connect(self._cams)
        # run-8/9 §5: derived light theme, matching the Windows node's control.
        self.b_theme = QPushButton("Light theme")
        self.b_theme.clicked.connect(lambda: self.win.toggle_theme())
        for b in (self.b_onoff, self.b_pause, self.b_cams, self.b_theme):
            lay.addWidget(b)

        lay.addStretch(1)

        self.status = QLabel("Ready")
        self.status.setObjectName("Hint")
        self.status.setFont(_font(T.T_HINT))
        lay.addWidget(self.status)

        lay.addSpacing(10)
        lay.addWidget(Divider(vertical=True))
        lay.addSpacing(10)

        # Build label sits with the licence badge rather than the status
        # readout: it is fixed identity, not changing state.
        build = QLabel(probes.version_label(short=True))
        build.setObjectName("Hint")
        build.setFont(_font(T.T_BADGE))
        build.setToolTip(f"Build: {probes.version_label()}")
        lay.addWidget(build)

        lay.addSpacing(10)
        lay.addWidget(Divider(vertical=True))
        lay.addSpacing(10)

        lic = QLabel("GPL 3.0")
        lic.setObjectName("Hint")
        lic.setFont(_font(T.T_BADGE))
        lay.addWidget(lic)

    def set_status(self, text, color=None):
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {color or T.TEXT_MUTED};")

    def _refresh(self, _=None):
        self.win.slow.refresh_now()

    def _onoff(self):
        enabled = self.win.last.get("enabled", False)
        action = "disable" if enabled else "enable"
        if not confirm(self.win, "Server On/Off",
                       f"{'Disable' if enabled else 'Enable'} the launchd login agent?\n"
                       f"This persists across reboots."):
            return
        self.win.set_action_busy(True, "Disabling…" if enabled else "Enabling…")
        probes.run_async(cd._livecam, action,
                         done=lambda _: self.win.set_action_busy(False))

    def _cams(self):
        CamHubDialog(self.win).exec()

    # Semantics unchanged from run-8 §3, only the label and location moved
    # (run-11 §1): manual on/off toggle for deliberate downtime, confirmation
    # -gated, session-only. Does not touch the login agent -- Stop server does.
    def _pause(self):
        running = self.win.last.get("svc", False)
        action = "stop" if running else "start"
        if not confirm(self.win, "Pause server",
                       f"{'Stop' if running else 'Start'} mediamtx and broadcast-api?"):
            return
        self.win.set_action_busy(True, "Stopping…" if running else "Starting…")
        probes.run_async(cd._livecam, action,
                         done=lambda _: self.win.set_action_busy(False))

    def update_from(self, snap):
        enabled = snap.get("enabled", False)
        svc = snap.get("svc", False)
        busy = self.win.action_busy
        self.b_onoff.setText("Stop server" if enabled else "Start server")
        self.b_onoff.setEnabled(not busy)
        self.b_pause.setText("Pause server" if svc else "Resume server")
        self.b_pause.setEnabled(not busy)
        self.set_status(self.win.action_label if busy else "Ready",
                        T.WARN if busy else None)


# ── Main window ──────────────────────────────────────────────────
class Dashboard(QWidget):
    def __init__(self):
        super().__init__()
        # The build goes in the title so it is readable from the window list
        # and from a screenshot, without needing the window focused.
        self.setWindowTitle(
            f"camdash — Laptop LiveCam Operator — {probes.version_label(short=True)}")
        self.resize(1400, 900)
        self.setStyleSheet(T.QSS)
        self.last = {}
        # Shared across FeedPanel (Pause/Repair) and BottomBar (On/Off): all
        # three ultimately shell out to `livecam`, which is not safe to run
        # concurrently with itself, so only one supervision action runs at a time
        # regardless of which panel started it.
        self.action_busy = False
        self.action_label = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(T.GAP_REGION, T.GAP_REGION, T.GAP_REGION, T.GAP_REGION)
        root.setSpacing(T.GAP_REGION)
        root.addLayout(self._build_header())

        self.p_system = SystemPanel()
        self.p_detect = DetectionPanel(self)
        self.p_procs = ProcessPanel()
        self.p_feed = FeedPanel(self)
        self.p_node = NodePanel()
        self.p_stack = StackPanel()
        self.p_msg = MessagePanel(self)

        cols = QHBoxLayout()
        cols.setSpacing(T.GAP_REGION)

        # Side columns: content-height panels stacked to the top, trailing
        # stretch soaking up the slack. That slack is what the feed reclaims.
        left = QVBoxLayout()
        left.setSpacing(T.GAP_REGION)
        left.addWidget(self.p_stack)
        left.addWidget(self.p_procs, 1)

        # PROCESSES sits under the feed rather than in a side column. The video is
        # 16:9; a tall narrow slot letterboxes it and the feed ends up surrounded
        # by dead bars — growing the panel without growing the picture. Parking a
        # content-height panel below takes the surplus height, so contain-fit
        # lands close to filling the width instead.
        centre = QVBoxLayout()
        centre.setSpacing(T.GAP_REGION)
        centre.addWidget(self.p_feed, 1)
        centre.addWidget(self.p_system)

        right = QVBoxLayout()
        right.setSpacing(T.GAP_REGION)
        for p in (self.p_detect, self.p_msg, self.p_node):
            right.addWidget(p)
        right.addStretch(1)

        cols.addLayout(left, 3)
        cols.addLayout(centre, 8)
        cols.addLayout(right, 3)
        root.addLayout(cols, 1)

        self.bottom = BottomBar(self)
        root.addWidget(self.bottom)

        self.panels = (self.p_system, self.p_detect, self.p_procs, self.p_feed,
                       self.p_node, self.p_stack, self.p_msg, self.bottom)

        # Split cadence: cheap counters at 500ms, everything that walks processes
        # or does I/O at 2.5s. See probes.FastWorker for why.
        self.fast = probes.FastWorker(interval_ms=500)
        self.fast.snapshot.connect(self.on_snapshot)
        self.fast.start()

        self.slow = probes.SlowWorker(interval_ms=2500)
        self.slow.snapshot.connect(self.on_snapshot)
        self.slow.start()

        # PM decision (run-7): the preview starts OFF and the decoder starts
        # stopped. This is not a mission-critical device -- the stack panels
        # report health, and web viewing is the primary use. Nothing here
        # affects the family-facing stream, which is served by mediamtx
        # regardless of whether this window decodes a preview.
        self.video = None
        self.feed_on = probes.read_feed_state(default=False)
        self._apply_video_state()

        self.clock = QTimer(self)
        self.clock.timeout.connect(self._tick_clock)
        self.clock.start(1000)
        self._tick_clock()

    def _build_header(self):
        bar = QHBoxLayout()
        bar.setContentsMargins(2, 0, 2, 0)

        # The product's own name, as the server reports it (/api/info).
        self.brand = QLabel("Laptop LiveCam")
        self.brand.setObjectName("Brand")
        self.brand.setFont(_font(T.T_BRAND))
        self.uptime = QLabel("—")
        self.uptime.setObjectName("Hint")
        self.uptime.setFont(_font(T.T_HINT))
        tabular(self.uptime)

        left = QVBoxLayout()
        left.setSpacing(1)
        left.addWidget(self.brand)
        left.addWidget(self.uptime)

        self.pill = StatusPill()
        self.qualifiers = QLabel("")
        self.qualifiers.setObjectName("Hint")
        self.qualifiers.setFont(_font(T.T_HINT))

        mid = QHBoxLayout()
        mid.setSpacing(8)
        mid.addWidget(self.pill)
        mid.addWidget(self.qualifiers)

        self.host = QLabel(cd.socket.gethostname())
        self.host.setFont(_font(T.T_BUTTON))
        self.host.setStyleSheet(f"color: {T.HEALTHY}; font-weight: 600;")
        self.time = QLabel("")
        self.time.setObjectName("Hint")
        self.time.setFont(_font(T.T_HINT))
        tabular(self.time)

        right = QVBoxLayout()
        right.setSpacing(1)
        right.addWidget(self.host, alignment=Qt.AlignRight)
        right.addWidget(self.time, alignment=Qt.AlignRight)

        bar.addLayout(left)
        bar.addStretch(1)
        bar.addLayout(mid)
        bar.addStretch(1)
        bar.addLayout(right)
        return bar

    def _tick_clock(self):
        self.time.setText(time.strftime("%H:%M:%S  %d-%b-%y"))

    def toggle_theme(self):
        want = "light" if T.THEME == "dark" else "dark"
        self.setStyleSheet(T.set_theme(want))
        self.bottom.b_theme.setText("Dark theme" if want == "light" else "Light theme")
        # Custom-painted widgets cache colors between calls; force one repaint
        # each rather than waiting out the next 500ms tick.
        self.pill._repaint()
        self.p_feed.view.update()
        for panel in (self.p_system,):
            for m in (panel.cpu, panel.mem, panel.swap, panel.load):
                m.bar.update()

    def set_action_busy(self, busy, label=""):
        self.action_busy = busy
        self.action_label = label
        self.p_feed.update_from(self.last)
        self.bottom.update_from(self.last)

    def on_snapshot(self, partial):
        # Two workers on different cadences both feed this; merge, then render
        # from the merged view so panels never see a half-populated snapshot.
        self.last.update(partial)
        snap = self.last
        if "svc" not in snap:
            return   # nothing from SlowWorker yet; don't paint a false OFF state

        up = snap.get("up", 0)
        self.uptime.setText(f"uptime {up // 3600}h {(up % 3600) // 60}m")

        svc = snap.get("svc", False)
        base = cd.system_status(snap.get("hls", "DOWN"), snap.get("ff"), snap.get("mm"), snap.get("v4l2"))

        # §2/§6c: the on-air pill is RED and pulsing. Service-up rows stay green.
        if not svc:
            self.pill.set_state("OFF", "OFF")
        elif base == "LIVE":
            self.pill.set_state("LIVE", "LIVE")
        else:
            self.pill.set_state(base)

        quals = []
        if not svc:
            quals.append("services stopped")
        elif base == "NO CAMERA":
            quals.append("plug in the camera")
        elif base in ("DEGRADED", "ERROR", "DOWN"):
            quals.append("suggest repair")
        if svc and snap.get("feed_mode") == "hide":
            quals.append("feed hidden for everyone")
        self.qualifiers.setText(" | ".join(quals))
        prod = (snap.get("info") or {}).get("product")
        if prod and self.brand.text() != prod:
            self.brand.setText(prod)

        for p in self.panels:
            p.update_from(snap)

        # Server down means no live source; drop the frame rather than let the
        # decoder's last texture linger (stale-frame rule).
        if not svc and self.feed_on:
            self.p_feed.view.clear_signal()

    # ── preview decoder lifecycle ────────────────────────────────
    def _want_video(self):
        """Decode only when the operator asked for it AND someone can see it."""
        return (self.feed_on
                and self.isVisible()
                and not self.isMinimized()
                and not self.window().windowState() & Qt.WindowMinimized)

    def _apply_video_state(self):
        want = self._want_video()
        if want and self.video is None:
            # QThread can't be restarted once stopped; make a fresh one.
            self.video = VideoWorker(probes.RTSP_URL)
            self.video.frame.connect(self.p_feed.view.set_frame)
            self.video.signal_lost.connect(self.p_feed.view.clear_signal)
            self.video.start()
        elif not want and self.video is not None:
            self.video.stop()
            self.video = None
            self.p_feed.view.clear_signal()
        self.p_feed.view.set_off(not self.feed_on)

    def toggle_feed(self):
        self.feed_on = not self.feed_on
        probes.write_feed_state(self.feed_on)   # keep camdash in step
        self._apply_video_state()

    def changeEvent(self, event):
        # Minimise/restore is the cheap, reliable visibility signal on macOS;
        # true occlusion isn't exposed to Qt.
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange:
            self._apply_video_state()

    def showEvent(self, event):
        super().showEvent(event)
        self._apply_video_state()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._apply_video_state()

    def closeEvent(self, event):
        if self.video is not None:
            self.video.stop()
        self.fast.stop()
        self.slow.stop()
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("camdash")
    icon_path = os.path.join(os.path.dirname(__file__), "assets", "AppIcon.icns")
    if os.path.exists(icon_path):
        # Not a bundled .app -- launched as `python -m gui.app` -- so there is
        # no Info.plist to read CFBundleIconFile from. Qt sets the Dock tile
        # for the running process directly from this at runtime instead.
        app.setWindowIcon(QIcon(icon_path))
    f = QFont()
    f.setPixelSize(T.T_BUTTON[0])
    app.setFont(f)
    win = Dashboard()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
