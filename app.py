"""SmartCane Monitor - Streamlit dashboard for the assistive Arduino device.

Run:  streamlit run app.py
Close the Arduino IDE Serial Monitor first (only one program can own the port).
"""
import html
import os
import random
import re
import threading
import time
from collections import deque
from datetime import datetime

import plotly.graph_objects as go
import streamlit as st

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # pyserial missing -> demo mode only
    serial = None

try:
    import requests
except ImportError:
    requests = None

BAUD = 9600
ALERT_DISPLAY_SECONDS = 10
CHART_WINDOW_S = 90

DIST_RE = re.compile(r"Distance:\s*([\d.]+)\s*cm\s*\|\s*Vibration:\s*(\w+)")
OUT_RE = re.compile(r"Distance:\s*Hors portee.*\|\s*Vibration:\s*(\w+)")
IMPACT_RE = re.compile(r"Impact:\s*([\d.]+)\s*g")

MODE_INFO = {
    "OFF": {"label": "OFF", "bars": 0, "color": "#64748b", "range": "No obstacle"},
    "LENTE": {"label": "SLOW", "bars": 1, "color": "#22c55e", "range": "100 - 150 cm"},
    "MOYENNE": {"label": "MEDIUM", "bars": 2, "color": "#f59e0b", "range": "50 - 100 cm"},
    "CONTINUE": {"label": "CONTINUOUS", "bars": 3, "color": "#ef4444", "range": "< 50 cm"},
}

GREEN, AMBER, RED, CYAN = "#22c55e", "#f59e0b", "#ef4444", "#22d3ee"


# ====================================================================
# WhatsApp sending
# ====================================================================
DEFAULT_PHONE = "21692117313"  # +216 92 117 313


def send_whatsapp(cfg, text):
    """Send a WhatsApp message. Returns (ok, detail)."""
    if requests is None:
        return False, "Module 'requests' missing: pip install requests"
    phone = cfg.get("phone", "")
    if not phone.isdigit():
        return False, "Invalid phone number"
    try:
        if cfg.get("provider") == "twilio":
            sid, token = cfg.get("sid", ""), cfg.get("token", "")
            if not (sid and token):
                return False, "Twilio SID / token missing"
            sender = cfg.get("from", "").lstrip("+").replace(" ", "")
            r = requests.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                data={"From": f"whatsapp:+{sender}", "To": f"whatsapp:+{phone}", "Body": text},
                auth=(sid, token), timeout=15)
            ok = r.status_code in (200, 201)
        else:
            key = cfg.get("apikey", "")
            if not key:
                return False, "CallMeBot API key missing"
            r = requests.get("https://api.callmebot.com/whatsapp.php",
                             params={"phone": "+" + phone, "text": text, "apikey": key}, timeout=20)
            ok = r.status_code == 200 and "error" not in r.text.lower()
        return (True, "WhatsApp message sent") if ok else (False, f"HTTP {r.status_code}: {r.text[:120]}")
    except Exception as e:  # noqa: BLE001
        return False, f"Send failed: {e}"


