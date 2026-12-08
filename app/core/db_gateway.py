"""Unico ponto de contato com o banco PostgreSQL (contas, admins e visitas).

As contas continuam na tabela `auth.users` copiada do Supabase: a senha fica em
`encrypted_password` (bcrypt) e o nome em `raw_user_meta_data->>'name'`. Por isso
os usuarios existentes entram com a mesma senha de antes.

A sessao e um token assinado com SECRET_KEY (itsdangerous). O mesmo token vai no
corpo da resposta (o frontend usa como Bearer) e num cookie HttpOnly.

Funcoes sincronas: o FastAPI as executa em threadpool. Erros do banco nunca vazam
ao cliente: viram `GatewayError` com um codigo estavel (chave i18n do frontend).
"""
import hashlib
import json
import threading
import time
import uuid

import bcrypt
import psycopg
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.core import config

_USER_CACHE_TTL = 30
_USER_CACHE_MAX = 2048
# Hash qualquer para gastar o mesmo tempo quando o e-mail nao existe.
_DUMMY_HASH = bcrypt.hashpw(b"pvbtcalc-dummy", bcrypt.gensalt(10))


class GatewayError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


# --- conexao -----------------------------------------------------------------

_pool: ConnectionPool | None = None
_pool_lock = threading.Lock()


def _get_pool() -> ConnectionPool:
    global _pool
    if not config.DATABASE_URL:
        raise GatewayError(503, "auth.err_server_unavailable")
    with _pool_lock:
        if _pool is None:
            _pool = ConnectionPool(
                config.DATABASE_URL, min_size=1, max_size=config.DB_POOL_MAX,
                kwargs={"row_factory": dict_row, "connect_timeout": 10},
                open=False, check=ConnectionPool.check_connection,
            )
            _pool.open(wait=False)
    return _pool


def close_pool() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.close()
            _pool = None


def _query(sql: str, params=(), *, fetch: str = "all"):
    try:
        with _get_pool().connection(timeout=10) as conn:
            cur = conn.execute(sql, params)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            return None
    except GatewayError:
        raise
    except psycopg.errors.UniqueViolation:
        raise GatewayError(409, "auth.err_email_in_use")
    except Exception:
        import traceback
        traceback.print_exc()
        raise GatewayError(503, "auth.err_server_unavailable")


# --- tokens --------------------------------------------------------------------

def _serializer(kind: str) -> URLSafeTimedSerializer:
    if not config.SECRET_KEY:
        raise GatewayError(503, "auth.err_server_unavailable")
    return URLSafeTimedSerializer(config.SECRET_KEY, salt=f"pvbtcalc-{kind}")


def _make_token(kind: str, user_id: str) -> str:
    return _serializer(kind).dumps({"uid": user_id})


def _read_token(kind: str, token: str, max_age: int) -> str | None:
    try:
        data = _serializer(kind).loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None
    uid = data.get("uid") if isinstance(data, dict) else None
    return uid if isinstance(uid, str) and uid else None


# --- usuarios --------------------------------------------------------------------

# A copia de auth.users pode nao ter todas as colunas do Supabase. So id, email e
# encrypted_password sao obrigatorias; as demais sao usadas se existirem.
_users_cols: frozenset[str] | None = None


def _cols() -> frozenset[str]:
    global _users_cols
    if _users_cols is None:
        rows = _query(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'auth' AND table_name = 'users'"
        )
        if rows:  # nao guarda resultado vazio (tabela inacessivel): tenta de novo depois
            _users_cols = frozenset(r["column_name"] for r in rows)
            print(f"auth.users: colunas encontradas = {sorted(_users_cols)}")
        return frozenset(r["column_name"] for r in rows)
    return _users_cols


def _name_sql(cols: frozenset[str], alias: str = "") -> str:
    for meta in ("raw_user_meta_data", "user_metadata"):
        if meta in cols:
            return f"({alias}{meta}::jsonb ->> 'name')"
    return f"{alias}name::text" if "name" in cols else "NULL::text"


def _opt(col: str, cols: frozenset[str], cast: str = "timestamptz") -> str:
    return f"{col}" if col in cols else f"NULL::{cast}"


def is_admin(user_id: str) -> bool:
    """Admin = linha em public.admins. Falha de consulta => nao admin."""
    if not user_id:
        return False
    try:
        row = _query("SELECT 1 AS ok FROM public.admins WHERE user_id::text = %s LIMIT 1", (user_id,), fetch="one")
    except GatewayError:
        return False
    return row is not None


def _grant_admin(user_id: str) -> None:
    # NOT EXISTS em vez de ON CONFLICT: a copia de public.admins pode nao ter PK.
    _query(
        """INSERT INTO public.admins (user_id)
           SELECT %s::uuid WHERE NOT EXISTS (SELECT 1 FROM public.admins WHERE user_id::text = %s)""",
        (user_id, user_id), fetch="none",
    )


