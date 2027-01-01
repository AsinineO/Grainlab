#!/usr/bin/env python3
"""
grainlab - measure, brute-force tune and replicate film grain for AV1 (NVENC) re-encodes.

Needs: Python 3.9+, numpy, ffmpeg + ffprobe in PATH.  openpyxl is optional (for .xlsx).
    pip install numpy openpyxl

Commands
  tune    Folder of short ORIGINAL clips from one title -> encodes them over and over,
          measures grain strength and grain size against the originals, adjusts the filter
          until it matches, and writes grainlab_results.xlsx/.csv plus best_params.json.
  encode  Encode a full file with the tuned params (audio/subs/chapters copied untouched).
  filter  Print the ffmpeg filter for a params file (for use in batch scripts).

Examples
  python grainlab.py tune "H:\\Media\\Mr. Robot\\claude"
  python grainlab.py tune "H:\\Media\\Utopia\\clips" --cq 20.5 --grid full
  python grainlab.py encode "in.mkv" "out.mkv" --params "H:\\Media\\Mr. Robot\\claude\\grainlab\\best_params.json"
"""
import argparse, csv, json, math, os, shutil, subprocess, sys, time, itertools
import numpy as np

# --------------------------------------------------------------------------------------
# defaults = GrainMatch6b (the Mr. Robot version that looked "almost identical")
DEFAULTS = dict(
    sharpen=0.2,
    gain=1.16,
    alpha=[0.421, 0.432, 0.745],   # knots at luma 28 / 65 / 130 (8-bit scale)
    beta=[0.705, 0.621, 0.637],
    band_mult=[0.899, 0.932, 0.971],  # deep / mid / bright strength multipliers (what tune adjusts)
    floor_mult=[1.0, 1.0, 1.0],       # extra multiplier on the minimum grain per band (tuned separately)
    fine_blur=0.35, coarse_blur=0.7,
    fs_b=2.98, fs_m=3.0,           # fine-grain share = clip(fs_b - fs_m * R)
    chroma=3,                      # chroma grain strength (luma is 10)
    cq=20.5, aq=8,
)
BANDS = {"deep": (16, 40), "mid": (40, 96), "bright": (96, 236)}
BNAMES = ["deep", "mid", "bright"]


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, **kw)


# ---- hooks so a GUI can follow along (all optional) ----
HOOKS = {"phase": None, "progress": None, "preview": None, "result": None, "scan": None}
STOP = {"now": False, "after_file": False}
CURRENT = {"proc": None}
PREVIEW = {"path": None}          # set by the GUI to get a live preview image


class Stopped(Exception):
    pass


def emit(kind, *a, **k):
    f = HOOKS.get(kind)
    if f:
        try: f(*a, **k)
        except Exception: pass


def check_stop():
    if STOP["now"]: raise Stopped()


def run_ffmpeg(cmd, duration=0.0, label="", env=None):
    """run ffmpeg, report progress (0..1) and speed through HOOKS, stop when asked"""
    import tempfile
    cmd = [cmd[0], "-progress", "pipe:1", "-nostats"] + [c for c in cmd[1:] if c != "-stats"]
    errf = tempfile.TemporaryFile()
    pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, env=env, text=True, bufsize=1)
    CURRENT["proc"] = pr
    fps = 0.0; t0 = time.time()
    try:
        for line in pr.stdout:
            if STOP["now"]:
                pr.kill(); pr.wait(); raise Stopped()
            k, _, v = line.strip().partition("=")
            if k == "fps":
                try: fps = float(v)
                except ValueError: pass
            elif k == "out_time_us" and duration > 0:
                try: done = max(0.0, int(v) / 1e6)
                except ValueError: continue
                frac = min(done / duration, 1.0)
                el = time.time() - t0
                eta = el / frac - el if frac > 0.01 else None
                emit("progress", label, frac, fps, eta)
        pr.wait()
    finally:
        CURRENT["proc"] = None
    if pr.returncode != 0:
        errf.seek(0); tail = errf.read().decode("utf-8", "replace").strip().splitlines()[-6:]
        raise subprocess.CalledProcessError(pr.returncode, cmd, output="\n".join(tail))
    emit("progress", label, 1.0, fps, 0)


def _fps(r):
    try:
        a, b = r.split("/"); return float(a) / float(b) if float(b) else 24.0
    except Exception:
        return 24.0


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "V:0",
                          "-show_entries", "stream=width,height,pix_fmt,color_transfer,color_primaries,"
                          "color_space,color_range,r_frame_rate,codec_name:format=duration,size",
                          "-of", "json", path], capture_output=True, text=True, check=True).stdout
    j = json.loads(out); s = j["streams"][0]; f = j["format"]
    return dict(w=int(s["width"]), h=int(s["height"]), pix=s.get("pix_fmt", ""),
                trc=s.get("color_transfer", ""), prim=s.get("color_primaries", ""),
                space=s.get("color_space", ""), rng=s.get("color_range", ""),
                codec=s.get("codec_name", ""), fps=_fps(s.get("r_frame_rate", "24/1")),
                dur=float(f.get("duration", 0) or 0), size=int(f.get("size", 0) or 0))


# --------------------------------------------------------------------------------------
# filter generator (works for any resolution, 8- or 10-bit, SDR or HDR)
_layer_var_cache = {}
_layer_rho_cache = {}


def layer_rho(blur):
    """grain size (neighbour correlation) of one synthetic layer before encoding"""
    if blur in _layer_rho_cache: return _layer_rho_cache[blur]
    fc = (f"color=c=black:s=1920x1080:d=0.1,format=yuv420p,lutyuv=y=128:u=128:v=128,noise=all_seed=101:c0s=10:c0f=t,"
          f"format=yuv420p10le,gblur=sigma={blur}:planes=1,extractplanes=y")
    raw = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", fc, "-frames:v", "1", "-f", "rawvideo",
                          "-pix_fmt", "gray10le", "-"], capture_output=True, check=True).stdout
    x = np.frombuffer(raw, "<u2").astype(np.float64).reshape(1080, 1920); x -= x.mean()
    r = float((x[:, :-1] * x[:, 1:]).mean() / x.var()); _layer_rho_cache[blur] = r; return r


def blur_for_size(target_pre):
    """smallest blur whose layer grain size reaches target_pre (pre-encode)"""
    for b in [0.25, 0.3, 0.35, 0.4, 0.5, 0.6, 0.7, 0.85, 1.0, 1.2, 1.4, 1.7, 2.0, 2.4, 3.0]:
        if layer_rho(b) >= target_pre: return b
    return 3.0


def layer_var(blur, chroma):
    """Variance (8-bit levels^2) of one synthetic grain layer - measured with ffmpeg."""
    key = (round(blur, 4), chroma)
    if key in _layer_var_cache:
        return _layer_var_cache[key]
    fc = (f"color=c=black:s=1920x1080:d=0.1,format=yuv420p,lutyuv=y=128:u=128:v=128,"
          f"noise=all_seed=101:c0s=10:c0f=t:c1s={chroma}:c1f=t:c2s={chroma}:c2f=t,"
          f"format=yuv420p10le,gblur=sigma={blur}:planes=7,extractplanes=y")
    raw = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", fc, "-frames:v", "1",
                          "-f", "rawvideo", "-pix_fmt", "gray10le", "-"], capture_output=True, check=True).stdout
    x = np.frombuffer(raw, "<u2").astype(np.float64) / 4
    v = float(x.var())
    _layer_var_cache[key] = v
    return v


def _pw(k, scale):
    a, b, c = k
    return (f"{scale}*if(lt(X,28),{a:.4f},if(lt(X,65),{a:.4f}+(X-28)*({b-a:.4f})/37,"
            f"if(lt(X,130),{b:.4f}+(X-65)*({c-b:.4f})/65,{c:.4f})))").replace("X", "(val/257)")