# ====================================================================
# Serial reader (background thread)
# ====================================================================
class SerialReader:
    def __init__(self, port, demo=False):
        self.port = port
        self.demo = demo
        self.lock = threading.Lock()
        self.running = True
        self.error = None
        self.connected = False
        self.started = time.time()

        self.distance = None
        self.mode = "OFF"
        self.history = deque(maxlen=1500)  # (time, distance or None)
        self.events = deque(maxlen=200)  # (time, kind, text)
        self.raw = deque(maxlen=200)
        self.alert = None
        self.last_line_time = None
        self.wa_config = {"enabled": False}
        self.last_click_sent = 0.0

        target = self._run_demo if demo else self._run_serial
        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()

    def _run_serial(self):
        try:
            ser = serial.Serial(self.port, BAUD, timeout=1)
        except Exception as e:  # noqa: BLE001
            self.error = f"Cannot open {self.port}: {e}"
            return
        self.connected = True
        try:
            while self.running:
                try:
                    line = ser.readline().decode("utf-8", errors="ignore").strip()
                except Exception as e:  # noqa: BLE001
                    self.error = f"Serial error: {e}"
                    break
                if line:
                    self._handle(line)
        finally:
            self.connected = False
            try:
                ser.close()
            except Exception:  # noqa: BLE001
                pass

    def _run_demo(self):
        self.connected = True
        self._handle("=== SYSTEME D'ASSISTANCE DEMARRE ===")
        self._handle("[OK] MPU-6050 detecte et calibre (+-8g).")
        d, t0 = 140.0, time.time()
        fired = set()
        while self.running:
            d += random.uniform(-14, 9)
            d = max(8, min(195, d))
            if d > 150:
                self._handle("Distance: Hors portee (> 150 cm) | Vibration: OFF")
            elif d < 50:
                self._handle(f"Distance: {d:.1f} cm | Vibration: CONTINUE (< 50 cm)")
            elif d < 100:
                self._handle(f"Distance: {d:.1f} cm | Vibration: MOYENNE (50-100 cm)")
            else:
                self._handle(f"Distance: {d:.1f} cm | Vibration: LENTE (100-150 cm)")
            el = time.time() - t0
            if el > 20 and "b" not in fired:
                fired.add("b")
                self._handle("BTN:SINGLE")
            if el > 30 and "d" not in fired:
                fired.add("d")
                self._handle("BTN:DOUBLE")
            if el > 45 and "f" not in fired:
                fired.add("f")
                self._handle("EVENT:FALL")
                self._handle(">>> FALL DETECTED! Impact: 2.74g <<<")
            if el > 75 and "s" not in fired:
                fired.add("s")
                self._handle("EVENT:SOS")
            time.sleep(0.5)

    def _handle(self, line):
        now = time.time()
        with self.lock:
            self.last_line_time = now
            self.raw.append((now, line))

            m = DIST_RE.search(line)
            if m:
                self.distance = float(m.group(1))
                self.mode = m.group(2).upper()
                self.history.append((now, self.distance))
                return
            m = OUT_RE.search(line)
            if m:
                self.distance = None
                self.mode = m.group(1).upper()
                self.history.append((now, None))
                return

            m = IMPACT_RE.search(line)
            if m:
                if self.alert and self.alert["kind"] == "FALL":
                    self.alert["impact"] = float(m.group(1))
                if self.events and self.events[-1][1] == "FALL":
                    t, k, _ = self.events[-1]
                    self.events[-1] = (t, k, f"Fall detected - impact {m.group(1)} g")
                return

            if "EVENT:FALL" in line:
                self.alert = {"kind": "FALL", "time": now, "impact": None}
                self.events.append((now, "FALL", "Fall detected"))
            elif "EVENT:SOS" in line:
                self.alert = {"kind": "SOS", "time": now, "impact": None}
                self.events.append((now, "SOS", "Manual SOS (long press)"))
            elif "EVENT:CANCEL" in line:
                self.alert = None
                self.events.append((now, "CANCEL", "Alert cancelled by user"))
            elif "BTN:SINGLE" in line:
                self.events.append((now, "BUTTON", "Single click"))
                self._notify_click(now)
            elif "BTN:DOUBLE" in line:
                self.events.append((now, "BUTTON", "Double click"))
            elif line.startswith("[OK]"):
                self.events.append((now, "SYSTEM", "MPU-6050 detected & calibrated (+-8g)"))
            elif line.startswith("[ERREUR]"):
                self.events.append((now, "ERROR", line))
            elif line.startswith("=== SYSTEME"):
                self.events.append((now, "SYSTEM", "System started"))

    def _notify_click(self, now):
        """Called with self.lock held: start a WhatsApp send in the background."""
        cfg = dict(self.wa_config)
        if not cfg.get("enabled"):
            return
        if now - self.last_click_sent < cfg.get("cooldown", 10):
            self.events.append((now, "WHATSAPP", "Skipped (cooldown)"))
            return
        self.last_click_sent = now
        dist = f"{self.distance:.0f} cm" if self.distance is not None else "hors portée"
        text = f"🦯 SmartCane : le bouton a été pressé à {fmt(now)} (obstacle : {dist})."
        self.events.append((now, "WHATSAPP", "Sending message..."))
        threading.Thread(target=self._send_job, args=(cfg, text), daemon=True).start()

    def _send_job(self, cfg, text):
        ok, detail = send_whatsapp(cfg, text)
        with self.lock:
            self.events.append((time.time(), "WHATSAPP" if ok else "ERROR", detail))

    def stop(self):
        self.running = False


