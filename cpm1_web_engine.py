"""Motor CPM1 web independiente con rutas reales de Firebase y Cloud Functions."""
import base64
import hashlib
import json
import random
import re
import sqlite3
import string
import struct
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from typing import Any, Dict, List, Optional, Tuple

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

try:
    import brotli
    HAS_BROTLI = True
except ImportError:
    brotli = None
    HAS_BROTLI = False

try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False

FK = "AIzaSyBW1ZbMiUeDZHYUO2bY8Bfnf5rRgrQGPTM"
LOAD_URL = "https://europe-west1-cp-multiplayer.cloudfunctions.net/GetPlayerRecords3"
SAVE_URL = "https://europe-west1-cp-multiplayer.cloudfunctions.net/SavePlayerRecordsPartially8"
RANK_URL = "https://us-central1-cp-multiplayer.cloudfunctions.net/SetUserRating5"
CPM_CARS_FETCH_URL = "https://europe-west1-cp-multiplayer.cloudfunctions.net/GetAllCars2"
CPM_CARS_SAVE_URL = "https://europe-west1-cp-multiplayer.cloudfunctions.net/SaveCarsPartially8"

MAX_MONEY = 50_000_000
MAX_COIN = 500_000

GAME_HEADERS = {
    "Accept": "*/*",
    "Accept-Encoding": "gzip",
    "Content-Type": "application/json",
    "User-Agent": "UnityPlayer/2022.3.62f2 (UnityWebRequest/1.0, libcurl/8.10.1-DEV)",
    "X-Unity-Version": "2022.3.62f2",
}

http_session = requests.Session()
adapter = requests.adapters.HTTPAdapter(pool_connections=50, pool_maxsize=50, max_retries=2)
http_session.mount("https://", adapter)