def build_filter(p, w, h, info=None):
    """grain filter; if a live preview is wanted (PREVIEW['path'] set) also outputs [pv]"""
    want_pv = bool(PREVIEW["path"]) and info is not None
    if not p.get("grain", True):
        sh = p["sharpen"]
        core = f"[0:V:0]" + (f"unsharp=5:5:{sh}:5:5:0.0," if sh > 0 else "") + "format=yuv420p10le"
        if want_pv:
            return (f"[0:V:0]split[src][po];[src]" + core[len('[0:V:0]'):] + ",split[v][pn];" + preview_chain(info))
        return core + "[v]"
    fc = _build_grain(p, w, h)
    if want_pv:
        fc = fc.replace("[0:V:0]", "[src]", 1)
        fc = "[0:V:0]split[src][po];" + fc
        fc = fc[:fc.rindex("[v]")] + "[vv];[vv]split[v][pn];" + preview_chain(info)
    return fc


def _build_grain(p, w, h):
    s = h / 1080.0                              # analysis windows scale with resolution
    cw, ch = w // 2, h // 2
    m = p["band_mult"]
    fm = p.get("floor_mult", [1.0, 1.0, 1.0])
    al = [p["alpha"][i] * m[i] * fm[i] for i in range(3)]
    be = [p["beta"][i] * m[i] for i in range(3)]
    vf = layer_var(p["fine_blur"], p["chroma"]); vc = layer_var(p["coarse_blur"], p["chroma"])
    share = f"clip({p['fs_b']:.4f}-{p['fs_m']:.4f}*val/65535,0,1)"
    wf = f"st(0,{share});st(1,ld(0)*{vc:.4f}/(ld(0)*{vc:.4f}+(1-ld(0))*{vf:.4f}+0.000001));65535*sqrt(ld(1))"
    wc = wf.replace("sqrt(ld(1))", "sqrt(1-ld(1))")
    # NB mergeplanes with 3 gray inputs -> planes 0,1,2 from inputs 0,1,2
    toyuv = lambda t: (f"setsar=1,split[{t}y][{t}c];[{t}c]scale={cw}:{ch},setsar=1,split[{t}u][{t}v];"
                       f"[{t}y][{t}u][{t}v]mergeplanes=0x001020:yuv420p16le,format=yuv420p10le")
    sh = p["sharpen"]
    head = f"[0:V:0]unsharp=5:5:{sh}:5:5:0.0," if sh > 0 else "[0:V:0]"
    c = p["chroma"]
    grain = lambda seed, blur: (f"format=yuv420p,lutyuv=y=128:u=128:v=128,noise=all_seed={seed}:c0s=10:c0f=t:"
                                f"c1s={c}:c1f=t:c2s={c}:c2f=t,format=yuv420p10le,gblur=sigma={blur}:planes=7")
    G = lambda x: f"{x * s:.3f}"
    fc = (head + "split=8[b8][mt][ms][ml][mz][gf0][gc0][ns0];[b8]format=yuv420p10le[base];"
          # grain-strength estimate (temporal and spatial, 16-bit, 8-bit-level units *257)
          f"[mt]extractplanes=y,format=gray16le,tblend=all_mode=difference,lut=c0='min(val,1542)*30',gblur=sigma={G(8)}[te];"
          f"[ms]extractplanes=y,format=gray16le,split[s1][s2];[s2]gblur=sigma=1.5[s2b];"
          f"[s1][s2b]blend=all_mode=difference,lut=c0='min(val,1542)*40',gblur=sigma={G(8)}[se];"
          "[te][se]blend=all_mode=darken[est];"
          f"[ml]extractplanes=y,format=gray16le,gblur=sigma={G(4)},split[l1][l2];"
          f"[l1]lut=c0='{_pw(be, 65535)}'[beta];[l2]lut=c0='{_pw(al, 257 * 30)}'[alpha];"
          "[est][beta]blend=all_mode=multiply[eb];"
          f"[eb][alpha]blend=all_mode=addition,lut=c0='clip({p['gain']}*val*2.515,0,65535)',{toyuv('ma')}[maskA];"
          # grain-size estimate -> fine/coarse mix
          f"[mz]extractplanes=y,format=gray16le,tblend=all_mode=grainextract,split[z1][z2];"
          f"[z1]lut=c0='min(abs(val-32768)/257,6)*10000',gblur=sigma={G(16)}[za];"
          f"[z2]gblur=sigma=0.7,lut=c0='min(abs(val-32768)/257,6)*10000',gblur=sigma={G(16)}[zb];"
          "[zb][za]blend=all_mode=divide,split[r1][r2];"
          f"[r1]lut=c0='{wf}',{toyuv('mf')}[maskF];[r2]lut=c0='{wc}',{toyuv('mc')}[maskC];"
          # grain layers made from the video's own frames (fresh every frame, same colour labels)
          f"[gf0]{grain(101, p['fine_blur'])}[gf];[gc0]{grain(202, p['coarse_blur'])}[gc];"
          "[ns0]format=yuv420p,lutyuv=y=128:u=128:v=128,format=yuv420p10le,split=3[n1][n2][n3];"
          "[n1][gf][maskF]maskedmerge[gfw];[n2][gc][maskC]maskedmerge[gcw];"
          "[gfw][gcw]blend=all_mode=grainmerge[gmix];[n3][gmix][maskA]maskedmerge[ga];"
          "[base][ga]blend=all_mode=grainmerge[v]")
    return fc


def color_args(info):
    a = []
    if info["prim"] and info["prim"] != "unknown": a += ["-color_primaries", info["prim"]]
    if info["trc"] and info["trc"] != "unknown": a += ["-color_trc", info["trc"]]
    if info["space"] and info["space"] != "unknown": a += ["-colorspace", info["space"]]
    if info["rng"] and info["rng"] != "unknown": a += ["-color_range", info["rng"]]
    return a


# quality numbers differ per encoder: 'start' is the visually-equal starting point,
# 'ladder' the steps the CQ search climbs (higher = smaller files)
ENCODERS = {
    "nvenc":      dict(label="AV1 - NVIDIA NVENC", codec="av1_nvenc", q="CQ", start=20.5, step=1.0,
                       ladder=[21.5, 22.5, 23.5, 25, 27, 30], hw=True,
                       desc="Fast (30-60 fps) on RTX 40-series and newer. The setting everything was tuned on."),
    "svt":        dict(label="AV1 - Software (SVT-AV1)", codec="libsvtav1", q="CRF", start=24, step=2,
                       ladder=[26, 28, 30, 33, 36, 40], hw=False,
                       desc="Smallest files for the same quality, but slow (often 5-20 fps) and keeps the CPU at 100%."),
    "hevc_nvenc": dict(label="HEVC - NVIDIA NVENC", codec="hevc_nvenc", q="CQ", start=20, step=1.0,
                       ladder=[21, 22, 23, 24, 26, 28], hw=True,
                       desc="Plays on almost everything (older TVs, Shield, Fire Stick). Files ~20-30% larger than AV1."),
    "x265":       dict(label="HEVC - Software (x265)", codec="libx265", q="CRF", start=19, step=1.0,
                       ladder=[20, 21, 22, 23, 25, 27], hw=False,
                       desc="Very good grain handling and widest compatibility, but slow on the CPU."),
}


def enc_args(p, encoder):
    q = str(p["cq"])
    if encoder == "nvenc":
        return ["-c:v", "av1_nvenc", "-preset", "p7", "-tune", "hq", "-rc", "vbr", "-cq", q, "-b:v", "0",
                "-spatial-aq", "1", "-aq-strength", str(p["aq"]), "-pix_fmt", "p010le"]
    if encoder == "hevc_nvenc":
        return ["-c:v", "hevc_nvenc", "-profile:v", "main10", "-preset", "p7", "-tune", "hq", "-rc", "vbr", "-cq", q,
                "-b:v", "0", "-spatial-aq", "1", "-aq-strength", str(p["aq"]), "-pix_fmt", "p010le"]
    if encoder == "svt":
        return ["-c:v", "libsvtav1", "-preset", str(p.get("svt_preset", 6)), "-crf", str(int(round(p["cq"]))),
                "-svtav1-params", "tune=0:enable-tf=0", "-pix_fmt", "yuv420p10le"]
    if encoder == "x265":
        return ["-c:v", "libx265", "-preset", p.get("x265_preset", "slow"), "-crf", q,
                "-x265-params", "aq-mode=3:log-level=error", "-pix_fmt", "yuv420p10le"]
    raise SystemExit("unknown encoder " + encoder)


