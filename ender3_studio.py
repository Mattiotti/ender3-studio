#!/usr/bin/env python3
"""Ender 3 Studio - controle da Ender 3 Pro pelo USB, com interface moderna.

O Python conversa com a impressora pela porta serial e serve a interface
(ui/index.html) em http://127.0.0.1:8765, aberta como janela de aplicativo.

Requisitos: Python 3 + pyserial  (python -m pip install pyserial)
Uso:  pythonw ender3_studio.py        (ou  python ender3_studio.py --no-browser)
"""
import collections
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import serial
from serial.tools import list_ports

HOST, PORT = "127.0.0.1", 8765
BAUD = 115200
UI_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui", "index.html")


def _load_ui():
    """Lê a tela uma vez só, para ela ser sempre da mesma versão do programa em execução."""
    with open(UI_FILE, "rb") as f:
        html = f.read()
    with open(os.path.abspath(__file__), "rb") as f:
        version = hashlib.sha256(f.read() + html).hexdigest()[:12]
    return html.replace(b"__VERSION__", version.encode()), version


UI_HTML, VERSION = _load_ui()
QUIET = {"M105", "M114", "M27", "M31"}

RE_TEMP = re.compile(r"T:\s*([\d.]+)\s*/\s*([\d.]+).*?B:\s*([\d.]+)\s*/\s*([\d.]+)")
RE_POS = re.compile(r"X:\s*([-\d.]+)\s+Y:\s*([-\d.]+)\s+Z:\s*([-\d.]+)")
RE_ZOFF = re.compile(r"(?:M851|Probe Offset).*?Z:?\s*([-\d.]+)")
RE_SDPROG = re.compile(r"SD printing byte (\d+)/(\d+)")
RE_MESH_HDR = re.compile(r"^\s*\d+(\s+\d+)+\s*$")
RE_MESH_ROW = re.compile(r"^\s*\d+((\s+[-+]?\d*\.\d+)+)\s*$")


def checksum(s):
    cs = 0
    for ch in s:
        cs ^= ord(ch)
    return cs & 0xFF


def parse_duration(s):
    total = 0
    for n, unit in re.findall(r"(\d+)\s*([dhms])", s):
        total += int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
    return total


MAX_LINE = 95          # limite do Marlin por linha, já com numeração e checksum


def prepare_sd_lines(text):
    """Limpa o G-code para gravar no cartão. Levanta ValueError se não for seguro."""
    lines = []
    for raw in text.splitlines():
        l = raw.split(";", 1)[0].strip()
        if not l:
            continue
        word = l.split()[0].upper()
        if word in ("M117", "M118", "M108"):      # só mensagens: não fazem falta
            continue
        if not l.isascii() or "*" in l:
            raise ValueError(f"O arquivo tem uma linha que a impressora não aceita: {l[:40]}")
        # M28/M29/M30/M112/M410 no meio do arquivo encerrariam a gravação ou a impressora
        if re.search(r"M(?:28|29|30|112|410)(?!\d)", l.upper()):
            raise ValueError(f"O arquivo tem um comando que impede a gravação: {l[:40]}")
        if len(l) + 14 > MAX_LINE:
            raise ValueError(f"O arquivo tem uma linha longa demais para a impressora: {l[:40]}...")
        lines.append(l)
    if not lines:
        raise ValueError("O arquivo não tem nenhum comando.")
    return lines


def short_name(name, taken):
    """Nome 8.3 que ainda não existe no cartão (o M28 sobrescreveria sem avisar)."""
    base = unicodedata.normalize("NFKD", os.path.splitext(os.path.basename(name))[0])
    base = re.sub(r"[^A-Z0-9_]", "", base.encode("ascii", "ignore").decode().upper().replace(" ", "_")) or "PECA"
    taken = {t.upper() for t in taken}
    cand, i = base[:8], 1
    while cand + ".GCO" in taken:
        suffix = f"_{i}"
        cand = base[:8 - len(suffix)] + suffix
        i += 1
    return cand + ".GCO"