db_path = "/tmp/cpm_web.db"
with sqlite3.connect(db_path) as _c:
    _c.execute(
        "CREATE TABLE IF NOT EXISTS tokens ("
        "user_id INTEGER PRIMARY KEY, auth_token TEXT, email TEXT, password TEXT, "
        "refresh_token TEXT, firebase_uid TEXT, token_expires_at REAL)"
    )
    _c.execute(
        "CREATE TABLE IF NOT EXISTS user_data ("
        "cache_key TEXT PRIMARY KEY, email TEXT, data_json TEXT, "
        "saved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    _c.commit()


def make_xor_key(uid: str) -> bytes:
    chars = list(str(uid or ""))
    if len(chars) >= 9:
        chars[1], chars[8] = chars[8], chars[1]
    if len(chars) >= 3:
        chars.pop(2)
    if len(chars) >= 5:
        chars.append(chars[4])
    return "".join(chars).encode("utf-8") or b"0"


def xor_bytes(data: bytes, key: bytes) -> bytes:
    return bytes(data[i] ^ key[i % len(key)] for i in range(len(data)))


def decompress(data: bytes):
    if HAS_BROTLI and brotli is not None:
        try:
            return brotli.decompress(data)
        except Exception:
            pass
    for args in ((zlib.MAX_WBITS | 16,), tuple()):
        try:
            return zlib.decompress(data, *args)
        except Exception:
            pass
    return None


def decrypt_aes(data: bytes, key: bytes):
    if not HAS_CRYPTO:
        return None
    try:
        return unpad(AES.new(key[:16], AES.MODE_CBC, b"\x00" * 16).decrypt(data), 16)
    except Exception:
        return None


def _md5(text: str) -> bytes:
    return hashlib.md5(str(text).encode()).digest()


def _sha1(text: str) -> bytes:
    return hashlib.sha1(str(text).encode()).digest()[:16]


def build_aes_keys(uid: str, password: Optional[str] = None, email: Optional[str] = None) -> list:
    keys = [_md5("olzhas_carparking")]
    if password:
        keys.extend([_md5(password), _sha1(password)])
    if uid:
        keys.extend([_md5(uid), _sha1(uid)])
    if email:
        keys.append(_md5(email))
    return keys


class Reader:
    def __init__(self, data: bytes):
        self.buf, self.pos = data, 0

    def has_bytes(self, n: int) -> bool:
        return self.pos + n <= len(self.buf)

    def read_byte(self) -> int:
        if not self.has_bytes(1):
            return 0
        v = self.buf[self.pos]
        self.pos += 1
        return v

    def read_int(self) -> int:
        if not self.has_bytes(4):
            self.pos = len(self.buf)
            return 0
        v = struct.unpack_from("<i", self.buf, self.pos)[0]
        self.pos += 4
        return v

    def read_float(self) -> float:
        if not self.has_bytes(4):
            self.pos = len(self.buf)
            return 0.0
        v = struct.unpack_from("<f", self.buf, self.pos)[0]
        self.pos += 4
        return v

    def read_string(self) -> str:
        marker = self.read_int()
        if marker in (0, -1):
            return ""
        length = (-marker) - 1 if marker < -1 else marker
        if marker < -1:
            self.read_int()
        length = max(0, min(length, 1000000))
        if not self.has_bytes(length):
            return ""
        text = self.buf[self.pos : self.pos + length].decode("utf-8", errors="replace")
        self.pos += length
        return text.replace("\x00", "").strip()

    def read_list(self, item_fn):
        count = self.read_int()
        if count <= 0 or count > 1000000:
            return []
        res = []
        for _ in range(count):
            if self.pos >= len(self.buf):
                break
            val = item_fn()
            if val is not None:
                res.append(val)
        return res

    def read_dict(self) -> dict:
        count = self.read_int()
        if count <= 0 or count > 1000000:
            return {}
        return {self.read_int(): self.read_int() for _ in range(count) if self.pos < len(self.buf)}

    def read_equipment(self):
        if self.read_byte() == 0:
            return None
        return {
            k: self.read_list(self.read_int)
            for k in [
                "hair", "face", "beard", "cap", "mask", "top",
                "gloves", "bag", "pants", "shoes", "glasses", "SelectedEquipments",
            ]
        } | {"Gender": self.read_int()}


def parse_player(buf: bytes) -> Optional[dict]:
    r = Reader(buf)
    if r.read_byte() == 0:
        return None
    player = {
        "Name": r.read_string(),
        "money": r.read_int(),
        "coin": r.read_int(),
        "localID": r.read_string(),
        "boughtFsos": r.read_list(r.read_int),
    }
    player["FriendsID"] = r.read_list(
        lambda: (r.read_byte(), {"id": r.read_string(), "Name": r.read_string(), "accountID": r.read_string()})[1]
    )
    player.update(
        {
            "LevelsDoneTime": r.read_list(r.read_float),
            "floats": r.read_list(r.read_float),
            "integers": r.read_list(r.read_int),
            "fcar": r.read_list(r.read_int),
            "favouriteWheels": r.read_list(r.read_int),
            "favouriteVinyls": r.read_list(r.read_int),
            "favouriteEmojis": r.read_list(r.read_int),
            "personEquipmentsMale": r.read_equipment(),
            "personEquipmentsFemale": r.read_equipment(),
        }
    )
    if r.read_byte() == 0:
        player["platesData"] = None
    else:
        def read_vinyl():
            r.read_byte()
            return {
                "vectors": r.read_list(lambda: {"x": r.read_float(), "y": r.read_float(), "z": r.read_float()}),
                "v": r.read_list(r.read_string),
                "floats": r.read_list(r.read_float),
                "text": r.read_string(),
            }

        def read_plate():
            r.read_byte()
            return {
                "plateId": r.read_int(),
                "frontCarId": r.read_int(),
                "rearCarId": r.read_int(),
                "vinyls": r.read_list(read_vinyl),
            }

        player["platesData"] = {"allPlates": r.read_list(read_plate)}

    if r.read_byte() == 0:
        player["carIDnStatus"] = None
    else:
        player["carIDnStatus"] = {
            "carGeneratedIDs": r.read_list(r.read_string),
            "carStatus": r.read_list(r.read_int),
        }

    player["allData"] = r.read_string()
    player["flags"] = r.read_dict()
    player["animations"] = r.read_list(r.read_int)
    player["emojiPacks"] = r.read_list(r.read_int)
    player["wheels"] = r.read_list(r.read_int)
    player["boughtPoliceLights"] = r.read_list(r.read_int)
    player["boughtPoliceSirens"] = r.read_list(r.read_int)
    return player


def try_parse(buf: bytes) -> Optional[dict]:
    candidates = [buf, decompress(buf)]
    if candidates[1]:
        candidates.append(decompress(candidates[1]))
    for candidate in filter(None, candidates):
        if candidate[0] in (17, 23, 24):
            try:
                p = parse_player(candidate)
                if p and p.get("Name") is not None:
                    return p
            except Exception:
                pass
        try:
            clean = candidate[3:] if len(candidate) >= 3 and candidate[:2] == b"\xef\xbb" else candidate
            if clean and clean[0] == 123:
                return json.loads(clean.decode("utf-8"))
        except Exception:
            pass
    return None


def decrypt_player_record(base64_text: str, uid: str, password: Optional[str] = None, email: Optional[str] = None) -> dict:
    try:
        buf = base64.b64decode(base64_text)
    except Exception:
        return {"success": False, "message": "Bad base64"}
    if len(buf) < 10:
        return {"success": False, "message": "Too small"}
    direct = try_parse(buf)
    if direct:
        return {"success": True, "record": direct}
    if uid:
        try:
            decoded = decompress(xor_bytes(buf, make_xor_key(uid)))
            if decoded:
                parsed = try_parse(decoded)
                if parsed:
                    return {"success": True, "record": parsed}
        except Exception:
            pass
    for key in build_aes_keys(uid or "", password, email):
        plain = decrypt_aes(buf, key)
        if not plain:
            continue
        parsed = try_parse(plain)
        if parsed:
            return {"success": True, "record": parsed}
    return {"success": False, "message": "Could not decrypt"}


class Writer:
    def __init__(self):
        self._p: List[bytes] = []

    def write_byte(self, v):
        self._p.append(bytes([int(v or 0) & 0xFF]))

    def write_int(self, v):
        self._p.append(struct.pack("<i", int(v or 0)))

    def write_float(self, v):
        self._p.append(struct.pack("<f", float(v or 0.0)))

    def write_string(self, s):
        if s is None:
            self._p.append(struct.pack("<i", -1))
            return
        s = str(s)
        if s == "":
            self._p.append(struct.pack("<i", 0))
            return
        enc = s.encode("utf-8")
        self._p.append(struct.pack("<ii", -(len(enc)) - 1, len(s)) + enc)

    def write_list(self, lst, fn):
        if lst is None:
            self._p.append(struct.pack("<i", -1))
            return
        self._p.append(struct.pack("<i", len(lst)))
        for item in lst:
            fn(item)

    def write_equipment(self, data):
        if not data:
            self.write_byte(0)
            return
        self.write_byte(13)
        for key in [
            "hair", "face", "beard", "cap", "mask", "top",
            "gloves", "bag", "pants", "shoes", "glasses", "SelectedEquipments",
        ]:
            self.write_list(data.get(key, []), self.write_int)
        self.write_int(data.get("Gender", 0))

    def write_plates(self, data):
        if not data:
            self.write_byte(0)
            return
        self.write_byte(1)
        plates = data.get("allPlates", [])
        self._p.append(struct.pack("<i", len(plates)))
        for plate in plates:
            self.write_byte(4)
            self.write_int(plate.get("plateId", 0))
            self.write_int(plate.get("frontCarId", 0))
            self.write_int(plate.get("rearCarId", 0))
            vinyls = plate.get("vinyls", [])
            self._p.append(struct.pack("<i", len(vinyls)))
            for vinyl in vinyls:
                self.write_byte(4)
                vecs = vinyl.get("vectors", [])
                self._p.append(struct.pack("<i", len(vecs)))
                for vec in vecs:
                    self._p.append(struct.pack("<fff", vec.get("x", 0), vec.get("y", 0), vec.get("z", 0)))
                self.write_list(vinyl.get("v", []), self.write_string)
                self.write_list(vinyl.get("floats", []), self.write_float)
                self.write_string(vinyl.get("text", ""))

    def write_car_id_status(self, data):
        if not data:
            self.write_byte(0)
            return
        self.write_byte(2)
        self.write_list(data.get("carGeneratedIDs", []), self.write_string)
        self.write_list(data.get("carStatus", []), self.write_int)

    def to_bytes(self):
        return b"".join(self._p)


FIELD_MAPPING = [
    (1, "localID"), (2, "money"), (3, "Name"), (4, "coin"), (5, "allData"),
    (6, "boughtFsos"), (7, "boughtPoliceLights"), (8, "boughtPoliceSirens"),
    (9, "FriendsID"), (10, "LevelsDoneTime"), (11, "floats"), (12, "integers"),
    (13, "fcar"), (14, "favouriteWheels"), (15, "favouriteVinyls"),
    (16, "favouriteEmojis"), (18, "emojiPacks"), (41, "personEquipmentsMale"),
    (42, "personEquipmentsFemale"), (43, "platesData"), (44, "carIDnStatus"),
    (45, "flags"), (46, "animations"), (48, "wheels"),
]
INT_LIST_FIELDS = {6, 7, 8, 12, 13, 14, 15, 16, 18, 46, 48}
FLOAT_LIST_FIELDS = {10, 11}


def _field_modified(new_value, old_value) -> bool:
    if new_value is None and old_value is None:
        return False
    if new_value is None or old_value is None:
        return True
    if type(new_value) != type(old_value):
        return True
    if isinstance(new_value, (dict, list)):
        return json.dumps(new_value, sort_keys=True) != json.dumps(old_value, sort_keys=True)
    return new_value != old_value


def serialize_field(fid: int, value: Any) -> Optional[bytes]:
    w = Writer()
    if fid in (1, 3, 5):
        w.write_string(value)
        return w.to_bytes()
    if fid in (2, 4):
        w.write_int(value or 0)
        return w.to_bytes()
    if fid == 9:
        friends = value or []
        w._p.append(struct.pack("<i", len(friends)))
        for friend in friends:
            w.write_byte(3)
            w.write_string(friend.get("id", ""))
            w.write_string(friend.get("Name", ""))
            w.write_string(friend.get("accountID", ""))
        return w.to_bytes()
    if fid in INT_LIST_FIELDS:
        w.write_list(value or [], w.write_int)
        return w.to_bytes()
    if fid in FLOAT_LIST_FIELDS:
        w.write_list(value or [], w.write_float)
        return w.to_bytes()
    if fid in (41, 42):
        w.write_equipment(value)
        return w.to_bytes()
    if fid == 43:
        w.write_plates(value)
        return w.to_bytes()
    if fid == 44:
        w.write_car_id_status(value)
        return w.to_bytes()
    if fid == 45:
        w._p.append(struct.pack("<i", len(value or {})))
        for key, val in (value or {}).items():
            w.write_int(int(key))
            w.write_int(int(val))
        return w.to_bytes()
    return None


def build_payload(record: Dict[str, Any], uid: str, original: Optional[Dict[str, Any]] = None, force_fields: Optional[set] = None) -> str:
    force_fields = set(force_fields or [])
    fields = []
    for fid, key in FIELD_MAPPING:
        value = record.get(key)
        if value is None:
            continue
        if key == "allData":
            should_send = isinstance(value, str) and len(value) > 0
        elif key in force_fields:
            should_send = True
        elif original is not None:
            should_send = _field_modified(value, original.get(key))
        else:
            should_send = True
        if not should_send:
            continue
        raw = serialize_field(fid, value)
        if raw is not None:
            fields.append((fid, raw))
    parts = [struct.pack("<i", len(fields))]
    for fid, raw in fields:
        parts.extend([struct.pack("<hi", fid, len(raw)), raw])
    combined = b"".join(parts)
    compressed = brotli.compress(combined) if (HAS_BROTLI and brotli is not None) else zlib.compress(combined)
    encrypted = xor_bytes(compressed, make_xor_key(uid))
    return base64.b64encode(encrypted).decode("ascii")


class SyncCPMClient:
    def __init__(self):
        self.cache: Dict[str, Any] = {}

    def _ck(self, uid: int, email: Optional[str] = None) -> str:
        td = self.get_token_data(uid)
        return f"{uid}_{email or (td.get('email') if td else '')}"

    def save_token(self, uid: int, auth: str, email: str, pw: Optional[str] = None, rt: Optional[str] = None, fuid: Optional[str] = None):
        with sqlite3.connect(db_path) as c:
            c.execute(
                "INSERT OR REPLACE INTO tokens (user_id, auth_token, email, password, refresh_token, firebase_uid, token_expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (uid, auth, email, pw, rt, fuid, time.time() + 3600),
            )
            c.commit()

    def get_token_data(self, uid: int) -> Optional[Dict[str, Any]]:
        with sqlite3.connect(db_path) as c:
            row = c.execute(
                "SELECT auth_token, email, password, refresh_token, firebase_uid, token_expires_at FROM tokens WHERE user_id=?",
                (uid,),
            ).fetchone()
        if not row:
            return None
        return {
            "auth_token": row[0],
            "email": row[1],
            "password": row[2],
            "refresh_token": row[3],
            "firebase_uid": row[4],
            "token_expires_at": row[5],
        }

    def update_token(self, uid: int, auth: str, rt: Optional[str] = None):
        with sqlite3.connect(db_path) as c:
            if rt:
                c.execute(
                    "UPDATE tokens SET auth_token=?, refresh_token=?, token_expires_at=? WHERE user_id=?",
                    (auth, rt, time.time() + 3600, uid),
                )
            else:
                c.execute(
                    "UPDATE tokens SET auth_token=?, token_expires_at=? WHERE user_id=?",
                    (auth, time.time() + 3600, uid),
                )
            c.commit()

    def is_expired(self, uid: int) -> bool:
        td = self.get_token_data(uid)
        return not td or not td.get("token_expires_at") or td.get("token_expires_at") < time.time()

    def get_record(self, uid: int, email: Optional[str] = None) -> Dict[str, Any]:
        ck = self._ck(uid, email)
        if ck not in self.cache:
            with sqlite3.connect(db_path) as c:
                row = c.execute("SELECT data_json FROM user_data WHERE cache_key=?", (ck,)).fetchone()
            if row:
                try:
                    self.cache[ck] = json.loads(row[0])
                except Exception:
                    pass
        return self.cache.get(ck, {})

    def set_record(self, uid: int, data: Dict[str, Any], email: Optional[str] = None):
        ck = self._ck(uid, email)
        self.cache[ck] = data
        with sqlite3.connect(db_path) as c:
            c.execute(
                "INSERT OR REPLACE INTO user_data (cache_key, email, data_json) VALUES (?, ?, ?)",
                (ck, email, json.dumps(data)),
            )
            c.commit()

    def _post(self, url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: int = 12) -> Dict[str, Any]:
        try:
            clean_headers = {k: v for k, v in headers.items() if k.lower() != "host"}
            resp = http_session.post(url, json=payload, headers=clean_headers, timeout=timeout)
            try:
                return resp.json()
            except Exception:
                return {"raw": resp.text, "status": resp.status_code, "ok": False}
        except Exception:
            return {"ok": False, "message": "CONNECTION FAILED."}

    def login(self, email: str, password: str) -> Dict[str, Any]:
        url = f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={FK}"
        payload = {"email": email, "password": password, "returnSecureToken": True, "clientType": "CLIENT_TYPE_ANDROID"}
        result = self._post(url, payload, GAME_HEADERS)
        if result.get("ok") is False:
            return result
        if "idToken" in result:
            return {
                "ok": True,
                "message": "OK",
                "auth": result["idToken"],
                "refresh_token": result.get("refreshToken", ""),
                "firebase_uid": result.get("localId", ""),
            }
        err = "INVALID_CREDENTIALS"
        try:
            if isinstance(result.get("error"), dict):
                err = str(result["error"].get("message", "INVALID_CREDENTIALS"))
            elif isinstance(result.get("error"), str):
                err = result["error"]
        except Exception:
            pass
        return {"ok": False, "message": err.upper()[:80]}

    def register(self, email: str, password: str) -> Dict[str, Any]:
        email = (email or "").strip()
        password = password or ""
        if not email or "@" not in email or "." not in email.split("@")[-1]:
            return {"ok": False, "message": "INVALID_EMAIL"}
        if len(password) < 6:
            return {"ok": False, "message": "WEAK_PASSWORD"}
        url = f"https://identitytoolkit.googleapis.com/v1/accounts:signUp?key={FK}"
        payload = {"email": email, "password": password, "returnSecureToken": True, "clientType": "CLIENT_TYPE_ANDROID"}
        result = self._post(url, payload, GAME_HEADERS)
        if result.get("ok") is False:
            return {"ok": False, "message": result.get("message", "CONNECTION FAILED")}
        if "idToken" in result:
            return {
                "ok": True,
                "message": "OK",
                "auth": result["idToken"],
                "refresh_token": result.get("refreshToken", ""),
                "firebase_uid": result.get("localId", ""),
            }
        err = "REGISTRATION_FAILED"
        try:
            if isinstance(result.get("error"), dict):
                err = str(result["error"].get("message", "FAILED"))
            elif isinstance(result.get("error"), str):
                err = result["error"]
        except Exception:
            pass
        return {"ok": False, "message": err.upper()[:80]}

    def _refresh(self, uid: int) -> Tuple[bool, str]:
        td = self.get_token_data(uid)
        if not td:
            return False, "NO_TOKEN"
        rt, em, pw = td.get("refresh_token"), td.get("email"), td.get("password")
        if rt:
            res = self._post(
                f"https://securetoken.googleapis.com/v1/token?key={FK}",
                {"grant_type": "refresh_token", "refresh_token": rt},
                {"Content-Type": "application/json"},
            )
            if res.get("id_token"):
                self.update_token(uid, res["id_token"], res.get("refresh_token", rt))
                return True, "OK"
        if em and pw:
            res = self.login(em, pw)
            if res.get("ok"):
                self.save_token(uid, res["auth"], em, pw, res.get("refresh_token", ""), res.get("firebase_uid", ""))
                return True, "OK"
        return False, "REFRESH_FAILED"

    def get_auth(self, uid: int) -> Tuple[bool, str, str]:
        if self.is_expired(uid):
            ok, msg = self._refresh(uid)
            if not ok:
                return False, msg, ""
        td = self.get_token_data(uid)
        if td and td.get("auth_token"):
            return True, "OK", td.get("auth_token")
        return False, "NO_TOKEN", ""

    def load(self, uid: int, force: bool = False) -> bool:
        td = self.get_token_data(uid)
        if not td:
            return False
        if not force and self._ck(uid) in self.cache:
            return True
        ok, _, auth = self.get_auth(uid)
        if not ok:
            return False
        res = self._post(LOAD_URL, {"data": None}, {**GAME_HEADERS, "Authorization": f"Bearer {auth}"})
        if res.get("ok") is False or not res.get("result"):
            return False
        dec = decrypt_player_record(res["result"], td.get("firebase_uid", ""), td.get("password", ""), td.get("email", ""))
        if dec.get("success") and dec.get("record"):
            self.set_record(uid, dec["record"], td.get("email", ""))
            return True
        return False

    def _ok(self, value: Any) -> bool:
        if value in (1, True, "1"):
            return True
        if value in (0, False, None, "0"):
            return False
        if isinstance(value, str):
            try:
                return self._ok(json.loads(value.strip()))
            except Exception:
                return False
        if isinstance(value, dict):
            for k in ("result", "ok", "success"):
                if k in value:
                    return self._ok(value[k])
        return False

    def _send(self, auth: str, record: Dict[str, Any], fuid: str, original: Optional[Dict[str, Any]] = None, force_fields: Optional[set] = None) -> Tuple[bool, str]:
        if not fuid:
            return False, "NO_FIREBASE_UID"
        try:
            payload = build_payload(record, fuid, original, force_fields=force_fields)
            res = self._post(
                SAVE_URL,
                {"data": {"data": payload, "deviceId": fuid[:8]}},
                {
                    **GAME_HEADERS,
                    "Authorization": f"Bearer {auth}",
                    "Connection": "Keep-Alive",
                    "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 12; Pixel 6 Build/SD1A.210817.036)",
                },
            )
            if res.get("ok") is False:
                return False, res.get("message", "API TIMEOUT")
            if res and self._ok(res):
                return True, "OK"
            return False, "SAVE-FAILED"
        except Exception as e:
            return False, str(e)


cpm_client = SyncCPMClient()


def cpm1_ios_headers(token: str) -> Dict[str, str]:
    return {
        "accept": "*/*",
        "authorization": f"Bearer {token}",
        "content-type": "application/json; charset=utf-8",
        "user-agent": "CarParking/265 CFNetwork/3860.600.12 Darwin/25.5.0",
        "x-client-platform": "IOS",
        "x-client-version": "4.9.10",
        "x-client-deviceid": "WEB-CLIENT-CPM1",
        "x-request-nonce": "web-nonce-cpm1",
        "x-unity-version": "2022.3.62f2",
        "accept-encoding": "gzip",
        "connection": "Keep-Alive",
    }


def cpm1_fetch_cars_v2(token: str) -> Dict[str, Any]:
    try:
        resp = http_session.post(CPM_CARS_FETCH_URL, json={"data": ""}, headers=cpm1_ios_headers(token), timeout=12)
        if resp.status_code < 200 or resp.status_code >= 300:
            return {"success": False, "error": f"HTTP {resp.status_code}", "status": resp.status_code, "cars": []}
        parsed = resp.json() if resp.text else {}
        if isinstance(parsed, str):
            try:
                parsed = json.loads(parsed)
            except Exception:
                pass
        raw_result = None
        if isinstance(parsed, dict):
            if parsed.get("result") is not None:
                raw_result = parsed["result"]
            elif isinstance(parsed.get("data"), dict) and parsed["data"].get("result") is not None:
                raw_result = parsed["data"]["result"]
        if raw_result is None:
            return {"success": True, "cars": []}
        cars = []
        try:
            cars = json.loads(raw_result)
        except Exception:
            m = re.search(r"\[\s*\{[\s\S]*\}\s*\]", str(raw_result))
            if m:
                try:
                    cars = json.loads(m.group(0))
                except Exception:
                    pass
        return {"success": True, "cars": cars if isinstance(cars, list) else []}
    except Exception as e:
        return {"success": False, "error": str(e), "cars": []}


def _rand_gmail() -> str:
    n = random.randint(8, 12)
    name = "".join(random.choice(string.ascii_letters) for _ in range(n))
    name = "".join(c.upper() if random.random() < 0.35 else c.lower() for c in name)
    digits = str(random.randint(10, 9999))
    return name + digits + "@gmail.com"


def _rand_password() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(random.choice(alphabet) for _ in range(random.randint(10, 14)))


def verify_and_prepare_account(email: str, password: str, src_record: Dict[str, Any]) -> Tuple[bool, str]:
    reg = cpm_client.register(email, password)
    if reg.get("ok") and reg.get("auth"):
        fuid = reg.get("firebase_uid", "")
        auth = reg.get("auth", "")
        uid_hash = abs(hash(email)) % (10**9)
        cpm_client.save_token(uid_hash, auth, email, password, reg.get("refresh_token", ""), fuid)
        blank = {
            "Name": "Player",
            "money": min(int(src_record.get("money") or 25000), MAX_MONEY) if isinstance(src_record, dict) else 25000,
            "coin": min(int(src_record.get("coin") or 0), MAX_COIN) if isinstance(src_record, dict) else 0,
            "localID": str(random.randint(1000000, 9999999)).zfill(8),
            "allData": '{"cars":[]}',
        }
        if fuid and auth:
            cpm_client._send(auth, blank, fuid)
        return True, "complete"

    lr = cpm_client.login(email, password)
    if lr.get("ok") and lr.get("auth"):
        load_resp = cpm_client._post(
            LOAD_URL,
            {"data": None},
            {**GAME_HEADERS, "Authorization": f"Bearer {lr['auth']}"},
            timeout=10,
        )
        if load_resp.get("ok") is not False:
            return True, "complete"

    return False, "faile"


def run_web_bulk_clone_with_check(src_email: str, src_password: str, count: int) -> Dict[str, Any]:
    count = max(1, int(count))
    login_src = cpm_client.login(src_email, src_password)
    if not login_src.get("ok") or not login_src.get("auth"):
        return {
            "ok": False,
            "error": f"La cuenta origen no funciona ({login_src.get('message', 'error de autenticación')}).",
        }

    src_uid_hash = abs(hash(src_email)) % (10**9)
    cpm_client.save_token(
        src_uid_hash,
        login_src["auth"],
        src_email,
        src_password,
        login_src.get("refresh_token", ""),
        login_src.get("firebase_uid", ""),
    )
    cpm_client.load(src_uid_hash, force=True)
    src_record = cpm_client.get_record(src_uid_hash, src_email) or {}
    _ = cpm1_fetch_cars_v2(login_src["auth"])

    used_emails = {src_email.lower()}
    candidates: List[Tuple[int, str, str]] = []
    for i in range(1, count + 1):
        em = _rand_gmail()
        while em.lower() in used_emails:
            em = _rand_gmail()
        used_emails.add(em.lower())
        pw = _rand_password()
        candidates.append((i, em, pw))

    results_map: Dict[int, str] = {}
    cuentas_generadas = len(candidates)
    cuentas_funcionales = 0
    cuentas_fallidas = 0

    def _worker(item: Tuple[int, str, str]) -> Tuple[int, str, str, str]:
        idx, em, pw = item
        ok_acc, status = verify_and_prepare_account(em, pw, src_record)
        return idx, em, pw, ("complete" if ok_acc and status == "complete" else "faile")

    max_workers = min(8, max(1, count))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_worker, item) for item in candidates]
        for fut in as_completed(futs):
            idx, em, pw, status = fut.result()
            if status == "complete":
                cuentas_funcionales += 1
            else:
                cuentas_fallidas += 1
            results_map[idx] = f"{idx}|{em}|{pw}|{status}"

    lines = [results_map[i] for i in range(1, count + 1)]
    return {
        "ok": True,
        "filename": f"cpm1_bulkclone_{count}.txt",
        "duplicadas": count,
        "cuentas_para_duplicar": count,
        "cuentas_generadas": cuentas_generadas,
        "cuentas_fallidas": cuentas_fallidas,
        "cuentas_funcionales": cuentas_funcionales,
        "batch_rate": "2000 cuentas cada 40 minutos",
        "lines": lines,
        "file_content": "\n".join(lines),
    }