def available_encoders():
    """which encoders actually work on this PC (tries a tiny encode for the hardware ones)"""
    out = {}
    try:
        lst = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    except FileNotFoundError:
        return {k: "FFmpeg not found" for k in ENCODERS}
    for k, e in ENCODERS.items():
        if e["codec"] not in lst:
            out[k] = "not in your FFmpeg build"; continue
        if e["hw"]:
            r = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=256x256:d=0.2", "-c:v", e["codec"],
                                "-f", "null", "-"], capture_output=True, text=True)
            out[k] = "ok" if r.returncode == 0 else "no compatible NVIDIA GPU/driver"
        else:
            out[k] = "ok"
    return out


def preview_chain(info):
    """ffmpeg filter text turning the [po] (original) and [pn] (encoder input) pads into one preview image [pv]:
    full frame on top, a 100% crop of original | new underneath"""
    hdr = info.get("trc") in ("smpte2084", "arib-std-b67")
    tm = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
          "zscale=t=bt709:m=bt709:r=tv,format=yuv420p," if hdr and HAVE_ZSCALE() else "")
    sel = "select='not(mod(n\\,36))',"
    return (f"[po]{sel}{tm}split[po1][po2];[pn]{sel}{tm}split[pn1][pn2];"
            f"[pn1]scale=960:-2,format=rgb24[full];"
            f"[po2]crop=480:270,format=rgb24[co];[pn2]crop=480:270,format=rgb24[cn];[po1]nullsink;"
            f"[co][cn]hstack[crops];[full][crops]vstack[pv]")


_zs = {}
def HAVE_ZSCALE():
    if "v" not in _zs:
        try: _zs["v"] = "zscale" in subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
        except Exception: _zs["v"] = False
    return _zs["v"]


def preview_out():
    if not PREVIEW["path"]: return []
    return ["-map", "[pv]", "-fps_mode", "passthrough", "-update", "1", "-f", "image2", "-y", PREVIEW["path"]]


# --------------------------------------------------------------------------------------
# measurement (numpy only)
def box(a, r, axis):
    if r < 1: return a
    n = a.shape[axis]
    pad = [(0, 0)] * a.ndim; pad[axis] = (r + 1, r)
    c = np.cumsum(np.pad(a, pad, mode="edge"), axis=axis, dtype=np.float64)
    hi = np.take(c, np.arange(2 * r + 1, 2 * r + 1 + n), axis=axis)
    lo = np.take(c, np.arange(0, n), axis=axis)
    return ((hi - lo) / (2 * r + 1)).astype(np.float32)


def blur(a, sigma):
    r = max(1, int(round((math.sqrt(12 * sigma * sigma / 3 + 1) - 1) / 2)))
    for _ in range(3):
        a = box(box(a, r, 0), r, 1)
    return a


def tstd(x):
    x = x - np.median(x)
    x = x[np.abs(x) <= 12]
    return float(np.std(x)) if x.size else float("nan")


def rho(dm, m, lag):
    num = float((dm[:, :-lag] * dm[:, lag:]).sum()); c = float((m[:, :-lag] & m[:, lag:]).sum())
    var = float((dm ** 2).sum()) / max(float(m.sum()), 1)
    return num / c / var if c and var else float("nan")


def reader(path, w, h, step):
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-map", "0:V:0", "-vf",
           f"select='lt(mod(n\\,{step})\\,2)',extractplanes=y,format=gray16le",
           "-fps_mode", "passthrough", "-f", "rawvideo", "-"]
    pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=w * h * 4)
    nb = w * h * 2
    while True:
        b = pr.stdout.read(nb)
        if len(b) < nb: break
        yield np.frombuffer(b, "<u2").reshape(h, w).astype(np.float32) / 257.0
    pr.stdout.close(); pr.wait()


def measure(orig, others, w, h, step=12):
    """Grain sd / size per band per frame-pair, on static areas chosen from the original.
    Returns list of rows: {"pair":i,"bands":{band:{"orig":(sd,rho1),name:(sd,rho1)}}}"""
    its = [reader(orig, w, h, step)] + [reader(o, w, h, step) for o in others.values()]
    names = ["orig"] + list(others.keys())
    minpix = 20000 * (w * h) / (1920 * 1080)
    s = h / 1080.0
    rows = []; i = 0
    while True:
        check_stop()
        try:
            fr = [(next(it), next(it)) for it in its]
        except StopIteration:
            break
        y0, y1 = fr[0]
        if y0.mean() >= 17:
            motion = np.abs(blur(y1, 3 * s) - blur(y0, 3 * s))
            lum = (blur(y0, 2 * s) + blur(y1, 2 * s)) / 2
            gy, gx = np.gradient(blur(y0, 1.5 * s))
            static = (motion < 0.6) & (np.hypot(gx, gy) < 1.5 / s)
            e = max(8, int(8 * s)); static[:e] = static[-e:] = False; static[:, :e] = static[:, -e:] = False
            row = {"pair": i, "meanY": float(y0.mean()), "bands": {}}
            for b, (lo, hi) in BANDS.items():
                mk = static & (lum >= lo) & (lum < hi)
                if mk.sum() < minpix: continue
                ent = {}
                for n, (a, c) in zip(names, fr):
                    d = c - a; dd = d[mk]
                    med = np.median(dd)
                    dm = np.where(mk, d - med, 0).astype(np.float32)
                    ent[n] = (tstd(dd) / math.sqrt(2), rho(dm, mk, 1))
                row["bands"][b] = ent
            rows.append(row)
        i += 1
    return rows


def summarise(rows, key):
    out = {}
    for b in BNAMES:
        R = [(r["bands"][b]["orig"], r["bands"][b][key], r["bands"][b].get("plain")) for r in rows if b in r["bands"]]
        if not R: continue
        O = np.array([x[0][0] for x in R]); F = np.array([x[1][0] for x in R])
        q = F / O
        P = np.array([x[2][0] for x in R]) if R[0][2] is not None else None
        out[b] = dict(n=len(R), ratio=float(np.median(q)), err=float(np.median(np.abs(q - 1))),
                      within=float(np.mean(np.abs(q - 1) < 0.15)),
                      size_o=float(np.nanmedian([x[0][1] for x in R])), size_f=float(np.nanmedian([x[1][1] for x in R])),
                      O=O, F=F, P=P)
    return out


# ---- detail loss vs grain masking ----
def groups(path, w, h, step, k=4):
    cmd = ["ffmpeg","-v","error","-i",path,"-map","0:V:0","-vf",f"select='lt(mod(n\\,{step})\\,{k})',extractplanes=y,format=gray16le",
           "-fps_mode","passthrough","-f","rawvideo","-"]
    pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL); nb = w*h*2
    while True:
        fr = []
        for _ in range(k):
            b = pr.stdout.read(nb)
            if len(b) < nb: pr.stdout.close(); pr.wait(); return
            fr.append(np.frombuffer(b,"<u2").reshape(h,w).astype(np.float32)/257)
        yield fr

def layer(fr, s):
    a = blur(sum(fr)/len(fr), 0.7*s)
    return a - blur(a, 4*s)

