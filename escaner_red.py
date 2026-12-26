#!/usr/bin/env python3
"""Lista los dispositivos de tu red local y controla bombillos WiZ.

Uso:
  python escaner_red.py                      escanea la red
  python escaner_red.py on  192.168.1.20     enciende un bombillo
  python escaner_red.py off 192.168.1.20     apaga un bombillo
  python escaner_red.py brillo 192.168.1.20 50    brillo de 10 a 100
"""
import json, platform, re, socket, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor

PUERTO = 38899


def ip_local():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("8.8.8.8", 80))  # no envía datos, solo elige la interfaz
        return s.getsockname()[0]


def ping(ip):
    win = platform.system() == "Windows"
    cmd = ["ping", "-n" if win else "-c", "1", ip]
    try:
        subprocess.run(cmd, capture_output=True, timeout=2)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass


def tabla_arp(prefijo):
    for cmd in (["arp", "-a"], ["ip", "neigh"]):
        try:
            texto = subprocess.run(cmd, capture_output=True, text=True,
                                   errors="ignore").stdout
        except FileNotFoundError:
            continue
        equipos = {}
        for linea in texto.splitlines():
            ip = re.search(r"\d+\.\d+\.\d+\.\d+", linea)
            mac = re.search(r"(?:[0-9a-fA-F]{1,2}[:-]){5}[0-9a-fA-F]{1,2}", linea)
            if ip and mac and ip[0].startswith(prefijo) and not ip[0].endswith(".255"):
                partes = re.split("[:-]", mac[0])
                equipos[ip[0]] = ":".join(p.zfill(2) for p in partes).lower()
        return equipos
    return {}


def buscar_wiz(local, prefijo):
    bombillos = {}
    msg = json.dumps({"method": "getPilot", "params": {}}).encode()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind((local, 0))
        s.settimeout(0.5)
        for _ in range(3):  # UDP puede perder paquetes
            s.sendto(msg, (prefijo + "255", PUERTO))
            fin = time.time() + 1
            while time.time() < fin:
                try:
                    datos, (ip, _p) = s.recvfrom(2048)
                    bombillos[ip] = json.loads(datos)["result"]
                except (OSError, ValueError, KeyError):
                    pass
    return bombillos


def enviar(ip, params):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(2)
        s.sendto(json.dumps({"method": "setPilot", "params": params}).encode(),
                 (ip, PUERTO))
        try:
            print(s.recvfrom(2048)[0].decode())
        except OSError:
            print("Sin respuesta. Revisa la IP y la comunicación local.")


def nombre(ip):
    try:
        return socket.gethostbyaddr(ip)[0]
    except OSError:
        return "-"


def escanear():
    local = ip_local()
    prefijo = local.rsplit(".", 1)[0] + "."  # asume red /24
    print(f"Escaneando {prefijo}0/24 ...")
    with ThreadPoolExecutor(64) as pool:
        pool.map(ping, [f"{prefijo}{i}" for i in range(1, 255)])
    equipos = tabla_arp(prefijo)
    wiz = buscar_wiz(local, prefijo)
    todos = sorted(set(equipos) | set(wiz), key=lambda i: int(i.split(".")[-1]))
    print(f"\n{'IP':<16}{'MAC':<19}{'TIPO':<30}NOMBRE")
    for ip in todos:
        tipo = "otro"
        mac = equipos.get(ip, "-")
        if ip in wiz:
            r = wiz[ip]
            estado = "encendido" if r.get("state") else "apagado"
            tipo = f"WiZ {estado} {r.get('dimming', '')}"
            mac = r.get("mac", mac)
        print(f"{ip:<16}{mac:<19}{tipo:<30}{nombre(ip)}")
    print(f"\n{len(todos)} dispositivos, {len(wiz)} bombillos WiZ")


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        escanear()
    elif len(a) == 2 and a[0] in ("on", "off"):
        enviar(a[1], {"state": a[0] == "on"})
    elif len(a) == 3 and a[0] == "brillo" and a[2].isdigit() and 10 <= int(a[2]) <= 100:
        enviar(a[1], {"state": True, "dimming": int(a[2])})
    else:
        print(__doc__)