class Printer:
    def __init__(self):
        self.lock = threading.RLock()
        self.cmds = collections.deque()
        self.ser = None
        self.thread = None
        self.running = False
        self.waiting = False
        self.line_no = 0
        self.sent = collections.OrderedDict()
        self.resend_from = None
        self.last_activity = 0.0
        self.last_poll = 0.0
        self.last_sdpoll = 0.0
        self.logs = collections.deque(maxlen=1500)
        self.log_id = 0
        self.history = collections.deque(maxlen=900)
        self._files = None
        self._mesh = None
        self._asked_file = False
        self._idle_reports = 0
        self.last_cmd = ""
        self.up_lines = None
        self.up_idx = 0
        self._up_seen = set()
        self.job_lines = None
        self.job_idx = 0
        self.reset_state()

    # ------------------------------------------------------------ estado
    def reset_state(self):
        self.st = {
            "connected": False, "connecting": False, "port": None, "firmware": None,
            "hot": None, "hotT": 0.0, "bed": None, "bedT": 0.0,
            "x": None, "y": None, "z": None, "homed": False,
            "zoff": None, "leveling": None, "mesh": None,
            "sd_ok": None, "files": None, "sd_checked": False,
            "sd": {"active": False, "paused": False, "done": False, "file": None,
                   "progress": 0.0, "elapsed": None},
            "job": {"active": False, "paused": False, "name": None, "done": 0, "total": 0,
                    "started": None, "result": None},
            "up": {"active": False, "stage": None, "name": None, "file": None, "print": False,
                   "done": 0, "total": 0, "started": None, "result": None, "ok": None},
            "fan": 0, "speed": 100, "flow": 100, "babystep": 0.0,
            "busy": False, "queue": 0,
        }

    def log(self, kind, text):
        with self.lock:
            self.log_id += 1
            self.logs.append((self.log_id, time.time(), kind, text))

    def snapshot(self, since):
        with self.lock:
            st = json.loads(json.dumps(self.st))
            st["busy"] = self.waiting
            st["queue"] = len(self.cmds)
            st["locked"] = self.locked
            return {
                "version": VERSION,
                "state": st,
                "history": list(self.history),
                "logs": [l for l in self.logs if l[0] > since],
                "now": time.time(),
            }

    # ------------------------------------------------------------ conexão
    @property
    def connected(self):
        return self.running and self.ser is not None

    @property
    def locked(self):
        """Imprimindo (ou pausada), ou ainda sem saber se há impressão do cartão."""
        st = self.st
        return bool(st["job"]["active"] or st["sd"]["active"] or st["up"]["active"]
                    or (st["connected"] and not st["sd_checked"]))

    def connect(self, port):
        if self.running:
            return
        self.ser = serial.Serial(port, BAUD, timeout=0.1, write_timeout=2)
        with self.lock:
            self.cmds.clear()
            self.reset_state()
            self.st["connecting"] = True
            self.st["port"] = port
            self.history.clear()
        self.waiting = False
        self.resend_from = None
        self.sent.clear()
        self.up_lines = None
        self._files = None
        self._mesh = None
        self._asked_file = False
        self._idle_reports = 0
        self.job_lines = None
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def disconnect(self):
        self.running = False
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=3)

    def send(self, *cmds):
        with self.lock:
            for c in cmds:
                for line in str(c).splitlines():
                    line = line.split(";", 1)[0].strip()
                    if not line:
                        continue
                    word = line.split()[0].upper()
                    if word == "G28" and line.strip().upper() == "G28":
                        self.st["homed"] = True
                    elif word in ("M84", "M18"):
                        self.st["homed"] = False
                    self.cmds.append(line)

    def emergency(self):
        with self.lock:
            self.cmds.clear()
            self.job_lines = None
            self.st["job"]["active"] = False
            if self.st["up"]["active"]:
                self._up_end(False, "interrompida pela emergência")
        if self.ser:
            try:
                self.ser.write(b"M112\n")
            except Exception:
                pass
        self.log("err", "PARADA DE EMERGÊNCIA enviada (M112). Para voltar a usar: desligue a impressora, tire o cabo USB por 10 segundos, ligue tudo e reconecte.")

    def unlock(self):
        self.waiting = False
        self.resend_from = None
        self.log("warn", "Fila destravada manualmente.")

    # ------------------------------------------------------------ impressão USB
    def start_job(self, name, text):
        lines = [l.split(";", 1)[0].strip() for l in text.splitlines()]
        lines = [l for l in lines if l]
        with self.lock:
            self.job_lines = lines
            self.job_idx = 0
            self.st["job"] = {"active": True, "paused": False, "name": name, "done": 0,
                              "total": len(lines), "started": time.time(), "result": None}
        self.log("info", f"Impressão pelo USB iniciada: {name} ({len(lines)} linhas)")

    def stop_job(self, result="cancelada"):
        with self.lock:
            self.job_lines = None
            self.cmds.clear()
            self.st["job"]["active"] = False
            self.st["job"]["paused"] = False
            self.st["job"]["result"] = result

    def start_sd(self, name):
        """Imprime um arquivo que já está no cartão."""
        with self.lock:
            self._idle_reports = 0
            self.st["sd"].update(active=True, paused=False, done=False, file=name, progress=0.0, elapsed=0)
            self.cmds.extend([f"M23 {name}", "M24", "M27"])

    # ------------------------------------------------------------ gravar no cartão (M28/M29)
    def start_upload(self, name, text, then_print):
        lines = prepare_sd_lines(text)
        with self.lock:
            if self.locked:
                raise ValueError("A impressora está ocupada.")
            self.up_lines = lines
            self.up_idx = 0
            self.st["up"] = {"active": True, "stage": "prepare", "name": name, "file": None,
                             "print": bool(then_print), "done": 0, "total": len(lines),
                             "started": time.time(), "result": None, "ok": None}

    def cancel_upload(self):
        with self.lock:
            if self.st["up"]["active"]:
                self._up_error = "cancelada"

    def _up_end(self, ok, result):
        up = self.st["up"]
        up.update(active=False, ok=ok, result=result)
        self.up_lines = None
        self._up_error = None
        if ok:
            self.log("ok", f"{up['name']} salvo no cartão como {up['file']}")
        else:
            self.log("info" if result == "cancelada" else "err", f"Cópia para o cartão {result}.")

    _up_error = None

    def _next_upload(self):
        """Próximo comando da gravação. Só é chamado depois do 'ok' do anterior."""
        up = self.st["up"]
        stage = up["stage"]
        if stage == "prepare":
            if self.cmds:
                return self.cmds.popleft()
            if self._up_error:
                return self._up_end(False, self._up_error)
            self._up_seen.clear()
            up["stage"] = "list"
            return "M20"
        if stage == "list":
            if self._up_error or "listed" not in self._up_seen:
                return self._up_end(False, self._up_error or "falhou: não consegui ler o cartão")
            up["file"] = short_name(up["name"], [f["name"] for f in self.st["files"]])
            up["stage"] = "open"
            return f"M28 {up['file']}"
        if stage == "open":
            # Sem esta confirmação, as linhas seguintes seriam EXECUTADAS pela impressora.
            if "writing" not in self._up_seen:
                return self._up_end(False, "falhou: a impressora não abriu o arquivo para gravar")
            up["stage"] = stage = "send"
            up["started"] = time.time()
        if stage == "send":
            if not self._up_error and self.up_idx < len(self.up_lines):
                line = self.up_lines[self.up_idx]
                self.up_idx += 1
                up["done"] = self.up_idx
                return line
            up["stage"] = "close"
            return "M29"
        if stage == "close":
            if self._up_error:
                up["stage"] = "delete"
                return f"M30 {up['file']}"       # apaga só o arquivo incompleto que criamos
            self._up_seen.discard("listed")
            up["stage"] = "verify"
            return "M20"
        if stage == "verify":
            if self._up_error:
                up["stage"] = "delete"
                return f"M30 {up['file']}"
            size = next((f["size"] for f in self.st["files"] or [] if f["name"].upper() == up["file"]), None)
            chars = sum(map(len, self.up_lines))
            n = len(self.up_lines)
            if "listed" not in self._up_seen or size not in (chars + n, chars + 2 * n):
                self._up_error = f"falhou: o arquivo ficou incompleto ({size} de {chars + 2 * n} bytes)"
                up["stage"] = "delete"
                return f"M30 {up['file']}"
            self._up_end(True, "concluída")
            if up["print"]:
                self.start_sd(up["file"])
            return None
        if stage == "delete":
            self._up_end(False, self._up_error)
            self.cmds.append("M20")
        return None

    def _watch_upload(self, l):
        """Confere as respostas durante a gravação."""
        up = self.st["up"]
        low = l.lower()
        # "error writing to file" também contém "writing to file": comparar o início
        if low.startswith("writing to file"):
            self._up_seen.add("writing")
        elif up["stage"] == "send":
            if "error writing" in low or "write to file" in low:
                self._up_error = self._up_error or "falhou: erro ao gravar no cartão (mal encaixado, cheio ou com defeito?)"
            elif "busy:" in low or low == "start" or "unknown command" in low:
                # a impressora saiu do modo de gravação: não mandar mais nenhuma linha
                self.up_lines = []
                self._up_end(False, "interrompida: a impressora saiu do modo de gravação")
                self.cmds.append("M29")

    # ------------------------------------------------------------ laço serial
    def _send_line(self, line, from_job=False):
        body = f"N{self.line_no} {line}"
        raw = f"{body}*{checksum(body)}\n"
        self.sent[self.line_no] = raw.encode()
        while len(self.sent) > 20:
            self.sent.popitem(last=False)
        self.last_cmd = line.upper()
        self.line_no += 1
        self.ser.write(raw.encode())
        self.waiting = True
        self.last_activity = time.time()
        if not from_job and line.split()[0].upper() not in QUIET:
            self.log("tx", line)

    def _next(self):
        now = time.time()
        with self.lock:
            if self.st["up"]["active"]:
                # nada de M105/M27 aqui: tudo que for enviado vai para dentro do arquivo
                stage = self.st["up"]["stage"]
                line = self._next_upload()
                return line, stage in ("open", "send") and line != "M29"
            if self.cmds:
                return self.cmds.popleft(), False
            if now - self.last_poll >= 2:
                self.last_poll = now
                return "M105", False
            if now - self.last_sdpoll >= 6 and self.st["sd_ok"]:
                self.last_sdpoll = now
                if self.st["sd"]["active"]:
                    self.cmds.append("M31")
                return "M27", False
            job = self.st["job"]
            if self.job_lines is not None and not job["paused"]:
                if self.job_idx < len(self.job_lines):
                    line = self.job_lines[self.job_idx]
                    self.job_idx += 1
                    job["done"] = self.job_idx
                    return line, True
                self.job_lines = None
                job["active"] = False
                job["result"] = "concluída"
                self.log("ok", f"Impressão pelo USB concluída: {job['name']}")
        return None, False

    def _loop(self):
        try:
            self.log("info", f"Conectando em {self.st['port']}...")
            t0 = time.time()
            while self.running and time.time() - t0 < 2.5:
                self._read()
            self.line_no = 0
            self._send_line("M110 N0")
            with self.lock:
                self.st["connected"] = True
                self.st["connecting"] = False
            # M29: se um programa caiu no meio de uma gravação, fecha o arquivo antes de tudo.
            self.send("M29")
            # M27 primeiro: se já houver impressão do cartão, não mexe no cartão.
            self.send("M27", "M155 S0", "M115", "M114", "M851")
            while self.running:
                self._read()
                if not self.waiting:
                    line, from_job = self._next()
                    if line:
                        self._send_line(line, from_job)
                elif time.time() - self.last_activity > 45:
                    self.log("warn", "Sem resposta 'ok' há 45 s - seguindo em frente.")
                    self.waiting = False
        except (serial.SerialException, OSError) as e:
            self.log("err", f"Erro de comunicação: {e}")
        finally:
            self.running = False
            try:
                if self.st["up"]["active"]:
                    self.ser.write(b"M29\n")
                    self.ser.flush()
            except Exception:
                pass
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None
            with self.lock:
                if self.st["job"]["active"]:
                    self.st["job"]["active"] = False
                    self.st["job"]["result"] = "interrompida (conexão perdida)"
                self.job_lines = None
                if self.st["up"]["active"]:
                    self._up_end(False, "interrompida (conexão perdida); há um arquivo incompleto no cartão")
                self.st["connected"] = False
                self.st["connecting"] = False
            self.log("info", "Desconectado.")

    def _read(self):
        raw = self.ser.readline()
        while raw:
            with self.lock:
                self._handle(raw.decode(errors="replace").strip())
            if not self.ser.in_waiting:
                break
            raw = self.ser.readline()

    def _handle(self, l):
        if not l or l.startswith("TT::"):
            return
        st = self.st
        quiet = False
        if st["up"]["active"]:
            self._watch_upload(l)
        elif "Done saving file" in l:
            self.log("warn", "Uma gravação anterior foi interrompida: há um arquivo incompleto no cartão.")
            return

        # malha de nivelamento (M420 V)
        if self._mesh is not None:
            m = RE_MESH_ROW.match(l)
            if m:
                self._mesh.append([float(v) for v in m.group(1).split()])
                return
            if RE_MESH_HDR.match(l):
                return
            st["mesh"] = self._mesh or None
            self._mesh = None
        if "Bilinear Leveling Grid" in l or "Mesh Bed Leveling" in l:
            self._mesh = []
            return

        if l.startswith("ok"):
            self.last_activity = time.time()
            raw = self.sent.get(self.resend_from) if self.resend_from is not None else None
            if raw:
                self.ser.write(raw)
                self.resend_from += 1
                if self.resend_from >= self.line_no:
                    self.resend_from = None
            else:
                self.resend_from = None
                self.waiting = False
                if self.last_cmd == "M27" and not st["sd_checked"]:
                    st["sd_checked"] = True
                    if not st["sd"]["active"]:
                        self.cmds.extend(["M20", "M420 V"])
            quiet = True
        elif l.lower().startswith(("resend:", "rs:")):
            m = re.search(r"\d+", l)
            self.resend_from = int(m.group()) if m else self.line_no - 1
            quiet = True
        elif "busy:" in l:
            self.last_activity = time.time()
            quiet = "processing" in l
            if "paused for user" in l:
                self.log("warn", "A impressora está esperando um clique no botão dela. "
                                 "Use 'Destravar' no console ou reconecte.")
                quiet = True

        m = RE_TEMP.search(l)
        if m:
            hot, hotT, bed, bedT = map(float, m.groups())
            st.update(hot=hot, hotT=hotT, bed=bed, bedT=bedT)
            self.history.append((round(time.time(), 1), hot, hotT, bed, bedT))
            if " W:" in l:
                self.last_activity = time.time()
            quiet = True
        m = RE_POS.search(l)
        if m and "Count" in l:
            st["x"], st["y"], st["z"] = map(float, m.groups())
            quiet = True
        m = RE_ZOFF.search(l)
        if m:
            st["zoff"] = float(m.group(1))
        if "Bed Leveling ON" in l:
            st["leveling"] = True
        elif "Bed Leveling OFF" in l:
            st["leveling"] = False
        if "FIRMWARE_NAME:" in l:
            st["firmware"] = l.split("FIRMWARE_NAME:")[1].split(" SOURCE")[0]
        if l.startswith("Cap:") or "FIRMWARE_NAME" in l:
            quiet = True

        # cartão SD
        if "SD card ok" in l:
            st["sd_ok"] = True
        elif "No SD card" in l or "SD init fail" in l:
            st["sd_ok"] = False
            st["files"] = None
        if "Begin file list" in l:
            self._files = []
            quiet = True
        elif "End file list" in l:
            st["files"] = self._files or []
            self._up_seen.add("listed")
            st["sd_ok"] = True
            self._files = None
            quiet = True
        elif self._files is not None:
            name = l.split(" ")[0]
            size = l.split(" ")[1] if len(l.split(" ")) > 1 else "0"
            if name.lower().endswith((".gco", ".gcode", ".g")) and not name.startswith("/"):
                self._files.append({"name": name, "size": int(size) if size.isdigit() else 0})
            quiet = True
        sd = st["sd"]
        m = RE_SDPROG.search(l)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            st["sd_ok"] = True
            self._idle_reports = 0
            sd.update(active=True, paused=False, done=False, progress=100.0 * a / max(b, 1))
            if not sd["file"] and not self._asked_file:
                self._asked_file = True
                self.cmds.append("M27 C")
            quiet = True
        if l.startswith("Current file:"):
            name = l.split(":", 1)[1].strip().split(" ")[0]
            if name and "(no" not in name:
                sd["file"] = name
            quiet = True
        if "Not SD printing" in l:
            # duas respostas seguidas: a primeira pode ter saído antes do M24
            if sd["active"] and not sd["paused"]:
                self._idle_reports += 1
                if self._idle_reports >= 2:
                    sd["active"] = False
            quiet = True
        if "Done printing file" in l:
            sd.update(active=False, paused=False, done=True, progress=100.0)
            self.log("ok", "Impressão do cartão concluída!")
            quiet = True
        if "Print time:" in l:
            sd["elapsed"] = parse_duration(l.split("Print time:")[1])
            quiet = True

        if "cold extrusion prevented" in l:
            self.log("warn", "Extrusão bloqueada: o bico está frio (precisa de 170 °C ou mais).")
            return
        if quiet:
            return
        low = l.lower()
        if "checksum" in low or "line number is not" in low:
            self.log("warn", f"Falha de transmissão, linha reenviada ({l})")
        elif l.startswith("Error") or "halted" in low or "mintemp" in low or "runaway" in low:
            self.log("err", l)
        elif "unknown command" in low:
            self.log("warn", l)
        else:
            self.log("rx", l)


