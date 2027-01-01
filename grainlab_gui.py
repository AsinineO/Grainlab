"""
grainlab - desktop app.  Pick a show folder or movie, choose an encoder and where you want to sit between
"closest to the original" and "smallest files", and it measures, tunes and encodes everything,
showing what it is doing as it goes.
"""
import os, sys, io, time, argparse, tempfile, subprocess, traceback

# no console windows flashing up for every ffmpeg call when running as a windowed exe
if os.name == "nt":
    _orig_init = subprocess.Popen.__init__
    def _quiet_init(self, *a, **k):
        k.setdefault("creationflags", 0x08000000)   # CREATE_NO_WINDOW
        _orig_init(self, *a, **k)
    subprocess.Popen.__init__ = _quiet_init

from PySide6.QtCore import Qt, QThread, Signal, QObject, QTimer, QUrl
from PySide6.QtGui import QPixmap, QImage, QPalette, QColor, QFont, QDesktopServices, QIcon
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel,
                               QPushButton, QComboBox, QSlider, QCheckBox, QGroupBox, QDoubleSpinBox, QSpinBox,
                               QProgressBar, QTabWidget, QTableWidget, QTableWidgetItem, QPlainTextEdit, QFileDialog,
                               QScrollArea, QFrame, QSizePolicy, QHeaderView, QMessageBox, QStyleFactory)

import grainlab as G

APP_NAME = "grainlab"
ACCENT = "#e0a030"

STYLE = f"""
QWidget {{ color: #e6e6e6; font-size: 10pt; }}
QMainWindow, QWidget#root {{ background: #16181c; }}
QGroupBox {{ background: #1f2228; border: 1px solid #2c3038; border-radius: 10px; margin-top: 14px; padding: 12px 12px 10px 12px; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 12px; top: 2px; padding: 0 4px; color: #9aa3b2; font-weight: 600; letter-spacing: 1px; }}
QLabel#h1 {{ font-size: 20pt; font-weight: 700; color: #ffffff; }}
QLabel#sub {{ color: #8a93a3; }}
QLabel#phase {{ font-size: 14pt; font-weight: 600; color: #ffffff; }}
QLabel#muted {{ color: #8a93a3; }}
QLabel#drop {{ border: 2px dashed #3a404b; border-radius: 10px; padding: 16px; color: #8a93a3; background: #1a1d22; }}
QLabel#drop[hot="true"] {{ border-color: {ACCENT}; color: {ACCENT}; }}
QLabel#preview {{ background: #0e0f12; border-radius: 8px; color: #5d6470; }}
QPushButton {{ background: #2a2e36; border: 1px solid #3a404b; border-radius: 7px; padding: 7px 14px; }}
QPushButton:hover {{ background: #323743; }}
QPushButton:disabled {{ color: #5d6470; background: #22252b; }}
QPushButton#start {{ background: {ACCENT}; color: #16181c; font-weight: 700; border: none; padding: 10px 18px; font-size: 11pt; }}
QPushButton#start:hover {{ background: #f0b545; }}
QPushButton#start:disabled {{ background: #5a4a2a; color: #2a2a2a; }}
QComboBox, QSpinBox, QDoubleSpinBox {{ background: #2a2e36; border: 1px solid #3a404b; border-radius: 6px; padding: 5px 8px; }}
QComboBox QAbstractItemView {{ background: #2a2e36; selection-background-color: #3a404b; }}
QSlider::groove:horizontal {{ height: 6px; border-radius: 3px;
    background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #4a9d6f, stop:0.5 {ACCENT}, stop:1 #c0584a); }}
QSlider::handle:horizontal {{ background: #ffffff; width: 18px; height: 18px; margin: -7px 0; border-radius: 9px; }}
QProgressBar {{ background: #2a2e36; border: none; border-radius: 6px; height: 12px; text-align: center; color: transparent; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 6px; }}
QProgressBar#overall::chunk {{ background: #4a9d6f; }}
QTabWidget::pane {{ border: 1px solid #2c3038; border-radius: 8px; background: #1f2228; }}
QTabBar::tab {{ background: transparent; padding: 7px 14px; color: #8a93a3; }}
QTabBar::tab:selected {{ color: #ffffff; border-bottom: 2px solid {ACCENT}; }}
QTableWidget {{ background: #1f2228; gridline-color: #2c3038; border: none; }}
QHeaderView::section {{ background: #23262d; color: #9aa3b2; border: none; padding: 5px; }}
QPlainTextEdit {{ background: #121418; border: none; font-family: Consolas, monospace; font-size: 9pt; color: #b8c0cc; }}
QCheckBox::indicator {{ width: 16px; height: 16px; }}
QScrollArea {{ border: none; background: transparent; }}
"""

