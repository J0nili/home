#!/usr/bin/env python3
"""Panel para controlar bombillos WiZ y Android TV desde el navegador.  Uso: python panel_luces.py"""
import asyncio, ipaddress, json, platform, re, shutil, socket, subprocess, threading, time, webbrowser
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import urlopen
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PUERTO_WIZ, PUERTO_WEB = 38899, 8765
conocidos = set()

# --- Android TV (requiere: pip install androidtvremote2) ---
CARPETA = Path.home() / ".panel_tv"
bucle = asyncio.new_event_loop()
tv = None

# --- Configuración guardada ---
CONFIG = CARPETA / "config.json"
candado = threading.RLock()


def leer():
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"luces": {}, "ocultas": []}


def guardar(c):
    CARPETA.mkdir(exist_ok=True)
    CONFIG.write_text(json.dumps(c, indent=2), encoding="utf-8")


def recordadas():
    luces = list(leer()["luces"].values())
    conocidos.update(l["ip"] for l in luces)
    return luces


def anotar(c, clave, tipo, nombre, ip, mac=""):
    """Registra o actualiza un dispositivo en el historial."""
    h = c.setdefault("historial", {})
    ahora = int(time.time())
    e = h.setdefault(clave, {"clave": clave, "primera": ahora})
    e.update(tipo=tipo, nombre=nombre or e.get("nombre") or ip, ip=ip, mac=mac, ultima=ahora)
    if len(h) > 200:
        for k in sorted(h, key=lambda k: h[k]["ultima"])[:len(h) - 200]:
            h.pop(k)


def actualizar():
    halladas = buscar()
    with candado:
        c = leer()
        for l in halladas:
            mac = l.get("mac", l["ip"])
            if mac not in c["ocultas"]:
                c["luces"][mac] = {**c["luces"].get(mac, {}), **l, "mac": mac}
                anotar(c, mac, "wiz", c["luces"][mac].get("nombre"), l["ip"], mac)
        guardar(c)
    return recordadas()


def cambiar_config(ruta, d):
    with candado:
        c = leer()
        if ruta == "/nombre":
            c["luces"][d["mac"]]["nombre"] = d["nombre"]
            if d["mac"] in c.get("historial", {}):
                c["historial"][d["mac"]]["nombre"] = limpiar(d["nombre"])
        elif ruta == "/desvincular":
            luz = c["luces"].pop(d["mac"])
            conocidos.discard(luz["ip"])
            c["ocultas"].append(d["mac"])
        else:
            c["ocultas"] = []
        guardar(c)


async def accion_tv(d):
    global tv
    try:
        from androidtvremote2 import AndroidTVRemote
    except ImportError:
        return "Falta instalar: pip install androidtvremote2"
    CARPETA.mkdir(exist_ok=True)
    archivo_ip = CARPETA / "ip.txt"

    async def crear(ip):
        ipaddress.ip_address(ip)
        r = AndroidTVRemote("Panel de casa", str(CARPETA / "cert.pem"),
                            str(CARPETA / "key.pem"), ip)
        await r.async_generate_cert_if_missing()
        return r

    async def conectar(r):
        await r.async_connect()
        r.keep_reconnecting()
        archivo_ip.write_text(r.host)
        with candado:
            c = leer()
            anotar(c, "tv:" + r.host, "tv", "Android TV", r.host)
            guardar(c)

    try:
        if d["accion"] == "cancelar":
            if tv:
                try:
                    tv.disconnect()
                except Exception:
                    pass
            tv = None
            return ""
        if d["accion"] == "desvincular":
            if tv:
                tv.disconnect()
            tv = None
            for n in ("ip.txt", "cert.pem", "key.pem"):
                (CARPETA / n).unlink(missing_ok=True)
            return "TV desvinculado"
        if d["accion"] == "conectar":
            if tv:
                tv.disconnect()
            tv = await crear(d["valor"].strip())
            try:
                await conectar(tv)
            except Exception as e:
                if type(e).__name__ != "InvalidAuth":
                    raise
                await tv.async_start_pairing()
                return "Escribe el código que aparece en el TV y pulsa Vincular"
        elif d["accion"] == "codigo":
            try:
                await tv.async_finish_pairing(d["valor"].strip())
            except Exception:
                await tv.async_start_pairing()
                return "Código incorrecto. Revisa el código en el TV e inténtalo de nuevo"
            await conectar(tv)
        else:
            if not tv:
                tv = await crear(archivo_ip.read_text())
                await conectar(tv)
            if d["accion"] == "app":
                tv.send_launch_app_command(d["valor"])
                return "Orden enviada. Si no abre, revisa que la app esté instalada."
            else:
                tv.send_key_command(d["valor"])
            return ""
        return "TV conectado"
    except Exception as e:
        if d["accion"] in ("tecla", "app"):
            if tv:
                tv.disconnect()
            tv = None
        return f"No se pudo ({type(e).__name__}). Revisa la IP y conecta de nuevo."



def ip_local():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("8.8.8.8", 80))  # no envía datos
        return s.getsockname()[0]


def buscar():
    local = ip_local()
    destino = local.rsplit(".", 1)[0] + ".255"
    msg = json.dumps({"method": "getPilot", "params": {}}).encode()
    luces = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind((local, 0))
        s.settimeout(0.3)
        for _ in range(3):
            s.sendto(msg, (destino, PUERTO_WIZ))
            fin = time.time() + 0.6
            while time.time() < fin:
                try:
                    datos, (ip, _p) = s.recvfrom(2048)
                    luces[ip] = {"ip": ip, **json.loads(datos)["result"]}
                except (OSError, ValueError, KeyError):
                    pass
    conocidos.update(luces)
    return list(luces.values())


def enviar(ip, params):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(1)
        msg = json.dumps({"method": "setPilot", "params": params}).encode()
        for _ in range(2):
            s.sendto(msg, (ip, PUERTO_WIZ))
            try:
                return json.loads(s.recv(2048)).get("result", {}).get("success", False)
            except (OSError, ValueError):
                pass
    return False