# ======================================================================= ações
P = Printer()


def heat_cmds(req):
    """Comandos para garantir bico quente antes de mexer no filamento."""
    if req.get("heat"):
        return [f"M109 S{int(req['heat'])}"]
    hot, hotT = P.st["hot"] or 0, P.st["hotT"] or 0
    if hotT >= 170 and hot < hotT - 3:
        return [f"M109 S{int(hotT)}"]
    return []


# Durante a impressão só passam leitura, ajustes finos e pausar/cancelar.
PRINT_OK_ACTIONS = {"temp", "fan", "speed", "flow", "babystep", "mesh_refresh", "gcode",
                    "sd_pause", "sd_resume", "sd_stop", "usb_pause", "usb_resume", "usb_stop",
                    "emergency", "unlock"}
PRINT_OK_GCODE = {"M27", "M31", "M105", "M106", "M107", "M114", "M115", "M117", "M119",
                  "M220", "M221", "M290", "M503"}
PRINT_OK_EXACT = {"M851", "M420 V"}
LOCK_MSG = "Bloqueado durante a impressão. Cancele ou espere terminar para usar."
MIN_PRINT_HOT = 170


def blocked_reason(req):
    """Motivo para recusar a ação durante a impressão, ou None se for permitida."""
    if not P.locked:
        return None
    a = req.get("action")
    if P.st["up"]["active"]:
        return None if a in ("up_cancel", "emergency") else \
            "Copiando arquivo para o cartão. Espere terminar ou cancele a cópia."
    if a not in PRINT_OK_ACTIONS:
        return LOCK_MSG
    if a == "temp":
        if req.get("hot") is not None and int(req["hot"]) < MIN_PRINT_HOT:
            return f"Durante a impressão, o bico precisa ficar em {MIN_PRINT_HOT} °C ou mais."
        if req.get("bed") is not None and int(req["bed"]) <= 0:
            return "A mesa não pode ser desligada durante a impressão."
    if a == "gcode":
        for c in req.get("cmds", []):
            for line in str(c).splitlines():
                line = " ".join(line.split(";", 1)[0].upper().split())
                if line and line.split()[0] not in PRINT_OK_GCODE and line not in PRINT_OK_EXACT:
                    return f"{line.split()[0]}: {LOCK_MSG}"
    return None


