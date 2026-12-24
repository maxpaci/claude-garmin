"""OMRON connect -> Garmin Connect weight bridge.

Reads the weigh-ins an OMRON scale uploads to the OMRON connect cloud and
writes the missing ones to Garmin Connect, with body fat and muscle.

    python omron_sync.py setup    guided setup: OMRON login, preview, first sync, schedule
    python omron_sync.py run      one silent sync (what the scheduled task runs)
    python omron_sync.py preview  show what would be written, write nothing
    python omron_sync.py status   last run and last weigh-in
    python omron_sync.py remove   remove the scheduled task

OMRON publishes no API for private use: this talks to the server of its phone
app, so an OMRON update can break it. The protocol was learned from the
omramin project (https://github.com/bugficks/omramin); no code was copied.

Rules, chosen so that an unattended run cannot make a mess:
  * every weigh-in goes to Garmin with its own time, and only once: one that
    Garmin already shows (same weight, same minute) or that was sent before is
    left alone, even if it was later deleted in Garmin
  * nothing before FIRST_DAY is ever sent
  * only one user of the scale; manual OMRON entries are ignored
  * a jump of more than MAX_JUMP_KG is held back, not written
  * the OMRON password is never stored, only the renewable token
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from getpass import getpass
from typing import Any, Iterator

for _name in ("stdout", "stderr"):          # pythonw.exe has neither
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, "w", encoding="utf-8"))

logging.getLogger("httpx").setLevel(logging.WARNING)      # its lines would bury the setup dialogue

HOME = os.path.join(os.path.expanduser("~"), ".omron_sync")
CONFIG = os.path.join(HOME, "config.json")      # token, server, scale user
STATE = os.path.join(HOME, "state.json")        # outcome of the last run
LOCK = os.path.join(HOME, "lock")
# Its own Garmin session: two programs sharing one would invalidate each other.
GARMIN_TOKENS = os.path.join(HOME, "garmin")
TASK = "Garmin OMRON peso"
EU_SERVERS = ("https://vlt-mobile-api.prd.eu.ohiomron.eu/prd", "https://oi-api.ohiomron.eu/app")
APP = "OCM"
USER_AGENT = "OMRON connect/8.2.1 (com.omronhealthcare.omronconnect; build:24; iOS 18.7.2) Alamofire/5.9.1"
MAX_JUMP_KG = 4.0
FIRST_DAY = "2026-12-24"        # older weigh-ins stay out of Garmin
SAME_WEIGH_IN_S = 60            # Garmin may drop the seconds
RUN_DAYS = 30


class OmronError(RuntimeError):
    """OMRON refused or could not be reached. `auth` = a new login is needed."""

    def __init__(self, message: str, auth: bool = False) -> None:
        super().__init__(message)
        self.auth = auth


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def _load(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: str, data: dict[str, Any]) -> None:
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


@contextmanager
def _locked() -> Iterator[None]:
    """One sync at a time: OMRON replaces the token at every use."""
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    try:
        if time.time() - os.path.getmtime(LOCK) > 900:      # left by a crash
            os.remove(LOCK)
    except OSError:
        pass
    try:
        os.close(os.open(LOCK, os.O_CREAT | os.O_EXCL))
    except OSError as e:
        raise OmronError("un'altra sincronizzazione e' gia' in corso") from e
    try:
        yield
    finally:
        try:
            os.remove(LOCK)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# OMRON connect
# ---------------------------------------------------------------------------

def _http(method: str, url: str, body: dict[str, Any] | None = None, token: str = "",
          params: dict[str, Any] | None = None) -> dict[str, Any]:
    import httpx

    # identity: these servers sometimes label plain text as gzip
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "identity"}
    if token:
        headers["Authorization"] = token
    content = None
    if body is not None:
        content = json.dumps(body, separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"
        headers["Checksum"] = hashlib.sha256(content).hexdigest()
    try:
        r = httpx.request(method, url, content=content, headers=headers, params=params, timeout=30)
    except httpx.HTTPError as e:
        raise OmronError(f"server OMRON non raggiungibile ({type(e).__name__})") from e
    if r.status_code >= 400:
        raise OmronError(f"OMRON ha risposto {r.status_code}", auth=r.status_code in (400, 401, 403, 404))
    try:
        data = r.json()
    except ValueError as e:
        raise OmronError("risposta di OMRON non leggibile") from e
    return data if isinstance(data, dict) else {}


def _tokens(server: str, body: dict[str, Any]) -> tuple[str, str]:
    data = _http("POST", f"{server}/login", body)
    access, refresh = data.get("accessToken"), data.get("refreshToken")
    if not access or not refresh:
        raise OmronError("OMRON non ha accettato l'accesso", auth=True)
    return access, refresh


def omron_login(email: str, password: str, country: str = "IT") -> tuple[dict[str, Any], str]:
    """First login. Returns (config to save, access token)."""
    errors = []
    for server in EU_SERVERS:
        try:
            access, refresh = _tokens(server, {"emailAddress": email, "password": password,
                                               "country": country, "app": APP})
            return {"email": email, "country": country, "server": server, "refresh_token": refresh}, access
        except OmronError as e:
            errors.append(e)
    raise OmronError(" / ".join(str(e) for e in errors), auth=any(e.auth for e in errors))


def _omron_session(cfg: dict[str, Any]) -> str:
    """Renew the access token, saving the new refresh token at once."""
    if not cfg.get("refresh_token"):
        raise OmronError("accesso OMRON non configurato: esegui 'setup'", auth=True)
    access, cfg["refresh_token"] = _tokens(cfg["server"], {
        "app": APP, "emailAddress": cfg["email"], "refreshToken": cfg["refresh_token"]})
    _save(CONFIG, cfg)
    return access


def _positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _parse(m: dict[str, Any]) -> dict[str, Any] | None:
    """One OMRON weigh-in in our own terms, or None when it is unusable."""
    kg = _positive(m.get("weight"))
    if kg is None and _positive(m.get("weightInLbs")):
        kg = float(m["weightInLbs"]) * 0.45359237
    stamp = _positive(m.get("measurementDate"))
    if kg is None or stamp is None or not 30 <= kg <= 200:
        return None
    if str(m.get("isManualEntry") or 0).lower() not in ("0", "false"):
        return None
    zone = timezone(timedelta(seconds=int(float(m.get("timeZone") or 0))))
    when = datetime.fromtimestamp(stamp / 1000, tz=zone).replace(microsecond=0)
    return {
        "day": when.date().isoformat(), "time": when.isoformat(), "kg": round(kg, 1),
        "fat_pct": _positive(m.get("bodyFatPercentage")),
        "muscle_pct": _positive(m.get("skeletalMusclePercentage")),
        "visceral": _positive(m.get("visceralFatLevel")),
        "kcal_rest": _positive(m.get("restingMetabolism")),
        "bmi": _positive(m.get("bmiValue")),
        "user": int(float(m.get("userNumberInDevice") or 0)),
    }


def omron_weigh_ins(server: str, access: str, days: int) -> list[dict[str, Any]]:
    """Weigh-ins of the last `days` days, oldest first."""
    first = date.today() - timedelta(days=days)
    since = int(datetime.combine(first, datetime.min.time()).timestamp() * 1000)
    url = f"{server}{'/v2' if server.endswith('/app') else ''}/sync/weight"
    rows: dict[tuple[str, int], dict[str, Any]] = {}
    page: Any = 0
    for _ in range(20):
        data = _http("GET", url, token=access, params={
            "nextpaginationKey": page, "lastSyncedTime": since, "phoneIdentifier": ""})
        for m in data.get("data") or []:
            row = _parse(m) if isinstance(m, dict) else None
            if row and row["day"] >= first.isoformat():
                rows[(row["time"], row["user"])] = row
        following = data.get("nextpaginationKey") or data.get("nextPaginationKey")
        if not following or following == page:
            break
        page = following
    return sorted(rows.values(), key=lambda r: datetime.fromisoformat(r["time"]))


# ---------------------------------------------------------------------------
# Plan and write
# ---------------------------------------------------------------------------

def _ms(r: dict[str, Any]) -> int:
    return int(datetime.fromisoformat(r["time"]).timestamp() * 1000)


def _in_garmin(r: dict[str, Any], garmin: list[tuple[int, float]]) -> bool:
    """Same weight at the same time. The Android app uses the same rule."""
    return any(abs(ms - _ms(r)) < SAME_WEIGH_IN_S * 1000 and abs(kg - r["kg"]) < 0.05 for ms, kg in garmin)


def make_plan(rows: list[dict[str, Any]], garmin: list[tuple[int, float]], user: int | None,
              settled: set[str] | None = None) -> dict[str, Any]:
    """Decide what to write. `garmin` is [(UTC ms, kg)] already in Garmin
    Connect, `settled` the times of weigh-ins dealt with by earlier runs."""
    users = sorted({r["user"] for r in rows})
    if user is None:
        if len(users) > 1:
            return {"write": [], "held": [], "present": 0, "users": users, "need_user": True}
        user = users[0] if users else None
    known = list(garmin)
    write, held, present = [], [], 0
    for r in sorted(rows, key=_ms):
        if r["user"] != user or r["day"] < FIRST_DAY or r["time"] in (settled or ()):
            continue
        if _in_garmin(r, known):
            present += 1
            continue
        near = min(known, key=lambda k: abs(k[0] - _ms(r)), default=None)
        if near and abs(r["kg"] - near[1]) > MAX_JUMP_KG:
            day = datetime.fromtimestamp(near[0] / 1000).date().isoformat()
            held.append({**r, "why": f"{r['kg'] - near[1]:+.1f} kg rispetto al {day}"})
            continue
        write.append(r)
        known.append((_ms(r), r["kg"]))
    return {"write": write, "held": held, "present": present, "users": users, "need_user": False}


def _garmin(interactive: bool = False) -> Any:
    import garmin_mcp

    os.makedirs(HOME, mode=0o700, exist_ok=True)
    garmin_mcp.TOKEN_STORE = GARMIN_TOKENS
    return garmin_mcp._login_with_recovery(allow_interactive_mfa=interactive)


def _garmin_weights(client: Any, days: int) -> list[tuple[int, float]]:
    """[(UTC ms, kg)]. Unlike the read tools, any error stops the sync: an
    empty answer taken for "nothing recorded" would write duplicates."""
    import garmin_mcp

    start = date.today() - timedelta(days=days + 60)       # older ones: reference for jumps
    raw = client.get_weigh_ins(start.isoformat(), date.today().isoformat())
    if not isinstance(raw, dict) or not isinstance(raw.get("dailyWeightSummaries"), list):
        raise RuntimeError("elenco pesi di Garmin non leggibile")
    entries = garmin_mcp._weight_entries(raw)
    expected = sum(d.get("numOfWeightEntries") or 0 for d in raw["dailyWeightSummaries"])
    if len(entries) < expected or any(not e["utc_ms"] for e in entries):
        raise RuntimeError("elenco pesi di Garmin incompleto")
    return [(e["utc_ms"], e["kg"]) for e in entries]


def _send(client: Any, r: dict[str, Any]) -> None:
    try:
        client.add_body_composition(
            timestamp=r["time"], weight=r["kg"], percent_fat=r["fat_pct"],
            muscle_mass=round(r["kg"] * r["muscle_pct"] / 100, 2) if r["muscle_pct"] else None,
            basal_met=r["kcal_rest"], visceral_fat_rating=r["visceral"], bmi=r["bmi"])
    except Exception as e:
        if type(e).__name__ != "GarminConnectConsentRequiredError":
            raise
        # File uploads not allowed on this account: the plain weight still is.
        client.add_weigh_in(r["kg"], "kg", r["time"])


def _apply(client: Any, plan: dict[str, Any], days: int) -> dict[str, Any]:
    """Send the planned weigh-ins, then wait until Garmin shows them."""
    pending = list(plan["write"])
    for r in pending:
        _send(client, r)
    for wait_s in (1, 3, 6, 10):
        if not pending:
            break
        time.sleep(wait_s)
        shown = _garmin_weights(client, days)
        pending = [r for r in pending if not _in_garmin(r, shown)]

    def brief(rows: list[dict[str, Any]], *more: str) -> list[dict[str, Any]]:
        return [{k: r[k] for k in ("day", "time", "kg", *more)} for r in rows]

    return {"written": brief([r for r in plan["write"] if r not in pending]),
            "not_visible_yet": brief(pending), "held": brief(plan["held"], "why")}


def _record(**fields: Any) -> dict[str, Any]:
    state = _load(STATE)
    state.update({"last_run": datetime.now().isoformat(timespec="seconds"), "error": None, "retry_after": None})
    state.update(fields)
    _save(STATE, state)
    return state


def sync(days: int = RUN_DAYS, write: bool = True, client: Any = None) -> dict[str, Any]:
    """One full pass. Garmin is contacted only when OMRON has a new weigh-in."""
    state = _load(STATE)
    if write and client is None and (state.get("retry_after") or "") > datetime.now().isoformat():
        return {**state, "skipped": "in pausa dopo un errore"}
    try:
        with _locked():
            cfg = _load(CONFIG)
            rows = omron_weigh_ins(cfg.get("server", ""), _omron_session(cfg), days)
            mine = [r for r in rows if cfg.get("user") in (None, r["user"])]
            latest = {k: mine[-1][k] for k in ("day", "time", "kg", "fat_pct")} if mine else state.get("latest")
            settled = set(state.get("settled") or [])
            if write and client is None and all(r["time"] in settled for r in mine if r["day"] >= FIRST_DAY):
                return _record(latest=latest, written=[])
            client = client or _garmin()
            plan = make_plan(rows, _garmin_weights(client, days), cfg.get("user"), settled)
            if plan["need_user"]:
                raise OmronError("la bilancia ha piu' utenti: esegui 'setup' e scegli il tuo", auth=True)
            if not write:
                return {"would_write": plan["write"], "held": plan["held"], "already_in_garmin": plan["present"]}
            result = _apply(client, plan, days)
            # Sent is sent, visible or not: a second try would write it twice.
            settled |= {r["time"] for r in mine if r["day"] >= FIRST_DAY}
            oldest = (date.today() - timedelta(days=days + 1)).isoformat()
            # Not retried, so keep showing them.
            result["held"] = [h for h in state.get("held") or [] if h["day"] >= oldest] + result["held"]
            return _record(latest=latest, settled=sorted(t for t in settled if len(t) > 10 and t >= oldest), **result)
    except Exception as e:
        if not write:
            raise
        # Wait before knocking again, longer when only a person can fix it.
        hours = 12 if getattr(e, "auth", False) or "Authentication" in type(e).__name__ else 2
        return _record(error=f"{type(e).__name__}: {e}"[:400], written=[],
                       retry_after=(datetime.now() + timedelta(hours=hours)).isoformat(timespec="seconds"))


def status() -> dict[str, Any]:
    cfg, state = _load(CONFIG), _load(STATE)
    return {"configured": bool(cfg.get("refresh_token")), "scale_user": cfg.get("user"),
            **{k: state.get(k) for k in ("last_run", "latest", "written", "held", "not_visible_yet",
                                         "error", "retry_after")}}


# ---------------------------------------------------------------------------
# Scheduled task (Windows)
# ---------------------------------------------------------------------------

def _powershell(script: str) -> tuple[bool, str]:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()     # no quoting trouble
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                           capture_output=True, text=True, timeout=60)
        return p.returncode == 0, (p.stderr or p.stdout).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)


def task_script(python: str, script: str) -> str:
    def q(s: str) -> str:
        return "'" + s.replace("'", "''") + "'"

    argument = f'"{script}" run'
    return (
        "$ErrorActionPreference='Stop';"
        f"$a=New-ScheduledTaskAction -Execute {q(python)} -Argument {q(argument)}"
        f" -WorkingDirectory {q(os.path.dirname(script))};"
        "$t=New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Hours 1);"
        "$s=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries"
        " -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew;"
        f"Register-ScheduledTask -TaskName {q(TASK)} -Action $a -Trigger $t -Settings $s -Force | Out-Null"
    )


def install_task() -> tuple[bool, str]:
    if os.name != "nt":
        return False, "solo su Windows; altrove usa cron con 'omron_sync.py run'"
    windowless = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return _powershell(task_script(windowless if os.path.exists(windowless) else sys.executable,
                                   os.path.abspath(__file__)))


def remove_task() -> tuple[bool, str]:
    return _powershell(f"Unregister-ScheduledTask -TaskName '{TASK}' -Confirm:$false -ErrorAction Stop")


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def _line(r: dict[str, Any]) -> str:
    fat = f"  grasso {r['fat_pct']:.1f}%" if r.get("fat_pct") else ""
    return f"  {r['day']} {r['time'][11:16]}  {r['kg']:5.1f} kg{fat}"


def _yes(question: str) -> bool:
    return input(f"{question} (s/n): ").strip().lower() in ("s", "si", "sì", "y")


def setup() -> int:
    print("\n1/4  Accesso a OMRON connect (la password non viene salvata)")
    email = input("Email OMRON connect: ").strip()
    cfg, access = omron_login(email, getpass("Password (non si vede mentre scrivi): "))
    old = _load(CONFIG)
    if old.get("email") == email and old.get("user") is not None:
        cfg["user"] = old["user"]
    _save(CONFIG, cfg)
    print("Accesso riuscito.")

    print("\n2/4  Pesate trovate su OMRON negli ultimi 90 giorni")
    rows = omron_weigh_ins(cfg["server"], access, 90)
    if not rows:
        print("Nessuna. Apri OMRON connect sul telefono, controlla che la sincronizzazione con il\n"
              "cloud sia attiva e che la pesata compaia nell'app, poi rilancia 'setup'.")
        return 1
    users = sorted({r["user"] for r in rows})
    if len(users) > 1:
        for u in users:
            print(f"Utente {u}, ultima pesata:")
            print(_line([r for r in rows if r["user"] == u][-1]))
        choice = input(f"Qual e' il tuo numero? {users}: ").strip()
        if not choice.isdigit() or int(choice) not in users:
            print("Numero non valido: rilancia 'setup'.")
            return 1
        cfg["user"] = int(choice)
    else:
        cfg["user"] = users[0]
    _save(CONFIG, cfg)
    for r in [r for r in rows if r["user"] == cfg["user"]][-10:]:
        print(_line(r))

    print("\n3/4  Confronto con Garmin (accesso con le credenziali gia' salvate)...")
    client = _garmin(interactive=True)
    plan = make_plan(rows, _garmin_weights(client, 90), cfg["user"], set(_load(STATE).get("settled") or []))
    for h in plan["held"]:
        print(f"{_line(h)}   NON scritta: {h['why']}")
    if plan["write"]:
        print(f"Mancano su Garmin {len(plan['write'])} pesate:")
        for r in plan["write"]:
            print(_line(r))
        if not _yes("Le scrivo su Garmin?"):
            print("Non ho scritto nulla e non ho attivato l'automatismo.")
            return 0
        result = _apply(client, plan, 90)
        print(f"Scritte e verificate: {len(result['written'])}")
        if result["not_visible_yet"]:
            print(f"Inviate ma non ancora visibili: {[r['time'] for r in result['not_visible_yet']]}")
    else:
        print("Garmin ha gia' tutto.")

    print("\n4/4  Automatismo")
    if _yes("Controllo da solo ogni ora, quando il PC e' acceso?"):
        ok, message = install_task()
        print("Attivato." if ok else f"Non riuscito: {message}")
        _record()
        return 0 if ok else 1
    return 0


def main(argv: list[str]) -> int:
    command = argv[0] if argv else ""
    try:
        if command == "setup":
            return setup()
        if command == "run":
            return 1 if sync().get("error") else 0
        if command in ("preview", "status"):
            result = sync(write=False) if command == "preview" else status()
            print(json.dumps(result, indent=1, ensure_ascii=False))
            return 0
        if command == "remove":
            ok, message = remove_task()
            print("Automatismo rimosso." if ok else f"Non riuscito: {message}")
            return 0 if ok else 1
    except KeyboardInterrupt:
        print("\nInterrotto.")
        return 1
    except Exception as e:
        print(f"\nErrore: {e}")
        return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