def measure_detail(orig, enc, w, h, step=24):
    s = h/1080; out = []
    for fo, fe in zip(groups(orig,w,h,step), groups(enc,w,h,step)):
        if fo[0].mean() < 17: continue
        do, de = layer(fo, s), layer(fe, s)
        err = np.sqrt(blur((de-do)**2, 8*s))
        det = np.sqrt(blur(do**2, 8*s))                       # how much detail is there
        g = np.sqrt(blur(np.minimum((fo[1]-fo[0])**2/2, 36), 8*s))   # local grain sd (original)
        tex = det > 0.6                                         # areas that actually have detail
        if tex.mean() < 0.02: continue
        r = (err/np.maximum(g, 0.15))[tex]
        out.append(dict(kept=float(1 - np.sqrt(((de-do)**2)[tex].mean())/np.sqrt((do**2)[tex].mean())),
                        ratio_med=float(np.median(r)), ratio_p90=float(np.percentile(r,90)),
                        visible=float(np.mean(r > 1.0)), grain=float(np.median(g[tex]))))
    k = lambda key: float(np.median([o[key] for o in out]))
    return {key: k(key) for key in ["kept","ratio_med","ratio_p90","visible","grain"]} | {"n": len(out)}


# --------------------------------------------------------------------------------------
class Clip:
    def __init__(self, path, work):
        self.path = path; self.name = os.path.splitext(os.path.basename(path))[0]
        self.info = probe(path); self.work = work
        self.plain = os.path.join(work, self.name + " __plain.mkv")
        self.base_rows = None


def encode_clip(clip, p, out, encoder, grain=True):
    info = clip.info
    pp = dict(p, grain=grain and p.get("grain", True))
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", clip.path, "-filter_complex", build_filter(pp, info["w"], info["h"], info),
           "-map", "[v]"] + enc_args(p, encoder) + color_args(info) + ["-an", "-sn", out] + preview_out()
    env = dict(os.environ, SVT_LOG="1")
    t = time.time(); run_ffmpeg(cmd, info["dur"], f"clip {clip.name}", env=env); return time.time() - t


def score(summ, sizes):
    bands = [b for b in BNAMES if b in summ]
    if not bands: return 9.0
    strength = np.mean([abs(summ[b]["ratio"] - 1) for b in bands])
    scene = np.mean([summ[b]["err"] for b in bands])
    size = np.mean([abs(summ[b]["size_f"] - summ[b]["size_o"]) for b in bands])
    return float(strength + 0.5 * scene + 2.0 * size)


def pooled(clips_summ):
    """combine per-clip summaries into one per-band summary (median over all pairs)"""
    out = {}
    for b in BNAMES:
        O = np.concatenate([s[b]["O"] for s in clips_summ if b in s] or [np.array([])])
        if O.size == 0: continue
        F = np.concatenate([s[b]["F"] for s in clips_summ if b in s])
        Ps = [s[b]["P"] for s in clips_summ if b in s]
        P = np.concatenate(Ps) if all(x is not None for x in Ps) else None
        q = F / O
        out[b] = dict(n=int(O.size), ratio=float(np.median(q)), err=float(np.median(np.abs(q - 1))),
                      within=float(np.mean(np.abs(q - 1) < 0.15)),
                      size_o=float(np.median([s[b]["size_o"] for s in clips_summ if b in s])),
                      size_f=float(np.median([s[b]["size_f"] for s in clips_summ if b in s])), O=O, F=F, P=P)
    return out


def update(p, summ, damp=0.85):
    """one correction step: strength per band via the survival model, size via fine/coarse share"""
    q = dict(p); q["band_mult"] = list(p["band_mult"])
    for i, b in enumerate(BNAMES):
        if b not in summ: continue
        sm = summ[b]; O, F, P = sm["O"], sm["F"], sm["P"]
        if P is not None:
            s_now = np.sqrt(np.maximum(F ** 2 - P ** 2, 1e-4)); s_req = np.sqrt(np.maximum(O ** 2 - P ** 2, 1e-4))
            f = float(np.median(s_req / s_now))
        else:
            f = 1.0 / sm["ratio"]
        f = min(max(f, 0.5), 2.0)
        q["band_mult"][i] = round(p["band_mult"][i] * f ** damp, 4)
        if P is not None and O.size >= 8:
            lo = O <= np.percentile(O, 33)                       # the cleanest third of scenes
            s_now = np.sqrt(np.maximum(F[lo] ** 2 - P[lo] ** 2, 1e-4)); s_req = np.sqrt(np.maximum(O[lo] ** 2 - P[lo] ** 2, 1e-4))
            fl = min(max(float(np.median(s_req / s_now)) / f, 0.5), 2.0)   # how far clean scenes are off, beyond the band fix
            q.setdefault("floor_mult", [1.0, 1.0, 1.0])
            q["floor_mult"] = list(q["floor_mult"]); q["floor_mult"][i] = round(min(max(p.get("floor_mult", [1,1,1])[i] * fl ** damp, 0.2), 4.0), 4)
    d = np.mean([summ[b]["size_f"] - summ[b]["size_o"] for b in BNAMES if b in summ])
    q["fs_b"] = round(min(max(p["fs_b"] + 3.5 * d * damp, 0.5), 6.0), 4)   # coarser than original -> more fine grain
    return q


def write_sheet(path, rows, header):
    with open(path + ".csv", "w", newline="", encoding="utf-8") as f:
        wr = csv.writer(f); wr.writerow(header); wr.writerows(rows)
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill
        from openpyxl.formatting.rule import ColorScaleRule
    except ImportError:
        print("  (openpyxl not installed - wrote CSV only; pip install openpyxl for .xlsx)")
        return
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Trials"
    ws.append(header)
    for c in ws[1]: c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="305496")
    for r in rows: ws.append(r)
    ws.freeze_panes = "A2"
    for i, hname in enumerate(header, 1):
        col = openpyxl.utils.get_column_letter(i)
        ws.column_dimensions[col].width = max(10, min(28, len(hname) + 2))
        if hname.endswith("% of orig"):
            ws.conditional_formatting.add(f"{col}2:{col}{len(rows)+1}", ColorScaleRule(
                start_type="num", start_value=70, start_color="F8696B", mid_type="num", mid_value=100,
                mid_color="63BE7B", end_type="num", end_value=130, end_color="F8696B"))
        if hname in ("score", "scene err %"):
            ws.conditional_formatting.add(f"{col}2:{col}{len(rows)+1}", ColorScaleRule(
                start_type="min", start_color="63BE7B", end_type="max", end_color="F8696B"))
    ws.auto_filter.ref = ws.dimensions
    wb.save(path + ".xlsx")


# --------------------------------------------------------------------------------------