def act(req):
    a = req.get("action")
    st = P.st

    if a == "connect":
        try:
            P.connect(req["port"])
        except serial.SerialException as e:
            return {"ok": False, "msg": f"Não consegui abrir {req['port']}. Feche Cura/Pronterface e tente de novo. ({e})"}
        return {"ok": True}
    if a == "disconnect":
        if P.st["up"]["active"]:
            return {"ok": False, "msg": "Cancele a cópia para o cartão antes de desconectar."}
        P.disconnect()
        return {"ok": True}
    if not P.connected:
        return {"ok": False, "msg": "Conecte a impressora primeiro."}
    reason = blocked_reason(req)
    if reason:
        return {"ok": False, "msg": reason}

    if a == "gcode":
        P.send(*req.get("cmds", []))
    elif a == "jog":
        axis, d = req["axis"].upper(), float(req["dist"])
        feed = 600 if axis == "Z" else 4000
        P.send("G91", f"G0 {axis}{d:g} F{feed}", "G90", "M114")
    elif a == "home":
        axes = req.get("axes", "")
        P.send(f"G28 {axes}".strip(), "M114")
    elif a == "temp":
        if req.get("hot") is not None:
            P.send(f"M104 S{int(req['hot'])}")
        if req.get("bed") is not None:
            P.send(f"M140 S{int(req['bed'])}")
    elif a == "cooldown":
        P.send("M104 S0", "M140 S0")
    elif a == "fan":
        pct = max(0, min(100, int(req["pct"])))
        st["fan"] = pct
        P.send(f"M106 S{round(pct * 2.55)}" if pct else "M107")
    elif a == "extrude":
        mm = float(req["mm"])
        P.send(*heat_cmds(req), "M83", f"G1 E{mm:g} F{300 if mm > 0 else 1200}", "M82")
    elif a == "unload":
        P.send(*heat_cmds(req), "M83", "G1 E10 F300", *(["G1 E-100 F1500"] * 4), "G1 E-20 F1500", "M82")
        P.log("info", "Descarregando filamento... quando o motor parar, puxe o filamento para fora.")
    elif a == "load":
        P.send(*heat_cmds(req), "M83", *(["G1 E100 F1500"] * 3), "G1 E30 F1500", "G1 E30 F180", "M82")
        P.log("info", "Carregando filamento...")
    elif a == "motors_off":
        P.send("M84")
    elif a == "present":
        P.send("G90", "G0 Z15 F600", "G0 X0 Y220 F4000", "M114")
    elif a == "level_point":
        pre = [] if st["homed"] else ["G28"]
        P.send(*pre, "G90", "G0 Z5 F600", f"G0 X{float(req['x']):g} Y{float(req['y']):g} F5000",
               "G0 Z0 F300", "M114")
    elif a == "auto_level":
        bed = int(req.get("bed", 60))
        P.send(f"M190 S{bed}" if bed else "", "G28", "G29", "M420 S1", "M500", "M420 V", "M114")
        P.log("info", "Medindo a mesa... isso leva alguns minutos. A malha será salva ao final.")
    elif a == "mesh_refresh":
        P.send("M420 V")
    elif a == "leveling":
        P.send(f"M420 S{1 if req.get('on') else 0}", "M500", "M420 V")
    elif a == "zoff":
        P.send(f"M851 Z{float(req['z']):.2f}", "M500", "M851")
    elif a == "zoff_test":
        P.send("G28", "G90", "G0 X117.5 Y117.5 F5000", "G0 Z0 F300", "M114")
    elif a == "save":
        P.send("M500")
    elif a == "sd_list":
        P.send("M21", "M20")
    elif a == "sd_print":
        P.start_sd(req["file"])
    elif a == "up_cancel":
        P.cancel_upload()
    elif a == "sd_pause":
        st["sd"]["paused"] = True
        P.send("M25")
    elif a == "sd_resume":
        P._idle_reports = 0
        st["sd"]["paused"] = False
        P.send("M24")
    elif a == "sd_stop":
        with P.lock:
            st["sd"].update(active=False, paused=False)
        P.send("M25", "M524", "M104 S0", "M140 S0", "M107", "G91", "G0 Z10 F600", "G90", "G28 X Y", "M84")
        P.log("info", "Impressão do cartão cancelada.")
    elif a == "usb_pause":
        st["job"]["paused"] = True
    elif a == "usb_resume":
        st["job"]["paused"] = False
    elif a == "usb_stop":
        P.stop_job()
        P.send("M104 S0", "M140 S0", "M107", "G91", "G0 Z10 F600", "G90", "G28 X Y", "M84")
        P.log("info", "Impressão pelo USB cancelada.")
    elif a == "speed":
        st["speed"] = int(req["pct"])
        P.send(f"M220 S{st['speed']}")
    elif a == "flow":
        st["flow"] = int(req["pct"])
        P.send(f"M221 S{st['flow']}")
    elif a == "babystep":
        dz = float(req["z"])
        st["babystep"] = round(st["babystep"] + dz, 3)
        P.send(f"M290 Z{dz:g}")
    elif a == "power_resume":
        P.send("M1000")
    elif a == "emergency":
        P.emergency()
    elif a == "unlock":
        P.unlock()
    else:
        return {"ok": False, "msg": f"Ação desconhecida: {a}"}
    return {"ok": True}