PAGINA = r"""<!doctype html><html lang="es"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><title>Mi casa</title><script>try{var t=localStorage.getItem("tema");if(t&&t!=="auto")document.documentElement.dataset.tema=t}catch(e){}</script>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Nunito:wght@400;600;700;800&display=swap">
<style>
:root{color-scheme:light dark;--bg:#f2f2f7;--card:#fff;--card2:#e9e9ee;--tx:#1c1c1e;--tx2:#8e8e93;--line:#0000001a;--ac:#0a84ff;--gr:255 255 255;--vid:.62;--glass:rgb(var(--gr)/var(--vid));--card:rgb(var(--gr)/calc(var(--vid) + .2))}
@media(prefers-color-scheme:dark){:root:not([data-tema=claro]){--bg:#000;--card2:#ffffff1f;--tx:#fff;--tx2:#98989f;--line:#ffffff26;--gr:28 28 30}}
:root[data-tema=oscuro]{color-scheme:dark;--bg:#000;--card2:#ffffff1f;--tx:#fff;--tx2:#98989f;--line:#ffffff26;--gr:28 28 30}
:root[data-tema=claro]{color-scheme:light}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}[hidden]{display:none!important}
body{--f:"Nunito",ui-rounded,"SF Pro Rounded","Segoe UI Variable Display",system-ui,sans-serif;margin:0;height:100vh;display:flex;background:var(--bg);color:var(--tx);font:16px -apple-system,"SF Pro Text","Helvetica Neue",system-ui,sans-serif}
button{font:inherit;color:inherit;cursor:pointer;border:0;background:var(--card2);border-radius:14px;padding:10px 14px}
button:active{opacity:.6}input{font:inherit;color:inherit}
.lado{width:290px;flex:none;margin:0;padding:24px 12px;border-radius:0;background:var(--glass);backdrop-filter:blur(40px) saturate(1.8);-webkit-backdrop-filter:blur(40px) saturate(1.8);border-right:1px solid var(--line);overflow:auto;z-index:5}
.marca{font:700 28px -apple-system,system-ui;padding:6px 12px 18px}.marca small{display:block;font:400 14px system-ui;color:var(--tx2)}
.lado nav button{display:flex;align-items:center;gap:12px;width:100%;background:none;text-align:left;padding:9px 12px;border-radius:14px;margin-bottom:4px;font-weight:500}
.lado nav button.act{background:var(--ac);color:#fff}
.lado nav b{position:relative;display:grid;place-items:center;width:30px;height:30px;border-radius:9px;font-size:16px;box-shadow:inset 0 1px 1px #fffa,inset 0 -8px 10px #0003,0 2px 5px #0003;overflow:hidden}.lado nav b::after{content:"";position:absolute;inset:0 0 50%;background:linear-gradient(#fff6,#fff0)}
main.pantalla{flex:1;min-width:0;display:flex;flex-direction:column}
.barra{display:flex;align-items:center;gap:12px;padding:12px 28px;background:var(--glass);backdrop-filter:blur(40px) saturate(1.8);-webkit-backdrop-filter:blur(40px) saturate(1.8);border-bottom:1px solid var(--line);z-index:4}
#tema{margin-left:auto}#menu,#tema{width:40px;height:40px;border-radius:50%;padding:0;font-size:18px;background:var(--card2);box-shadow:inset 0 1px 1px #fff6,0 1px 4px #0002}
#tvista{font:700 22px -apple-system,system-ui;margin:0}
.vistas{flex:1;overflow:auto;padding:24px 28px 90px}
.rejilla{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:16px}
.tile{background:var(--card);backdrop-filter:blur(30px) saturate(1.6);-webkit-backdrop-filter:blur(30px) saturate(1.6);border-radius:26px;padding:18px;transition:.25s;box-shadow:inset 0 1px 1px #fff5,0 0 0 1px var(--line),0 8px 24px #0002}
.tile.on{background:linear-gradient(145deg,#ffe08a,#ffb340);color:#1c1c1e}.tile.on button{background:#ffffff80;color:#1c1c1e}
.cab{display:flex;align-items:center;gap:12px}.foco{font-size:28px}.tt{flex:1;min-width:0}
.nombre{width:100%;background:none;border:0;font-weight:600;font-size:18px;padding:0}.sub{display:block;opacity:.6;font-size:13px}
.sw input{position:absolute;opacity:0}.sw i{display:block;width:51px;height:31px;border-radius:16px;background:var(--card2);position:relative;transition:.2s}
.sw i::after{content:"";position:absolute;top:2px;left:2px;width:27px;height:27px;border-radius:50%;background:#fff;box-shadow:0 2px 5px #0004;transition:.2s}
.sw input:checked+i{background:#34c759}.sw input:checked+i::after{left:22px}.sw input:focus-visible+i{outline:3px solid var(--ac)}
.paso{display:grid;grid-template-columns:48px 1fr 48px;gap:8px;align-items:center;text-align:center;margin-top:12px;font-size:14px}
.paso button{height:40px;padding:0;border-radius:20px;font-size:20px}
.colores{display:flex;justify-content:space-between;margin-top:14px}
.colores button,.colores input{width:34px;height:34px;padding:0;border-radius:50%;border:2px solid #fff8;cursor:pointer;background:none}
.seg{display:flex;gap:4px;padding:4px;margin:12px;background:var(--card2);border-radius:999px}.seg button{flex:1;background:none;box-shadow:none;padding:9px 12px;font-weight:600}.seg button.act{background:var(--card);box-shadow:0 1px 4px #0003,inset 0 1px 1px #fff6}
#nomcasa{display:block;overflow-wrap:anywhere}
.centro{max-width:425px;margin:0 auto;text-align:center}
.vista.pleno{display:flex;flex:1;min-height:0}.vistas.pleno{display:flex;flex-direction:column;padding:0;overflow:hidden}
.musica{display:flex;flex:1;min-width:0;min-height:0;align-items:stretch}
.portada{position:relative;flex:none;height:100%;aspect-ratio:1;max-width:52%;display:grid;place-items:center;font-size:120px;color:#fff8;background:linear-gradient(145deg,#fa2d48,#5e5ce6);-webkit-mask-image:linear-gradient(90deg,#000 72%,#0000 100%);mask-image:linear-gradient(90deg,#000 72%,#0000 100%)}
.portada img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}.portada img[hidden]{display:none}
.controles{flex:1;min-width:0;display:flex;flex-direction:column;justify-content:center;overflow:auto;padding:24px 32px;position:relative;text-align:center;align-items:center;max-width:600px;margin:0 auto}
.controles .cancion b{font-size:34px;line-height:1.15;margin-bottom:6px}.controles .cancion span{font-size:20px}
.controles .redondos,.controles .fila,.controles .chips{justify-content:center}.controles>*{max-width:100%}.controles .fila{gap:8px}.controles .fila button{min-width:0;padding:11px 14px}
.prog{display:flex;align-items:center;gap:10px;width:100%;margin:18px 0 8px;font-size:12px;color:var(--tx2);font-variant-numeric:tabular-nums}
.prog span{width:38px}.prog span:first-child{text-align:right}.prog span:last-child{text-align:left}
.prog .pista{flex:1;height:3px;border-radius:2px;background:var(--card2);overflow:hidden}
.prog .pista i{display:block;height:100%;width:0;border-radius:2px;background:var(--tx);transition:width .5s linear}
@property --c1{syntax:"<color>";inherits:true;initial-value:#5e5ce6}@property --c2{syntax:"<color>";inherits:true;initial-value:#fa2d48}@property --c3{syntax:"<color>";inherits:true;initial-value:#30b0c7}
:root{transition:--c1 2.5s,--c2 2.5s,--c3 2.5s}
@media(max-width:600px){.musica{flex-direction:column}.portada{height:44vh;width:100%;max-width:none;aspect-ratio:auto;-webkit-mask-image:linear-gradient(180deg,#000 50%,#0000 100%);mask-image:linear-gradient(180deg,#000 50%,#0000 100%)}.controles{margin:-8vh 0 0;padding:0 20px 24px;text-align:center}.controles .redondos,.controles .fila,.controles .chips{justify-content:center}}
.arte{position:relative;width:min(100%,381px);aspect-ratio:1;margin:0 auto 18px;display:grid;place-items:center;border-radius:24px;font-size:96px;color:#fff8;background:linear-gradient(145deg,#fa2d48,#5e5ce6);box-shadow:0 24px 50px #0006}
.arte img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;border-radius:24px}
.cancion b{display:block;font-size:22px}.cancion span{display:block;color:#fa2d48;font-size:18px}.cancion small{color:var(--tx2);font-size:15px}
.redondos{display:flex;justify-content:center;align-items:center;gap:14px;margin:20px 0}
.redondos button{width:56px;height:56px;border-radius:50%;padding:0;font-size:22px}.redondos .grande{width:72px;height:72px;font-size:30px;background:var(--tx);color:var(--bg)}
.chips{display:flex;flex-wrap:wrap;gap:8px;justify-content:center}.chips button{background:var(--c);color:#fff;border-radius:20px;font-weight:600}
.anillo{width:min(100%,300px);aspect-ratio:1;margin:10px auto 24px;border-radius:50%;background:var(--card);backdrop-filter:blur(30px);-webkit-backdrop-filter:blur(30px);display:grid;grid-template:repeat(3,1fr)/repeat(3,1fr);box-shadow:0 1px 3px #0002;padding:6px}
.anillo button{background:none;font-size:24px;border-radius:50%}.anillo .ok{grid-area:2/2;background:var(--card2);font-size:18px;font-weight:600}
.fila{display:flex;gap:10px;justify-content:center;flex-wrap:wrap;margin-bottom:12px}.fila button{min-width:84px;border-radius:22px}
#apps{display:grid;grid-template-columns:repeat(auto-fill,minmax(96px,1fr));gap:22px 12px}
#apps button{background:none;display:flex;flex-direction:column;align-items:center;gap:8px;font-size:13px;padding:0}
#apps i{position:relative;overflow:hidden;width:72px;height:72px;border-radius:17px;display:grid;place-items:center;font:700 30px system-ui;font-style:normal;color:#fff;box-shadow:inset 0 1px 1px #fffb,inset 0 -14px 18px #0003,0 4px 10px #0003}
#apps i::after{content:"";position:absolute;inset:0 0 50%;background:linear-gradient(#fff5,#fff0)}
h4{margin:24px 14px 8px;color:var(--tx2);font:600 13px system-ui;text-transform:uppercase}
.grupo{background:var(--card);box-shadow:0 0 0 1px var(--line);border-radius:20px;overflow:hidden;max-width:620px}.grupo:empty{display:none}
.grupo>button{display:block;width:100%;text-align:left;background:none;border-radius:0;padding:15px 18px;color:var(--ac)}
.grupo>*+*{border-top:1px solid var(--line)}.grupo .rojo,#quitar button{color:#ff453a}
.campo{display:flex;gap:8px;padding:8px 12px}.campo input{flex:1;min-width:0;background:var(--card2);border:0;border-radius:12px;padding:10px 12px}
#aviso{position:fixed;right:24px;bottom:24px;z-index:9;width:max-content;max-width:90vw}
#aviso span{display:block;margin-top:6px;padding:11px 18px;border-radius:22px;background:var(--glass);backdrop-filter:blur(20px);box-shadow:0 8px 30px #0004,0 0 0 1px var(--line)}#aviso span:empty{display:none}
body.plegado .lado{display:none}
.fondo{position:fixed;inset:-25%;z-index:-1;pointer-events:none;will-change:transform;background:radial-gradient(40% 35% at 25% 30%,color-mix(in srgb,var(--c1) 40%,transparent),#0000 70%),radial-gradient(35% 30% at 75% 25%,color-mix(in srgb,var(--c2) 32%,transparent),#0000 70%),radial-gradient(40% 35% at 60% 80%,color-mix(in srgb,var(--c3) 32%,transparent),#0000 70%);animation:deriva 50s ease-in-out infinite alternate}
@keyframes deriva{0%{transform:translate3d(-3%,-2%,0) rotate(0) scale(1)}50%{transform:translate3d(3%,2%,0) rotate(6deg) scale(1.08)}100%{transform:translate3d(-2%,3%,0) rotate(-5deg) scale(1.03)}}
@media(prefers-reduced-motion:reduce){.fondo{animation:none}}
body,button,input,h1,h4,.marca,.marca small,#tvista,#apps i{font-family:var(--f)}
button{display:inline-flex;align-items:center;justify-content:center;gap:8px;font-weight:700;border-radius:999px;padding:11px 20px;background:linear-gradient(180deg,#ffffff30,#ffffff08),var(--card2);box-shadow:inset 0 1px 1px #fff7,0 0 0 1px var(--line),0 2px 6px #0002}
.anillo button{background:none;box-shadow:none}.anillo .ok{background:var(--card2);box-shadow:inset 0 1px 1px #fff6,0 2px 6px #0002}.fila .ic{font-size:22px}
.lado nav button{justify-content:flex-start;box-shadow:none;font-weight:600}.lado nav button.act{font-weight:700}
dialog{border:0;border-radius:28px;padding:24px;width:min(360px,90vw);color:var(--tx);background:rgb(var(--gr)/.94);backdrop-filter:blur(40px);-webkit-backdrop-filter:blur(40px);box-shadow:0 20px 60px #0007,0 0 0 1px var(--line)}
dialog::backdrop{background:#0007;backdrop-filter:blur(6px)}dialog h3{margin:0 0 6px;font-size:22px}dialog p{color:var(--tx2);margin:0 0 14px}
dialog input{width:100%;box-sizing:border-box;background:var(--card2);border:0;border-radius:14px;padding:14px;font-size:26px;letter-spacing:.3em;text-align:center;text-transform:uppercase;color:var(--tx)}
dialog #coderr{color:#ff453a;min-height:1.3em;margin:10px 0}dialog .acciones{display:flex;gap:10px;justify-content:flex-end}dialog .primario{background:var(--ac);color:#fff}
.disp{display:flex;align-items:center;gap:12px;padding:12px 16px}.disp .ico{font-size:26px;color:var(--ac)}
.disp .dt{flex:1;min-width:0;display:flex;flex-direction:column}.disp b,.disp small{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.disp small{color:var(--tx2)}
.disp input{background:var(--card2);border:0;border-radius:10px;padding:7px 10px;font-weight:700;width:100%}.disp button{padding:8px 14px;font-size:14px;flex:none}
.disp button:disabled{opacity:.5}.disp .acciones{display:flex;gap:6px}
.grupo>button{display:block;border-radius:0;background:none;box-shadow:none;font-weight:600}
#apps button{display:flex;background:none;box-shadow:none}
.ic{display:inline-grid;place-items:center;font-size:1.3em;line-height:0}.ic svg{display:block}
.lado nav b{color:#fff;font-size:15px}.lado nav b .ic{font-size:1.25em}
.redondos .ic{font-size:26px}.redondos .grande .ic{font-size:34px}.anillo .ic{font-size:30px}
.foco{font-size:30px;color:var(--tx2)}.tile.on .foco{color:#1c1c1e}
.ctl{display:flex;align-items:center;gap:12px;margin-top:14px}.ctl .ic{font-size:22px;opacity:.7}.ctl output{width:56px;text-align:right;font-size:14px;font-weight:700;opacity:.7}
.sl{--fill:var(--ac);-webkit-appearance:none;appearance:none;flex:1;min-width:0;height:28px;margin:0;padding:0;border-radius:14px;outline:0;background:linear-gradient(90deg,var(--fill) calc(14px + (100% - 28px)*var(--p,50)/100),var(--card2) 0);box-shadow:inset 0 1px 3px #0003}
.tile.on .sl{--fill:#fff}
.sl.arco{background:linear-gradient(90deg,#ffa836,#fff1dc,#cfe4ff)}.sl.matiz{background:linear-gradient(90deg,#f00,#ff0,#0f0,#0ff,#00f,#f0f,#f00)}
.sl::-webkit-slider-thumb{-webkit-appearance:none;width:28px;height:28px;border-radius:50%;background:#fff;box-shadow:0 1px 5px #0006,inset 0 0 0 1px #0001}
.sl::-moz-range-thumb{width:28px;height:28px;border:0;border-radius:50%;background:#fff;box-shadow:0 1px 5px #0006}
.sl:focus-visible{outline:3px solid var(--ac);outline-offset:2px}
/* menú lateral: aparece al acercar el puntero al borde izquierdo */
.lado{position:fixed;top:0;bottom:0;left:0;width:min(290px,86vw);padding:max(24px,env(safe-area-inset-top)) 12px 24px max(12px,env(safe-area-inset-left));transform:translateX(-104%);visibility:hidden;transition:transform .25s ease,visibility 0s linear .25s;z-index:8}
body.abierto .lado{transform:none;visibility:visible;transition:transform .25s ease,visibility 0s;box-shadow:0 0 60px #0006}
#borde{position:fixed;left:0;top:0;bottom:0;width:14px;z-index:7}
#borde::after{content:"";position:absolute;left:4px;top:50%;width:4px;height:56px;margin-top:-28px;border-radius:2px;background:var(--tx);opacity:.25;transition:opacity .2s}
body.abierto #borde::after{opacity:0}
/* adaptación a cualquier pantalla y orientación */
body{height:100vh;height:100dvh}
.barra{padding:max(12px,env(safe-area-inset-top)) max(clamp(14px,3vw,28px),env(safe-area-inset-right)) 12px max(clamp(14px,3vw,28px),env(safe-area-inset-left))}
.vistas{padding:24px max(clamp(14px,3vw,28px),env(safe-area-inset-right)) calc(90px + env(safe-area-inset-bottom)) max(clamp(14px,3vw,28px),env(safe-area-inset-left))}
.vistas.pleno{padding:0}
#tvista{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#aviso{right:max(24px,env(safe-area-inset-right));bottom:max(24px,env(safe-area-inset-bottom))}
.rejilla{grid-template-columns:repeat(auto-fill,minmax(min(100%,260px),1fr))}
.vistas>.vista:not(.pleno){max-width:1400px;margin-inline:auto;width:100%}
.grupo{max-width:min(620px,100%)}
.anillo{width:min(100%,300px,58dvh)}
.musica{--b:clamp(44px,7.2dvh,76px)}
.controles .redondos button{width:var(--b);height:var(--b)}.controles .redondos .grande{width:calc(var(--b)*1.3);height:calc(var(--b)*1.3)}
.controles .cancion b{font-size:clamp(20px,4.2dvh,44px)}.controles .cancion span{font-size:clamp(15px,2.6dvh,26px)}
@media(min-width:1600px){.rejilla{grid-template-columns:repeat(auto-fill,minmax(320px,1fr))}.tile{padding:22px}.nombre{font-size:21px}#apps{grid-template-columns:repeat(auto-fill,minmax(120px,1fr))}.controles{max-width:720px}}
@media(max-width:760px),(orientation:portrait){
.musica{flex-direction:column;overflow-y:auto}
.portada{flex:none;width:100%;height:min(46dvh,100vw);max-width:none;aspect-ratio:auto;-webkit-mask-image:linear-gradient(180deg,#000 70%,#0000 100%);mask-image:linear-gradient(180deg,#000 70%,#0000 100%)}
.controles{flex:none;overflow:visible;margin:-4dvh auto 0;padding:0 20px calc(24px + env(safe-area-inset-bottom));max-width:560px;width:100%}}
@media(orientation:landscape) and (max-height:520px){
.portada{max-width:44%}.controles{padding:8px 16px;overflow:auto}.controles .cancion small{display:none}
.prog{margin:8px 0 4px}.redondos{margin:8px 0;gap:10px}.controles .fila{margin-bottom:6px}
.controles .fila button,.chips button{padding:6px 12px;font-size:13px}
.barra{padding-top:max(6px,env(safe-area-inset-top));padding-bottom:6px}#menu,#tema{width:36px;height:36px}
.vistas{padding-top:12px}.anillo{margin:0 auto 12px}}
@media(pointer:coarse){button{min-height:44px}#menu,#tema{min-width:44px;min-height:44px}.sl{height:32px}}
</style>
<div class="fondo" aria-hidden="true"></div>
<div id="borde" aria-hidden="true"></div>
<aside class="lado" id="lado"><div class="marca"><span id="nomcasa">Mi casa</span><small>Panel de control</small></div>
<nav>
<button data-v="luces"><b style="background:#ff9f0a"><span class="ic" data-ic="bulb"></span></b>Luces</button>
<button data-v="musica"><b style="background:#fa2d48"><span class="ic" data-ic="music"></span></b>Música y video</button>
<button data-v="remoto"><b style="background:#5e5ce6"><span class="ic" data-ic="tv"></span></b>Control remoto</button>
<button data-v="apps"><b style="background:#30b0c7"><span class="ic" data-ic="grid"></span></b>Aplicaciones</button>
<button data-v="red"><b style="background:#34c759"><span class="ic" data-ic="wifi"></span></b>Dispositivos</button>
<button data-v="ajustes"><b style="background:#8e8e93"><span class="ic" data-ic="sliders"></span></b>Ajustes</button>
</nav></aside>
<main class="pantalla" id="principal">
<div class="barra"><button id="menu" aria-label="Menú" aria-expanded="false"><span class="ic" data-ic="sidebar"></span></button><h1 id="tvista">Luces</h1><button id="tema" aria-label="Cambiar entre modo claro y oscuro"><span class="ic" data-ic="moon"></span></button></div>
<div class="vistas">
<section class="vista" id="v-luces"><div class="rejilla" id="lista"></div></section>
<section class="vista" id="v-musica" hidden><div class="musica">
<div class="portada"><img id="arte" alt="Carátula" hidden></div>
<div class="controles">
<div class="cancion"><b id="titulo">—</b><span id="artista"></span><small id="album"></small></div>
<div class="prog" id="prog" hidden role="progressbar" aria-label="Progreso" aria-valuemin="0" aria-valuemax="100"><span id="t_act">0:00</span><div class="pista"><i id="barrap"></i></div><span id="t_tot">0:00</span></div>
<div class="redondos">
<button data-k="MEDIA_PREVIOUS" aria-label="Anterior"><span class="ic" data-ic="prev"></span></button><button data-k="MEDIA_REWIND" aria-label="Retroceder"><span class="ic" data-ic="rew"></span></button>
<button class="grande" data-k="MEDIA_PLAY_PAUSE" aria-label="Play o pausa"><span class="ic" data-ic="playpause"></span></button>
<button data-k="MEDIA_FAST_FORWARD" aria-label="Adelantar"><span class="ic" data-ic="ff"></span></button><button data-k="MEDIA_NEXT" aria-label="Siguiente"><span class="ic" data-ic="next"></span></button></div>
<div class="fila"><button data-k="MEDIA_STOP"><span class="ic" data-ic="stop"></span>Detener</button><button data-k="VOLUME_DOWN" aria-label="Bajar volumen"><span class="ic" data-ic="voldown"></span></button><button data-k="VOLUME_MUTE" aria-label="Silenciar"><span class="ic" data-ic="mute"></span></button><button data-k="VOLUME_UP" aria-label="Subir volumen"><span class="ic" data-ic="volup"></span></button></div>
<div class="chips">
<button style="--c:#ff0033" data-app="com.google.android.youtube.tv">YouTube</button>
<button style="--c:#ff6a00" data-app="com.google.android.youtube.tvmusic">YT Music</button>
<button style="--c:#1db954" data-app="com.spotify.tv.android">Spotify</button>
<button style="--c:#e50914" data-app="com.netflix.ninja">Netflix</button>
<button style="--c:#fa2d48" data-app="com.apple.android.music">Apple Music</button></div></div></div></section>
<section class="vista" id="v-remoto" hidden><div class="centro">
<div class="fila"><button data-k="POWER" aria-label="Encender o apagar"><span class="ic" data-ic="power"></span></button><button data-k="HOME"><span class="ic" data-ic="home"></span>Inicio</button><button data-k="BACK"><span class="ic" data-ic="back"></span>Atrás</button></div>
<div class="anillo"><button data-k="DPAD_UP" aria-label="up" style="grid-area:1/2"><span class="ic" data-ic="up"></span></button><button data-k="DPAD_LEFT" aria-label="left" style="grid-area:2/1"><span class="ic" data-ic="left"></span></button>
<button class="ok" data-k="DPAD_CENTER">OK</button><button data-k="DPAD_RIGHT" aria-label="right" style="grid-area:2/3"><span class="ic" data-ic="right"></span></button><button data-k="DPAD_DOWN" aria-label="down" style="grid-area:3/2"><span class="ic" data-ic="down"></span></button></div>
<div class="fila"><button data-k="VOLUME_DOWN" aria-label="Bajar volumen"><span class="ic" data-ic="voldown"></span></button><button data-k="VOLUME_MUTE" aria-label="Silenciar"><span class="ic" data-ic="mute"></span></button><button data-k="VOLUME_UP" aria-label="Subir volumen"><span class="ic" data-ic="volup"></span></button></div>
<div class="fila"><button data-k="MEDIA_PLAY_PAUSE" aria-label="Play o pausa"><span class="ic" data-ic="playpause"></span></button></div></div></section>
<section class="vista" id="v-apps" hidden><div class="fila" style="justify-content:flex-start"><button id="verapps">Actualizar lista</button></div>
<p id="appsestado"></p><div id="apps"></div></section>
<section class="vista" id="v-red" hidden>
<div class="fila" style="justify-content:flex-start"><button id="escanear"><span class="ic" data-ic="wifi"></span>Escanear red</button></div>
<p id="redestado"></p>
<h4>Encontrados</h4><div class="grupo" id="encontrados"></div>
<h4>Guardados</h4><div class="grupo" id="guardados"></div>
<h4>Historial</h4><div class="grupo" id="historial"></div></section>
<section class="vista" id="v-ajustes" hidden>
<h4>Casa</h4><div class="grupo"><div class="campo"><input id="casain" maxlength="30" placeholder="Nombre de la casa" aria-label="Nombre de la casa"></div></div>
<h4>Idioma</h4><div class="grupo"><div class="seg" role="group" aria-label="Idioma"><button data-l="es">Español</button><button data-l="en">English</button></div></div>
<h4>Apariencia</h4><div class="grupo"><div class="seg" role="group" aria-label="Tema"><button data-t="auto">Automático</button><button data-t="claro">Claro</button><button data-t="oscuro">Oscuro</button></div><div class="campo" style="align-items:center"><span>Claro</span><input type="range" id="vidrio" min="0" max="100" aria-label="Transparencia del cristal" style="flex:1;padding:0;background:none;accent-color:var(--ac)"><span>Tintado</span></div></div>
<h4>Luces</h4><div class="grupo"><button id="buscar">Buscar luces</button><button id="todoOn">Encender todo</button><button id="todoOff">Apagar todo</button><button id="restaurar">Restaurar desvinculadas</button></div>
<div class="grupo" id="quitar" style="margin-top:12px"></div>
<h4>Android TV</h4><div class="grupo">
<div class="campo"><input id="tvip" placeholder="IP del TV" aria-label="IP del TV"><button id="tvcon">Conectar</button></div>
<button id="tvdes" class="rojo">Desvincular TV</button></div></section>
</div></main>
<dialog id="dlgcod" aria-labelledby="dlgtit"><h3 id="dlgtit">Vincular TV</h3>
<p>Escribe el código que aparece en la pantalla del TV</p>
<input id="codin" maxlength="8" autocomplete="off" autocapitalize="characters" spellcheck="false" placeholder="Código" aria-label="Código">
<p id="coderr" role="alert"></p>
<div class="acciones"><button id="codno">Cancelar</button><button id="codok" class="primario">Vincular</button></div></dialog>
<div id="aviso"><span id="estado"></span><span id="tvestado"></span></div>
<script>
const $=id=>document.getElementById(id);let luces=[],appsListas=false;
const IDIOMA=localStorage.getItem('idioma')||((navigator.language||'es').toLowerCase().startsWith('en')?'en':'es');
document.documentElement.lang=IDIOMA;
const EN={"Mi casa": "My home", "Panel de control": "Control panel", "Luces": "Lights", "Música y video": "Music & video", "Control remoto": "Remote", "Aplicaciones": "Apps", "Ajustes": "Settings", "Detener": "Stop", "Inicio": "Home", "Atrás": "Back", "Actualizar lista": "Refresh list", "Casa": "Home", "Nombre de la casa": "Home name", "Idioma": "Language", "Apariencia": "Appearance", "Automático": "Automatic", "Claro": "Light", "Oscuro": "Dark", "Tintado": "Tinted", "Buscar luces": "Find lights", "Encender todo": "Turn all on", "Apagar todo": "Turn all off", "Restaurar desvinculadas": "Restore unlinked", "Conectar": "Connect", "Vincular": "Pair", "Desvincular TV": "Unpair TV", "Menú": "Menu", "Cambiar entre modo claro y oscuro": "Switch between light and dark mode", "Anterior": "Previous", "Retroceder": "Rewind", "Play o pausa": "Play or pause", "Adelantar": "Fast forward", "Siguiente": "Next", "Bajar volumen": "Volume down", "Silenciar": "Mute", "Subir volumen": "Volume up", "Encender o apagar": "Power", "Tema": "Theme", "Transparencia del cristal": "Glass transparency", "IP del TV": "TV IP", "Código del TV": "TV code", "Nombre": "Name", "Brillo": "Brightness", "Calidez": "Warmth", "Sin respuesta de ": "No response from ", "El panel no está corriendo": "The panel is not running", "Encendida · ": "On · ", "Apagada": "Off", "Desvincular ": "Unlink ", "Buscando…": "Searching…", "No se encontraron bombillos": "No bulbs found", "No se pudo buscar. Revisa la red.": "Couldn't search. Check your network.", "Sin respuesta del panel": "No response from the panel", "Consultando…": "Loading…", "Pulsa otra vez para confirmar": "Press again to confirm", "Falta instalar: pip install androidtvremote2": "Missing package: pip install androidtvremote2", "TV desvinculado": "TV unpaired", "Escribe el código que aparece en el TV y pulsa Vincular": "Enter the code shown on the TV and press Pair", "Orden enviada. Si no abre, revisa que la app esté instalada.": "Command sent. If it does not open, make sure the app is installed.", "TV conectado": "TV connected", "Instala adb (Platform Tools)": "Install adb (Platform Tools)", "Conecta primero el TV": "Connect the TV first", "No se pudo consultar el TV": "Couldn't query the TV", "Nada sonando, o falta autorizar la depuración": "Nothing playing, or debugging is not authorized", "Sin datos. Revisa la depuración y autorízala en el TV.": "No data. Check debugging and authorize it on the TV.", "App abierta": "App opened", "Dispositivos": "Devices", "Escanear red": "Scan network", "Encontrados": "Found", "Guardados": "Saved", "Escaneando la red… (puede tardar unos segundos)": "Scanning the network… (this may take a few seconds)", "Dispositivos encontrados: ": "Devices found: ", "No se pudo escanear la red": "Couldn't scan the network", "Ya hay un escaneo en curso": "A scan is already running", "Escanea la red de nuevo": "Scan the network again", "Límite de dispositivos guardados": "Saved devices limit reached", "Luz WiZ": "WiZ light", "Cámara / DVR": "Camera / DVR", "Impresora": "Printer", "Computador / NAS": "Computer / NAS", "Este computador": "This computer", "Celular o tablet (MAC privada)": "Phone or tablet (private MAC)", "Dispositivo con página web": "Device with a web page", "Desconocido": "Unknown", "Agregar a Luces": "Add to Lights", "Usar como TV": "Use as TV", "Guardar": "Save", "Agregado": "Added", "Abrir": "Open", "Quitar": "Remove", "Nombre del dispositivo": "Device name", "Historial": "History", "Última conexión: ": "Last connected: ", "Eliminar": "Delete", "¿Seguro?": "Sure?", "Vincular TV": "Pair TV", "Escribe el código que aparece en la pantalla del TV": "Enter the code shown on the TV screen", "Cancelar": "Cancel", "Código": "Code", "Código incorrecto. Revisa el código en el TV e inténtalo de nuevo": "Wrong code. Check the code on the TV and try again", "Progreso": "Progress"};
const tr=s=>{if(IDIOMA!=='en'||!s)return s;if(EN[s])return EN[s];
  const m=/^No se pudo \((\w+)\)\. Revisa la IP y conecta de nuevo\.$/.exec(s);return m?`Failed (${m[1]}). Check the IP and connect again.`:s};
function traducirDOM(r){if(IDIOMA!=='en')return;
  const w=document.createTreeWalker(r,NodeFilter.SHOW_TEXT),ns=[];while(w.nextNode())ns.push(w.currentNode);
  ns.forEach(n=>{if(/^(SCRIPT|STYLE)$/.test(n.parentNode.nodeName))return;const v=n.nodeValue.trim();if(v&&EN[v])n.nodeValue=n.nodeValue.replace(v,EN[v])});
  r.querySelectorAll('[aria-label],[placeholder],[title]').forEach(e=>['aria-label','placeholder','title'].forEach(at=>{
    const v=e.getAttribute(at);if(v&&EN[v])e.setAttribute(at,EN[v])}))}
const casa=()=>localStorage.getItem('casa')||tr('Mi casa');
function nombreCasa(){$('nomcasa').textContent=casa();document.title=casa();$('casain').value=casa()}
$('casain').oninput=e=>{const v=e.target.value.trim().slice(0,30);
  v?localStorage.setItem('casa',v):localStorage.removeItem('casa');$('nomcasa').textContent=casa();document.title=casa()};
document.querySelectorAll('[data-l]').forEach(b=>{b.classList.toggle('act',b.dataset.l===IDIOMA);
  b.onclick=()=>{localStorage.setItem('idioma',b.dataset.l);location.reload()}});

const ICONOS={
bulb:'M9 18h6M10 21h4M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.2 1 2.1h5c0-.9.4-1.6 1-2.1A6 6 0 0 0 12 3z',
music:'M9 18V6l10-2v12M9 18a3 3 0 1 1-6 0 3 3 0 0 1 6 0zM19 16a3 3 0 1 1-6 0 3 3 0 0 1 6 0z',
tv:'M3 6a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM8 21h8M12 17v4',
grid:'M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z',
sliders:'M4 7h9M17 7h3M4 17h3M11 17h9M15 5v4M9 15v4',
sidebar:'M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zM9 4v16',
prev:'FM6 6v12M18 6 9 12l9 6z',next:'FM18 6v12M6 6l9 6-9 6z',
rew:'FM11 6v12l-8-6zM21 6v12l-8-6z',ff:'FM13 6v12l8-6zM3 6v12l8-6z',
playpause:'FM4 5v14l9-7zM16 5v14M20 5v14',stop:'FM7 7h10v10H7z',
power:'M12 3v9M6.3 7.3a8 8 0 1 0 11.4 0',home:'M4 11l8-7 8 7v9h-5v-6H9v6H4z',
back:'M9 14 4 9l5-5M4 9h10a6 6 0 0 1 0 12h-3',
up:'M6 15l6-6 6 6',down:'M6 9l6 6 6-6',left:'M15 6l-6 6 6 6',right:'M9 6l6 6-6 6',
voldown:'M4 10v4h4l5 4V6l-5 4zM16 10.5a3 3 0 0 1 0 3',
volup:'M4 10v4h4l5 4V6l-5 4zM16 9a4.5 4.5 0 0 1 0 6M18.5 6.5a8 8 0 0 1 0 11',
mute:'M4 10v4h4l5 4V6l-5 4zM17 9l5 6M22 9l-5 6',
moon:'M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z',
sun:'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.5 1.5M17.5 17.5 19 19M5 19l1.5-1.5M17.5 6.5 19 5',
flame:'M12 3c1 4 5 5.5 5 10a5 5 0 0 1-10 0c0-2 1-3 2-4 0 2 1 3 2 3 0-3-1-5 1-9z',
wifi:'M5 12.5a10 10 0 0 1 14 0M8.5 16a5 5 0 0 1 7 0M12 19.5h.01',
phone:'M8 3h8a1 1 0 0 1 1 1v16a1 1 0 0 1-1 1H8a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1zM11 18h2',
laptop:'M5 6h14v10H5zM2 19h20',
camera:'M3 8h4l2-3h6l2 3h4v11H3zM12 17a4 4 0 1 0 0-8 4 4 0 0 0 0 8z',
printer:'M7 9V4h10v5M7 17H4v-7h16v7h-3M7 14h10v6H7z',
globe:'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM3 12h18M12 3c2.5 2.5 3.5 5.5 3.5 9S14.5 18.5 12 21c-2.5-2.5-3.5-5.5-3.5-9S9.5 5.5 12 3z',
dot:'M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6z',
palette:'M12 3a9 9 0 1 0 0 18c1.5 0 2-1 1.5-2-.6-1.2.2-2.5 1.5-2.5H17a4 4 0 0 0 4-4c0-5-4-9.5-9-9.5zM7.5 11h.01M10 7h.01M15 7h.01'};
function icons(r=document){r.querySelectorAll('[data-ic]').forEach(e=>{const d=ICONOS[e.dataset.ic],f=d[0]==='F';
  e.innerHTML=`<svg viewBox="0 0 24 24" width="1em" height="1em" fill="${f?'currentColor':'none'}" stroke="currentColor" stroke-width="${f?2:1.8}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${f?d.slice(1):d}"/></svg>`})}
const tono=(r,g,b)=>{const m=Math.max(r,g,b),n=Math.min(r,g,b),d=m-n;if(!d)return 0;
  const h=m===r?((g-b)/d)%6:m===g?(b-r)/d+2:(r-g)/d+4;return Math.round((h*60+360)%360)};
const rgbDeTono=h=>{const f=n=>{const k=(n+h/30)%12;return Math.round(255*(.5-.5*Math.max(Math.min(k-3,9-k,1),-1)))};return[f(0),f(8),f(4)]};
const post=(ruta,d)=>fetch(ruta,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d)});
async function mandar(ip,params){
  try{const ok=(await (await post('/luz',{ip,params})).json()).ok;$('estado').textContent=ok?'':tr('Sin respuesta de ')+ip;return ok}
  catch(e){$('estado').textContent=tr('El panel no está corriendo');return false}
}
function pintar(){
  $('lista').innerHTML='';$('quitar').innerHTML='';
  if(!luces.length)$('lista').innerHTML='<p>No hay luces guardadas. Ve a Ajustes y pulsa Buscar luces.</p>';
  for(const l of luces){
    const a=document.createElement('div');a.className='tile';
    a.innerHTML=`<div class="cab"><span class="foco ic" data-ic="bulb"></span><div class="tt"><input class="nombre" aria-label="Nombre"><small class="sub"></small></div>
    <label class="sw"><input type="checkbox" role="switch" class="onoff" aria-label="Encender"><i></i></label></div>
    <div class="ctl"><span class="ic" data-ic="sun"></span><input type="range" class="sl" min="10" max="100" aria-label="Brillo"><output></output></div>
    <div class="ctl"><span class="ic" data-ic="flame"></span><input type="range" class="sl arco" min="2700" max="6500" step="100" aria-label="Calidez"><output></output></div>
    <div class="ctl"><span class="ic" data-ic="palette"></span><input type="range" class="sl matiz" min="0" max="360" aria-label="Color"></div>`;
    icons(a);traducirDOM(a);
    const q=s=>a.querySelector(s),nom=q('.nombre'),sw=q('.onoff');
    const nombre=()=>l.nombre||localStorage.getItem(l.mac)||l.ip;
    const [bri,tem,mat]=a.querySelectorAll('.sl');
    const fijar=(el,v)=>{el.value=v;el.style.setProperty('--p',(el.value-el.min)*100/(el.max-el.min));
      if(el.nextElementSibling)el.nextElementSibling.textContent=el.value+(el===bri?'%':'K')};
    const marca=()=>{sw.checked=!!l.state;a.classList.toggle('on',!!l.state);
      q('.sub').textContent=l.state?tr('Encendida · ')+(l.dimming||100)+'%':tr('Apagada');
      fijar(bri,l.dimming||100);fijar(tem,l.temp||4000);if(l.r!==undefined)mat.value=tono(l.r,l.g,l.b)};
    const cambiar=async p=>{if(await mandar(l.ip,p))Object.assign(l,p);marca()};
    const color=h=>{const n=parseInt(h.slice(1),16);cambiar({state:true,r:n>>16,g:n>>8&255,b:n&255})};
    nom.value=nombre();marca();
    const x=document.createElement('button');x.textContent=tr('Desvincular ')+nombre();
    x.onclick=async()=>{await post('/desvincular',{mac:l.mac});luces=luces.filter(y=>y!==l);pintar()};
    $('quitar').append(x);
    nom.onchange=()=>{l.nombre=nom.value;x.textContent=tr('Desvincular ')+nombre();post('/nombre',{mac:l.mac,nombre:nom.value})};
    sw.onchange=()=>cambiar({state:sw.checked});
    [[bri,'dimming'],[tem,'temp']].forEach(([el,p])=>{el.oninput=()=>fijar(el,el.value);
      el.onchange=()=>cambiar({state:true,[p]:+el.value})});
    mat.onchange=()=>{const[r,g,b]=rgbDeTono(+mat.value);cambiar({state:true,r,g,b})};
    $('lista').append(a);
  }
}
async function buscar(ruta='/buscar'){
  $('estado').textContent=tr('Buscando…');
  try{luces=await (await fetch(ruta)).json();pintar();
    $('estado').textContent=luces.length?'':tr('No se encontraron bombillos')}
  catch(e){$('estado').textContent=tr('No se pudo buscar. Revisa la red.')}
}
async function todo(state){for(const l of luces){if(await mandar(l.ip,{state}))l.state=state}pintar()}
function pedirCodigo(msg){
  const d=$('dlgcod');if(!d.open)d.showModal();
  $('coderr').textContent=msg.startsWith('Código incorrecto')?tr(msg):'';$('codin').value='';$('codin').focus()}
async function tele(accion,valor){
  try{const r=await (await post('/tv',{accion,valor})).json();
    if(r.pedir){pedirCodigo(r.msg);return}
    if($('dlgcod').open)$('dlgcod').close();
    $('tvestado').textContent=tr(r.msg);if(accion==='codigo'||accion==='conectar')verHistorial()}
  catch(e){$('tvestado').textContent=tr('Sin respuesta del panel')}
}
async function enviarCodigo(){const v=$('codin').value.replace(/\s/g,'').toUpperCase();if(!v)return;
  $('codok').disabled=true;await tele('codigo',v);$('codok').disabled=false}
function cancelarCodigo(){if($('dlgcod').open)$('dlgcod').close();tele('cancelar','')}
let prog={pos:0,dur:0,t0:0,suena:false};
const fmt=ms=>{const t=Math.max(0,Math.floor(ms/1000));return Math.floor(t/60)+':'+String(t%60).padStart(2,'0')};
function pintarProg(){const p=$('prog');if(!prog.dur){p.hidden=true;return}p.hidden=false;
  const pos=Math.min(prog.dur,prog.pos+(prog.suena?performance.now()-prog.t0:0)),pc=pos*100/prog.dur;
  $('barrap').style.width=pc+'%';$('t_act').textContent=fmt(pos);$('t_tot').textContent=fmt(prog.dur);p.setAttribute('aria-valuenow',Math.round(pc))}
function colores(src){
  const st=document.documentElement.style;
  if(!src){['--c1','--c2','--c3'].forEach(v=>st.removeProperty(v));return}
  const im=new Image();im.onload=()=>{try{
    const n=40,c=document.createElement('canvas');c.width=c.height=n;const x=c.getContext('2d',{willReadFrequently:true});
    x.drawImage(im,0,0,n,n);const px=x.getImageData(0,0,n,n).data,bins=Array.from({length:12},()=>({w:0,r:0,g:0,b:0}));
    let tr_=0,tg=0,tb=0;
    for(let i=0;i<px.length;i+=4){tr_+=px[i];tg+=px[i+1];tb+=px[i+2];
      const R=px[i]/255,G=px[i+1]/255,B=px[i+2]/255,mx=Math.max(R,G,B),mn=Math.min(R,G,B),l=(mx+mn)/2,d=mx-mn;
      if(d<.12||l<.12||l>.92)continue;const w=d,h=((mx===R?((G-B)/d)%6:mx===G?(B-R)/d+2:(R-G)/d+4)*60+360)%360,k=bins[Math.floor(h/30)%12];
      k.w+=w;k.r+=px[i]*w;k.g+=px[i+1]*w;k.b+=px[i+2]*w}
    const orden=bins.map((k,i)=>[k,i]).filter(([k])=>k.w>0).sort((p,q)=>q[0].w-p[0].w),el=[];
    for(const[k,i]of orden){if(el.every(([,e])=>{const dd=Math.abs(e-i);return Math.min(dd,12-dd)>=2}))el.push([k,i]);if(el.length===3)break}
    const m=n*n,base=[tr_/m,tg/m,tb/m].map(Math.round),col=[0,1,2].map(i=>{
      const e=el.length?el[i%el.length][0]:null;return e?[e.r/e.w,e.g/e.w,e.b/e.w].map(Math.round):base});
    col.forEach((v,i)=>st.setProperty('--c'+(i+1),`rgb(${v[0]} ${v[1]} ${v[2]})`))
  }catch(e){}};im.src=src}
async function consultarAhora(){
  try{const d=await (await fetch('/sonando')).json();
    $('titulo').textContent=d.titulo||'—';$('artista').textContent=d.artista||tr(d.aviso)||'';
    $('album').textContent=d.album||'';$('arte').hidden=!d.arte;
    const src=!d.arte?'':d.arte.startsWith('data:')?d.arte:'/arte?u='+encodeURIComponent(d.arte);
    if($('arte').getAttribute('src')!==src&&(src||$('arte').getAttribute('src'))){$('arte').src=src||'';if(!src)$('arte').removeAttribute('src');colores(src)}
    prog={pos:d.posicion||0,dur:d.duracion||0,t0:performance.now(),suena:!!d.suena};pintarProg();
  }catch(e){$('artista').textContent=tr('Sin respuesta del panel')}
}
async function verApps(){
  $('appsestado').textContent=tr('Consultando…');appsListas=true;
  try{const d=await (await fetch('/apps')).json();$('appsestado').textContent=tr(d.aviso)||'';$('apps').innerHTML='';
    for(const a of d.apps||[]){const b=document.createElement('button'),i=document.createElement('i'),t=document.createElement('span');
      let h=0;for(const c of a.id)h=(h*31+c.charCodeAt(0))%360;
      i.style.background=`linear-gradient(145deg,hsl(${h} 75% 58%),hsl(${(h+40)%360} 70% 42%))`;
      i.textContent=a.nombre[0].toUpperCase();t.textContent=a.nombre;b.title=a.id;b.append(i,t);
      b.onclick=()=>tele('app',a.id);$('apps').append(b)}
  }catch(e){$('appsestado').textContent=tr('Sin respuesta del panel')}
}
const TIPOS={wiz:'Luz WiZ',tv:'Android TV',cast:'Chromecast / Google Cast',roku:'Roku',apple:'iPhone / iPad',camara:'Cámara / DVR',impresora:'Impresora',router:'Router',pc:'Computador / NAS',este:'Este computador',movil:'Celular o tablet (MAC privada)',web:'Dispositivo con página web',otro:'Desconocido'};
const ICONO_TIPO={wiz:'bulb',tv:'tv',cast:'tv',roku:'tv',apple:'phone',movil:'phone',camara:'camera',impresora:'printer',router:'wifi',pc:'laptop',este:'laptop',web:'globe',otro:'dot'};
function filaDisp(d,guardados){
  const f=document.createElement('div');f.className='disp';
  const i=document.createElement('span');i.className='ic ico';i.dataset.ic=ICONO_TIPO[d.tipo]||'dot';
  const t=document.createElement('div');t.className='dt';
  const acc=document.createElement('div');acc.className='acciones';
  const sub=document.createElement('small');
  sub.textContent=[tr(TIPOS[d.tipo]||'Desconocido'),d.ip,d.mac,d.fabricante].filter(Boolean).join(' · ');
  if(guardados){
    const n=document.createElement('input');n.value=d.nombre||d.fabricante||d.ip;n.maxLength=60;n.setAttribute('aria-label',tr('Nombre del dispositivo'));
    n.onchange=()=>post('/nombredisp',{clave:d.clave,nombre:n.value});t.append(n,sub);
    const web=(d.puertos||[]).includes(443)?'https':(d.puertos||[]).includes(80)?'http':'';
    if(web){const o=document.createElement('button');o.textContent=tr('Abrir');
      o.onclick=()=>window.open(web+'://'+d.ip,'_blank','noopener');acc.append(o)}
    const q=document.createElement('button');q.textContent=tr('Quitar');q.className='rojo';
    q.onclick=async()=>{await post('/quitardisp',{clave:d.clave});verGuardados()};acc.append(q);
  }else{
    const n=document.createElement('b');n.textContent=d.nombre||d.fabricante||d.ip;t.append(n,sub);
    const b=document.createElement('button');
    b.textContent=d.guardado?tr('Agregado'):tr(d.tipo==='wiz'?'Agregar a Luces':d.tipo==='tv'?'Usar como TV':'Guardar');
    b.disabled=d.guardado||d.tipo==='este';if(d.tipo==='este')b.hidden=true;
    b.onclick=async()=>{b.disabled=true;
      if(d.tipo==='tv'){await tele('conectar',d.ip);b.textContent=tr('Agregado');return}
      const r=await (await post('/agregardisp',{clave:d.clave})).json();
      if(r.ok){b.textContent=tr('Agregado');if(d.tipo==='wiz')buscar('/luces');else verGuardados()}
      else{b.disabled=false;$('redestado').textContent=tr(r.msg)}};
    acc.append(b);
  }
  f.append(i,t,acc);return f;
}
async function verGuardados(){
  try{const l=await (await fetch('/dispositivos')).json();$('guardados').replaceChildren(...l.map(d=>filaDisp(d,true)));
    icons($('guardados'))}catch(e){}
}
async function verHistorial(){
  try{const l=await (await fetch('/historial')).json();
    const filas=l.map(e=>{
      const f=document.createElement('div');f.className='disp';
      const i=document.createElement('span');i.className='ic ico';i.dataset.ic=ICONO_TIPO[e.tipo]||'dot';
      const t=document.createElement('div');t.className='dt';
      const n=document.createElement('b');n.textContent=e.nombre||e.ip;
      const fecha=new Date(e.ultima*1000).toLocaleString(IDIOMA==='en'?'en-US':'es-CO',{dateStyle:'medium',timeStyle:'short'});
      const sm=document.createElement('small');sm.textContent=[tr(TIPOS[e.tipo]||'Desconocido'),e.ip,tr('Última conexión: ')+fecha].filter(Boolean).join(' · ');
      t.append(n,sm);
      const b=document.createElement('button');b.className='rojo';b.textContent=tr('Eliminar');
      b.onclick=async()=>{
        if(!b.dataset.ok){b.dataset.ok=1;b.textContent=tr('¿Seguro?');
          setTimeout(()=>{delete b.dataset.ok;b.textContent=tr('Eliminar')},4000);return}
        b.disabled=true;await post('/borrarhist',{clave:e.clave});
        verHistorial();verGuardados();buscar('/luces');fetch('/tvip').then(r=>r.json()).then(ip=>$('tvip').value=ip)};
      f.append(i,t,b);return f});
    $('historial').replaceChildren(...filas);icons($('historial'))}catch(x){}
}

async function escanear(){
  $('escanear').disabled=true;$('redestado').textContent=tr('Escaneando la red… (puede tardar unos segundos)');
  try{const d=await (await fetch('/red')).json();
    if(d.error){$('redestado').textContent=tr(d.error)}
    else{$('redestado').textContent=tr('Dispositivos encontrados: ')+d.dispositivos.length;
      $('encontrados').replaceChildren(...d.dispositivos.map(x=>filaDisp(x,false)));icons($('encontrados'))}
  }catch(e){$('redestado').textContent=tr('No se pudo escanear la red')}
  $('escanear').disabled=false;
}
$('escanear').onclick=escanear;

const titulos={luces:'Luces',musica:'Música y video',remoto:'Control remoto',apps:'Aplicaciones',red:'Dispositivos',ajustes:'Ajustes'};
const angosto=()=>matchMedia('(max-width:900px)').matches;
function ir(v){
  document.querySelectorAll('.vista').forEach(s=>s.hidden=s.id!=='v-'+v);
  document.querySelectorAll('nav [data-v]').forEach(b=>b.classList.toggle('act',b.dataset.v===v));
  $('tvista').textContent=tr(titulos[v]);localStorage.setItem('vista2',v);
  if(v==='musica')consultarAhora();if(v==='red'){verGuardados();verHistorial()}if(v==='apps'&&!appsListas)verApps();
  document.querySelector('.vistas').classList.toggle('pleno',v==='musica');$('v-musica').classList.toggle('pleno',v==='musica');
  menu(false);
}
document.querySelectorAll('nav [data-v]').forEach(b=>b.onclick=()=>ir(b.dataset.v));
function menu(abierto){document.body.classList.toggle('abierto',abierto);$('menu').setAttribute('aria-expanded',abierto)}
let cierre;const abrirMenu=()=>{clearTimeout(cierre);menu(true)};
const cerrarMenu=ms=>{clearTimeout(cierre);cierre=setTimeout(()=>menu(false),ms??350)};
const raton=e=>e.pointerType==='mouse'||e.pointerType==='pen';
const t0=performance.now();  // ignora el evento simulado que algunos navegadores envían al cargar
$('borde').addEventListener('pointerenter',e=>{if(raton(e)&&performance.now()-t0>1500)abrirMenu()});
$('lado').addEventListener('pointerenter',e=>{if(raton(e))clearTimeout(cierre)});
$('lado').addEventListener('pointerleave',e=>{if(raton(e))cerrarMenu()});
$('lado').addEventListener('focusout',e=>{if(!$('lado').contains(e.relatedTarget)&&!$('lado').matches(':hover'))cerrarMenu(150)});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&document.body.classList.contains('abierto'))menu(false)});
$('menu').onclick=()=>menu(!document.body.classList.contains('abierto'));
$('principal').onclick=e=>{if(!e.target.closest('#menu'))menu(false)};
let toque=null;
addEventListener('touchstart',e=>{const t=e.touches[0];toque=(t.clientX<24||document.body.classList.contains('abierto'))?[t.clientX,t.clientY]:null},{passive:true});
addEventListener('touchend',e=>{if(!toque)return;const t=e.changedTouches[0],dx=t.clientX-toque[0],abierto=document.body.classList.contains('abierto');
  if(Math.abs(t.clientY-toque[1])<60){if(dx>60&&!abierto)menu(true);else if(dx<-60&&abierto)menu(false)}toque=null},{passive:true});
const vid=v=>{document.documentElement.style.setProperty('--vid',(.25+v/100*.7).toFixed(2));localStorage.setItem('vidrio',v)};
const oscuro=()=>{const t=document.documentElement.dataset.tema;return t?t==='oscuro':matchMedia('(prefers-color-scheme:dark)').matches};
function tema(t){const r=document.documentElement;t==='auto'?r.removeAttribute('data-tema'):r.dataset.tema=t;
  try{localStorage.setItem('tema',t)}catch(e){}
  document.querySelectorAll('.seg button[data-t]').forEach(b=>b.classList.toggle('act',b.dataset.t===t));
  $('tema').firstElementChild.dataset.ic=oscuro()?'sun':'moon';icons($('tema'))}
document.querySelectorAll('.seg button[data-t]').forEach(b=>b.onclick=()=>tema(b.dataset.t));
$('tema').onclick=()=>tema(oscuro()?'claro':'oscuro');
matchMedia('(prefers-color-scheme:dark)').addEventListener('change',()=>tema(localStorage.getItem('tema')||'auto'));
$('vidrio').value=localStorage.getItem('vidrio')||40;vid($('vidrio').value);$('vidrio').oninput=e=>vid(e.target.value);
$('buscar').onclick=()=>buscar();$('todoOn').onclick=()=>todo(true);$('todoOff').onclick=()=>todo(false);
$('restaurar').onclick=async()=>{await post('/restaurar',{});buscar()};
$('tvcon').onclick=()=>tele('conectar',$('tvip').value);
$('codok').onclick=enviarCodigo;$('codno').onclick=cancelarCodigo;
$('dlgcod').addEventListener('cancel',e=>{e.preventDefault();cancelarCodigo()});
$('codin').onkeydown=e=>{if(e.key==='Enter')enviarCodigo()};
$('tvdes').onclick=async()=>{if($('tvdes').dataset.ok){delete $('tvdes').dataset.ok;
  $('tvdes').textContent=tr('Desvincular TV');await tele('desvincular','');$('tvip').value=''}
  else{$('tvdes').dataset.ok=1;$('tvdes').textContent=tr('Pulsa otra vez para confirmar')}};
$('verapps').onclick=verApps;
document.querySelectorAll('[data-app]').forEach(b=>b.onclick=()=>tele('app',b.dataset.app));
document.querySelectorAll('[data-k]').forEach(b=>b.onclick=()=>tele('tecla',b.dataset.k));
fetch('/tvip').then(r=>r.json()).then(ip=>$('tvip').value=ip);
setInterval(()=>{if(!document.hidden&&!$('v-musica').hidden)consultarAhora()},5000);
setInterval(()=>{if(!document.hidden&&!$('v-musica').hidden)pintarProg()},500);
icons();
tema(localStorage.getItem('tema')||'auto');
traducirDOM(document.body);nombreCasa();
ir(titulos[localStorage.getItem('vista2')]?localStorage.getItem('vista2'):'luces');
buscar('/luces').then(()=>{if(!luces.length)buscar()});
</script></html>"""