ZONES = [
    (0, 25, "Closest to the original",
     "Keeps as much fine detail and real grain as it can. The quality search stops early and is strict about any "
     "detail loss. Files are still smaller than the originals, but this saves the least space.",
     (55, 80)),
    (25, 75, "Visually equal  (recommended)",
     "Finds the smallest file where the detail that is lost stays hidden under the grain, with the grain matched to "
     "the original. Watched normally it should look the same as the original.",
     (40, 65)),
    (75, 101, "Smallest files",
     "Pushes the quality setting further and accepts some loss of fine detail - skin texture, stubble, distant "
     "detail - that you may notice if you pause and zoom in. The grain is still matched.",
     (25, 45)),
]


# --------------------------------------------------------------------------------------
class Bus(QObject):
    phase = Signal(str, str, object)
    progress = Signal(str, float, float, object)
    result = Signal(str, dict)
    log = Signal(str)
    finished = Signal(str)
    scanned = Signal(object)
    encoders = Signal(dict)


class Stream(io.TextIOBase):
    def __init__(self, bus): self.bus = bus; self.buf = ""
    def write(self, s):
        self.buf += s
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1); self.bus.log.emit(line)
        return len(s)
    def flush(self): pass


class Job(QThread):
    def __init__(self, bus, ns):
        super().__init__(); self.bus = bus; self.ns = ns
    def run(self):
        old = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = Stream(self.bus)
        try:
            G.cmd_auto(self.ns); self.bus.finished.emit("ok")
        except SystemExit as e:
            self.bus.log.emit(str(e)); self.bus.finished.emit(str(e))
        except Exception as e:
            self.bus.log.emit(traceback.format_exc()); self.bus.finished.emit(f"error: {e}")
        finally:
            sys.stdout, sys.stderr = old


class Scanner(QThread):
    def __init__(self, bus, path): super().__init__(); self.bus = bus; self.path = path
    def run(self):
        try: self.bus.scanned.emit(G.scan_source(self.path))
        except Exception as e: self.bus.scanned.emit(str(e))


class EncProbe(QThread):
    def __init__(self, bus): super().__init__(); self.bus = bus
    def run(self): self.bus.encoders.emit(G.available_encoders())


def card(title):
    g = QGroupBox(title.upper()); l = QVBoxLayout(g); l.setSpacing(8); return g, l


def muted(text, wrap=True):
    l = QLabel(text); l.setObjectName("muted"); l.setWordWrap(wrap); return l


def fmt_time(s):
    if s is None: return "estimating..."
    s = int(s)
    if s < 60: return f"{s} s"
    if s < 3600: return f"{s // 60} min"
    return f"{s // 3600} h {s % 3600 // 60:02d} min"