@st.cache_resource
def get_reader(port, demo, nonce):
    return SerialReader(port, demo)


def fmt(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


# ====================================================================
# Styling
# ====================================================================
CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@500;700&display=swap');

html, body, [class*="css"], .stApp { font-family: 'Inter', sans-serif; }
.stApp {
  background:
    radial-gradient(1200px 600px at 10% -10%, rgba(34,211,238,.13), transparent 60%),
    radial-gradient(900px 500px at 100% 0%, rgba(99,102,241,.14), transparent 55%),
    #070b14;
  color: #e2e8f0;
}
header[data-testid="stHeader"], footer, #MainMenu { visibility: hidden; height: 0; }
.block-container { padding-top: 1.4rem; padding-bottom: 2rem; max-width: 1400px; }
section[data-testid="stSidebar"] { background: #0a1020; border-right: 1px solid rgba(148,163,184,.12); }

.hero { display:flex; align-items:center; justify-content:space-between; margin-bottom: 14px; flex-wrap: wrap; gap: 10px; }
.hero h1 { margin:0; font-size: 2rem; font-weight: 800; letter-spacing: -.02em;
  background: linear-gradient(90deg,#22d3ee,#818cf8 60%,#c084fc); -webkit-background-clip:text; background-clip:text; color:transparent; }
.hero p { margin: 2px 0 0 0; color:#94a3b8; font-size:.92rem; }

.pill { display:inline-flex; align-items:center; gap:8px; padding:7px 14px; border-radius:999px; font-size:.78rem;
  font-weight:700; letter-spacing:.08em; border:1px solid; }
.pill .dot { width:9px; height:9px; border-radius:50%; background:currentColor; animation:pulse 1.4s infinite; }
.pill.live { color:#22c55e; border-color:rgba(34,197,94,.4); background:rgba(34,197,94,.09); }
.pill.demo { color:#f59e0b; border-color:rgba(245,158,11,.4); background:rgba(245,158,11,.09); }
.pill.off  { color:#ef4444; border-color:rgba(239,68,68,.4); background:rgba(239,68,68,.09); }
.pill.wait { color:#94a3b8; border-color:rgba(148,163,184,.35); background:rgba(148,163,184,.08); }
@keyframes pulse { 0%{box-shadow:0 0 0 0 currentColor;opacity:1} 70%{box-shadow:0 0 0 8px transparent;opacity:.55} 100%{box-shadow:0 0 0 0 transparent;opacity:1} }

.card { background: linear-gradient(160deg, rgba(30,41,59,.62), rgba(15,23,42,.72)); border:1px solid rgba(148,163,184,.14);
  border-radius:18px; padding:16px 18px; backdrop-filter: blur(10px); box-shadow: 0 10px 30px rgba(0,0,0,.35); }
.card-title { font-size:.72rem; font-weight:700; letter-spacing:.14em; color:#64748b; text-transform:uppercase; margin-bottom:6px; }

.alert { border-radius:18px; padding:18px 24px; display:flex; align-items:center; gap:18px; margin-bottom:16px;
  border:1px solid rgba(239,68,68,.7); background: linear-gradient(90deg, rgba(239,68,68,.30), rgba(127,29,29,.30));
  animation: alertglow 1s infinite alternate; }
.alert .icon { font-size:2.6rem; animation: shake .5s infinite; }
.alert .t1 { font-size:1.5rem; font-weight:800; letter-spacing:.04em; color:#fecaca; }
.alert .t2 { color:#fca5a5; font-size:.95rem; }
@keyframes alertglow { from{box-shadow:0 0 12px rgba(239,68,68,.35)} to{box-shadow:0 0 38px rgba(239,68,68,.85)} }
@keyframes shake { 0%,100%{transform:rotate(-8deg)} 50%{transform:rotate(8deg)} }
.alert.sos { border-color: rgba(251,146,60,.8); background: linear-gradient(90deg, rgba(249,115,22,.32), rgba(124,45,18,.3)); }
.alert.ok { animation:none; border:1px solid rgba(34,197,94,.3); background: rgba(34,197,94,.07); padding:12px 20px; }
.alert.ok .icon { animation:none; font-size:1.4rem; }
.alert.ok .t1 { font-size:1rem; color:#86efac; }
.alert.ok .t2 { color:#4ade80; opacity:.8; font-size:.82rem; }

.bigval { font-family:'JetBrains Mono',monospace; font-weight:700; font-size:2.6rem; line-height:1.1; }
.bigval small { font-size:1rem; color:#94a3b8; font-weight:500; margin-left:4px; }
.sub { color:#94a3b8; font-size:.82rem; margin-top:2px; }

.vibbars { display:flex; gap:8px; align-items:flex-end; height:62px; margin:8px 0 6px 0; }
.vibbars .b { flex:1; border-radius:8px; background:rgba(100,116,139,.22); }
.vibbars .b:nth-child(1){height:34%} .vibbars .b:nth-child(2){height:67%} .vibbars .b:nth-child(3){height:100%}
.vibbars .b.on { animation: buzz .16s infinite alternate; }
@keyframes buzz { from{transform:translateX(-1.5px)} to{transform:translateX(1.5px)} }
.vibbars .b.on.cont { animation-duration:.08s; }

.stat { display:flex; justify-content:space-between; padding:9px 0; border-bottom:1px solid rgba(148,163,184,.1); font-size:.9rem; }
.stat:last-child { border-bottom:none; }
.stat span:first-child { color:#94a3b8; }
.stat span:last-child { font-family:'JetBrains Mono',monospace; font-weight:700; }

.tl { max-height: 330px; overflow-y:auto; padding-right:4px; }
.ev { display:flex; gap:12px; align-items:center; padding:9px 12px; margin-bottom:7px; border-radius:11px;
  background:rgba(15,23,42,.65); border-left:4px solid var(--c); }
.ev .time { font-family:'JetBrains Mono',monospace; font-size:.76rem; color:#64748b; min-width:62px; }
.ev .tag { font-size:.68rem; font-weight:800; letter-spacing:.08em; color:var(--c); min-width:92px; }
.ev .txt { font-size:.86rem; color:#cbd5e1; }
.empty { color:#64748b; font-size:.9rem; padding:20px 0; text-align:center; }
div[data-testid="stExpander"] { background: rgba(15,23,42,.6); border:1px solid rgba(148,163,184,.14); border-radius:14px; }
</style>
"""


# ====================================================================
# Figures
# ====================================================================
def base_layout(fig, height):
    fig.update_layout(
        height=height,
        margin=dict(l=10, r=10, t=10, b=10),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color="#94a3b8", family="Inter"),
        showlegend=False,
    )
    return fig


def zone_color(d):
    if d is None:
        return CYAN
    return RED if d < 50 else AMBER if d < 100 else GREEN


def radar_fig(distance, trail):
    fig = go.Figure()
    # coloured zones (largest first so smaller ones paint on top)
    for r, color in ((150, GREEN), (100, AMBER), (50, RED)):
        fig.add_trace(go.Barpolar(r=[r], theta=[90], width=[180], base=0,
                                  marker=dict(color=color, opacity=0.16, line=dict(color=color, width=1.4)),
                                  hoverinfo="skip"))
    # fading trail
    pts = [d for d in trail if d is not None][-14:]
    if pts:
        n = len(pts)
        fig.add_trace(go.Scatterpolar(
            r=pts, theta=[90 + random.uniform(-2.5, 2.5) for _ in pts], mode="markers",
            marker=dict(size=[6 + 6 * i / n for i in range(n)], color=CYAN,
                        opacity=[0.05 + 0.45 * i / n for i in range(n)]),
            hoverinfo="skip"))
    # sensor origin
    fig.add_trace(go.Scatterpolar(r=[0], theta=[90], mode="markers",
                                  marker=dict(size=13, color="#e2e8f0", symbol="diamond"), hoverinfo="skip"))
    # detected object
    if distance is not None:
        c = zone_color(distance)
        fig.add_trace(go.Scatterpolar(r=[distance], theta=[90], mode="markers",
                                      marker=dict(size=44, color=c, opacity=0.22), hoverinfo="skip"))
        fig.add_trace(go.Scatterpolar(r=[distance], theta=[90], mode="markers+text",
                                      marker=dict(size=20, color=c, line=dict(color="white", width=2)),
                                      text=[f"{distance:.0f} cm"], textposition="middle right",
                                      textfont=dict(color="white", size=14, family="JetBrains Mono"),
                                      hoverinfo="skip"))
    fig.update_layout(
        polar=dict(
            bgcolor="rgba(0,0,0,0)", sector=[0, 180],
            radialaxis=dict(range=[0, 150], tickvals=[50, 100, 150], ticksuffix=" cm", angle=90,
                            gridcolor="rgba(148,163,184,.25)", linecolor="rgba(0,0,0,0)",
                            tickfont=dict(size=10, color="#64748b")),
            angularaxis=dict(showgrid=True, gridcolor="rgba(148,163,184,.12)", tickvals=[0, 45, 90, 135, 180],
                             ticktext=["", "", "", "", ""], linecolor="rgba(148,163,184,.25)"),
        ),
    )
    return base_layout(fig, 330)


def gauge_fig(distance):
    out = distance is None
    val = 150 if out else distance
    c = CYAN if out else zone_color(distance)
    fig = go.Figure(go.Indicator(
        mode="gauge+number", value=val,
        number=dict(prefix="> " if out else "", suffix=" cm",
                    font=dict(size=40, color="#f1f5f9", family="JetBrains Mono")),
        gauge=dict(
            axis=dict(range=[0, 150], tickvals=[0, 50, 100, 150], tickcolor="#475569",
                      tickfont=dict(color="#64748b", size=11)),
            bar=dict(color="rgba(0,0,0,0)" if out else c, thickness=0.28),
            bgcolor="rgba(0,0,0,0)", borderwidth=0,
            steps=[dict(range=[0, 50], color="rgba(239,68,68,.38)"),
                   dict(range=[50, 100], color="rgba(245,158,11,.33)"),
                   dict(range=[100, 150], color="rgba(34,197,94,.30)")],
            threshold=dict(line=dict(color="white", width=3), thickness=0.85, value=val),
        ),
    ))
    return base_layout(fig, 250)


def history_fig(history):
    now = time.time()
    pts = [(t, d) for t, d in history if now - t <= CHART_WINDOW_S]
    fig = go.Figure()
    fig.add_hrect(y0=0, y1=50, fillcolor=RED, opacity=0.07, line_width=0)
    fig.add_hrect(y0=50, y1=100, fillcolor=AMBER, opacity=0.06, line_width=0)
    fig.add_hrect(y0=100, y1=150, fillcolor=GREEN, opacity=0.05, line_width=0)
    if pts:
        xs = [datetime.fromtimestamp(t) for t, _ in pts]
        ys = [d for _, d in pts]
        fig.add_trace(go.Scatter(x=xs, y=ys, mode="lines", connectgaps=False,
                                 line=dict(color=CYAN, width=3, shape="spline", smoothing=0.5),
                                 fill="tozeroy", fillcolor="rgba(34,211,238,.10)",
                                 hovertemplate="%{y:.1f} cm<extra></extra>"))
        last = [(x, y) for x, y in zip(xs, ys) if y is not None]
        if last:
            fig.add_trace(go.Scatter(x=[last[-1][0]], y=[last[-1][1]], mode="markers",
                                     marker=dict(size=11, color=zone_color(last[-1][1]),
                                                 line=dict(color="white", width=2)),
                                     hoverinfo="skip"))
    for y, col in ((50, RED), (100, AMBER)):
        fig.add_hline(y=y, line=dict(color=col, width=1, dash="dot"), opacity=0.55)
    fig.update_yaxes(range=[0, 160], gridcolor="rgba(148,163,184,.08)", ticksuffix=" cm", zeroline=False)
    fig.update_xaxes(gridcolor="rgba(148,163,184,.06)", tickformat="%H:%M:%S")
    return base_layout(fig, 300)


# ====================================================================
# Page
# ====================================================================
st.set_page_config(page_title="SmartCane Monitor", page_icon="🦯", layout="wide")
st.markdown(CSS, unsafe_allow_html=True)

if "nonce" not in st.session_state:
    st.session_state.nonce = 0

with st.sidebar:
    st.markdown("### ⚙️ Connection")
    demo = st.toggle("Demo mode (no Arduino)", value=serial is None)
    port = None
    if not demo:
        if serial is None:
            st.error("pyserial not installed: `pip install pyserial`")
        else:
            ports = [p.device for p in serial.tools.list_ports.comports()]
            port = st.selectbox("Serial port", ports or ["(none found)"])
            if port == "(none found)":
                port = None
    refresh = st.slider("Refresh every (s)", 0.5, 3.0, 1.0, 0.5)
    if st.button("🔄 Reconnect", width="stretch"):
        get_reader(port, demo, st.session_state.nonce).stop()
        st.session_state.nonce += 1
        st.rerun()
    st.markdown("### 💬 WhatsApp alert")
    wa_enabled = st.toggle("Send WhatsApp on single click", value=False)
    wa_provider = st.selectbox("Provider", ["CallMeBot (free)", "Twilio"])
    wa_phone = st.text_input("Phone (international, no +)", value=os.getenv("WA_PHONE", DEFAULT_PHONE))
    wa_cfg = {"enabled": wa_enabled, "cooldown": 10,
              "provider": "twilio" if wa_provider == "Twilio" else "callmebot",
              "phone": wa_phone.strip().lstrip("+").replace(" ", "")}
    if wa_cfg["provider"] == "callmebot":
        wa_cfg["apikey"] = st.text_input("CallMeBot API key", value=os.getenv("CALLMEBOT_APIKEY", ""), type="password")
    else:
        wa_cfg["sid"] = st.text_input("Twilio Account SID", value=os.getenv("TWILIO_SID", ""))
        wa_cfg["token"] = st.text_input("Twilio Auth Token", value=os.getenv("TWILIO_TOKEN", ""), type="password")
        wa_cfg["from"] = st.text_input("Twilio WhatsApp sender", value=os.getenv("TWILIO_FROM", "+14155238886"))
    wa_test = st.button("Send test message", width="stretch")
    st.caption(f"Baud rate: {BAUD}")

if not demo and port is None:
    st.markdown(CSS, unsafe_allow_html=True)
    st.info("Plug in the Arduino and select its serial port in the sidebar (or enable demo mode).")
    st.stop()

reader = get_reader(port, demo, st.session_state.nonce)
reader.wa_config = wa_cfg
if wa_test:
    ok, detail = send_whatsapp(wa_cfg, "✅ SmartCane : message de test")
    (st.sidebar.success if ok else st.sidebar.error)(detail)


@st.fragment(run_every=refresh)
def dashboard():
    with reader.lock:
        distance = reader.distance
        mode = reader.mode
        history = list(reader.history)
        events = list(reader.events)
        raw = list(reader.raw)
        alert = dict(reader.alert) if reader.alert else None
        last = reader.last_line_time

    now = time.time()
    stale = last is None or now - last > 5
    if reader.error or not reader.connected:
        pill = '<span class="pill off"><span class="dot"></span>OFFLINE</span>'
    elif stale:
        pill = '<span class="pill wait"><span class="dot"></span>WAITING FOR DATA</span>'
    elif reader.demo:
        pill = '<span class="pill demo"><span class="dot"></span>DEMO</span>'
    else:
        pill = '<span class="pill live"><span class="dot"></span>LIVE</span>'

    st.markdown(
        f'<div class="hero"><div><h1>🦯 SmartCane Monitor</h1>'
        f'<p>Obstacle detection · Fall detection · SOS button</p></div>{pill}</div>',
        unsafe_allow_html=True)

    if reader.error:
        st.error(reader.error)

    # ---- alert banner
    if alert and now - alert["time"] < ALERT_DISPLAY_SECONDS:
        if alert["kind"] == "FALL":
            imp = f" · Impact {alert['impact']:.2f} g" if alert.get("impact") else ""
            st.markdown(
                f'<div class="alert"><div class="icon">🚨</div><div><div class="t1">FALL DETECTED</div>'
                f'<div class="t2">{fmt(alert["time"])}{imp} · Press the button on the device to cancel</div></div></div>',
                unsafe_allow_html=True)
        else:
            st.markdown(
                f'<div class="alert sos"><div class="icon">🆘</div><div><div class="t1">MANUAL SOS TRIGGERED</div>'
                f'<div class="t2">{fmt(alert["time"])} · Long press detected</div></div></div>',
                unsafe_allow_html=True)
    else:
        st.markdown(
            '<div class="alert ok"><div class="icon">🛡️</div><div><div class="t1">All systems normal</div>'
            '<div class="t2">No active alert</div></div></div>', unsafe_allow_html=True)

    # ---- row 1: radar | gauge + vibration
    info = MODE_INFO.get(mode, MODE_INFO["OFF"])
    trail = [d for _, d in history[-40:]]

    c1, c2 = st.columns([1.35, 1])
    with c1:
        st.markdown('<div class="card"><div class="card-title">📡 Live radar</div>', unsafe_allow_html=True)
        st.plotly_chart(radar_fig(distance, trail), width="stretch",
                        config={"displayModeBar": False}, key="radar")
        st.markdown("</div>", unsafe_allow_html=True)
    with c2:
        st.markdown('<div class="card"><div class="card-title">📏 Distance</div>', unsafe_allow_html=True)
        st.plotly_chart(gauge_fig(distance), width="stretch",
                        config={"displayModeBar": False}, key="gauge")
        st.markdown("</div>", unsafe_allow_html=True)
        on = info["bars"]
        cont = " cont" if mode == "CONTINUE" else ""
        bars = "".join(
            f'<div class="b{" on" + cont if i < on else ""}" style="{"background:" + info["color"] if i < on else ""}"></div>'
            for i in range(3))
        st.markdown(
            f'<div class="card" style="margin-top:14px"><div class="card-title">📳 Vibration motor</div>'
            f'<div class="vibbars">{bars}</div>'
            f'<div class="bigval" style="color:{info["color"]};font-size:1.7rem">{info["label"]}</div>'
            f'<div class="sub">{info["range"]}</div></div>', unsafe_allow_html=True)

    # ---- row 2: chart | stats
    valid = [d for _, d in history if d is not None]
    falls = sum(1 for e in events if e[1] == "FALL")
    soss = sum(1 for e in events if e[1] == "SOS")
    clicks = sum(1 for e in events if e[1] == "BUTTON")
    up = int(now - reader.started)
    uptime = f"{up // 3600:d}:{(up % 3600) // 60:02d}:{up % 60:02d}"
    closest = f"{min(valid):.1f} cm" if valid else "-"
    avg = f"{sum(valid) / len(valid):.1f} cm" if valid else "-"

    c3, c4 = st.columns([2, 1])
    with c3:
        st.markdown(f'<div class="card"><div class="card-title">📈 Distance - last {CHART_WINDOW_S}s</div>',
                    unsafe_allow_html=True)
        st.plotly_chart(history_fig(history), width="stretch",
                        config={"displayModeBar": False}, key="history")
        st.markdown("</div>", unsafe_allow_html=True)
    with c4:
        st.markdown(
            '<div class="card"><div class="card-title">📊 Session stats</div>'
            f'<div class="stat"><span>Uptime</span><span>{uptime}</span></div>'
            f'<div class="stat"><span>Closest obstacle</span><span>{closest}</span></div>'
            f'<div class="stat"><span>Average distance</span><span>{avg}</span></div>'
            f'<div class="stat"><span>Falls detected</span><span style="color:{RED if falls else "#e2e8f0"}">{falls}</span></div>'
            f'<div class="stat"><span>SOS triggered</span><span style="color:{AMBER if soss else "#e2e8f0"}">{soss}</span></div>'
            f'<div class="stat"><span>Button clicks</span><span>{clicks}</span></div>'
            f'<div class="stat"><span>Samples</span><span>{len(history)}</span></div></div>',
            unsafe_allow_html=True)

    # ---- row 3: timeline
    colors = {"FALL": RED, "SOS": AMBER, "CANCEL": GREEN, "BUTTON": CYAN, "SYSTEM": "#818cf8", "ERROR": RED, "WHATSAPP": "#25d366"}
    icons = {"FALL": "🚨", "SOS": "🆘", "CANCEL": "✅", "BUTTON": "🔘", "SYSTEM": "⚙️", "ERROR": "⛔", "WHATSAPP": "💬"}
    if events:
        items = "".join(
            f'<div class="ev" style="--c:{colors.get(k, CYAN)}"><span class="time">{fmt(t)}</span>'
            f'<span class="tag">{icons.get(k, "")} {k}</span><span class="txt">{html.escape(txt)}</span></div>'
            for t, k, txt in reversed(events[-30:]))
    else:
        items = '<div class="empty">No events yet</div>'
    st.markdown(f'<div class="card" style="margin-top:14px"><div class="card-title">🕒 Event timeline</div>'
                f'<div class="tl">{items}</div></div>', unsafe_allow_html=True)

    with st.expander("🖥️ Raw serial console"):
        st.code("\n".join(f"[{fmt(t)}] {l}" for t, l in reversed(raw[-60:])) or "(empty)")


dashboard()