def tune_at(clips, p, a, work, label, rows, header, state):
    """iteratively tune grain strength/size at fixed encoder settings; returns (best_p, S, score, size%, encode paths)"""
    best = None
    total_orig = sum(c.info["size"] for c in clips)
    for it in range(1, a.iters + 1):
        state["trial"] += 1; trial = state["trial"]
        print(f"\n[trial {trial}] {label} iter {it}  cq {p['cq']} fine {p['fine_blur']} coarse {p['coarse_blur']} aq {p['aq']}  "
              f"mult {p['band_mult']}  fs_b {p['fs_b']}")
        summs = []; esec = 0; esize = 0; outs = []
        emit("phase", "tune", title=f"Tuning - trial {trial} ({label}, round {it})",
             detail=(f"Encoding {len(clips)} test clips at {ENCODERS.get(a.encoder, {}).get('q', 'CQ')} {p['cq']} with the current grain settings, "
                     "then comparing their grain - strength in dark, mid and bright areas and grain size - against the originals. "
                     "After each round the grain strength per brightness band and the fine/coarse grain mix are corrected."))
        for ci, c in enumerate(clips, 1):
            out = os.path.join(work, f"{c.name} __t{trial}.mkv")
            emit("phase", "tune-clip", title=f"Tuning - trial {trial}: clip {ci}/{len(clips)}", detail=None)
            esec += encode_clip(c, p, out, a.encoder); esize += os.path.getsize(out); outs.append(out)
            summs.append(summarise(measure(c.path, {"plain": c.plain, "enc": out}, c.info["w"], c.info["h"], a.step), "enc"))
        S = pooled(summs); sc = score(S, None); szp = 100 * esize / total_orig
        emit("result", "trial", trial=trial, label=label, it=it, cq=p["cq"], score=sc, size=szp,
             bands={b: (S[b]["ratio"], S[b]["size_o"], S[b]["size_f"]) for b in S})
        print("   " + "  ".join(f"{b}: {S[b]['ratio']*100:.0f}% err {S[b]['err']*100:.0f}% size {S[b]['size_o']:.2f}/{S[b]['size_f']:.2f}"
                                 for b in BNAMES if b in S) + f"   score {sc:.3f}   size {szp:.1f}% of orig")
        rows.append([trial, label, it, p["fine_blur"], p["coarse_blur"], p["aq"], p["cq"], *p["band_mult"], p["fs_b"],
                     *[round(S[b]["ratio"] * 100, 1) if b in S else "" for b in BNAMES],
                     *[f"{S[b]['size_o']:.2f}/{S[b]['size_f']:.2f}" if b in S else "" for b in BNAMES],
                     round(np.mean([S[b]["err"] for b in S]) * 100, 1),
                     round(np.mean([S[b]["within"] for b in S]) * 100, 0),
                     round(sc, 4), round(szp, 1), round(esec, 1), str(p.get("floor_mult", ""))])
        write_sheet(os.path.join(work, "grainlab_results"), rows, header)
        if best is None or sc < best[2]:
            if best: [os.remove(x) for x in best[4] if os.path.exists(x)]
            best = (dict(p, band_mult=list(p["band_mult"])), S, sc, szp, outs)
        else:
            [os.remove(x) for x in outs if os.path.exists(x)]
        if all(abs(S[b]["ratio"] - 1) < a.tol for b in S) and \
           np.mean([abs(S[b]["size_f"] - S[b]["size_o"]) for b in S]) < 0.012:
            print("   converged."); break
        p = update(p, S)
    return best

def cmd_tune(a):
    src = a.folder
    files = sorted(f for f in os.listdir(src) if f.lower().endswith(".mkv") and
                   ("original" in f.lower() or a.all_mkv))
    if not files:
        raise SystemExit("No clips found. Name them '... ORIGINAL ....mkv' or use --all-mkv.")
    work = os.path.join(src, "grainlab"); os.makedirs(work, exist_ok=True)
    clips = [Clip(os.path.join(src, f), work) for f in files]
    if not a.step: a.step = 24 if max(c.info["h"] for c in clips) > 1600 else 12
    print(f"{len(clips)} clips: " + ", ".join(c.name for c in clips))

    base = dict(DEFAULTS); base["cq"] = a.cq; base["aq"] = a.aq; base["sharpen"] = a.sharpen
    if a.start:
        base.update(json.load(open(a.start)))

    # 1) baseline: NVENC with no grain added (how much grain the encoder keeps on its own)
    print("\n[baseline] encoding without added grain ...")
    emit("phase", "baseline", title="Baseline - encoding the test clips without added grain",
         detail="This shows how much of the original grain the encoder keeps on its own at this quality setting, "
                "so the grain filter knows how much it has to put back.")
    for c in clips:
        if not os.path.exists(c.plain):
            encode_clip(c, base, c.plain, a.encoder, grain=False)

    # --- survey the originals: how strong and how big is this title's grain? ---
    print("\n[survey] measuring the original grain ...")
    emit("phase", "survey", title="Measuring the original grain",
         detail="Comparing consecutive frames in still areas to measure the film grain: how strong it is in dark, "
                "mid-tone and bright areas, how it changes from scene to scene, and how big the grain particles are.")
    surv = []; osheet = []
    for c in clips:
        rws = measure(c.path, {}, c.info["w"], c.info["h"], a.step)
        for b in BNAMES:
            v = [r["bands"][b]["orig"] for r in rws if b in r["bands"]]
            if not v: continue
            sd = np.array([x[0] for x in v]); rh = np.array([x[1] for x in v])
            surv += list(rh[np.isfinite(rh)])
            osheet.append([c.name, b, len(v), round(float(np.median(sd)), 3), round(float(np.percentile(sd, 10)), 3),
                           round(float(np.percentile(sd, 90)), 3), round(float(np.nanmedian(rh)), 3)])
    write_sheet(os.path.join(work, "grainlab_originals"), osheet,
                ["clip", "band", "scenes", "grain median", "grain p10", "grain p90", "grain size"])
    lo_r, hi_r = float(np.percentile(surv, 15)), float(np.percentile(surv, 85))
    # NVENC makes grain ~0.2 clumpier, so aim the layers that much finer
    fb0 = blur_for_size(max(lo_r - 0.2, 0.05)); cb0 = blur_for_size(max(hi_r - 0.2, lo_r - 0.1, 0.2))
    if cb0 <= fb0: cb0 = round(fb0 * 1.8, 2)
    if a.fine_blur: fb0 = a.fine_blur
    if a.coarse_blur: cb0 = a.coarse_blur
    print(f"   original grain size {lo_r:.2f}-{hi_r:.2f}  ->  grain layers fine {fb0}  coarse {cb0}")
    base["fine_blur"], base["coarse_blur"] = fb0, cb0
    fs = [round(fb0 * k, 2) for k in (0.8, 1.0, 1.25)]; cs = [round(cb0 * k, 2) for k in (0.8, 1.0, 1.25)]
    if a.grid == "quick":
        combos = [(fb0, cb0, base["aq"])]
    elif a.grid == "blur":
        combos = [(f, co, base["aq"]) for f in fs for co in cs if co > f]
    else:
        combos = [(f, co, aq) for f in fs for co in cs if co > f for aq in (5, 8, 11)]
    header = (["trial", "setup", "iter", "fine blur", "coarse blur", "aq", "cq",
               "mult deep", "mult mid", "mult bright", "fine share b"] +
              [f"{b} % of orig" for b in BNAMES] + [f"{b} size o/f" for b in BNAMES] +
              ["scene err %", "within 15 %", "score", "video MB vs orig %", "encode s", "floor mult"])
    rows = []; state = {"trial": 0}; results = []

    # --- stage 1: grain setup brute force at the starting CQ ---
    for ci, (fb, cb, aq) in enumerate(combos, 1):
        p = dict(base, fine_blur=fb, coarse_blur=cb, aq=aq, band_mult=list(base["band_mult"]))
        r = tune_at(clips, p, a, work, f"setup {ci}/{len(combos)}", rows, header, state)
        results.append(r)
        if not a.auto_cq: [os.remove(x) for x in r[4] if os.path.exists(x)]
    best = min(results, key=lambda r: r[2])
    print(f"\nBest grain setup: score {best[2]:.3f}, fine {best[0]['fine_blur']} coarse {best[0]['coarse_blur']} aq {best[0]['aq']}")

    # --- stage 2: CQ search (highest CQ whose detail loss stays hidden under the grain) ---
    if a.auto_cq:
        cqh = ["cq", "video % of orig", "grain score", "deep %", "mid %", "bright %", "detail kept %",
               "loss/grain median", "loss/grain p90", "visible loss %", "passes"]
        cqrows = []; chosen = None; fails = 0
        ladder = [best[0]["cq"]] + [x for x in a.cq_ladder if x > best[0]["cq"]]
        prev = best; p = dict(best[0])
        emit("phase", "cqsearch", title="Finding the best quality setting",
             detail="Stepping the quality setting up (smaller files). At each step the grain is re-tuned, then the fine detail "
                    "of the encode is compared with the original. It keeps going while the detail lost stays hidden under the grain.")
        for cq in ladder:
            emit("phase", "cqstep", title=f"Finding the best quality setting - trying {ENCODERS.get(a.encoder, {}).get('q', 'CQ')} {cq}", detail=None)
            if cq == best[0]["cq"]:
                r = best
            else:
                p = dict(prev[0], cq=cq, band_mult=list(prev[0]["band_mult"]))
                r = tune_at(clips, p, a, work, f"cq {cq}", rows, header, state)
            dets = [measure_detail(c.path, o, c.info["w"], c.info["h"], a.step * 2) for c, o in zip(clips, r[4])]
            kept = np.mean([d["kept"] for d in dets]); med = np.mean([d["ratio_med"] for d in dets])
            p90 = max(d["ratio_p90"] for d in dets); vis = max(d["visible"] for d in dets)
            ok = (p90 <= a.max_p90) and (vis <= a.max_visible) and (r[2] <= a.max_score)
            S = r[1]
            cqrows.append([cq, round(r[3], 1), round(r[2], 3), *[round(S[b]["ratio"] * 100, 1) if b in S else "" for b in BNAMES],
                           round(kept * 100, 1), round(med, 2), round(p90, 2), round(vis * 100, 1), "yes" if ok else "no"])
            write_sheet(os.path.join(work, "grainlab_cq_search"), cqrows, cqh)
            print(f"   CQ {cq}: size {r[3]:.1f}%  detail kept {kept*100:.1f}%  loss/grain p90 {p90:.2f}  visible {vis*100:.1f}%  -> {'PASS' if ok else 'fail'}")
            emit("result", "cq", cq=cq, size=r[3], kept=kept, p90=p90, visible=vis, ok=ok)
            [os.remove(x) for x in r[4] if os.path.exists(x)]
            if ok:
                chosen = r; prev = r; fails = 0
            else:
                fails += 1
                if fails >= 2: break
        if chosen: best = chosen
        else: print("No CQ passed - keeping the starting CQ.")
    else:
        pass
    json.dump(best[0], open(os.path.join(work, "best_params.json"), "w"), indent=1)
    c0 = clips[0].info
    open(os.path.join(work, "best_filter.txt"), "w").write(build_filter(best[0], c0["w"], c0["h"]))
    print(f"\nChosen: CQ {best[0]['cq']}  grain score {best[2]:.3f}  size {best[3]:.1f}% of original (video only)")
    print("Saved in", work, ": best_params.json, best_filter.txt, grainlab_results.xlsx" + (", grainlab_cq_search.xlsx" if a.auto_cq else ""))
    return best[0]