# ======================================================================= servidor
LAST_SEEN = [0.0]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj))

    def _origin_ok(self):
        origin = self.headers.get("Origin")
        return origin in (None, f"http://{HOST}:{PORT}", f"http://localhost:{PORT}")

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._send(200, UI_HTML, "text/html; charset=utf-8")
        if u.path == "/api/version":
            return self._json({"version": VERSION})
        if u.path == "/api/state":
            LAST_SEEN[0] = time.time()
            since = int(parse_qs(u.query).get("log", ["0"])[0] or 0)
            return self._json(P.snapshot(since))
        if u.path == "/api/ports":
            ports = [{"device": p.device, "desc": p.description,
                      "likely": "CH340" in p.description or "USB" in p.description}
                     for p in list_ports.comports()]
            return self._json(ports)
        self._send(404, "{}")

    def do_POST(self):
        if not self._origin_ok():
            return self._send(403, "{}")
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        if u.path == "/api/quit":         # uma versão mais nova pediu para assumir
            if P.locked or P.st["connecting"]:
                return self._json({"ok": False})
            self._json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if u.path == "/api/action":
            try:
                req = json.loads(body or b"{}")
                return self._json(act(req))
            except Exception as e:
                return self._json({"ok": False, "msg": str(e)})
        if u.path == "/api/upload":
            if not P.connected:
                return self._json({"ok": False, "msg": "Conecte a impressora primeiro."})
            if P.locked:
                return self._json({"ok": False, "msg": "Já há uma impressão em andamento."})
            name = unquote(parse_qs(u.query).get("name", ["arquivo.gcode"])[0])
            q = parse_qs(u.query)
            to = q.get("to", [""])[0]
            if to not in ("sd", "usb") or q.get("v", [""])[0] != VERSION:
                return self._json({"ok": False, "msg": "A tela é de outra versão do programa. "
                                                       "Nada foi enviado: feche e abra o programa."})
            text = body.decode("utf-8", errors="replace")
            if to == "sd":
                try:
                    P.start_upload(name, text, q.get("print", ["0"])[0] == "1")
                except ValueError as e:
                    return self._json({"ok": False, "msg": str(e)})
            else:
                P.start_job(name, text)
            return self._json({"ok": True})
        self._send(404, "{}")