def _ensure_bootstrap(row: dict) -> None:
    """Conta listada em config.BOOTSTRAP_ADMINS vira admin ao entrar/cadastrar."""
    if (row.get("email") or "").lower() in config.BOOTSTRAP_ADMINS:
        try:
            _grant_admin(row["id"])
        except GatewayError:
            pass  # nao impede o login


def ensure_bootstrap_admins() -> None:
    if not config.BOOTSTRAP_ADMINS:
        return
    rows = _query(
        "SELECT id::text AS id, email FROM auth.users WHERE lower(email) = ANY(%s)",
        (list(config.BOOTSTRAP_ADMINS),),
    )
    for row in rows:
        _grant_admin(row["id"])


def _profile(row: dict) -> dict:
    email = row.get("email") or ""
    return {"id": row["id"], "email": email, "name": row.get("name") or email, "is_admin": is_admin(row["id"])}


def _load_user(user_id: str) -> dict | None:
    row = _query(
        f"SELECT id::text AS id, email, {_name_sql(_cols())} AS name FROM auth.users WHERE id::text = %s",
        (user_id,), fetch="one",
    )
    return _profile(row) if row else None


def _session(user: dict) -> dict:
    return {
        "access_token": _make_token("access", user["id"]),
        "refresh_token": _make_token("refresh", user["id"]),
        "expires_in": config.ACCESS_TOKEN_TTL,
        "user": user,
    }


def _check_password(password: str, hashed: str | None) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), (hashed or "").encode() or _DUMMY_HASH)
    except ValueError:
        # Conta sem senha (ex.: login social) ou hash invalido.
        return False


def sign_up(email: str, password: str, name: str) -> dict:
    cols = _cols()
    exists = _query("SELECT 1 AS ok FROM auth.users WHERE lower(email) = lower(%s) LIMIT 1", (email,), fetch="one")
    if exists:
        raise GatewayError(409, "auth.err_email_in_use")
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(10)).decode()
    fields = {"id": ("%s", str(uuid.uuid4())), "email": ("lower(%s)", email), "encrypted_password": ("%s", hashed)}
    meta = next((m for m in ("raw_user_meta_data", "user_metadata") if m in cols), None)
    if meta:
        fields[meta] = ("%s::jsonb", json.dumps({"name": name}))
    elif "name" in cols:
        fields["name"] = ("%s", name)
    for col in ("email_confirmed_at", "created_at", "updated_at"):
        if col in cols:
            fields[col] = ("now()", None)
    names = ", ".join(fields)
    values = ", ".join(v[0] for v in fields.values())
    params = tuple(v[1] for v in fields.values() if v[0] != "now()")
    row = _query(
        f"INSERT INTO auth.users ({names}) VALUES ({values}) RETURNING id::text AS id, email, {_name_sql(cols)} AS name",
        params, fetch="one",
    )
    _ensure_bootstrap(row)
    return {"confirm_email": False, "session": _session(_profile(row))}


def sign_in(email: str, password: str) -> dict:
    cols = _cols()
    row = _query(
        f"""SELECT id::text AS id, email, encrypted_password, {_name_sql(cols)} AS name,
                   {_opt("email_confirmed_at", cols)} AS email_confirmed_at
            FROM auth.users WHERE lower(email) = lower(%s) LIMIT 1""",
        (email,), fetch="one",
    )
    if not _check_password(password, row and row.get("encrypted_password")) or row is None:
        raise GatewayError(401, "auth.err_invalid_credentials")
    if "email_confirmed_at" in cols and row.get("email_confirmed_at") is None:
        raise GatewayError(403, "auth.err_email_not_confirmed")
    if "last_sign_in_at" in cols:
        try:
            _query("UPDATE auth.users SET last_sign_in_at = now() WHERE id::text = %s", (row["id"],), fetch="none")
        except GatewayError:
            pass  # so informativo: nao impede o login
    _ensure_bootstrap(row)
    return _session(_profile(row))


def refresh(refresh_token: str) -> dict:
    uid = _read_token("refresh", refresh_token, config.SESSION_TTL)
    user = _load_user(uid) if uid else None
    if user is None:
        raise GatewayError(401, "auth.err_session_expired")
    return _session(user)


_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def sign_out(access_token: str) -> None:
    with _cache_lock:
        _cache.pop(_digest(access_token), None)


def get_user(token: str, *, kind: str = "access") -> dict | None:
    """Valida a assinatura/validade do token e confirma que a conta ainda existe.
    Resultado em cache curto para nao consultar o banco a cada requisicao."""
    max_age = config.ACCESS_TOKEN_TTL if kind == "access" else config.SESSION_TTL
    uid = _read_token(kind, token, max_age)
    if not uid:
        return None
    key, now = _digest(f"{kind}:{token}"), time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    user = _load_user(uid)
    if user is None:
        return None
    with _cache_lock:
        if len(_cache) >= _USER_CACHE_MAX:
            _cache.clear()
        _cache[key] = (now + _USER_CACHE_TTL, user)
    return user


# --- visitas / painel admin -------------------------------------------------------

