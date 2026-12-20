"""Přehled místa na disku: co aplikace zabírá, kde to je, a bezpečné mazání a přesouvání.

Položky se hledají jen v známých složkách aplikace a jsou určené identifikátorem „skupina:název“,
takže přes rozhraní nejde smazat ani přesunout nic jiného."""
import os
import shutil
from pathlib import Path


def size_of(p):
    p = Path(p)
    try:
        if p.is_file() or p.is_symlink():
            return p.lstat().st_size
        total = 0
        for root, _dirs, files in os.walk(p):
            for f in files:
                try:
                    total += os.lstat(os.path.join(root, f)).st_size
                except OSError:
                    pass
        return total
    except OSError:
        return 0


def _model_root():
    try:
        from huggingface_hub import constants
        return Path(constants.HF_HUB_CACHE)
    except Exception:  # noqa: BLE001
        return Path.home() / ".cache" / "huggingface" / "hub"


def groups(data_dir, output_dir, work_dir):
    """Skupiny: id -> (popis, složka, lze přesunout, lze smazat, předpona ve jménu)."""
    data_dir = Path(data_dir)
    return {
        "clips": ("Hotové klipy", Path(output_dir), True, True),
        "work": ("Stažená videa a přepisy (dočasná paměť)", Path(work_dir), False, True),
        "live": ("Nahrávky streamů", data_dir / "live", True, True),
        "model": ("Modely rozpoznávání řeči", _model_root(), False, True),
        "log": ("Protokoly aplikace", data_dir, False, True),
    }


_LOG_NAMES = {"app.log", "selftest.log"}


def _children(gid, folder):
    if not folder.is_dir():
        return []
    out = []
    for p in sorted(folder.iterdir()):
        if gid == "model" and not p.name.startswith("models--"):
            continue
        if gid == "live" and p.name.endswith(".json"):
            continue
        if gid == "log" and p.name not in _LOG_NAMES:
            continue
        out.append(p)
    return out


def _label(gid, p):
    if gid == "model":
        return p.name.replace("models--", "").replace("--", "/")
    return p.name


def overview(data_dir, output_dir, work_dir):
    res = []
    for gid, (title, folder, movable, deletable) in groups(data_dir, output_dir, work_dir).items():
        items = [{"id": f"{gid}:{p.name}", "name": _label(gid, p), "bytes": size_of(p),
                  "mtime": p.stat().st_mtime if p.exists() else 0} for p in _children(gid, folder)]
        items.sort(key=lambda x: -x["bytes"])
        res.append({"id": gid, "title": title, "path": str(folder), "movable": movable, "deletable": deletable,
                    "bytes": sum(i["bytes"] for i in items), "items": items})
    probe = Path(output_dir)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        du = shutil.disk_usage(probe)
        disk = {"total": du.total, "free": du.free, "used": du.used}
    except OSError:
        disk = {"total": 0, "free": 0, "used": 0}
    return {"disk": disk, "groups": res, "app_bytes": sum(g["bytes"] for g in res)}


def resolve(item_id, data_dir, output_dir, work_dir):
    """Vrátí (skupina, cesta) jen pro položku, která opravdu leží přímo v některé ze známých složek."""
    gid, _, name = str(item_id).partition(":")
    g = groups(data_dir, output_dir, work_dir).get(gid)
    if not g or not name:
        raise KeyError("Neznámá položka.")
    for p in _children(gid, g[1]):
        if p.name == name:
            return gid, p
    raise KeyError("Položka už neexistuje.")


def delete(item_id, data_dir, output_dir, work_dir):
    gid, p = resolve(item_id, data_dir, output_dir, work_dir)
    freed = size_of(p)
    if gid == "log":
        try:
            p.write_text("", encoding="utf-8")       # protokol může být právě otevřený, proto se jen vyprázdní
        except OSError:
            pass
    elif p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    else:
        p.unlink()
    return freed


def move(item_id, dest, data_dir, output_dir, work_dir):
    gid, p = resolve(item_id, data_dir, output_dir, work_dir)
    if not groups(data_dir, output_dir, work_dir)[gid][2]:
        raise ValueError("Tuhle položku nejde přesunout, jen smazat.")
    dest = Path(dest).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / p.name
    if target.exists():
        raise ValueError(f"V cílové složce už „{p.name}“ existuje.")
    if dest == p or p in dest.parents:
        raise ValueError("Cíl nemůže být uvnitř přesouvané položky.")
    shutil.move(str(p), str(target))
    return str(target)