def open_window(url):
    for base in (os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", ""),
                 os.environ.get("LOCALAPPDATA", "")):
        exe = os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
        if base and os.path.exists(exe):
            subprocess.Popen([exe, f"--app={url}", "--window-size=1360,900"])
            return
    webbrowser.open(url)


def already_running():
    try:
        with socket.create_connection((HOST, PORT), timeout=0.5):
            return True
    except OSError:
        return False


def replace_old(url):
    """Pede para uma versão diferente, e parada, encerrar. True se a porta ficou livre."""
    try:
        with urllib.request.urlopen(url + "api/version", timeout=3) as r:
            if json.load(r).get("version") == VERSION:
                return False
        req = urllib.request.Request(url + "api/quit", b"{}")
        with urllib.request.urlopen(req, timeout=3) as r:
            if not json.load(r).get("ok"):
                return False
    except (OSError, ValueError):
        return False
    for _ in range(40):
        if not already_running():
            return True
        time.sleep(0.25)
    return False


def watchdog(server):
    """Fecha o programa quando a janela é fechada (exceto durante impressão ou cópia pelo USB)."""
    while True:
        time.sleep(5)
        seen = LAST_SEEN[0]
        if seen and time.time() - seen > 25 and not (P.st["job"]["active"] or P.st["up"]["active"]):
            P.disconnect()
            server.shutdown()
            return


def auto_connect():
    for p in list_ports.comports():
        if "CH340" in p.description:
            try:
                P.connect(p.device)
            except serial.SerialException as e:
                P.log("warn", f"Não consegui conectar automaticamente em {p.device}: {e}")
            return
    P.log("info", "Impressora não encontrada. Ligue o cabo USB e clique em Conectar.")


def main():
    url = f"http://{HOST}:{PORT}/"
    if already_running() and not replace_old(url):
        open_window(url)
        return
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    auto_connect()
    if "--no-browser" not in sys.argv:
        open_window(url)
        threading.Thread(target=watchdog, args=(server,), daemon=True).start()
    try:
        server.serve_forever()
    finally:
        P.disconnect()           # libera a COM antes de liberar a porta local
        server.server_close()


if __name__ == "__main__":
    main()