def cmd_encode(a):
    p = dict(DEFAULTS); p.update(json.load(open(a.params)))
    if a.cq is not None: p["cq"] = a.cq
    info = probe(a.input)
    if os.path.exists(a.output): raise SystemExit("output exists - not overwriting")
    cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-stats", "-i", a.input,
           "-filter_complex", build_filter(p, info["w"], info["h"]), "-map", "[v]",
           "-map", "0:a?", "-map", "0:s?", "-map", "0:t?"] + enc_args(p, a.encoder) + color_args(info) + \
          ["-c:a", "copy", "-c:s", "copy", "-c:t", "copy", "-map_metadata", "0", "-map_chapters", "0", a.output]
    run(cmd)
    o = os.path.getsize(a.input); n = os.path.getsize(a.output)
    print(f"{o/1e9:.2f} GB -> {n/1e9:.2f} GB  ({100*n/o:.0f}% of original)")


def cmd_filter(a):
    p = dict(DEFAULTS)
    if a.params: p.update(json.load(open(a.params)))
    print(build_filter(p, a.width, a.height))


# ======================================================================================
# auto: one command for a whole show or movie
VIDEO_EXT = (".mkv", ".mp4", ".m2ts", ".ts", ".mov")
SKIP_DIRS = ("reencode", "grainlab", "claude", "spare")
SKIP_NAMES = ("original", "plain", "grainmatch", "__", "-poster")


def find_videos(src):
    if os.path.isfile(src): return [src]
    out = []
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS and not d.lower().startswith("grainlab")]
        for f in files:
            if f.lower().endswith(VIDEO_EXT) and not any(k in f.lower() for k in SKIP_NAMES):
                out.append(os.path.join(root, f))
    return sorted(out)


def vcodec(path):
    return subprocess.run(["ffprobe", "-v", "error", "-select_streams", "V:0", "-show_entries", "stream=codec_name",
                           "-of", "default=nw=1:nk=1", path], capture_output=True, text=True).stdout.strip()


def bits_per_pixel(info):
    """rough bits per pixel per frame for the whole file - remuxes are ~0.3+, small web encodes <0.05"""
    if not info["dur"] or not info["size"]: return 1.0
    fps = 24.0
    return (info["size"] * 8 / info["dur"]) / (info["w"] * info["h"] * fps)


def cut_clips(videos, clipdir, n_eps, per_ep, secs=30):
    os.makedirs(clipdir, exist_ok=True)
    if len(videos) == 1:
        picks = [(videos[0], [0.05 + 0.85 * (k + 0.5) / per_ep for k in range(per_ep)])]
    else:
        n = min(n_eps, len(videos))
        idx = sorted({int((k + 0.5) * len(videos) / n) for k in range(n)})
        picks = [(videos[i], [0.0, 0.45]) for i in idx]
    made = []
    for v, fracs in picks:
        info = probe(v)
        for fr in fracs:
            t = int(max(0, min(info["dur"] * fr, info["dur"] - secs - 1)))
            base = os.path.splitext(os.path.basename(v))[0].replace("[", "").replace("]", "")
            out = os.path.join(clipdir, f"{base} @{t//60:02d}m{t%60:02d}s ORIGINAL {secs}s.mkv")
            if not os.path.exists(out):
                run(["ffmpeg", "-v", "error", "-n", "-ss", str(t), "-i", v, "-t", str(secs), "-map", "0:V:0", "-c", "copy", out])
            made.append(out)
    return made


def countdown(secs=5):
    """returns 'go', 'skip' or 'quit'. P pauses. Works on Windows; elsewhere just waits."""
    try:
        import msvcrt
    except ImportError:
        time.sleep(0.1); return "go"
    end = time.time() + secs
    while time.time() < end:
        left = int(end - time.time()) + 1
        print(f"\r    starting in {left} s ...  [P]ause  [S]kip  [Q]uit ", end="", flush=True)
        if msvcrt.kbhit():
            k = msvcrt.getwch().lower()
            if k == "p":
                print("\n    paused - press any key to continue"); msvcrt.getwch(); break
            if k == "s": print(); return "skip"
            if k == "q": print(); return "quit"
        time.sleep(0.1)
    print(); return "go"


def stream_sig(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "stream=codec_type,codec_name,profile,channels:stream_tags=language:chapter=start_time",
                        "-of", "compact", path], capture_output=True, text=True).stdout
    return [l for l in r.splitlines() if "codec_type=video" not in l]