def log_visit(user: dict) -> None:
    _query(
        "INSERT INTO public.visits (user_id, name, email) VALUES (%s, %s, %s)",
        (user["id"], user["name"], user["email"]), fetch="none",
    )


def list_visits(limit: int = 10000) -> list[dict]:
    return _query(
        """SELECT id, user_id::text AS user_id, name, email, visited_at
           FROM public.visits ORDER BY visited_at DESC LIMIT %s""",
        (int(limit),),
    )


def list_users(limit: int = 20000) -> list[dict]:
    """Contas cadastradas; so o necessario para o painel."""
    cols = _cols()
    order = "created_at" if "created_at" in cols else "email"
    rows = _query(
        f"""SELECT id::text AS user_id, email, {_name_sql(cols)} AS name,
                   {_opt("created_at", cols)} AS created_at, {_opt("last_sign_in_at", cols)} AS last_sign_in_at
            FROM auth.users ORDER BY {order} LIMIT %s""",
        (int(limit),),
    )
    return [
        {
            "user_id": r["user_id"], "name": r.get("name") or r.get("email") or "",
            "email": r.get("email") or "", "created_at": r.get("created_at"),
            "last_sign_in_at": r.get("last_sign_in_at"),
        }
        for r in rows
    ]


def list_admins() -> list[dict]:
    cols = _cols()
    rows = _query(
        f"""SELECT a.user_id::text AS user_id, u.email, {_name_sql(cols, "u.")} AS name
            FROM public.admins a LEFT JOIN auth.users u ON u.id::text = a.user_id::text
            ORDER BY u.email"""
    )
    return [
        {
            "user_id": r["user_id"], "email": r.get("email") or "",
            "name": r.get("name") or r.get("email") or "",
            "fixed": (r.get("email") or "").lower() in config.BOOTSTRAP_ADMINS,
        }
        for r in rows
    ]


def add_admin(email: str) -> dict:
    row = _query(
        "SELECT id::text AS id, email FROM auth.users WHERE lower(email) = lower(%s) LIMIT 1",
        (email.strip(),), fetch="one",
    )
    if row is None:
        raise GatewayError(404, "admin.err_user_not_found")
    _grant_admin(row["id"])
    with _cache_lock:
        _cache.clear()  # o is_admin em cache muda
    return {"user_id": row["id"], "email": row["email"]}


def remove_admin(user_id: str, by_user_id: str) -> None:
    if user_id == by_user_id:
        raise GatewayError(400, "admin.err_remove_self")
    row = _query("SELECT email FROM auth.users WHERE id::text = %s", (user_id,), fetch="one")
    if row and (row.get("email") or "").lower() in config.BOOTSTRAP_ADMINS:
        raise GatewayError(400, "admin.err_remove_fixed")
    _query("DELETE FROM public.admins WHERE user_id::text = %s", (user_id,), fetch="none")
    with _cache_lock:
        _cache.clear()


# --- tour guiado (onboarding) --------------------------------------------------------

TOUR_TRACKS = ("linear", "radial", "export")
_onboarding_ready = False


def ensure_onboarding_table() -> None:
    """Cria public.user_onboarding na primeira vez. Nessa criacao, todo usuario que ja
    existe recebe as tres trilhas como concluidas: o tour so abre sozinho para quem se
    cadastrar depois."""
    global _onboarding_ready
    if _onboarding_ready:
        return
    try:
        with _get_pool().connection(timeout=10) as conn:
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(724001)")
                existed = conn.execute(
                    "SELECT to_regclass('public.user_onboarding') IS NOT NULL AS ok"
                ).fetchone()["ok"]
                if not existed:
                    conn.execute(
                        """CREATE TABLE public.user_onboarding (
                               user_id text NOT NULL,
                               track text NOT NULL,
                               completed_at timestamptz NOT NULL DEFAULT now(),
                               PRIMARY KEY (user_id, track))"""
                    )
                    conn.execute(
                        """INSERT INTO public.user_onboarding (user_id, track)
                           SELECT u.id::text, t.track FROM auth.users u
                           CROSS JOIN unnest(%s::text[]) AS t(track)""",
                        (list(TOUR_TRACKS),),
                    )
        _onboarding_ready = True
    except GatewayError:
        raise
    except Exception:
        import traceback
        traceback.print_exc()
        raise GatewayError(503, "auth.err_server_unavailable")


def get_onboarding(user_id: str) -> dict:
    ensure_onboarding_table()
    rows = _query(
        "SELECT track, completed_at FROM public.user_onboarding WHERE user_id = %s", (user_id,)
    )
    done = {r["track"]: r["completed_at"] for r in rows}
    return {t: done.get(t) for t in TOUR_TRACKS}


def mark_onboarding(user_id: str, track: str) -> None:
    ensure_onboarding_table()
    _query(
        """INSERT INTO public.user_onboarding (user_id, track) VALUES (%s, %s)
           ON CONFLICT (user_id, track) DO NOTHING""",
        (user_id, track), fetch="none",
    )