# --- Qué está sonando (requiere adb y depuración activada en el TV) ---
def adb(*args):
    return subprocess.run(["adb", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="ignore", timeout=6).stdout


def leer_sesion(texto):
    halladas = []
    for bloque in re.split(r"(?m)^(?=\s*package=)", texto)[1:]:
        m = re.search(r"description=(.*)", bloque)
        if "active=true" not in bloque or not m:
            continue
        partes = m[1].strip().rsplit(", ", 2)
        titulo, artista, album = [("" if p == "null" else p) for p in partes + [""] * (3 - len(partes))]
        if titulo:
            suena = bool(re.search(r"state=(PLAYING|3\b)", bloque))
            pos = re.search(r"(?<!buffered )position=(\d+)", bloque)
            act = re.search(r"updated=(\d+)", bloque)
            vel = re.search(r"speed=([\d.]+)", bloque)
            halladas.append({"titulo": titulo, "artista": artista, "album": album, "suena": suena,
                             "posicion": int(pos[1]) if pos else None,
                             "actualizado": int(act[1]) if act else 0,
                             "velocidad": float(vel[1]) if vel else 1.0})
    return max(halladas, key=lambda x: x["suena"], default=None)


@lru_cache(maxsize=100)
def caratula(titulo, artista):
    consulta = urlencode({"term": f"{titulo} {artista}", "entity": "song", "limit": 5, "country": "CO"})
    with urlopen("https://itunes.apple.com/search?" + consulta, timeout=5) as r:
        for x in json.load(r)["results"]:
            nombre = x["artistName"].casefold()
            if artista and (artista.casefold() in nombre or nombre in artista.casefold()):
                return x["artworkUrl100"].replace("100x100", "600x600"), int(x.get("trackTimeMillis") or 0)
    return "", 0


@lru_cache(maxsize=24)
def bajar_arte(url):
    p = urlparse(url)
    if p.scheme != "https" or not (p.hostname or "").endswith(".mzstatic.com"):
        return None
    with urlopen(url, timeout=5) as resp:
        tipo = resp.headers.get_content_type()
        return (resp.read(3_000_000), tipo) if tipo.startswith("image/") else None


def sonando():
    if not shutil.which("adb"):
        return {"aviso": "Instala adb (Platform Tools)"}
    try:
        ip = (CARPETA / "ip.txt").read_text().strip()
        equipos = re.findall(rf"(?m)^({re.escape(ip)}:\d+)\s+device$", adb("devices"))
        if not equipos:
            adb("connect", f"{ip}:5555")
            equipos = [f"{ip}:5555"]
        info = leer_sesion(adb("-s", equipos[0], "shell", "dumpsys", "media_session"))
    except FileNotFoundError:
        return {"aviso": "Conecta primero el TV"}
    except (OSError, subprocess.TimeoutExpired):
        return {"aviso": "No se pudo consultar el TV"}
    if not info:
        return {"aviso": "Nada sonando, o falta autorizar la depuración"}
    try:
        info["arte"], info["duracion"] = caratula(info["titulo"], info["artista"])
    except (OSError, ValueError, KeyError):
        info["arte"], info["duracion"] = "", 0
    if info.get("posicion") is not None and info["suena"] and info["actualizado"]:
        try:  # avanza la posición desde que el TV la reportó
            arranque = float(adb("-s", equipos[0], "shell", "cat", "/proc/uptime").split()[0]) * 1000
            info["posicion"] += int(min(max(0, arranque - info["actualizado"]), 6 * 3600_000) * info["velocidad"])
        except (ValueError, IndexError, OSError, subprocess.TimeoutExpired):
            pass
    info.pop("actualizado", None)
    info.pop("velocidad", None)
    return info


# --- Escaneo de toda la red ---
PUERTOS = [22, 80, 443, 445, 554, 631, 5555, 6466, 6467, 7000, 8008, 8009, 8060, 9100, 62078]
cerrojo_escaneo = threading.Lock()
ultimo = {}


def limpiar(texto, largo=60):
    return re.sub(r"[\x00-\x1f\x7f<>]", "", str(texto or "")).strip()[:largo]


def ping(ip):
    win = platform.system() == "Windows"
    cmd = ["ping", "-n", "1", "-w", "700", ip] if win else ["ping", "-c", "1", "-W", "1", ip]
    try:
        subprocess.run(cmd, capture_output=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        pass


def tabla_arp(prefijo):
    equipos = {}
    for cmd in (["arp", "-a"], ["ip", "neigh"]):
        try:
            texto = subprocess.run(cmd, capture_output=True, text=True, errors="ignore").stdout
        except OSError:
            continue
        for linea in texto.splitlines():
            ip = re.search(r"\d+\.\d+\.\d+\.\d+", linea)
            mac = re.search(r"(?:[0-9a-fA-F]{1,2}[:-]){5}[0-9a-fA-F]{1,2}", linea)
            if ip and mac and ip[0].startswith(prefijo) and not ip[0].endswith(".255"):
                partes = re.split("[:-]", mac[0])
                equipos[ip[0]] = ":".join(p.zfill(2) for p in partes).lower()
        if equipos:
            break
    return equipos


def ssdp(local):
    """Descubre equipos UPnP y lee su nombre y fabricante."""
    msg = ('M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\n'
           "MX: 2\r\nST: ssdp:all\r\n\r\n").encode()
    urls = {}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            sk.bind((local, 0))
            sk.settimeout(0.5)
            sk.sendto(msg, ("239.255.255.250", 1900))
            fin = time.time() + 3
            while time.time() < fin:
                try:
                    datos, (ip, _p) = sk.recvfrom(4096)
                except OSError:
                    continue
                m = re.search(r"(?im)^location:\s*(http://\S+)", datos.decode("utf-8", "ignore"))
                if m and m[1].startswith(f"http://{ip}:") or m and m[1].startswith(f"http://{ip}/"):
                    urls.setdefault(ip, m[1])
    except OSError:
        return {}

    def leer_xml(item):
        ip, url = item
        try:
            with urlopen(url, timeout=2) as resp:
                crudo = resp.read(100000)
            if b"<!DOCTYPE" in crudo or b"<!ENTITY" in crudo:
                return ip, {}
            info = {}
            for e in ET.fromstring(crudo).iter():
                nombre = e.tag.split("}")[-1]
                if nombre in ("friendlyName", "manufacturer", "modelName") and e.text:
                    info.setdefault(nombre, limpiar(e.text))
            return ip, info
        except (OSError, ValueError, ET.ParseError):
            return ip, {}

    with ThreadPoolExecutor(8) as ex:
        return dict(ex.map(leer_xml, urls.items()))


def puertos_abiertos(ip):
    def prueba(p):
        try:
            socket.create_connection((ip, p), 0.5).close()
            return p
        except OSError:
            return None
    with ThreadPoolExecutor(len(PUERTOS)) as ex:
        return [p for p in ex.map(prueba, PUERTOS) if p]


def nombre_host(ip):
    try:
        return limpiar(socket.gethostbyaddr(ip)[0].split(".")[0])
    except OSError:
        return ""


def tipo_de(ip, local, puertos, es_wiz, privada):
    if ip == local:
        return "este"
    if es_wiz:
        return "wiz"
    if 6466 in puertos or 6467 in puertos:
        return "tv"
    if 8008 in puertos or 8009 in puertos:
        return "cast"
    if 8060 in puertos:
        return "roku"
    if 62078 in puertos:
        return "apple"
    if 554 in puertos:
        return "camara"
    if 9100 in puertos or 631 in puertos:
        return "impresora"
    if ip.endswith(".1") and (80 in puertos or 443 in puertos):
        return "router"
    if 445 in puertos or 22 in puertos:
        return "pc"
    if privada:
        return "movil"
    if 80 in puertos or 443 in puertos:
        return "web"
    return "otro"


def escanear_red():
    local = ip_local()
    prefijo = local.rsplit(".", 1)[0] + "."
    with ThreadPoolExecutor(64) as ex:
        list(ex.map(ping, [prefijo + str(i) for i in range(1, 255)]))
    arp = tabla_arp(prefijo)
    arp.setdefault(local, "")
    wiz = {l["ip"]: l for l in buscar() if l["ip"].startswith(prefijo)}
    upnp = ssdp(local)
    ips = sorted(set(arp) | set(wiz), key=lambda i: int(i.split(".")[-1]))
    with ThreadPoolExecutor(16) as ex:
        puertos = dict(zip(ips, ex.map(puertos_abiertos, ips)))
        nombres = dict(zip(ips, ex.map(nombre_host, ips)))
    nuevo = {}
    for ip in ips:
        w = wiz.get(ip)
        crudo = (w or {}).get("mac", "")
        mac = arp.get(ip) or ":".join(crudo[i:i + 2] for i in range(0, len(crudo), 2)).lower()
        privada = bool(mac) and bool(int(mac[:2], 16) & 2)
        u = upnp.get(ip, {})
        tipo = tipo_de(ip, local, puertos[ip], bool(w), privada)
        clave = crudo if w else (mac or ip)
        nuevo[clave] = {
            "clave": clave, "ip": ip, "mac": mac, "tipo": tipo, "puertos": puertos[ip],
            "nombre": u.get("friendlyName") or nombres[ip],
            "fabricante": u.get("manufacturer", ""), "modelo": u.get("modelName", ""),
            "privada": privada, "_wiz": w,
        }
    return nuevo


def lista_red():
    if not cerrojo_escaneo.acquire(blocking=False):
        return {"error": "Ya hay un escaneo en curso"}
    try:
        global ultimo
        ultimo = escanear_red()
    except OSError:
        return {"error": "No se pudo escanear la red"}
    finally:
        cerrojo_escaneo.release()
    with candado:
        c = leer()
        for d in ultimo.values():
            if d["clave"] in c.get("dispositivos", {}):
                c["dispositivos"][d["clave"]]["ip"] = d["ip"]
                anotar(c, d["clave"], d["tipo"], c["dispositivos"][d["clave"]].get("nombre"), d["ip"], d["mac"])
        guardar(c)
    try:
        tv_ip = (CARPETA / "ip.txt").read_text().strip()
    except OSError:
        tv_ip = ""
    salida = []
    for d in ultimo.values():
        guardado = (d["clave"] in c["luces"] or d["clave"] in c.get("dispositivos", {})
                    or (d["tipo"] == "tv" and d["ip"] == tv_ip))
        salida.append({**{k: v for k, v in d.items() if k != "_wiz"}, "guardado": guardado})
    return {"dispositivos": salida}


def borrar_historial(clave):
    """Quita un dispositivo del historial y de la aplicación."""
    tv = clave.startswith("tv:")
    with candado:
        c = leer()
        c.get("historial", {}).pop(clave, None)
        if clave in c["luces"]:
            conocidos.discard(c["luces"].pop(clave)["ip"])
            if clave not in c["ocultas"]:
                c["ocultas"].append(clave)
        c.get("dispositivos", {}).pop(clave, None)
        guardar(c)
    if tv:
        asyncio.run_coroutine_threadsafe(accion_tv({"accion": "desvincular", "valor": ""}), bucle).result(10)
    return {"ok": True}


def gestionar_disp(ruta, d):
    clave = str(d.get("clave", ""))
    with candado:
        c = leer()
        guardados = c.setdefault("dispositivos", {})
        if ruta == "/agregardisp":
            x = ultimo.get(clave)
            if not x:
                return {"ok": False, "msg": "Escanea la red de nuevo"}
            if x["tipo"] == "wiz" and x["_wiz"]:
                c["luces"][clave] = {**c["luces"].get(clave, {}), **x["_wiz"], "mac": clave}
                c["ocultas"] = [m for m in c["ocultas"] if m != clave]
                conocidos.add(x["ip"])
                anotar(c, clave, "wiz", c["luces"][clave].get("nombre"), x["ip"], clave)
            elif x["tipo"] != "tv":
                if len(guardados) >= 100:
                    return {"ok": False, "msg": "Límite de dispositivos guardados"}
                guardados[clave] = {k: x[k] for k in ("clave", "ip", "mac", "tipo", "puertos", "nombre", "fabricante", "modelo")}
                anotar(c, clave, x["tipo"], x["nombre"] or x["fabricante"], x["ip"], x["mac"])
        elif ruta == "/quitardisp":
            guardados.pop(clave, None)
        elif ruta == "/nombredisp" and clave in guardados:
            guardados[clave]["nombre"] = limpiar(d.get("nombre"))
            if clave in c.get("historial", {}):
                c["historial"][clave]["nombre"] = guardados[clave]["nombre"]
        guardar(c)
    return {"ok": True}


# --- Abrir aplicaciones ---
ENLACES = {
    "com.google.android.youtube.tv": "https://www.youtube.com",
    "com.google.android.youtube.tvmusic": "https://music.youtube.com",
    "com.spotify.tv.android": "spotify://",
    "com.netflix.ninja": "https://www.netflix.com/title",
    "com.apple.android.music": "https://music.apple.com",
}


NOMBRES = {
    "com.google.android.youtube.tv": "YouTube", "com.google.android.youtube.tvmusic": "YT Music",
    "com.spotify.tv.android": "Spotify", "com.netflix.ninja": "Netflix",
    "com.apple.android.music": "Apple Music", "com.apple.atve.androidtv.appletv": "Apple TV",
    "com.amazon.amazonvideo.livingroom": "Prime Video", "com.disney.disneyplus": "Disney+",
    "com.android.vending": "Play Store", "com.android.tv.settings": "Ajustes",
}
PAQUETE = re.compile(r"[A-Za-z]\w*(\.\w+)+")


def nombre_app(paquete):
    if paquete in NOMBRES:
        return NOMBRES[paquete]
    genericas = {"com", "org", "net", "tv", "android", "androidtv", "app", "google", "livingroom"}
    partes = [p for p in paquete.split(".") if p.lower() not in genericas]
    return " ".join(partes[-2:]).replace("_", " ").title() or paquete


def apps_instaladas():
    if not shutil.which("adb"):
        return {"aviso": "Instala adb (Platform Tools)"}
    try:
        ip = (CARPETA / "ip.txt").read_text().strip()
        equipos = re.findall(rf"(?m)^({re.escape(ip)}:\d+)\s+device$", adb("devices"))
        if not equipos:
            adb("connect", f"{ip}:5555")
            equipos = [f"{ip}:5555"]
        paquetes = set()
        for categoria in ("LEANBACK_LAUNCHER", "LAUNCHER"):
            salida = adb("-s", equipos[0], "shell", "cmd", "package", "query-activities", "--brief",
                         "-a", "android.intent.action.MAIN", "-c", "android.intent.category." + categoria)
            paquetes.update(re.findall(r"(?m)^\s*([\w.]+)/\S+\s*$", salida))
    except FileNotFoundError:
        return {"aviso": "Conecta primero el TV"}
    except (OSError, subprocess.TimeoutExpired):
        return {"aviso": "No se pudo consultar el TV"}
    if not paquetes:
        return {"aviso": "Sin datos. Revisa la depuración y autorízala en el TV."}
    apps = [{"id": p, "nombre": nombre_app(p)} for p in paquetes]
    return {"apps": sorted(apps, key=lambda a: a["nombre"].lower())}


def abrir_con_adb(paquete):
    if not PAQUETE.fullmatch(paquete) or not shutil.which("adb"):
        return False
    try:
        ip = (CARPETA / "ip.txt").read_text().strip()
        equipos = re.findall(rf"(?m)^({re.escape(ip)}:\d+)\s+device$", adb("devices"))
        if not equipos:
            adb("connect", f"{ip}:5555")
            equipos = [f"{ip}:5555"]
        for categoria in ("LEANBACK_LAUNCHER", "LAUNCHER"):
            salida = adb("-s", equipos[0], "shell", "monkey", "-p", paquete,
                         "-c", "android.intent.category." + categoria, "1")
            if "Events injected: 1" in salida:
                return True
    except (OSError, subprocess.TimeoutExpired):
        pass
    return False


class Panel(BaseHTTPRequestHandler):
    def responder(self, cuerpo, tipo="application/json", codigo=200):
        self.send_response(codigo)
        self.send_header("Content-Type", tipo + "; charset=utf-8")
        self.end_headers()
        self.wfile.write(cuerpo.encode())

    def local(self):  # rechaza peticiones dirigidas a otro nombre de host
        return self.headers.get("Host") in (f"127.0.0.1:{PUERTO_WEB}", f"localhost:{PUERTO_WEB}")

    def do_GET(self):
        if not self.local():
            return self.responder("{}", codigo=403)
        if self.path == "/":
            return self.responder(PAGINA, "text/html")
        if self.path == "/red":
            return self.responder(json.dumps(lista_red()))
        if self.path.startswith("/arte?"):
            try:
                crudo = bajar_arte(parse_qs(urlparse(self.path).query).get("u", [""])[0])
            except OSError:
                crudo = None
            if not crudo:
                return self.responder("{}", codigo=404)
            self.send_response(200)
            self.send_header("Content-Type", crudo[1])
            self.send_header("Content-Length", str(len(crudo[0])))
            self.send_header("Cache-Control", "max-age=86400")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            return self.wfile.write(crudo[0])
        if self.path == "/historial":
            h = leer().get("historial", {})
            return self.responder(json.dumps(sorted(h.values(), key=lambda e: -e["ultima"])))
        if self.path == "/dispositivos":
            return self.responder(json.dumps(list(leer().get("dispositivos", {}).values())))
        if self.path == "/tvip":
            f = CARPETA / "ip.txt"
            return self.responder(json.dumps(f.read_text() if f.exists() else ""))
        if self.path == "/apps":
            return self.responder(json.dumps(apps_instaladas()))
        if self.path == "/sonando":
            return self.responder(json.dumps(sonando()))
        if self.path == "/luces":
            return self.responder(json.dumps(recordadas()))
        if self.path == "/buscar":
            try:
                return self.responder(json.dumps(actualizar()))
            except OSError:
                return self.responder("{}", codigo=500)
        self.responder("{}", codigo=404)

    def do_POST(self):
        if not self.local() or self.headers.get("Content-Type") != "application/json":
            return self.responder("{}", codigo=403)
        try:
            d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/tv":
                if d["accion"] == "app":
                    if abrir_con_adb(d["valor"]):
                        return self.responder(json.dumps({"msg": "App abierta"}))
                    d["valor"] = ENLACES.get(d["valor"], d["valor"])
                msg = asyncio.run_coroutine_threadsafe(accion_tv(d), bucle).result(20)
                pedir = msg.startswith(("Escribe el código", "Código incorrecto"))
                return self.responder(json.dumps({"msg": msg, "pedir": pedir}))
            if self.path == "/borrarhist":
                return self.responder(json.dumps(borrar_historial(str(d["clave"]))))
            if self.path in ("/agregardisp", "/quitardisp", "/nombredisp"):
                return self.responder(json.dumps(gestionar_disp(self.path, d)))
            if self.path != "/luz":
                cambiar_config(self.path, d)
                return self.responder('{"ok": true}')
            ok = d["ip"] in conocidos and enviar(d["ip"], d["params"])
            if ok:
                with candado:
                    c = leer()
                    for l in c["luces"].values():
                        if l["ip"] == d["ip"]:
                            l.update(d["params"])
                            anotar(c, l["mac"], "wiz", l.get("nombre"), l["ip"], l["mac"])
                    guardar(c)
        except Exception:
            ok = False
        self.responder(json.dumps({"ok": ok}))

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    threading.Thread(target=bucle.run_forever, daemon=True).start()
    servidor = ThreadingHTTPServer(("127.0.0.1", PUERTO_WEB), Panel)
    url = f"http://127.0.0.1:{PUERTO_WEB}"
    print(f"Panel en {url}  (Ctrl+C para cerrar)")
    webbrowser.open(url)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