def audio_hash(path):
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", "0:a?", "-c", "copy",
                        "-f", "streamhash", "-hash", "sha256", "-"], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def encode_checked(src, p, encoder, english_subs=False, label=""):
    """encode one file into <folder>/reencode/<name> with safety checks. returns (status, info dict)"""
    info = probe(src)
    outdir = os.path.join(os.path.dirname(src), "reencode"); os.makedirs(outdir, exist_ok=True)
    final = os.path.join(outdir, os.path.basename(src)); tmp = final + ".__tmp.mkv"
    if os.path.exists(tmp): os.remove(tmp)
    subs = ["-map", "0:s:m:language:eng?"] if english_subs else ["-map", "0:s?"]
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-stats", "-y", "-i", src,
           "-filter_complex", build_filter(p, info["w"], info["h"], info), "-map", "[v]", "-map", "0:a?", *subs, "-map", "0:t?"] + \
          enc_args(p, encoder) + color_args(info) + \
          ["-c:a", "copy", "-c:s", "copy", "-c:t", "copy", "-map_metadata", "0", "-map_chapters", "0", "-f", "matroska", tmp] + \
          preview_out()
    t0 = time.time()
    try:
        emit("phase", "encode", title=f"Encoding {label}", detail=("Adding the tuned grain and encoding. " if p.get("grain", True) else
             "Encoding (grain matching off). ") + "Audio, subtitles, chapters and attachments are copied untouched.")
        print("    [1/5] encoding"); run_ffmpeg(cmd, info["dur"], label, env=dict(os.environ, SVT_LOG="1"))
        emit("phase", "checks", title=f"Checking {label}", detail="Decoding the whole new file to check for errors, then comparing "
             "running time, audio/subtitle/chapter tracks, and a checksum of the audio against the original.")
        print("    [2/5] decode check")
        d = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", tmp, "-map", "0:v", "-f", "null", "-"],
                           capture_output=True, text=True)
        if d.returncode or d.stderr.strip(): raise RuntimeError("decode errors")
        print("    [3/5] running time")
        if abs(probe(tmp)["dur"] - info["dur"]) > 1.0: raise RuntimeError("running time differs")
        print("    [4/5] tracks and chapters")
        a, b = stream_sig(src), stream_sig(tmp)
        if english_subs:
            a = [l for l in a if "codec_type=subtitle" not in l]; b = [l for l in b if "codec_type=subtitle" not in l]
        if a != b: raise RuntimeError("audio/chapter tracks differ")
        print("    [5/5] audio checksum")
        if audio_hash(src) != audio_hash(tmp): raise RuntimeError("audio not identical")
    except (RuntimeError, subprocess.CalledProcessError) as e:
        if os.path.exists(tmp): os.remove(tmp)
        return "FAILED", dict(reason=str(e), secs=time.time() - t0)
    except (KeyboardInterrupt, Stopped):
        if os.path.exists(tmp): os.remove(tmp)
        raise
    os.replace(tmp, final)
    o, n = info["size"], os.path.getsize(final)
    return "OK", dict(orig_gb=o / 1e9, new_gb=n / 1e9, pct=100 * n / o, secs=time.time() - t0)


def scan_source(src, min_bpp=0.08):
    """list every video with what would happen to it"""
    items = []
    for v in find_videos(src):
        try:
            i = probe(v)
        except Exception:
            items.append(dict(path=v, worth=False, reason="unreadable", size=0, dur=0, w=0, h=0, hdr=False, done=False)); continue
        bpp = bits_per_pixel(i)
        done = os.path.exists(os.path.join(os.path.dirname(v), "reencode", os.path.basename(v)))
        if i["codec"] == "av1": worth, reason = False, "already AV1"
        elif bpp < min_bpp: worth, reason = False, f"already compressed ({i['size']*8/max(i['dur'],1)/1e6:.1f} Mbps)"
        else: worth, reason = True, ""
        items.append(dict(path=v, worth=worth, reason=reason, size=i["size"], dur=i["dur"], w=i["w"], h=i["h"],
                          hdr=i["trc"] in ("smpte2084", "arib-std-b67"), done=done, info=i))
    return items


def quality_settings(encoder, pos, big=False):
    """slider 0..100 -> starting quality number and how strict the CQ search is.
    0 = closest to the original, 50 = visually equal, 100 = smallest files"""
    E = ENCODERS[encoder]; t = (pos - 50) / 50.0
    start = E["start"] + (1.5 * E["step"] if big else 0)
    if t < 0:
        start = start + t * 1.5 * E["step"]
        p90, vis, sc = 0.45 + t * 0.2, 0.01, 0.15 + t * 0.05
    else:
        p90, vis, sc = 0.45 + t * 0.45, 0.01 + t * 0.04, 0.15 + t * 0.10
    start = round(start * 2) / 2 if E["q"] == "CQ" else round(start)
    ladder = [start + k * E["step"] for k in (1, 2, 3, 5, 7, 10)]
    return dict(start=start, ladder=ladder, max_p90=round(p90, 3), max_visible=round(vis, 3), max_score=round(sc, 3))


def cmd_auto(a):
    STOP["now"] = STOP["after_file"] = False
    src = os.path.abspath(a.source)
    home = os.path.dirname(src) if os.path.isfile(src) else src
    name = os.path.splitext(os.path.basename(src))[0] if os.path.isfile(src) else os.path.basename(src.rstrip("\\/"))
    lab = os.path.join(home, "grainlab" if os.path.isdir(src) else f"grainlab {name}")
    os.makedirs(lab, exist_ok=True)
    enc = a.encoder; E = ENCODERS[enc]
    pos = getattr(a, "quality", 50); fixed = getattr(a, "fixed_q", None) or None
    grain_on = not getattr(a, "no_grain", False)
    mode = ("nograin-" if not grain_on else "") + (f"fixed{fixed}" if fixed else f"q{int(pos)}")
    profile = os.path.join(lab, f"profile_{enc}_{mode}.json")
    emit("phase", "scan", title=f"Looking at {name}", detail="Checking every file: resolution, HDR, bitrate, and whether "
         "re-encoding it is worth it (files that are already AV1 or already small are skipped).")
    items = scan_source(src, a.min_bpp)
    if not items: raise SystemExit("no video files found")
    for it in items:
        if not it["worth"]: print(f"  skip {os.path.basename(it['path'])}: {it['reason']}")
    todo = [it["path"] for it in items if it["worth"]]
    print(f"{name}: {len(items)} video file(s), {len(todo)} to encode")
    if not todo: print("Nothing worth re-encoding."); emit("phase", "done", title="Nothing to do", detail="Every file was skipped."); return
    big = max(it["h"] for it in items if it["worth"]) > 1600
    qs = quality_settings(enc, pos, big)
    start_q = float(fixed) if fixed else qs["start"]

    try:
        # ---- profile: tune once per show / encoder / quality choice ----
        if not grain_on:
            p = dict(DEFAULTS, grain=False, cq=start_q, sharpen=a.sharpen)
            print(f"\nGrain matching off - plain encode at {E['q']} {start_q}")
        elif os.path.exists(profile) and not a.retune:
            p = dict(DEFAULTS); p.update(json.load(open(profile)))
            print(f"\nUsing saved profile {profile}  ({E['q']} {p['cq']})")
            emit("phase", "profile", title="Using the saved tuning for this show",
                 detail=f"{E['q']} {p['cq']} - tick 'tune again' to redo it.")
        else:
            clipdir = os.path.join(lab, "clips")
            emit("phase", "sample", title="Cutting test clips",
                 detail="Taking 30-second clips from across the show (a recap and a mid-episode scene from several episodes) "
                        "to tune on. These are straight copies - nothing is re-encoded yet.")
            print("\n== Sampling clips ==")
            cut_clips(todo, clipdir, a.sample_eps if not big else min(a.sample_eps, 3), 4 if big else 6)
            ta = argparse.Namespace(folder=clipdir, grid=a.grid, iters=a.iters or (8 if big else 5), tol=0.02,
                                    cq=start_q, aq=getattr(a, "aq", 8), sharpen=a.sharpen, step=0,
                                    fine_blur=None, coarse_blur=None, encoder=enc, start=None, all_mkv=False,
                                    keep=False, auto_cq=not (a.no_auto_cq or fixed), cq_ladder=qs["ladder"],
                                    max_p90=qs["max_p90"], max_visible=qs["max_visible"], max_score=qs["max_score"])
            print("\n== Tuning (this is the long part) ==")
            p = cmd_tune(ta)
            if enc == "svt": p["svt_preset"] = getattr(a, "svt_preset", 6)
            json.dump(p, open(profile, "w"), indent=1)
            print(f"\nProfile saved: {profile}")
        if enc == "svt": p["svt_preset"] = getattr(a, "svt_preset", 6)
        gs = getattr(a, "grain_strength", 1.0) or 1.0
        if gs != 1.0: p = dict(p, band_mult=[m * gs for m in p["band_mult"]])
        emit("result", "profile", q=p["cq"], qname=E["q"], encoder=E["label"])
        if a.tune_only:
            emit("phase", "done", title="Tuning finished", detail=f"Saved to {profile}"); return

        # ---- encode everything ----
        print(f"\n== Encoding {len(todo)} file(s) into 'reencode' folders (originals are never touched) ==")
        logrows, header = [], ["file", "status", "original GB", "new GB", "% of original", "minutes", "note"]
        logp = os.path.join(lab, "encode_log"); totals = [0.0, 0.0, 0]
        for n, v in enumerate(todo, 1):
            if STOP["after_file"] or STOP["now"]: print("Stopped as asked."); break
            final = os.path.join(os.path.dirname(v), "reencode", os.path.basename(v))
            rel = os.path.relpath(v, home)
            print(f"\n[{n}/{len(todo)}] {rel}")
            emit("result", "file-start", n=n, total=len(todo), file=rel)
            if os.path.exists(final):
                print("    already done - skipped"); emit("result", "file", file=rel, status="already done"); continue
            if getattr(a, "countdown", True):
                act = countdown(5)
                if act == "skip": continue
                if act == "quit": print("Stopped. Run the same command again to carry on."); break
            st, r = encode_checked(v, p, enc, a.english_subs, label=f"{n}/{len(todo)}: {os.path.basename(v)}")
            if st == "OK":
                note = "small saving" if r["pct"] > 75 else ""
                print(f"    OK  {r['orig_gb']:.2f} GB -> {r['new_gb']:.2f} GB ({r['pct']:.0f}%)")
                logrows.append([rel, st, round(r["orig_gb"], 3), round(r["new_gb"], 3), round(r["pct"], 1), round(r["secs"] / 60, 1), note])
                totals[0] += r["orig_gb"]; totals[1] += r["new_gb"]; totals[2] += 1
                emit("result", "file", file=rel, status="OK", orig=r["orig_gb"], new=r["new_gb"], pct=r["pct"], mins=r["secs"] / 60)
            else:
                print(f"    FAILED: {r['reason']} - original untouched")
                logrows.append([rel, st, "", "", "", round(r["secs"] / 60, 1), r["reason"]])
                emit("result", "file", file=rel, status="FAILED: " + r["reason"])
            write_sheet(logp, logrows, header)
        if totals[2]:
            msg = f"{totals[2]} encoded, {totals[0]:.2f} GB -> {totals[1]:.2f} GB ({100*totals[1]/totals[0]:.0f}%)"
            print(f"\nDone: {msg}. Log: {logp}.xlsx")
            emit("phase", "done", title="Finished", detail=msg)
        else:
            emit("phase", "done", title="Finished", detail="No new files were encoded.")
    except (Stopped, KeyboardInterrupt):
        print("\nStopped. Unfinished files were removed; start again to carry on where it left off.")
        emit("phase", "stopped", title="Stopped", detail="Unfinished files were removed. Start again to carry on where it left off.")
        return
    if a.shutdown and os.name == "nt":
        print("Shutting down in 2 minutes (cancel with: shutdown /a)")
        subprocess.run(["shutdown", "/s", "/t", "120"])