# --------------------------------------------------------------------------------------
class Main(QMainWindow):
    def __init__(self, start_path=None):
        super().__init__()
        self.setWindowTitle("grainlab")
        self.resize(1360, 880); self.setAcceptDrops(True)
        self.bus = Bus(); self.job = None; self.scan_items = None; self.enc_ok = {}
        self.preview_path = os.path.join(tempfile.gettempdir(), f"grainlab_preview_{os.getpid()}.png")
        self.preview_mtime = 0
        G.PREVIEW["path"] = self.preview_path
        G.HOOKS.update(phase=lambda kind, title, detail=None: self.bus.phase.emit(kind, title, detail),
                       progress=lambda label, frac, fps, eta: self.bus.progress.emit(label, frac, fps, eta),
                       result=lambda kind, **k: self.bus.result.emit(kind, k))
        self.bus.phase.connect(self.on_phase); self.bus.progress.connect(self.on_progress)
        self.bus.result.connect(self.on_result); self.bus.log.connect(self.on_log)
        self.bus.finished.connect(self.on_finished); self.bus.scanned.connect(self.on_scanned)
        self.bus.encoders.connect(self.on_encoders)
        self.build()
        self.timer = QTimer(self); self.timer.timeout.connect(self.poll_preview); self.timer.start(600)
        EncProbe(self.bus).start() if False else self._probe_encoders()
        if start_path: self.set_source(start_path)

    def _probe_encoders(self):
        self.encprobe = EncProbe(self.bus); self.encprobe.start()

    # ---------------- layout ----------------
    def build(self):
        root = QWidget(); root.setObjectName("root"); self.setCentralWidget(root)
        outer = QVBoxLayout(root); outer.setContentsMargins(18, 14, 18, 14); outer.setSpacing(10)
        head = QHBoxLayout()
        t = QLabel("grainlab"); t.setObjectName("h1")
        s = QLabel("Smaller files that keep the original film grain - measured, tuned and checked for you."); s.setObjectName("sub")
        tv = QVBoxLayout(); tv.setSpacing(0); tv.addWidget(t); tv.addWidget(s); head.addLayout(tv); head.addStretch(1)
        outer.addLayout(head)

        body = QHBoxLayout(); body.setSpacing(14); outer.addLayout(body, 1)

        # ---- left: settings ----
        left = QWidget(); ll = QVBoxLayout(left); ll.setContentsMargins(0, 0, 6, 0); ll.setSpacing(4)
        sc = QScrollArea(); sc.setWidget(left); sc.setWidgetResizable(True); sc.setFixedWidth(460)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff); left.setMaximumWidth(448)
        left.setObjectName("root"); sc.viewport().setStyleSheet("background: #16181c;")
        body.addWidget(sc)

        g, l = card("1  Source"); ll.addWidget(g)
        self.drop = QLabel("Drop a show folder or a movie file here"); self.drop.setObjectName("drop")
        self.drop.setAlignment(Qt.AlignCenter); self.drop.setWordWrap(True); l.addWidget(self.drop)
        b = QHBoxLayout(); bf = QPushButton("Choose folder..."); bm = QPushButton("Choose file...")
        bf.clicked.connect(self.pick_folder); bm.clicked.connect(self.pick_file); b.addWidget(bf); b.addWidget(bm); l.addLayout(b)
        self.scan_lbl = muted("No source selected."); l.addWidget(self.scan_lbl)

        g, l = card("2  Encoder"); ll.addWidget(g)
        self.enc = QComboBox()
        for k, e in G.ENCODERS.items(): self.enc.addItem(e["label"], k)
        self.enc.currentIndexChanged.connect(self.update_encoder); l.addWidget(self.enc)
        self.enc_desc = muted(""); l.addWidget(self.enc_desc)

        g, l = card("3  Quality"); ll.addWidget(g)
        self.zone_lbl = QLabel(); f = QFont(); f.setPointSize(12); f.setBold(True); self.zone_lbl.setFont(f); l.addWidget(self.zone_lbl)
        self.slider = QSlider(Qt.Horizontal); self.slider.setRange(0, 100); self.slider.setValue(50)
        self.slider.setTickInterval(25); self.slider.setTickPosition(QSlider.TicksBelow)
        self.slider.valueChanged.connect(self.update_quality); l.addWidget(self.slider)
        tk = QHBoxLayout(); a1 = muted("Closest to\noriginal", False); a2 = muted("Visually\nequal", False); a3 = muted("Smallest\nfiles", False)
        a2.setAlignment(Qt.AlignCenter); a3.setAlignment(Qt.AlignRight)
        tk.addWidget(a1); tk.addStretch(1); tk.addWidget(a2); tk.addStretch(1); tk.addWidget(a3); l.addLayout(tk)
        self.zone_desc = muted(""); l.addWidget(self.zone_desc)
        self.zone_est = QLabel(); self.zone_est.setWordWrap(True); l.addWidget(self.zone_est)

        self.custom = QCheckBox("Custom settings"); self.custom.toggled.connect(self.update_custom); l.addWidget(self.custom)
        self.cbox = QWidget(); cg = QGridLayout(self.cbox); cg.setContentsMargins(0, 4, 0, 0); cg.setVerticalSpacing(6)
        self.auto_q = QCheckBox("Find the quality number automatically"); self.auto_q.setChecked(True)
        self.auto_q.toggled.connect(self.update_custom)
        self.q_lbl = QLabel("Quality number"); self.q = QDoubleSpinBox(); self.q.setRange(0, 63); self.q.setSingleStep(0.5)
        self.grain = QCheckBox("Match the original grain"); self.grain.setChecked(True); self.grain.toggled.connect(self.update_custom)
        self.gs = QSpinBox(); self.gs.setRange(25, 200); self.gs.setValue(100); self.gs.setSuffix(" %")
        self.sharp = QDoubleSpinBox(); self.sharp.setRange(0, 1.5); self.sharp.setSingleStep(0.05); self.sharp.setValue(0.2)
        self.aq = QSpinBox(); self.aq.setRange(0, 15); self.aq.setValue(8)
        self.svt = QSpinBox(); self.svt.setRange(2, 12); self.svt.setValue(6)
        self.thor = QComboBox(); self.thor.addItem("Quick (1 grain setup)", "quick"); self.thor.addItem("Thorough (9 grain setups, ~5x longer)", "blur")
        rows = [(self.auto_q, None), (self.q_lbl, self.q), (self.grain, None), (QLabel("Grain strength"), self.gs),
                (QLabel("Sharpening"), self.sharp), (QLabel("Adaptive quantisation (NVENC)"), self.aq),
                (QLabel("SVT-AV1 preset (lower = slower, smaller)"), self.svt), (QLabel("Tuning"), self.thor)]
        for r, (a, bw) in enumerate(rows):
            if bw is None: cg.addWidget(a, r, 0, 1, 2)
            else: cg.addWidget(a, r, 0); cg.addWidget(bw, r, 1); a.setWordWrap(True) if isinstance(a, QLabel) else None; bw.setFixedWidth(120)
        self.cbox.setVisible(False); l.addWidget(self.cbox)

        g, l = card("4  Options"); ll.addWidget(g)
        self.eng = QCheckBox("Keep only English subtitles"); l.addWidget(self.eng)
        self.retune = QCheckBox("Tune again even if this show was tuned before"); l.addWidget(self.retune)
        self.shut = QCheckBox("Shut the PC down when finished"); l.addWidget(self.shut)
        l.addWidget(muted("Originals are never changed or deleted. New files go into a 'reencode' folder next to each "
                          "original, and finished files are skipped, so you can stop and carry on later."))
        ll.addStretch(1)

        bb = QHBoxLayout(); bb.setSpacing(8)
        self.start_b = QPushButton("Start"); self.start_b.setObjectName("start"); self.start_b.clicked.connect(self.start)
        self.after_b = QPushButton("Stop after this file"); self.after_b.clicked.connect(self.stop_after)
        self.now_b = QPushButton("Stop now"); self.now_b.clicked.connect(self.stop_now)
        self.after_b.setEnabled(False); self.now_b.setEnabled(False)
        bb.addWidget(self.start_b, 2); bb.addWidget(self.after_b, 1); bb.addWidget(self.now_b, 1); ll.addLayout(bb)

        # ---- right: live view + status ----
        right = QVBoxLayout(); right.setSpacing(4); body.addLayout(right, 1)
        g, l = card("Live view"); right.addWidget(g, 1)
        self.preview = QLabel("The current frame will appear here while it works."); self.preview.setObjectName("preview")
        self.preview.setAlignment(Qt.AlignCenter); self.preview.setMinimumHeight(340)
        self.preview.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        cap = muted("Top: the frame being worked on.  Bottom: 100% zoom - original (left) and what goes into the "
                    "encoder, with the matched grain (right). Updates every few seconds."); cap.setFixedHeight(36)
        l.addWidget(cap); l.addWidget(self.preview, 1)
        self._pix = None

        g, l = card("What's happening"); right.addWidget(g, 0)
        self.phase_lbl = QLabel("Ready"); self.phase_lbl.setObjectName("phase"); self.phase_lbl.setWordWrap(True); l.addWidget(self.phase_lbl)
        self.detail_lbl = muted("Choose a show folder or movie, pick an encoder and a quality, then press Start."); l.addWidget(self.detail_lbl)
        self.bar = QProgressBar(); self.bar.setRange(0, 1000); l.addWidget(self.bar)
        self.bar_lbl = muted("", False); l.addWidget(self.bar_lbl)
        self.obar = QProgressBar(); self.obar.setObjectName("overall"); self.obar.setRange(0, 1); self.obar.setValue(0); l.addWidget(self.obar)
        self.obar_lbl = muted("", False); l.addWidget(self.obar_lbl)

        self.tabs = QTabWidget(); self.tabs.setFixedHeight(210); right.addWidget(self.tabs, 0)
        self.res = QTableWidget(0, 5); self.res.setHorizontalHeaderLabels(["File", "Result", "Before", "After", "Size"])
        self.tun = QTableWidget(0, 7); self.tun.setHorizontalHeaderLabels(["Trial", "Quality", "Dark grain", "Mid grain", "Bright grain", "File size", "Score"])
        for t in (self.res, self.tun):
            t.verticalHeader().setVisible(False); t.setEditTriggers(QTableWidget.NoEditTriggers)
            t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents); t.horizontalHeader().setStretchLastSection(True)
        self.res.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.logw = QPlainTextEdit(); self.logw.setReadOnly(True); self.logw.setMaximumBlockCount(5000)
        self.tabs.addTab(self.res, "Files"); self.tabs.addTab(self.tun, "Tuning"); self.tabs.addTab(self.logw, "Log")
        ob = QPushButton("Open output folder"); ob.clicked.connect(self.open_folder)
        right.addWidget(ob, 0, Qt.AlignRight)

        self.update_encoder(); self.update_quality()

    # ---------------- settings logic ----------------
    def enc_key(self): return self.enc.currentData()

    def update_encoder(self):
        k = self.enc_key(); e = G.ENCODERS[k]
        st = self.enc_ok.get(k)
        status = "" if st is None else ("  Available on this PC." if st == "ok" else f"  Not available: {st}.")
        self.enc_desc.setText(e["desc"] + status)
        self.q_lbl.setText(f"Quality number ({e['q']}, lower = better)")
        big = bool(self.scan_items) and any(i["worth"] and i["h"] > 1600 for i in self.scan_items)
        self.q.setValue(G.quality_settings(k, self.slider.value(), big)["start"])
        self.svt.setEnabled(k == "svt"); self.aq.setEnabled(k in ("nvenc", "hevc_nvenc"))
        self.update_quality()

    def update_quality(self):
        v = self.slider.value()
        for lo, hi, name, desc, est in ZONES:
            if lo <= v < hi: break
        self.zone_lbl.setText(name); self.zone_desc.setText(desc)
        k = self.enc_key(); big = bool(self.scan_items) and any(i["worth"] and i["h"] > 1600 for i in self.scan_items)
        qs = G.quality_settings(k, v, big)
        q = G.ENCODERS[k]["q"]
        self.zone_est.setText(f"<span style='color:{ACCENT}'>Usually about {est[0]}-{est[1]}% of the original size</span> "
                              f"<span style='color:#8a93a3'>(grainy sources save less, clean ones more). Starts at {q} {qs['start']}"
                              f"{' and searches upwards' if not (self.custom.isChecked() and not self.auto_q.isChecked()) else ''}.</span>")
        if not (self.custom.isChecked() and not self.auto_q.isChecked()):
            self.q.blockSignals(True); self.q.setValue(qs["start"]); self.q.blockSignals(False)

    def update_custom(self):
        on = self.custom.isChecked(); self.cbox.setVisible(on)
        self.q.setEnabled(on and not self.auto_q.isChecked())
        for w in (self.gs,): w.setEnabled(on and self.grain.isChecked())
        self.update_quality()

    # ---------------- source ----------------
    def pick_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Choose a show folder")
        if d: self.set_source(d)

    def pick_file(self):
        f, _ = QFileDialog.getOpenFileName(self, "Choose a movie", "", "Video (*.mkv *.mp4 *.m2ts *.ts *.mov)")
        if f: self.set_source(f)

    def set_source(self, path):
        self.source = os.path.abspath(path)
        self.drop.setText(self.source)
        self.scan_lbl.setText("Scanning..."); self.scan_items = None
        self.scanner = Scanner(self.bus, self.source); self.scanner.start()

    def on_scanned(self, items):
        if isinstance(items, str):
            self.scan_lbl.setText(f"Could not scan: {items}"); return
        self.scan_items = items
        todo = [i for i in items if i["worth"]]; done = [i for i in todo if i["done"]]; skip = [i for i in items if not i["worth"]]
        gb = sum(i["size"] for i in todo) / 1e9
        res = sorted({f"{i['w']}x{i['h']}{' HDR' if i['hdr'] else ''}" for i in todo})
        txt = (f"<b>{len(items)}</b> video file(s) - <b>{len(todo)}</b> to encode ({gb:.1f} GB)"
               + (f", {len(done)} already done" if done else "") + (f", {len(skip)} skipped" if skip else "")
               + (f"<br>{', '.join(res)}" if res else ""))
        if skip:
            reasons = {}
            for i in skip: reasons[i["reason"].split(" (")[0]] = reasons.get(i["reason"].split(" (")[0], 0) + 1
            txt += "<br>Skipped: " + ", ".join(f"{n} {r}" for r, n in reasons.items())
        self.scan_lbl.setText(txt); self.update_encoder()

    def on_encoders(self, d):
        self.enc_ok = d
        m = self.enc.model()
        for i in range(self.enc.count()):
            k = self.enc.itemData(i); ok = d.get(k) == "ok"
            self.enc.setItemText(i, G.ENCODERS[k]["label"] + ("" if ok else "   (not available)"))
        if d.get(self.enc_key()) != "ok":
            for i in range(self.enc.count()):
                if d.get(self.enc.itemData(i)) == "ok": self.enc.setCurrentIndex(i); break
        self.update_encoder()

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls(): e.acceptProposedAction(); self.drop.setProperty("hot", True); self.drop.style().polish(self.drop)
    def dragLeaveEvent(self, e):
        self.drop.setProperty("hot", False); self.drop.style().polish(self.drop)
    def dropEvent(self, e):
        self.dragLeaveEvent(e)
        urls = e.mimeData().urls()
        if urls: self.set_source(urls[0].toLocalFile())

    # ---------------- run ----------------
    def start(self):
        if not getattr(self, "source", None):
            QMessageBox.information(self, APP_NAME, "Choose a show folder or movie first."); return
        k = self.enc_key()
        if self.enc_ok and self.enc_ok.get(k) != "ok":
            QMessageBox.warning(self, APP_NAME, f"{G.ENCODERS[k]['label']} is not available on this PC: {self.enc_ok.get(k)}."); return
        c = self.custom.isChecked()
        ns = argparse.Namespace(
            source=self.source, encoder=k, quality=self.slider.value(),
            fixed_q=(self.q.value() if c and not self.auto_q.isChecked() else None),
            no_grain=(c and not self.grain.isChecked()), grain_strength=(self.gs.value() / 100 if c else 1.0),
            svt_preset=self.svt.value(), aq=(self.aq.value() if c else 8), countdown=False,
            retune=self.retune.isChecked(), tune_only=False, no_auto_cq=False,
            grid=(self.thor.currentData() if c else "quick"), iters=0, sharpen=(self.sharp.value() if c else 0.2),
            max_p90=0.45, sample_eps=4, min_bpp=0.08, english_subs=self.eng.isChecked(), shutdown=self.shut.isChecked())
        G.STOP["now"] = G.STOP["after_file"] = False
        self.res.setRowCount(0); self.tun.setRowCount(0); self.logw.clear()
        self.obar.setRange(0, 1); self.obar.setValue(0); self.obar_lbl.setText("")
        self.set_running(True)
        self.job = Job(self.bus, ns); self.job.start()

    def set_running(self, on):
        self.start_b.setEnabled(not on); self.after_b.setEnabled(on); self.now_b.setEnabled(on)
        for w in (self.enc, self.slider, self.custom, self.cbox, self.eng, self.retune):
            w.setEnabled(not on)

    def stop_after(self):
        G.STOP["after_file"] = True; self.after_b.setEnabled(False)
        self.detail_lbl.setText("Will stop when the current file is finished.")

    def stop_now(self):
        G.STOP["now"] = True; self.now_b.setEnabled(False); self.after_b.setEnabled(False)
        self.detail_lbl.setText("Stopping - the unfinished file will be removed.")

    def on_finished(self, msg):
        self.set_running(False)
        if msg != "ok" and not msg.startswith("Nothing"):
            self.phase_lbl.setText("Stopped with a problem"); self.detail_lbl.setText(msg + "  (see the Log tab)")
        if self.source: self.set_source(self.source)   # refresh counts

    # ---------------- updates from the worker ----------------
    def on_phase(self, kind, title, detail):
        self.phase_lbl.setText(title)
        if detail: self.detail_lbl.setText(detail)
        if kind in ("done", "stopped"):
            self.bar.setValue(1000 if kind == "done" else self.bar.value()); self.bar_lbl.setText("")

    def on_progress(self, label, frac, fps, eta):
        self.bar.setValue(int(frac * 1000))
        self.bar_lbl.setText(f"{frac*100:.0f}%   -   {fps:.0f} fps   -   {fmt_time(eta) if frac < 1 else 'done'} left" if frac < 1 else "done")

    def on_result(self, kind, k):
        if kind == "file-start":
            self.obar.setRange(0, k["total"]); self.obar.setValue(k["n"] - 1)
            self.obar_lbl.setText(f"File {k['n']} of {k['total']}")
        elif kind == "file":
            r = self.res.rowCount(); self.res.insertRow(r)
            vals = [k["file"], k["status"], f"{k['orig']:.2f} GB" if "orig" in k else "",
                    f"{k['new']:.2f} GB" if "new" in k else "", f"{k['pct']:.0f}%" if "pct" in k else ""]
            for c, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if c == 1: it.setForeground(QColor("#6fcf97" if v == "OK" else "#e06c5a" if v.startswith("FAILED") else "#8a93a3"))
                self.res.setItem(r, c, it)
            self.res.scrollToBottom(); self.obar.setValue(self.obar.value() + 1)
        elif kind == "trial":
            r = self.tun.rowCount(); self.tun.insertRow(r)
            b = k["bands"]
            def band(n):
                if n not in b: return ""
                ratio, so, sf = b[n]; return f"{ratio*100:.0f}%  (size {sf:.2f}/{so:.2f})"
            vals = [str(k["trial"]), f"{k['cq']}", band("deep"), band("mid"), band("bright"), f"{k['size']:.0f}%", f"{k['score']:.3f}"]
            for c, v in enumerate(vals): self.tun.setItem(r, c, QTableWidgetItem(v))
            self.tun.scrollToBottom()
        elif kind == "cq":
            self.on_log(f"  quality {k['cq']}: detail kept {k['kept']*100:.1f}%, loss vs grain {k['p90']:.2f} -> {'PASS' if k['ok'] else 'fail'}")
        elif kind == "profile":
            self.obar_lbl.setText(f"Using {k['encoder']} at {k['qname']} {k['q']}")

    def on_log(self, line):
        if line.strip(): self.logw.appendPlainText(line)

    def poll_preview(self):
        try:
            m = os.path.getmtime(self.preview_path)
        except OSError:
            return
        if m == self.preview_mtime: return
        try:
            data = open(self.preview_path, "rb").read()
        except OSError:
            return
        if not data.endswith(b"IEND\xaeB`\x82"): return      # still being written
        img = QImage()
        if img.loadFromData(data):
            self.preview_mtime = m; self._pix = QPixmap.fromImage(img); self.fit_preview()

    def fit_preview(self):
        if self._pix:
            self.preview.setPixmap(self._pix.scaled(self.preview.size() - __import__('PySide6.QtCore').QtCore.QSize(8, 8), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def resizeEvent(self, e):
        super().resizeEvent(e); self.fit_preview()

    def open_folder(self):
        if getattr(self, "source", None):
            d = self.source if os.path.isdir(self.source) else os.path.dirname(self.source)
            QDesktopServices.openUrl(QUrl.fromLocalFile(d))

    def closeEvent(self, e):
        if self.job and self.job.isRunning():
            if QMessageBox.question(self, APP_NAME, "An encode is running. Stop it and close?") != QMessageBox.Yes:
                e.ignore(); return
            G.STOP["now"] = True; self.job.wait(15000)
        try: os.remove(self.preview_path)
        except OSError: pass
        e.accept()


def main():
    app = QApplication(sys.argv)
    app.setStyle(QStyleFactory.create("Fusion"))
    pal = QPalette()
    for role, col in [(QPalette.Window, "#16181c"), (QPalette.Base, "#1f2228"), (QPalette.Text, "#e6e6e6"),
                      (QPalette.Button, "#2a2e36"), (QPalette.ButtonText, "#e6e6e6"), (QPalette.WindowText, "#e6e6e6"),
                      (QPalette.Highlight, ACCENT), (QPalette.HighlightedText, "#16181c")]:
        pal.setColor(role, QColor(col))
    app.setPalette(pal); app.setStyleSheet(STYLE)
    start = sys.argv[1] if len(sys.argv) > 1 and os.path.exists(sys.argv[1]) else None
    w = Main(start); w.show()
    if not (G.shutil.which("ffmpeg") and G.shutil.which("ffprobe")):
        QMessageBox.warning(w, APP_NAME, "FFmpeg was not found.\n\nInstall it (for example in a terminal: winget install Gyan.FFmpeg), "
                                         "then restart grainlab.")
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