def ask(q, default="n"):
    while True:
        r = input(f"{q} [{'Y/n' if default == 'y' else 'y/N'}]: ").strip().lower() or default
        if r in ("y", "n"): return r == "y"


def interactive(path=None):
    """double-click / drag-and-drop mode"""
    print("grainlab - AV1 re-encodes that keep the original film grain\n")
    for x in ("ffmpeg", "ffprobe"):
        if not shutil.which(x):
            print(f"{x} was not found. Install FFmpeg and make sure it is in your PATH"
                  " (for example: winget install Gyan.FFmpeg), then try again.")
            return
    if not path:
        path = input("Drag a show folder or a movie file into this window and press Enter:\n> ").strip().strip('"')
    if not path or not os.path.exists(path):
        print("That path does not exist."); return
    argv = ["auto", path]
    if ask("Keep only English subtitles?"): argv.append("--english-subs")
    if ask("Tune again even if this show already has a profile?"): argv.append("--retune")
    if ask("Shut the PC down when finished?"): argv.append("--shutdown")
    print()
    main(argv)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    t = sp.add_parser("tune"); t.add_argument("folder")
    t.add_argument("--grid", choices=["quick", "blur", "full"], default="blur",
                   help="quick=1 setup, blur=9 grain-size setups (default), full=27 incl. AQ")
    t.add_argument("--iters", type=int, default=5); t.add_argument("--tol", type=float, default=0.02)
    t.add_argument("--cq", type=float, default=20.5); t.add_argument("--aq", type=int, default=8)
    t.add_argument("--sharpen", type=float, default=0.2)
    t.add_argument("--step", type=int, default=0, help="measure every Nth frame pair (default 12, 24 for 4K)")
    t.add_argument("--fine-blur", type=float); t.add_argument("--coarse-blur", type=float)
    t.add_argument("--encoder", default="nvenc"); t.add_argument("--start", help="params json to start from")
    t.add_argument("--all-mkv", action="store_true"); t.add_argument("--keep", action="store_true")
    t.add_argument("--auto-cq", action="store_true", help="after tuning, search for the highest CQ that keeps detail loss hidden under the grain")
    t.add_argument("--cq-ladder", type=float, nargs="+", default=[21.5, 22.5, 23.5, 25, 27, 30])
    t.add_argument("--max-p90", type=float, default=0.45, help="detail loss / grain, 90th percentile, allowed")
    t.add_argument("--max-visible", type=float, default=0.01, help="share of textured area where loss exceeds the grain")
    t.add_argument("--max-score", type=float, default=0.15, help="worst grain-match score allowed")
    e = sp.add_parser("encode"); e.add_argument("input"); e.add_argument("output"); e.add_argument("--params", required=True)
    e.add_argument("--cq", type=float); e.add_argument("--encoder", default="nvenc")
    u = sp.add_parser("auto", help="whole show or movie: sample, tune once, encode everything")
    u.add_argument("source", help="show folder or a single movie file")
    u.add_argument("--retune", action="store_true", help="tune again even if a profile exists")
    u.add_argument("--tune-only", action="store_true"); u.add_argument("--no-auto-cq", action="store_true")
    u.add_argument("--grid", choices=["quick", "blur", "full"], default="quick")
    u.add_argument("--iters", type=int, default=0)
    u.add_argument("--sharpen", type=float, default=0.2); u.add_argument("--max-p90", type=float, default=0.45)
    u.add_argument("--sample-eps", type=int, default=4); u.add_argument("--min-bpp", type=float, default=0.08)
    u.add_argument("--english-subs", action="store_true", help="keep only English subtitle tracks")
    u.add_argument("--shutdown", action="store_true", help="shut the PC down when finished")
    u.add_argument("--encoder", default="nvenc", choices=list(ENCODERS))
    u.add_argument("--quality", type=int, default=50, help="0 = closest to original, 50 = visually equal, 100 = smallest")
    u.add_argument("--fixed-q", type=float, help="use this quality number instead of searching")
    u.add_argument("--no-grain", action="store_true", help="plain encode without grain matching")
    u.add_argument("--grain-strength", type=float, default=1.0); u.add_argument("--svt-preset", type=int, default=6)
    u.add_argument("--aq", type=int, default=8); u.add_argument("--no-countdown", dest="countdown", action="store_false")
    f = sp.add_parser("filter"); f.add_argument("--params"); f.add_argument("--width", type=int, default=1920)
    f.add_argument("--height", type=int, default=1080)
    a = ap.parse_args(argv)
    {"tune": cmd_tune, "encode": cmd_encode, "filter": cmd_filter, "auto": cmd_auto}[a.cmd](a)


if __name__ == "__main__":
    cmds = ("tune", "encode", "filter", "auto", "-h", "--help")
    if len(sys.argv) == 1 or (len(sys.argv) == 2 and sys.argv[1] not in cmds):
        try:
            interactive(sys.argv[1] if len(sys.argv) == 2 else None)
        except KeyboardInterrupt:
            print("\nStopped.")
        except Exception as e:
            print(f"\nError: {e}")
        if getattr(sys, "frozen", False) or len(sys.argv) <= 2:
            input("\nPress Enter to close.")
    else:
        main()
