import os
import json
import hmac
import hashlib
import secrets
import logging
import smtplib
import threading
from email.message import EmailMessage
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("gold.auth.db")

class BancoIndisponivelError(RuntimeError):
    """PostgreSQL inacessível ou não configurado. O serviço falha com 503 sem criar SQLite."""


class _PooledConnection:
    """Proxy leve de conexão psycopg que devolve a conexão ao pool no .close()."""

    def __init__(self, pool: Any, conn: Any):
        self._pool = pool
        self._conn = conn
        self._closed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def __enter__(self) -> "_PooledConnection":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if exc_type is not None:
            try:
                self._conn.rollback()
            except Exception:
                pass
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._conn.rollback()
        except Exception:
            pass
        try:
            self._pool.putconn(self._conn)
        except Exception:
            try:
                self._conn.close()
            except Exception:
                pass


_pg_pool: Any = None
_pg_pool_lock = threading.Lock()
_pg_pool_failed = False


def get_database_url() -> str:
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url.startswith(("postgresql://", "postgres://")):
        raise BancoIndisponivelError(
            "DATABASE_URL não configurada ou inválida (esperado postgresql://...). "
            "Defina a variável no Coolify apontando para o PostgreSQL."
        )
    return url


def is_postgres_url(url: str) -> bool:
    return url.startswith(("postgresql://", "postgres://"))


def _get_or_create_pg_pool(url: str) -> Any:
    global _pg_pool, _pg_pool_failed
    if _pg_pool is not None:
        return _pg_pool
    if _pg_pool_failed:
        return None
    with _pg_pool_lock:
        if _pg_pool is not None:
            return _pg_pool
        if _pg_pool_failed:
            return None
        try:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
            pool = ConnectionPool(
                conninfo=url,
                min_size=1,
                max_size=12,
                timeout=5,
                kwargs={"row_factory": dict_row, "connect_timeout": 5},
                open=True,
            )
            _pg_pool = pool
            logger.info("[DB] Pool de conexões PostgreSQL inicializado (min=1, max=12).")
            return _pg_pool
        except ImportError:
            _pg_pool_failed = True
            return None
        except Exception as e:
            logger.warning(f"[DB] Falha ao inicializar pool PostgreSQL ({e}).")
            _pg_pool_failed = True
            return None


def close_db_pool() -> None:
    global _pg_pool
    with _pg_pool_lock:
        if _pg_pool is not None:
            try:
                _pg_pool.close()
            except Exception:
                pass
            _pg_pool = None


def get_connection():
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url.startswith(("postgresql://", "postgres://")):
        if (os.getenv("ENV") or "").lower() == "production":
            raise BancoIndisponivelError(
                "DATABASE_URL não configurada ou inválida (esperado postgresql://...). "
                "Defina a variável no Coolify apontando para o PostgreSQL."
            )
        import sqlite3
        conn = sqlite3.connect("auth_local.db")
        conn.row_factory = sqlite3.Row
        return conn, False

    pool = _get_or_create_pg_pool(url)
    if pool is not None:
        try:
            conn = pool.getconn(timeout=5)
            return _PooledConnection(pool, conn), True
        except Exception as e:
            logger.warning(f"[DB] Falha ao obter conexão do pool ({e}), tentando conexão direta...")

    try:
        import psycopg
        from psycopg.rows import dict_row
        conn = psycopg.connect(url, row_factory=dict_row, connect_timeout=5)
        return conn, True
    except psycopg.Error as e:
        logger.error(f"[DB] PostgreSQL inacessível: {e}")
        raise BancoIndisponivelError(f"[DB] PostgreSQL inacessível: {e}") from e


def verificar_conexao() -> Dict[str, Any]:
    """Usado pelo /api/health: confirma que o PostgreSQL responde e informa o banco e total de usuários."""
    conn, _ = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT current_database() AS banco, (SELECT COUNT(*) FROM schema_auth.usuarios) AS total_usuarios;")
        row = cur.fetchone()
        return {"engine": "postgresql", "database": row["banco"], "total_usuarios": row["total_usuarios"]}
    finally:
        conn.close()

def hash_password(password: str, salt: Optional[str] = None) -> str:
    if not salt:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        210000
    )
    return f"pbkdf2_sha256$210000${salt}${dk.hex()}"

def verify_password(password: str, stored_hash: str) -> bool:
    try:
        parts = stored_hash.split("$")
        if len(parts) != 4:
            return False
        _, iterations, salt, hash_hex = parts
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            int(iterations)
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False

def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()

def gerar_senha_temporaria() -> str:
    """Gera uma senha temporária amigável para digitação, mas segura (ex: Gold@4829)."""
    digitos = "".join(secrets.choice("23456789") for _ in range(4))
    sufixo = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(2))
    return f"Gold@{digitos}{sufixo}"

_initialized = False

def ensure_db_initialized():
    global _initialized
    if not _initialized:
        init_db()
        _initialized = True

DEFAULT_ROLES = [
    {
        "codigo": "TI",
        "nome": "TI",
        "descricao": "Acesso completo aos sistemas e visualização técnica.",
        "permissoes": ["*"],
        "apps_padrao": ["*"],
        "is_system": True
    },
    {
        "codigo": "ADMINISTRATIVO",
        "nome": "Administrativo",
        "descricao": "Gestão operacional ampla, visualização e edição de leads da equipe, carteira e cotações.",
        "permissoes": [
            "leads.view_all",
            "leads.edit",
            "cotador.use",
            "cotador.export",
            "carteira.view",
            "carteira.edit"
        ],
        "apps_padrao": ["painel-vendedor", "cotador-web", "carteira", "gold-auth"],
        "is_system": False
    },
    {
        "codigo": "VENDAS",
        "nome": "Vendas",
        "descricao": "Atendimento diário, negociação de leads próprios e emissão de cotações.",
        "permissoes": [
            "leads.view",
            "leads.edit",
            "cotador.use",
            "cotador.export"
        ],
        "apps_padrao": ["painel-vendedor", "cotador-web", "clicksign", "site-gold"],
        "is_system": False
    }
]

def init_db():
    conn, is_pg = get_connection()
    cur = conn.cursor()
    logger.info("Inicializando schema_auth com PostgreSQL isolado...")

    if is_pg:
        cur.execute("""
            CREATE SCHEMA IF NOT EXISTS schema_auth;

            CREATE TABLE IF NOT EXISTS schema_auth.cargos (
                id SERIAL PRIMARY KEY,
                codigo VARCHAR(50) UNIQUE NOT NULL,
                nome VARCHAR(100) NOT NULL,
                descricao TEXT,
                permissoes JSONB DEFAULT '[]'::jsonb,
                apps_padrao JSONB DEFAULT '[]'::jsonb,
                is_system BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS schema_auth.usuarios (
                id SERIAL PRIMARY KEY,
                nome VARCHAR(255) NOT NULL,
                email VARCHAR(255) UNIQUE NOT NULL,
                senha_hash TEXT NOT NULL,
                cargo VARCHAR(50) NOT NULL DEFAULT 'VENDEDOR',
                apps_permitidos JSONB DEFAULT '["painel-vendedor", "gold-db-api", "cotador-web"]'::jsonb,
                permissoes_extras JSONB DEFAULT '[]'::jsonb,
                ativo BOOLEAN DEFAULT TRUE,
                precisa_trocar_senha BOOLEAN DEFAULT FALSE,
                ultimo_login TIMESTAMPTZ,
                created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS precisa_trocar_senha BOOLEAN DEFAULT FALSE;

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS em_ferias BOOLEAN DEFAULT FALSE;

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS receber_copia_clicksign BOOLEAN DEFAULT FALSE;

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS ferias_inicio DATE;

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS ferias_retorno DATE;

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS ultimo_lead_em TIMESTAMPTZ;

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS telefone VARCHAR(50);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS data_nascimento DATE;

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS cpf VARCHAR(20);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS apelido VARCHAR(120);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS genero VARCHAR(50);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS cidade VARCHAR(120);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS uf VARCHAR(10);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS bairro VARCHAR(120);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS modelo_trabalho VARCHAR(50);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS escolaridade VARCHAR(100);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS curso VARCHAR(150);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS estuda_atualmente BOOLEAN;

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS certificacoes TEXT;

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS data_admissao DATE;

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS setor VARCHAR(100);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS gestor_direto VARCHAR(150);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS tipo_vinculo VARCHAR(60);

            ALTER TABLE schema_auth.usuarios
            ADD COLUMN IF NOT EXISTS unidade VARCHAR(120);

            CREATE TABLE IF NOT EXISTS schema_auth.sessoes (
                id SERIAL PRIMARY KEY,
                usuario_id INTEGER REFERENCES schema_auth.usuarios(id) ON DELETE CASCADE,
                token_hash VARCHAR(128) UNIQUE NOT NULL,
                ip VARCHAR(64),
                user_agent TEXT,
                expires_at TIMESTAMPTZ NOT NULL,
                created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS schema_auth.auditoria (
                id BIGSERIAL PRIMARY KEY,
                usuario_id INTEGER,
                usuario_nome VARCHAR(255),
                usuario_email VARCHAR(255),
                usuario_cargo VARCHAR(50),
                app VARCHAR(100),
                acao VARCHAR(120) NOT NULL,
                metodo VARCHAR(20),
                rota TEXT,
                detalhes JSONB DEFAULT '{}'::jsonb,
                ip VARCHAR(64),
                created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS schema_auth.configuracoes (
                chave VARCHAR(100) PRIMARY KEY,
                valor TEXT,
                updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS schema_auth.recuperacao_senha (
                id SERIAL PRIMARY KEY,
                usuario_id INTEGER REFERENCES schema_auth.usuarios(id) ON DELETE CASCADE,
                token_hash VARCHAR(128) UNIQUE NOT NULL,
                ip VARCHAR(64),
                usado BOOLEAN DEFAULT FALSE,
                expires_at TIMESTAMPTZ NOT NULL,
                created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_auth_recup_token ON schema_auth.recuperacao_senha(token_hash);
            CREATE INDEX IF NOT EXISTS idx_auth_sessoes_token ON schema_auth.sessoes(token_hash);
            CREATE INDEX IF NOT EXISTS idx_auth_auditoria_created ON schema_auth.auditoria(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_auth_auditoria_email ON schema_auth.auditoria(usuario_email);
        """)
    else:
        cur.executescript("""
            CREATE TABLE IF NOT EXISTS auth_cargos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                codigo TEXT UNIQUE NOT NULL,
                nome TEXT NOT NULL,
                descricao TEXT,
                permissoes TEXT DEFAULT '[]',
                apps_padrao TEXT DEFAULT '[]',
                is_system INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS auth_usuarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nome TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                senha_hash TEXT NOT NULL,
                cargo TEXT NOT NULL DEFAULT 'VENDEDOR',
                apps_permitidos TEXT DEFAULT '["painel-vendedor", "gold-db-api", "cotador-web"]',
                permissoes_extras TEXT DEFAULT '[]',
                ativo INTEGER DEFAULT 1,
                precisa_trocar_senha INTEGER DEFAULT 0,
                ultimo_login TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS auth_sessoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usuario_id INTEGER NOT NULL,
                token_hash TEXT UNIQUE NOT NULL,
                ip TEXT,
                user_agent TEXT,
                expires_at TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS auth_auditoria (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usuario_id INTEGER,
                usuario_nome TEXT,
                usuario_email TEXT,
                usuario_cargo TEXT,
                app TEXT,
                acao TEXT NOT NULL,
                metodo TEXT,
                rota TEXT,
                detalhes TEXT DEFAULT '{}',
                ip TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS auth_configuracoes (
                chave TEXT PRIMARY KEY,
                valor TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS auth_recuperacao_senha (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usuario_id INTEGER NOT NULL,
                token_hash TEXT UNIQUE NOT NULL,
                ip TEXT,
                usado INTEGER DEFAULT 0,
                expires_at TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_auth_recup_token ON auth_recuperacao_senha(token_hash);
            CREATE INDEX IF NOT EXISTS idx_auth_sessoes_token ON auth_sessoes(token_hash);
            CREATE INDEX IF NOT EXISTS idx_auth_auditoria_created ON auth_auditoria(created_at DESC);
        """)
        try:
            cur.execute("ALTER TABLE auth_usuarios ADD COLUMN precisa_trocar_senha INTEGER DEFAULT 0;")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE auth_usuarios ADD COLUMN ferias_inicio TEXT;")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE auth_usuarios ADD COLUMN ferias_retorno TEXT;")
        except Exception:
            pass
        for col_name in [
            "telefone", "data_nascimento", "cpf",
            "apelido", "genero", "cidade", "uf", "bairro", "modelo_trabalho",
            "escolaridade", "curso", "certificacoes",
            "data_admissao", "setor", "gestor_direto", "tipo_vinculo", "unidade"
        ]:
            try:
                cur.execute(f"ALTER TABLE auth_usuarios ADD COLUMN {col_name} TEXT;")
            except Exception:
                pass
        try:
            cur.execute("ALTER TABLE auth_usuarios ADD COLUMN estuda_atualmente INTEGER;")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE auth_usuarios ADD COLUMN receber_copia_clicksign INTEGER DEFAULT 0;")
        except Exception:
            pass

    conn.commit()

    # Seed e Upsert dos cargos padrão
    tb_cargos = "schema_auth.cargos" if is_pg else "auth_cargos"
    for r in DEFAULT_ROLES:
        if is_pg:
            from psycopg.types.json import Jsonb
            cur.execute(
                f"""
                INSERT INTO {tb_cargos} (codigo, nome, descricao, permissoes, apps_padrao, is_system)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (codigo) DO UPDATE SET
                    nome = EXCLUDED.nome,
                    descricao = EXCLUDED.descricao,
                    permissoes = EXCLUDED.permissoes,
                    apps_padrao = EXCLUDED.apps_padrao;
                """,
                (r["codigo"], r["nome"], r["descricao"], Jsonb(r["permissoes"]), Jsonb(r["apps_padrao"]), r["is_system"])
            )
        else:
            cur.execute(
                f"""
                INSERT INTO {tb_cargos} (codigo, nome, descricao, permissoes, apps_padrao, is_system)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(codigo) DO UPDATE SET
                    nome = excluded.nome,
                    descricao = excluded.descricao,
                    permissoes = excluded.permissoes,
                    apps_padrao = excluded.apps_padrao;
                """,
                (r["codigo"], r["nome"], r["descricao"], json.dumps(r["permissoes"]), json.dumps(r["apps_padrao"]), 1 if r["is_system"] else 0)
            )

    # Migração automática dos 3 usuários existentes: Gabriel (TI), Airton (ADMINISTRATIVO), Rúbia (VENDAS)
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    try:
        # Gabriel -> TI
        cur.execute(
            f"UPDATE {tb_users} SET cargo = 'TI' WHERE cargo = 'ADMIN' OR LOWER(email) LIKE '%gabriel%';"
        )
        # Airton -> ADMINISTRATIVO
        cur.execute(
            f"UPDATE {tb_users} SET cargo = 'ADMINISTRATIVO' WHERE LOWER(email) LIKE '%airton%';"
        )
        # Rúbia -> VENDAS
        cur.execute(
            f"UPDATE {tb_users} SET cargo = 'VENDAS' WHERE cargo = 'VENDEDOR' OR LOWER(email) LIKE '%rubia%';"
        )
        # Remover cargos legados antigos da tabela se não tiver mais ninguém neles
        cur.execute(f"DELETE FROM {tb_cargos} WHERE codigo IN ('ADMIN', 'SUPERVISOR', 'VENDEDOR');")
    except Exception as e:
        logger.warning(f"[DB] Aviso na sincronização de usuários/cargos legados: {e}")

    # Seed do usuário Admin Master caso não exista nenhum usuário
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    cur.execute(f"SELECT COUNT(*) as total FROM {tb_users};")
    total_users = cur.fetchone()["total"]

    if total_users == 0:
        admin_name = os.getenv("ADMIN_INITIAL_NAME", "Gabriel Gold").strip()
        admin_email = os.getenv("ADMIN_INITIAL_EMAIL", "admin@goldcorretora.com.br").strip().lower()
        admin_pass = os.getenv("ADMIN_INITIAL_PASSWORD", "Gold@2026")
        pw_hash = hash_password(admin_pass)

        if is_pg:
            from psycopg.types.json import Jsonb
            cur.execute(
                f"""
                INSERT INTO {tb_users} (nome, email, senha_hash, cargo, apps_permitidos, permissoes_extras, ativo, precisa_trocar_senha)
                VALUES (%s, %s, %s, 'TI', %s, %s, TRUE, FALSE);
                """,
                (admin_name, admin_email, pw_hash, Jsonb(["*"]), Jsonb(["*"]))
            )
        else:
            cur.execute(
                f"""
                INSERT INTO {tb_users} (nome, email, senha_hash, cargo, apps_permitidos, permissoes_extras, ativo, precisa_trocar_senha)
                VALUES (?, ?, ?, 'TI', ?, ?, 1, 0);
                """,
                (admin_name, admin_email, pw_hash, json.dumps(["*"]), json.dumps(["*"]))
            )
        logger.info(f"Usuário ADMIN inicial criado: {admin_email}")

    conn.commit()
    conn.close()

def _parse_json_field(val: Any, default: Any):
    if val is None:
        return default
    if isinstance(val, (list, dict)):
        return val
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return default
    return default

def _calcular_idade(data_nasc_str: str) -> Optional[int]:
    if not data_nasc_str:
        return None
    try:
        parts = str(data_nasc_str).split("T")[0].split("-")
        if len(parts) != 3:
            return None
        ano, mes, dia = int(parts[0]), int(parts[1]), int(parts[2])
        hoje = datetime.now(timezone.utc).date()
        idade = hoje.year - ano - ((hoje.month, hoje.day) < (mes, dia))
        return idade if 0 <= idade <= 120 else None
    except Exception:
        return None

def _calcular_tempo_casa_meses(data_adm_str: str) -> Optional[int]:
    if not data_adm_str:
        return None
    try:
        parts = str(data_adm_str).split("T")[0].split("-")
        if len(parts) != 3:
            return None
        ano, mes, dia = int(parts[0]), int(parts[1]), int(parts[2])
        hoje = datetime.now(timezone.utc).date()
        meses = (hoje.year - ano) * 12 + (hoje.month - mes)
        if hoje.day < dia:
            meses -= 1
        return max(0, meses)
    except Exception:
        return None

def _normalize_user(row: Any, is_pg: bool) -> Dict[str, Any]:
    d = dict(row)
    d.pop("senha_hash", None)
    d["apps_permitidos"] = _parse_json_field(d.get("apps_permitidos"), [])
    d["permissoes_extras"] = _parse_json_field(d.get("permissoes_extras"), [])
    d["ativo"] = bool(d.get("ativo", True))
    d["precisa_trocar_senha"] = bool(d.get("precisa_trocar_senha", False))
    d["em_ferias"] = bool(d.get("em_ferias", False))
    d["receber_copia_clicksign"] = bool(d.get("receber_copia_clicksign", False))
    d["ferias_inicio"] = str(d["ferias_inicio"]) if d.get("ferias_inicio") else None
    d["ferias_retorno"] = str(d["ferias_retorno"]) if d.get("ferias_retorno") else None
    d["ultimo_lead_em"] = d["ultimo_lead_em"].isoformat() if d.get("ultimo_lead_em") else None
    d["telefone"] = str(d["telefone"]) if d.get("telefone") else ""
    d["data_nascimento"] = str(d["data_nascimento"]) if d.get("data_nascimento") else ""
    d["cpf"] = str(d["cpf"]) if d.get("cpf") else ""

    # Etapa 2 & Etapa 4 (Perfil do Usuário)
    d["apelido"] = str(d["apelido"]).strip() if d.get("apelido") else ""
    d["genero"] = str(d["genero"]).strip() if d.get("genero") else ""
    d["cidade"] = str(d["cidade"]).strip() if d.get("cidade") else ""
    d["uf"] = str(d["uf"]).strip().upper() if d.get("uf") else ""
    d["bairro"] = str(d["bairro"]).strip() if d.get("bairro") else ""
    d["modelo_trabalho"] = str(d["modelo_trabalho"]).strip() if d.get("modelo_trabalho") else ""
    d["escolaridade"] = str(d["escolaridade"]).strip() if d.get("escolaridade") else ""
    d["curso"] = str(d["curso"]).strip() if d.get("curso") else ""
    raw_estuda = d.get("estuda_atualmente")
    d["estuda_atualmente"] = None if raw_estuda is None else bool(raw_estuda)
    d["certificacoes"] = str(d["certificacoes"]).strip() if d.get("certificacoes") else ""

    # Etapa 3 (Dados Funcionais / RH — 100% Opcionais)
    d["data_admissao"] = str(d["data_admissao"]) if d.get("data_admissao") else ""
    d["setor"] = str(d["setor"]).strip() if d.get("setor") else ""
    d["gestor_direto"] = str(d["gestor_direto"]).strip() if d.get("gestor_direto") else ""
    d["tipo_vinculo"] = str(d["tipo_vinculo"]).strip() if d.get("tipo_vinculo") else ""
    d["unidade"] = str(d["unidade"]).strip() if d.get("unidade") else ""

    # Etapa 5 (Métricas Calculadas Automaticamente)
    d["idade"] = _calcular_idade(d["data_nascimento"])
    d["tempo_casa_meses"] = _calcular_tempo_casa_meses(d["data_admissao"])
    primeiro_nome = d["nome"].strip().split()[0] if d.get("nome") and d["nome"].strip() else "Colaborador"
    d["nome_exibicao"] = d["apelido"] or primeiro_nome
    return d

def _normalize_role(row: Any) -> Dict[str, Any]:
    d = dict(row)
    d["permissoes"] = _parse_json_field(d.get("permissoes"), [])
    d["apps_padrao"] = _parse_json_field(d.get("apps_padrao"), [])
    d["is_system"] = bool(d.get("is_system", False))
    return d

# ==========================================================
# CONFIGURAÇÕES DE E-MAIL E SUPORTE DA GOLD CORRETORA
# ==========================================================
DEFAULT_EMAIL_SETTINGS = {
    "support_email": os.getenv("SUPPORT_EMAIL", "acesso@goldcorretora.com.br").strip(),
    "smtp_host": os.getenv("SMTP_HOST", "").strip(),
    "smtp_port": int(os.getenv("SMTP_PORT", "587") or 587),
    "smtp_user": os.getenv("SMTP_USER", "").strip(),
    "smtp_password": os.getenv("SMTP_PASSWORD", ""),
    "smtp_from_name": os.getenv("SMTP_FROM_NAME", "Gold Corretora de Seguros").strip(),
    "smtp_from_email": os.getenv("SMTP_FROM_EMAIL", "acesso@goldcorretora.com.br").strip(),
    "smtp_use_tls": os.getenv("SMTP_USE_TLS", "true").lower() == "true"
}

def obter_configuracoes_email(ocultar_senha: bool = False) -> Dict[str, Any]:
    """
    Retorna as credenciais de SMTP configuradas exclusivamente nas variaveis de ambiente (.env).
    Mantido 100% no .env para maxima seguranca e sem gravacao em banco de dados.
    """
    cfg = {
        "support_email": os.getenv("SUPPORT_EMAIL", "acesso@goldcorretora.com.br").strip(),
        "smtp_host": os.getenv("SMTP_HOST", "").strip(),
        "smtp_port": int(os.getenv("SMTP_PORT", "587") or 587),
        "smtp_user": os.getenv("SMTP_USER", "").strip(),
        "smtp_password": os.getenv("SMTP_PASSWORD", ""),
        "smtp_from_name": os.getenv("SMTP_FROM_NAME", "Gold Corretora de Seguros").strip(),
        "smtp_from_email": os.getenv("SMTP_FROM_EMAIL", "acesso@goldcorretora.com.br").strip(),
        "smtp_use_tls": os.getenv("SMTP_USE_TLS", "true").lower() == "true"
    }
    cfg["smtp_configurado"] = bool(cfg.get("smtp_host") and cfg.get("smtp_user") and cfg.get("smtp_password"))
    if ocultar_senha:
        cfg["tem_senha_salva"] = bool(cfg.get("smtp_password"))
        cfg["smtp_password"] = ""
    return cfg

def salvar_configuracoes_email(novos_dados: Dict[str, Any]) -> Dict[str, Any]:
    """
    As configuracoes agora sao geridas exclusivamente pelo .env.
    Retorna a configuracao atual das variaveis de ambiente.
    """
    return obter_configuracoes_email(ocultar_senha=True)

def enviar_email_recuperacao_senha(
    destinatario_email: str,
    destinatario_nome: str,
    senha_temporaria: str,
    portal_url: str = "https://auth.goldcorretora.com.br"
) -> Tuple[bool, str]:
    """
    Envia um e-mail institucional da Gold Corretora contendo a senha temporária
    e instruindo o colaborador a trocá-la no primeiro acesso.
    """
    cfg = obter_configuracoes_email(ocultar_senha=False)
    if not cfg.get("smtp_configurado"):
        return False, "Servidor de e-mail (SMTP) da Gold ainda não configurado no painel."

    host = cfg["smtp_host"]
    port = int(cfg.get("smtp_port") or 587)
    user = cfg["smtp_user"]
    password = cfg["smtp_password"]
    from_name = cfg.get("smtp_from_name") or "Gold Corretora de Seguros"
    from_email = cfg.get("smtp_from_email") or user
    reply_to = cfg.get("support_email") or from_email
    use_tls = bool(cfg.get("smtp_use_tls", True))

    msg = EmailMessage()
    msg["Subject"] = "Sua senha temporária de acesso • Gold Corretora"
    msg["From"] = f"{from_name} <{from_email}>"
    msg["To"] = destinatario_email
    if reply_to:
        msg["Reply-To"] = reply_to

    texto_puro = (
        f"Olá, {destinatario_nome}!\n\n"
        f"Uma senha temporária foi gerada para o seu acesso ao Portal Interno da Gold Corretora de Seguros.\n\n"
        f"E-mail de acesso: {destinatario_email}\n"
        f"Senha temporária: {senha_temporaria}\n\n"
        f"Acesse em: {portal_url}/login\n\n"
        f"Importante: Assim que você entrar com esta senha temporária, o sistema solicitará que você defina uma nova senha pessoal de sua preferência.\n\n"
        f"Dúvidas? Entre em contato pelo e-mail {reply_to}.\n"
        f"Gold Corretora de Seguros"
    )
    msg.set_content(texto_puro)

    html_content = f"""
    <!DOCTYPE html>
    <html lang="pt-BR">
    <body style="margin:0;padding:24px;background-color:#F1F5F9;font-family:'Segoe UI',system-ui,-apple-system,sans-serif;color:#0F1A2A;">
      <div style="max-width:520px;margin:0 auto;background:#FFFFFF;border-radius:16px;border:1px solid #E2E8F0;overflow:hidden;">
        <div style="background:#0F1A2A;padding:24px 28px;border-bottom:3px solid #C59B27;">
          <div style="color:#F5B82E;font-size:12px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;">Gold Corretora de Seguros</div>
          <h1 style="color:#FFFFFF;font-size:20px;margin:6px 0 0 0;font-weight:800;">Recuperação de Acesso ao Portal</h1>
        </div>
        <div style="padding:28px;">
          <p style="margin:0 0 16px 0;font-size:15px;line-height:1.6;color:#334155;">
            Olá, <strong>{destinatario_nome}</strong>.
          </p>
          <p style="margin:0 0 20px 0;font-size:14px;line-height:1.6;color:#475569;">
            Recebemos uma solicitação de redefinição de senha para a sua conta na Gold Corretora. Utilize a credencial temporária abaixo para acessar o sistema:
          </p>
          <div style="background:#F8FAFC;border:1px solid #CBD5E1;border-radius:12px;padding:18px 20px;margin-bottom:22px;">
            <div style="font-size:12px;color:#64748B;font-weight:600;margin-bottom:4px;">Seu e-mail de login:</div>
            <div style="font-size:14px;color:#0F1A2A;font-weight:700;font-family:monospace;margin-bottom:14px;">{destinatario_email}</div>
            <div style="font-size:12px;color:#64748B;font-weight:600;margin-bottom:6px;">Sua senha temporária:</div>
            <div style="display:inline-block;background:#0F1A2A;color:#F5B82E;font-family:monospace;font-size:20px;font-weight:800;letter-spacing:0.08em;padding:10px 16px;border-radius:8px;">
              {senha_temporaria}
            </div>
          </div>
          <p style="margin:0 0 24px 0;font-size:13px;line-height:1.5;color:#475569;background:#FEF3C7;border:1px solid #FDE68A;padding:12px 14px;border-radius:10px;">
            <strong>Troca obrigatória no primeiro acesso:</strong> Assim que você entrar com esta senha temporária, o portal pedirá para você escolher uma nova senha definitiva.
          </p>
          <a href="{portal_url}/login" style="display:inline-block;background:#0F1A2A;color:#FFFFFF;text-decoration:none;font-weight:700;font-size:14px;padding:12px 22px;border-radius:10px;">
            Acessar Portal Gold Corretora →
          </a>
        </div>
        <div style="background:#F8FAFC;padding:16px 28px;border-top:1px solid #E2E8F0;font-size:12px;color:#64748B;">
          Precisa de suporte? Responda este e-mail ou escreva para <a href="mailto:{reply_to}" style="color:#0F1A2A;font-weight:700;">{reply_to}</a>.
        </div>
      </div>
    </body>
    </html>
    """
    msg.add_alternative(html_content, subtype="html")

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=10) as server:
                server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=10) as server:
                if use_tls:
                    server.starttls()
                server.login(user, password)
                server.send_message(msg)
        return True, f"E-mail enviado com sucesso para {destinatario_email}."
    except Exception as e:
        logger.warning(f"Falha ao enviar e-mail SMTP para {destinatario_email}: {e}")
        return False, f"Falha no envio SMTP: {e}"


def verificar_cooldown_recuperacao_senha(usuario_id: int, segundos_cooldown: int = 90) -> int:
    """
    Verifica se já foi gerado um link de recuperação recentemente para este usuário.
    Retorna quantos segundos faltam para poder enviar novamente (0 se liberado).
    """
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_rec = "schema_auth.recuperacao_senha" if is_pg else "auth_recuperacao_senha"
    ph = "%s" if is_pg else "?"

    cur.execute(
        f"SELECT created_at FROM {tb_rec} WHERE usuario_id = {ph} AND usado = {'FALSE' if is_pg else '0'} ORDER BY id DESC LIMIT 1;",
        (usuario_id,)
    )
    row = cur.fetchone()
    conn.close()

    if not row:
        return 0

    created = dict(row).get("created_at")
    now = datetime.now(timezone.utc)
    created_dt = None
    if isinstance(created, str):
        try:
            created_dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            if created_dt.tzinfo is None:
                created_dt = created_dt.replace(tzinfo=timezone.utc)
        except Exception:
            pass
    elif isinstance(created, datetime):
        created_dt = created if created.tzinfo else created.replace(tzinfo=timezone.utc)

    if not created_dt:
        return 0

    decorrido = (now - created_dt).total_seconds()
    restante = int(segundos_cooldown - decorrido)
    return max(0, restante)


def criar_token_recuperacao_senha(usuario_id: int, ip: str = "", minutos_validade: int = 30) -> str:
    """
    Gera um token único e seguro para confirmação de redefinição de senha via e-mail,
    SEM alterar a senha atual e SEM derrubar as sessões ativas do colaborador.
    """
    ensure_db_initialized()
    raw_token = secrets.token_urlsafe(36)
    t_hash = hash_token(raw_token)
    expires = datetime.now(timezone.utc) + timedelta(minutes=minutos_validade)

    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_rec = "schema_auth.recuperacao_senha" if is_pg else "auth_recuperacao_senha"

    if is_pg:
        cur.execute(
            f"DELETE FROM {tb_rec} WHERE usuario_id = %s AND (usado = TRUE OR expires_at < CURRENT_TIMESTAMP);",
            (usuario_id,)
        )
        cur.execute(
            f"INSERT INTO {tb_rec} (usuario_id, token_hash, ip, usado, expires_at) VALUES (%s, %s, %s, FALSE, %s);",
            (usuario_id, t_hash, ip, expires)
        )
    else:
        now_iso = datetime.now(timezone.utc).isoformat()
        cur.execute(
            f"DELETE FROM {tb_rec} WHERE usuario_id = ? AND (usado = 1 OR expires_at < ?);",
            (usuario_id, now_iso)
        )
        cur.execute(
            f"INSERT INTO {tb_rec} (usuario_id, token_hash, ip, usado, expires_at) VALUES (?, ?, ?, 0, ?);",
            (usuario_id, t_hash, ip, expires.isoformat())
        )
    conn.commit()
    conn.close()
    return raw_token


def validar_token_recuperacao_senha(raw_token: str) -> Optional[Dict[str, Any]]:
    """
    Valida se o token do link de recuperação existe, não foi utilizado e está dentro do prazo (30 min).
    Retorna os dados do usuário se válido, ou None caso contrário.
    """
    if not raw_token or not raw_token.strip():
        return None
    ensure_db_initialized()
    t_hash = hash_token(raw_token.strip())

    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_rec = "schema_auth.recuperacao_senha" if is_pg else "auth_recuperacao_senha"
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    ph = "%s" if is_pg else "?"

    cur.execute(
        f"""
        SELECT r.id as rec_id, r.usado, r.expires_at, u.*
        FROM {tb_rec} r
        JOIN {tb_users} u ON u.id = r.usuario_id
        WHERE r.token_hash = {ph};
        """,
        (t_hash,)
    )
    row = cur.fetchone()
    conn.close()

    if not row:
        return None

    d = dict(row)
    if bool(d.get("usado", False)) or not bool(d.get("ativo", True)):
        return None

    exp = d.get("expires_at")
    now = datetime.now(timezone.utc)
    if isinstance(exp, str):
        try:
            exp_dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if exp_dt < now:
                return None
        except Exception:
            return None
    elif isinstance(exp, datetime):
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp < now:
            return None

    return _normalize_user(d, is_pg)


def consumir_token_e_redefinir_senha(raw_token: str, nova_senha: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Valida o token de recuperação, define a nova senha escolhida pelo usuário,
    invalida o token e todos os outros tokens pendentes de recuperação daquele usuário.
    """
    if len((nova_senha or "").strip()) < 4:
        return None, "A nova senha deve ter pelo menos 4 caracteres."

    user = validar_token_recuperacao_senha(raw_token)
    if not user:
        return None, "Este link de recuperação expirou ou já foi utilizado. Solicite um novo link."

    t_hash = hash_token(raw_token.strip())
    pw_hash = hash_password(nova_senha.strip())

    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_rec = "schema_auth.recuperacao_senha" if is_pg else "auth_recuperacao_senha"
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    ph = "%s" if is_pg else "?"
    false_val = False if is_pg else 0
    true_val = True if is_pg else 1

    cur.execute(
        f"UPDATE {tb_users} SET senha_hash = {ph}, precisa_trocar_senha = {ph}, updated_at = CURRENT_TIMESTAMP WHERE id = {ph};",
        (pw_hash, false_val, user["id"])
    )
    cur.execute(
        f"UPDATE {tb_rec} SET usado = {ph} WHERE usuario_id = {ph} OR token_hash = {ph};",
        (true_val, user["id"], t_hash)
    )
    conn.commit()
    conn.close()

    return buscar_usuario_por_id(user["id"]), None


def enviar_email_link_recuperacao_senha(
    destinatario_email: str,
    destinatario_nome: str,
    link_recuperacao: str,
    minutos_validade: int = 30
) -> Tuple[bool, str]:
    """
    Envia um e-mail institucional perguntando se o colaborador realmente esqueceu a senha
    e deseja redefini-la. Sem clicar no botão de confirmação, a senha atual permanece intacta.
    """
    cfg = obter_configuracoes_email(ocultar_senha=False)
    if not cfg.get("smtp_configurado"):
        return False, "Servidor de e-mail (SMTP) da Gold ainda não configurado no painel."

    host = cfg["smtp_host"]
    port = int(cfg.get("smtp_port") or 587)
    user = cfg["smtp_user"]
    password = cfg["smtp_password"]
    from_name = cfg.get("smtp_from_name") or "Gold Corretora de Seguros"
    from_email = cfg.get("smtp_from_email") or user
    reply_to = cfg.get("support_email") or from_email
    use_tls = bool(cfg.get("smtp_use_tls", True))

    msg = EmailMessage()
    msg["Subject"] = "Confirmação de recuperação de senha • Gold Corretora"
    msg["From"] = f"{from_name} <{from_email}>"
    msg["To"] = destinatario_email
    if reply_to:
        msg["Reply-To"] = reply_to

    texto_puro = (
        f"Olá, {destinatario_nome}!\n\n"
        f"Recebemos uma solicitação para redefinir a senha da sua conta ({destinatario_email}) no Portal Interno da Gold Corretora.\n\n"
        f"Você realmente esqueceu sua senha e deseja trocá-la?\n"
        f"Se SIM, confirme clicando no link abaixo (válido por {minutos_validade} minutos):\n"
        f"{link_recuperacao}\n\n"
        f"Se NÃO foi você quem solicitou, pode ficar tranquilo(a): basta ignorar esta mensagem. "
        f"Sua senha atual continua funcionando normalmente e nenhuma alteração foi feita na sua conta.\n\n"
        f"Dúvidas? Entre em contato pelo e-mail {reply_to}.\n"
        f"Gold Corretora de Seguros"
    )
    msg.set_content(texto_puro)

    html_content = f"""
    <!DOCTYPE html>
    <html lang="pt-BR">
    <body style="margin:0;padding:28px 16px;background-color:#F1F5F9;font-family:'Segoe UI',system-ui,-apple-system,sans-serif;color:#0F1A2A;">
      <div style="max-width:520px;margin:0 auto;background:#FFFFFF;border-radius:24px;border:1px solid #E2E8F0;overflow:hidden;box-shadow:0 12px 32px rgba(15,26,42,0.08);">
        <div style="background:#0F1A2A;padding:24px 30px;border-bottom:3px solid #C59B27;text-align:center;">
          <div style="color:#F5B82E;font-size:11px;font-weight:800;letter-spacing:0.08em;text-transform:uppercase;">Gold Corretora de Seguros</div>
          <h1 style="color:#FFFFFF;font-size:21px;margin:6px 0 0 0;font-weight:800;">Você esqueceu sua senha?</h1>
        </div>
        <div style="padding:32px 30px;text-align:center;">
          <p style="margin:0 0 14px 0;font-size:15px;line-height:1.6;color:#1E293B;">
            Olá, <strong>{destinatario_nome}</strong>!
          </p>
          <p style="margin:0 0 24px 0;font-size:14px;line-height:1.6;color:#475569;">
            Recebemos um pedido para redefinir a senha da conta <strong style="color:#0F1A2A;">{destinatario_email}</strong>.
            Você realmente esqueceu sua senha e deseja criar uma nova?
          </p>

          <div style="margin:28px 0;">
            <a href="{link_recuperacao}" style="display:inline-block;background:#0F1A2A;color:#FFFFFF;text-decoration:none;font-weight:800;font-size:14px;padding:14px 32px;border-radius:9999px;border:1px solid #C59B27;box-shadow:0 8px 20px rgba(15,26,42,0.22);">
              Sim, quero redefinir minha senha &rarr;
            </a>
          </div>

          <p style="margin:0 0 22px 0;font-size:12px;color:#64748B;">
            Este link de confirmação é válido por <strong>{minutos_validade} minutos</strong>.
          </p>

          <div style="background:#FBF7EB;border:1px solid #F5EBD0;border-radius:14px;padding:14px 18px;text-align:left;">
            <div style="font-size:12px;font-weight:800;color:#0F1A2A;margin-bottom:4px;">🔒 Não foi você quem pediu?</div>
            <div style="font-size:12px;line-height:1.5;color:#475569;">
              Nenhuma alteração foi feita na sua conta. Sem a sua confirmação clicando no botão acima, <strong>sua senha atual permanece exatamente a mesma</strong>. Basta ignorar este e-mail.
            </div>
          </div>
        </div>
        <div style="background:#F8FAFC;padding:16px 28px;border-top:1px solid #E2E8F0;font-size:12px;color:#64748B;text-align:center;">
          Precisa de ajuda? Fale com o suporte pelo e-mail <a href="mailto:{reply_to}" style="color:#0F1A2A;font-weight:700;">{reply_to}</a>.
        </div>
      </div>
    </body>
    </html>
    """
    msg.add_alternative(html_content, subtype="html")

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=10) as server:
                server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=10) as server:
                if use_tls:
                    server.starttls()
                server.login(user, password)
                server.send_message(msg)
        return True, f"Link de confirmação enviado com sucesso para {destinatario_email}."
    except Exception as e:
        logger.warning(f"Falha ao enviar link de recuperação SMTP para {destinatario_email}: {e}")
        return False, f"Falha no envio SMTP: {e}"

# ==========================================================
# AUTENTICAÇÃO E SESSÕES
# ==========================================================
def autenticar_usuario(email: str, senha: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    ph = "%s" if is_pg else "?"

    cur.execute(f"SELECT * FROM {tb_users} WHERE LOWER(email) = {ph};", (email.strip().lower(),))
    row = cur.fetchone()
    if not row:
        conn.close()
        return None, "Credenciais inválidas. Verifique seu e-mail e senha."

    user_dict = dict(row)
    if not bool(user_dict.get("ativo", True)):
        conn.close()
        return None, "Este acesso foi desativado pelo administrador."

    if not verify_password(senha, user_dict.get("senha_hash", "")):
        conn.close()
        return None, "Credenciais inválidas. Verifique seu e-mail e senha."

    # Atualiza ultimo_login
    cur.execute(f"UPDATE {tb_users} SET ultimo_login = CURRENT_TIMESTAMP WHERE id = {ph};", (user_dict["id"],))
    conn.commit()
    conn.close()

    return _normalize_user(user_dict, is_pg), None

def buscar_usuario_por_email(email: str) -> Optional[Dict[str, Any]]:
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    ph = "%s" if is_pg else "?"
    cur.execute(f"SELECT * FROM {tb_users} WHERE LOWER(email) = {ph};", (email.strip().lower(),))
    row = cur.fetchone()
    conn.close()
    return _normalize_user(row, is_pg) if row else None

def buscar_usuario_por_id(usuario_id: int) -> Optional[Dict[str, Any]]:
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    ph = "%s" if is_pg else "?"
    cur.execute(f"SELECT * FROM {tb_users} WHERE id = {ph};", (usuario_id,))
    row = cur.fetchone()
    conn.close()
    return _normalize_user(row, is_pg) if row else None

def definir_senha_temporaria_usuario(usuario_id: int, senha_temporaria: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    Define uma senha temporária para o usuário, marca precisa_trocar_senha = True
    e revoga sessões anteriores para garantir segurança.
    """
    ensure_db_initialized()
    temp_pw = (senha_temporaria or "").strip() or gerar_senha_temporaria()
    atualizado = atualizar_usuario(
        usuario_id,
        {"senha": temp_pw, "precisa_trocar_senha": True}
    )
    return atualizado, temp_pw

def trocar_propria_senha(
    usuario_id: int,
    nova_senha: str,
    senha_atual: Optional[str] = None,
    nome: Optional[str] = None,
    apelido: Optional[str] = None,
    telefone: Optional[str] = None,
    data_nascimento: Optional[str] = None
) -> Tuple[bool, str]:
    """
    Permite ao usuário logado definir sua nova senha definitiva e limpa precisa_trocar_senha = False.
    Se o usuário não estiver com precisa_trocar_senha=True e informar senha_atual, valida a senha atual.
    """
    ensure_db_initialized()
    if len(nova_senha.strip()) < 4:
        return False, "A nova senha deve ter pelo menos 4 caracteres."

    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    ph = "%s" if is_pg else "?"

    cur.execute(f"SELECT * FROM {tb_users} WHERE id = {ph};", (usuario_id,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return False, "Usuário não encontrado."

    user_dict = dict(row)
    obrigatorio = bool(user_dict.get("precisa_trocar_senha", False))

    if not obrigatorio and senha_atual:
        if not verify_password(senha_atual, user_dict.get("senha_hash", "")):
            conn.close()
            return False, "A senha atual informada está incorreta."

    if verify_password(nova_senha, user_dict.get("senha_hash", "")):
        conn.close()
        return False, "A nova senha precisa ser diferente da senha temporária atual."

    pw_hash = hash_password(nova_senha)
    false_val = False if is_pg else 0

    updates = [f"senha_hash = {ph}", f"precisa_trocar_senha = {ph}", "updated_at = CURRENT_TIMESTAMP"]
    params = [pw_hash, false_val]

    if nome and nome.strip():
        updates.append(f"nome = {ph}")
        params.append(nome.strip())
    if apelido is not None and apelido.strip():
        updates.append(f"apelido = {ph}")
        params.append(apelido.strip())
    if telefone is not None and telefone.strip():
        updates.append(f"telefone = {ph}")
        params.append(telefone.strip())
    if data_nascimento is not None and data_nascimento.strip():
        updates.append(f"data_nascimento = {ph}")
        params.append(data_nascimento.strip())

    params.append(usuario_id)
    sql_up = f"UPDATE {tb_users} SET {', '.join(updates)} WHERE id = {ph};"
    cur.execute(sql_up, tuple(params))
    conn.commit()
    conn.close()
    return True, "Senha atualizada com sucesso!"

def atualizar_proprio_perfil(usuario_id: int, dados: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Permite ao próprio colaborador atualizar seus dados pessoais e opcionais de pesquisa (Etapas 2 e 4),
    além de trocar sua senha opcionalmente se desejar.
    """
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    ph = "%s" if is_pg else "?"

    cur.execute(f"SELECT * FROM {tb_users} WHERE id = {ph};", (usuario_id,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return None, "Usuário não encontrado."

    atual_dict = dict(row)
    sets = []
    params = []

    if "nome" in dados and dados["nome"] is not None:
        nome_limpo = str(dados["nome"]).strip()
        if not nome_limpo:
            conn.close()
            return None, "O nome completo não pode ficar em branco."
        sets.append(f"nome = {ph}")
        params.append(nome_limpo)

    for str_col in [
        "apelido", "telefone", "genero", "cidade", "uf", "bairro",
        "modelo_trabalho", "escolaridade", "curso", "certificacoes"
    ]:
        if str_col in dados:
            val = (str(dados[str_col]).strip() if dados[str_col] is not None else "") or None
            if str_col == "uf" and val:
                val = val.upper()[:10]
            sets.append(f"{str_col} = {ph}")
            params.append(val)

    if "data_nascimento" in dados:
        val_nasc = (str(dados["data_nascimento"]).strip() if dados["data_nascimento"] else "") or None
        sets.append(f"data_nascimento = {ph}")
        params.append(val_nasc)

    if "estuda_atualmente" in dados:
        raw_est = dados["estuda_atualmente"]
        if raw_est is None or raw_est == "":
            val_est = None
        else:
            bool_est = bool(raw_est) if not isinstance(raw_est, str) else raw_est.lower() in ("true", "1", "sim")
            val_est = bool_est if is_pg else (1 if bool_est else 0)
        sets.append(f"estuda_atualmente = {ph}")
        params.append(val_est)

    # Troca opcional de senha dentro da página Editar Perfil
    nova_senha = (dados.get("nova_senha") or "").strip()
    if nova_senha:
        if len(nova_senha) < 4:
            conn.close()
            return None, "A nova senha deve ter pelo menos 4 caracteres."
        senha_atual = (dados.get("senha_atual") or "").strip()
        if not senha_atual:
            conn.close()
            return None, "Informe sua senha atual para definir uma nova senha."
        if not verify_password(senha_atual, atual_dict.get("senha_hash", "")):
            conn.close()
            return None, "A senha atual informada está incorreta."
        sets.append(f"senha_hash = {ph}")
        params.append(hash_password(nova_senha))

    if sets:
        sets.append("updated_at = CURRENT_TIMESTAMP")
        params.append(usuario_id)
        cur.execute(f"UPDATE {tb_users} SET {', '.join(sets)} WHERE id = {ph};", tuple(params))
        conn.commit()

    conn.close()
    return buscar_usuario_por_id(usuario_id), None

def criar_sessao(usuario_id: int, ip: str = "", user_agent: str = "", dias_validade: int = 7) -> str:
    ensure_db_initialized()
    raw_token = secrets.token_urlsafe(48)
    t_hash = hash_token(raw_token)
    expires = datetime.now(timezone.utc) + timedelta(days=dias_validade)

    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_sess = "schema_auth.sessoes" if is_pg else "auth_sessoes"

    if is_pg:
        cur.execute(
            f"INSERT INTO {tb_sess} (usuario_id, token_hash, ip, user_agent, expires_at) VALUES (%s, %s, %s, %s, %s);",
            (usuario_id, t_hash, ip, user_agent, expires)
        )
    else:
        cur.execute(
            f"INSERT INTO {tb_sess} (usuario_id, token_hash, ip, user_agent, expires_at) VALUES (?, ?, ?, ?, ?);",
            (usuario_id, t_hash, ip, user_agent, expires.isoformat())
        )
    conn.commit()
    conn.close()
    return raw_token

def validar_sessao_token(raw_token: str) -> Optional[Dict[str, Any]]:
    if not raw_token:
        return None
    ensure_db_initialized()
    t_hash = hash_token(raw_token)

    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_sess = "schema_auth.sessoes" if is_pg else "auth_sessoes"
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    tb_cargos = "schema_auth.cargos" if is_pg else "auth_cargos"
    ph = "%s" if is_pg else "?"

    cur.execute(
        f"""
        SELECT s.expires_at, u.*, c.nome as cargo_nome, c.permissoes as cargo_permissoes
        FROM {tb_sess} s
        JOIN {tb_users} u ON u.id = s.usuario_id
        LEFT JOIN {tb_cargos} c ON c.codigo = u.cargo
        WHERE s.token_hash = {ph};
        """,
        (t_hash,)
    )
    row = cur.fetchone()
    conn.close()

    if not row:
        return None

    d = dict(row)
    if not bool(d.get("ativo", True)):
        return None

    # Valida expiração
    exp = d.get("expires_at")
    now = datetime.now(timezone.utc)
    if isinstance(exp, str):
        try:
            exp_dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if exp_dt < now:
                return None
        except Exception:
            pass
    elif isinstance(exp, datetime):
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp < now:
            return None

    user = _normalize_user(d, is_pg)
    cargo_perms = _parse_json_field(d.get("cargo_permissoes"), [])
    extras = user.get("permissoes_extras", [])
    todas_perms = list(set(cargo_perms + extras))
    user["permissoes"] = todas_perms
    user["cargo_nome"] = d.get("cargo_nome") or user["cargo"]
    return user

def revogar_sessao(raw_token: str):
    if not raw_token:
        return
    ensure_db_initialized()
    t_hash = hash_token(raw_token)
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_sess = "schema_auth.sessoes" if is_pg else "auth_sessoes"
    ph = "%s" if is_pg else "?"
    cur.execute(f"DELETE FROM {tb_sess} WHERE token_hash = {ph};", (t_hash,))
    conn.commit()
    conn.close()

def revogar_todas_sessoes_usuario(usuario_id: int):
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_sess = "schema_auth.sessoes" if is_pg else "auth_sessoes"
    ph = "%s" if is_pg else "?"
    cur.execute(f"DELETE FROM {tb_sess} WHERE usuario_id = {ph};", (usuario_id,))
    conn.commit()
    conn.close()

# ==========================================================
# GESTÃO DE USUÁRIOS E CARGOS
# ==========================================================
def listar_usuarios() -> List[Dict[str, Any]]:
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    tb_cargos = "schema_auth.cargos" if is_pg else "auth_cargos"
    tb_sess = "schema_auth.sessoes" if is_pg else "auth_sessoes"

    # Remove sessões já expiradas para manter a contagem real e limpa
    if is_pg:
        cur.execute(f"DELETE FROM {tb_sess} WHERE expires_at < CURRENT_TIMESTAMP;")
    else:
        now_iso = datetime.now(timezone.utc).isoformat()
        cur.execute(f"DELETE FROM {tb_sess} WHERE expires_at < ?;", (now_iso,))
    conn.commit()

    cur.execute(
        f"""
        SELECT u.*, c.nome as cargo_nome,
               (SELECT COUNT(*) FROM {tb_sess} s WHERE s.usuario_id = u.id) as sessoes_ativas
        FROM {tb_users} u
        LEFT JOIN {tb_cargos} c ON c.codigo = u.cargo
        ORDER BY u.ativo DESC, u.nome ASC;
        """
    )
    rows = cur.fetchall()
    conn.close()
    res = []
    for r in rows:
        u = _normalize_user(r, is_pg)
        u["cargo_nome"] = r["cargo_nome"] or u["cargo"]
        u["sessoes_ativas"] = r["sessoes_ativas"] or 0
        res.append(u)
    return res

def criar_usuario(dados: Dict[str, Any]) -> Dict[str, Any]:
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"

    nome = dados["nome"].strip()
    email = dados["email"].strip().lower()
    senha = dados["senha"]
    cargo = dados.get("cargo", "VENDEDOR").strip().upper()
    apps = dados.get("apps_permitidos", ["painel-vendedor", "gold-db-api", "cotador-web"])
    perms = dados.get("permissoes_extras", [])
    precisa_trocar = bool(dados.get("precisa_trocar_senha", False))
    receber_copia = bool(dados.get("receber_copia_clicksign", False))
    pw_hash = hash_password(senha)

    if is_pg:
        from psycopg.types.json import Jsonb
        cur.execute(
            f"""
            INSERT INTO {tb_users} (nome, email, senha_hash, cargo, apps_permitidos, permissoes_extras, ativo, precisa_trocar_senha, receber_copia_clicksign)
            VALUES (%s, %s, %s, %s, %s, %s, TRUE, %s, %s)
            RETURNING *;
            """,
            (nome, email, pw_hash, cargo, Jsonb(apps), Jsonb(perms), precisa_trocar, receber_copia)
        )
        row = cur.fetchone()
    else:
        cur.execute(
            f"""
            INSERT INTO {tb_users} (nome, email, senha_hash, cargo, apps_permitidos, permissoes_extras, ativo, precisa_trocar_senha, receber_copia_clicksign)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?);
            """,
            (nome, email, pw_hash, cargo, json.dumps(apps), json.dumps(perms), 1 if precisa_trocar else 0, 1 if receber_copia else 0)
        )
        uid = cur.lastrowid
        cur.execute(f"SELECT * FROM {tb_users} WHERE id = ?;", (uid,))
        row = cur.fetchone()

    conn.commit()
    conn.close()
    novo = _normalize_user(row, is_pg)

    # Se o Admin já informou campos opcionais da Etapa 3 no momento da criação, salva também
    campos_etapa3 = {
        k: dados.get(k)
        for k in ("data_admissao", "setor", "gestor_direto", "tipo_vinculo", "unidade")
        if dados.get(k)
    }
    if campos_etapa3 and novo.get("id"):
        atualizado = atualizar_usuario(novo["id"], campos_etapa3)
        if atualizado:
            return atualizado
    return novo

def atualizar_usuario(usuario_id: int, dados: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    ph = "%s" if is_pg else "?"

    cur.execute(f"SELECT * FROM {tb_users} WHERE id = {ph};", (usuario_id,))
    atual = cur.fetchone()
    if not atual:
        conn.close()
        return None
    atual_dict = dict(atual)

    sets = []
    params = []

    if "nome" in dados and dados["nome"]:
        sets.append(f"nome = {ph}")
        params.append(dados["nome"].strip())

    email_mudou = False
    if "email" in dados and dados["email"]:
        novo_email = dados["email"].strip().lower()
        if novo_email != (atual_dict.get("email") or "").lower():
            email_mudou = True
        sets.append(f"email = {ph}")
        params.append(novo_email)

    cargo_mudou = False
    if "cargo" in dados and dados["cargo"]:
        novo_cargo = dados["cargo"].strip().upper()
        if novo_cargo != (atual_dict.get("cargo") or "").upper():
            cargo_mudou = True
        sets.append(f"cargo = {ph}")
        params.append(novo_cargo)

    if "senha" in dados and dados["senha"]:
        sets.append(f"senha_hash = {ph}")
        params.append(hash_password(dados["senha"]))

    if "precisa_trocar_senha" in dados and dados["precisa_trocar_senha"] is not None:
        sets.append(f"precisa_trocar_senha = {ph}")
        params.append(bool(dados["precisa_trocar_senha"]) if is_pg else (1 if dados["precisa_trocar_senha"] else 0))

    if "apps_permitidos" in dados and dados["apps_permitidos"] is not None:
        sets.append(f"apps_permitidos = {ph}")
        if is_pg:
            from psycopg.types.json import Jsonb
            params.append(Jsonb(dados["apps_permitidos"]))
        else:
            params.append(json.dumps(dados["apps_permitidos"]))

    if "permissoes_extras" in dados and dados["permissoes_extras"] is not None:
        sets.append(f"permissoes_extras = {ph}")
        if is_pg:
            from psycopg.types.json import Jsonb
            params.append(Jsonb(dados["permissoes_extras"]))
        else:
            params.append(json.dumps(dados["permissoes_extras"]))

    if "ativo" in dados and dados["ativo"] is not None:
        sets.append(f"ativo = {ph}")
        params.append(bool(dados["ativo"]) if is_pg else (1 if dados["ativo"] else 0))

    if "em_ferias" in dados and dados["em_ferias"] is not None:
        sets.append(f"em_ferias = {ph}")
        params.append(bool(dados["em_ferias"]) if is_pg else (1 if dados["em_ferias"] else 0))

    if "receber_copia_clicksign" in dados and dados["receber_copia_clicksign"] is not None:
        sets.append(f"receber_copia_clicksign = {ph}")
        params.append(bool(dados["receber_copia_clicksign"]) if is_pg else (1 if dados["receber_copia_clicksign"] else 0))

    if "ferias_inicio" in dados:
        sets.append(f"ferias_inicio = {ph}")
        params.append(dados["ferias_inicio"] or None)

    if "ferias_retorno" in dados:
        sets.append(f"ferias_retorno = {ph}")
        params.append(dados["ferias_retorno"] or None)

    # Etapa 3 (Dados Funcionais / RH — 100% Opcionais) + dados de perfil
    for opt_col in [
        "apelido", "telefone", "data_nascimento",
        "data_admissao", "setor", "gestor_direto", "tipo_vinculo", "unidade"
    ]:
        if opt_col in dados:
            val_opt = (str(dados[opt_col]).strip() if dados[opt_col] else "") or None
            sets.append(f"{opt_col} = {ph}")
            params.append(val_opt)

    if not sets:
        conn.close()
        return _normalize_user(atual_dict, is_pg)

    sets.append("updated_at = CURRENT_TIMESTAMP")
    params.append(usuario_id)

    try:
        cur.execute(f"UPDATE {tb_users} SET {', '.join(sets)} WHERE id = {ph};", params)
        conn.commit()
    except Exception as e:
        conn.close()
        raise ValueError(f"Não foi possível atualizar o usuário (verifique se o e-mail já está em uso): {e}")

    # Se desativou o usuário, trocou senha, trocou e-mail ou mudou cargo, revoga sessões ativas imediatamente
    if (
        ("ativo" in dados and not dados["ativo"])
        or ("senha" in dados and dados["senha"])
        or email_mudou
        or cargo_mudou
    ):
        tb_sess = "schema_auth.sessoes" if is_pg else "auth_sessoes"
        cur.execute(f"DELETE FROM {tb_sess} WHERE usuario_id = {ph};", (usuario_id,))
        conn.commit()

    cur.execute(f"SELECT * FROM {tb_users} WHERE id = {ph};", (usuario_id,))
    row = cur.fetchone()
    conn.close()
    return _normalize_user(row, is_pg) if row else None

def excluir_usuario(usuario_id: int) -> Optional[Dict[str, Any]]:
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    tb_sess = "schema_auth.sessoes" if is_pg else "auth_sessoes"
    ph = "%s" if is_pg else "?"

    cur.execute(f"SELECT * FROM {tb_users} WHERE id = {ph};", (usuario_id,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return None

    user_norm = _normalize_user(row, is_pg)
    cur.execute(f"DELETE FROM {tb_sess} WHERE usuario_id = {ph};", (usuario_id,))
    cur.execute(f"DELETE FROM {tb_users} WHERE id = {ph};", (usuario_id,))
    conn.commit()
    conn.close()
    return user_norm

def listar_cargos() -> List[Dict[str, Any]]:
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_cargos = "schema_auth.cargos" if is_pg else "auth_cargos"
    cur.execute(f"SELECT * FROM {tb_cargos} ORDER BY is_system DESC, nome ASC;")
    rows = cur.fetchall()
    conn.close()
    return [_normalize_role(r) for r in rows]

def salvar_cargo(dados: Dict[str, Any]) -> Dict[str, Any]:
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_cargos = "schema_auth.cargos" if is_pg else "auth_cargos"

    codigo = dados["codigo"].strip().upper().replace(" ", "_")
    nome = dados["nome"].strip()
    descricao = (dados.get("descricao") or "").strip()
    permissoes = dados.get("permissoes", [])
    apps_padrao = dados.get("apps_padrao", ["painel-vendedor", "gold-db-api", "cotador-web"])

    if is_pg:
        from psycopg.types.json import Jsonb
        cur.execute(
            f"""
            INSERT INTO {tb_cargos} (codigo, nome, descricao, permissoes, apps_padrao, is_system)
            VALUES (%s, %s, %s, %s, %s, FALSE)
            ON CONFLICT (codigo) DO UPDATE SET
                nome = EXCLUDED.nome,
                descricao = EXCLUDED.descricao,
                permissoes = EXCLUDED.permissoes,
                apps_padrao = EXCLUDED.apps_padrao
            RETURNING *;
            """,
            (codigo, nome, descricao, Jsonb(permissoes), Jsonb(apps_padrao))
        )
        row = cur.fetchone()
    else:
        cur.execute(
            f"""
            INSERT INTO {tb_cargos} (codigo, nome, descricao, permissoes, apps_padrao, is_system)
            VALUES (?, ?, ?, ?, ?, 0)
            ON CONFLICT(codigo) DO UPDATE SET
                nome = excluded.nome,
                descricao = excluded.descricao,
                permissoes = excluded.permissoes,
                apps_padrao = excluded.apps_padrao;
            """,
            (codigo, nome, descricao, json.dumps(permissoes), json.dumps(apps_padrao))
        )
        cur.execute(f"SELECT * FROM {tb_cargos} WHERE codigo = ?;", (codigo,))
        row = cur.fetchone()

    conn.commit()
    conn.close()
    return _normalize_role(row)

def excluir_cargo(codigo: str) -> bool:
    ensure_db_initialized()
    cod_upper = codigo.strip().upper()
    if cod_upper in ("TI", "ADMIN"):
        return False  # Cargo TI protegido por integridade de infraestrutura

    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_cargos = "schema_auth.cargos" if is_pg else "auth_cargos"
    tb_users = "schema_auth.usuarios" if is_pg else "auth_usuarios"
    ph = "%s" if is_pg else "?"

    # Impede exclusão se houver usuários usando o cargo
    cur.execute(f"SELECT COUNT(*) as total FROM {tb_users} WHERE cargo = {ph};", (cod_upper,))
    row = cur.fetchone()
    total_com_cargo = row["total"] if isinstance(row, dict) else row[0]
    if total_com_cargo > 0:
        conn.close()
        return False

    cur.execute(f"DELETE FROM {tb_cargos} WHERE codigo = {ph};", (cod_upper,))
    deleted = cur.rowcount > 0
    conn.commit()
    conn.close()
    return deleted

# ==========================================================
# AUDITORIA ("QUEM ESTÁ LOGADO FAZENDO O QUÊ")
# ==========================================================
def registrar_auditoria(
    acao: str,
    usuario: Optional[Dict[str, Any]] = None,
    app: str = "gold-auth",
    metodo: str = "GET",
    rota: str = "/",
    detalhes: Optional[Dict[str, Any]] = None,
    ip: str = ""
):
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_aud = "schema_auth.auditoria" if is_pg else "auth_auditoria"

    u_id = usuario.get("id") if usuario else None
    u_nome = usuario.get("nome") if usuario else "Visitante / Sistema"
    u_email = usuario.get("email") if usuario else None
    u_cargo = usuario.get("cargo") if usuario else None
    det = detalhes or {}

    try:
        if is_pg:
            from psycopg.types.json import Jsonb
            cur.execute(
                f"""
                INSERT INTO {tb_aud} (usuario_id, usuario_nome, usuario_email, usuario_cargo, app, acao, metodo, rota, detalhes, ip)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                """,
                (u_id, u_nome, u_email, u_cargo, app, acao, metodo, rota, Jsonb(det), ip)
            )
        else:
            cur.execute(
                f"""
                INSERT INTO {tb_aud} (usuario_id, usuario_nome, usuario_email, usuario_cargo, app, acao, metodo, rota, detalhes, ip)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (u_id, u_nome, u_email, u_cargo, app, acao, metodo, rota, json.dumps(det, ensure_ascii=False), ip)
            )
        conn.commit()
    except Exception as e:
        logger.warning(f"Erro ao gravar log de auditoria: {e}")
    finally:
        conn.close()

def listar_auditoria(
    busca: Optional[str] = None,
    app: Optional[str] = None,
    usuario_email: Optional[str] = None,
    limite: int = 100
) -> List[Dict[str, Any]]:
    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_aud = "schema_auth.auditoria" if is_pg else "auth_auditoria"
    ph = "%s" if is_pg else "?"

    where = []
    params = []

    if app and app != "TODOS":
        where.append(f"app = {ph}")
        params.append(app)

    if usuario_email and usuario_email != "TODOS":
        where.append(f"usuario_email = {ph}")
        params.append(usuario_email)

    if busca and busca.strip():
        t = f"%{busca.strip()}%"
        if is_pg:
            where.append("(usuario_nome ILIKE %s OR acao ILIKE %s OR rota ILIKE %s OR usuario_email ILIKE %s)")
        else:
            where.append("(usuario_nome LIKE ? OR acao LIKE ? OR rota LIKE ? OR usuario_email LIKE ?)")
        params.extend([t, t, t, t])

    w_sql = ("WHERE " + " AND ".join(where)) if where else ""
    cur.execute(f"SELECT * FROM {tb_aud} {w_sql} ORDER BY created_at DESC LIMIT {int(limite)};", params)
    rows = cur.fetchall()
    conn.close()

    res = []
    for r in rows:
        d = dict(r)
        d["detalhes"] = _parse_json_field(d.get("detalhes"), {})
        res.append(d)
    return res

def expurgar_auditoria_antiga(dias_retencao: int = 90) -> int:
    """
    Remove registros de auditoria com data anterior a 'dias_retencao' dias atrás.
    Mantém o banco enxuto, rápido e em conformidade com as diretrizes de governança.
    """
    if dias_retencao <= 0:
        return 0

    ensure_db_initialized()
    conn, is_pg = get_connection()
    cur = conn.cursor()
    tb_aud = "schema_auth.auditoria" if is_pg else "auth_auditoria"
    deletados = 0

    try:
        if is_pg:
            # Em PostgreSQL usa interval dinâmico com cast para dias
            cur.execute(
                f"DELETE FROM {tb_aud} WHERE created_at < CURRENT_TIMESTAMP - (%s * INTERVAL '1 day');",
                (int(dias_retencao),)
            )
        else:
            corte = (datetime.now(timezone.utc) - timedelta(days=dias_retencao)).isoformat()
            cur.execute(f"DELETE FROM {tb_aud} WHERE created_at < ?;", (corte,))
        deletados = cur.rowcount
        conn.commit()
        if deletados > 0:
            logger.info(f"[DB] Expurgados {deletados} registros de auditoria com mais de {dias_retencao} dias.")
    except Exception as e:
        logger.error(f"[DB] Erro ao expurgar auditoria antiga: {e}")
    finally:
        conn.close()

    return deletados


DEFAULT_HUB_APPS = [
    {
        "id": "app-painel-vendedor",
        "slug": "painel-vendedor",
        "name": "Painel do Consultor & CRM",
        "description": "Gestão de leads em tempo real, funil comercial e atendimento integrado via WhatsApp.",
        "icon": "Briefcase",
        "category": "comercial",
        "url": "https://vendas.goldcorretora.com.br",
        "status": "online",
        "sortOrder": 1
    },
    {
        "id": "app-cotador-web",
        "slug": "cotador-web",
        "name": "Cotador & Simulador ASSEPUC",
        "description": "Simulação instantânea de planos Vida Toda, Pecúlio e assistência funeral.",
        "icon": "Calculator",
        "category": "comercial",
        "url": "https://simulador.goldcorretora.com.br",
        "status": "online",
        "sortOrder": 2
    },
    {
        "id": "app-clicksign",
        "slug": "clicksign",
        "name": "Emissão de Apólice (Clicksign)",
        "description": "Formulário digital oficial para preenchimento e assinatura eletrônica de propostas.",
        "icon": "FileSignature",
        "category": "comercial",
        "url": "https://app.clicksign.com",
        "status": "online",
        "sortOrder": 3
    },
    {
        "id": "app-conciliacao",
        "slug": "conciliacao",
        "name": "Conciliação Bancária & Apólices",
        "description": "Cruzamento automatizado entre relatórios e extratos de débito/boleto.",
        "icon": "ArrowLeftRight",
        "category": "gestao",
        "url": "https://conciliacao.goldcorretora.com.br",
        "status": "online",
        "sortOrder": 4
    },
    {
        "id": "app-carteira",
        "slug": "carteira",
        "name": "Carteira de Segurados Gold",
        "description": "Consulta centralizada de clientes ativos, histórico de vigências e coberturas.",
        "icon": "Users",
        "category": "gestao",
        "url": "https://carteira.goldcorretora.com.br",
        "status": "online",
        "sortOrder": 5
    },
    {
        "id": "app-gold-auth",
        "slug": "gold-auth",
        "name": "Governança, Permissões & SSO",
        "description": "Central de identidade da Gold Corretora: controle de colaboradores e cargos.",
        "icon": "ShieldCheck",
        "category": "ti",
        "url": "https://auth.goldcorretora.com.br/admin",
        "status": "online",
        "sortOrder": 6
    },
    {
        "id": "app-site-institucional",
        "slug": "site-gold",
        "name": "Portal Institucional Gold",
        "description": "Site oficial da Gold Corretora de Seguros com canais de atendimento, produtos e informações institucionais.",
        "icon": "Globe",
        "category": "comercial",
        "url": "https://goldcorretora.com.br",
        "status": "online",
        "sortOrder": 7
    }
]

def listar_aplicativos_hub() -> List[Dict[str, Any]]:
    """
    Retorna a lista dinâmica de aplicativos cadastrados no Gold Hub Apps.
    1. Tenta consultar a tabela schema_hub.apps diretamente no PostgreSQL.
    2. Em ambiente local ou se a tabela não responder, lê gold-hub-apps/server/local-store.json.
    3. Fallback seguro para o catálogo padrão da Gold.
    """
    ensure_db_initialized()
    conn, is_pg = get_connection()
    apps = []

    if is_pg:
        try:
            cur = conn.cursor()
            cur.execute('''
                SELECT id, slug, name, description, icon, category, url, status, "sortOrder"
                FROM schema_hub.apps
                ORDER BY "sortOrder" ASC, name ASC;
            ''')
            rows = cur.fetchall()
            for r in rows:
                d = dict(r)
                k = (d.get("slug") or "").strip() or str(d.get("id"))
                apps.append({
                    "id": str(d.get("id")),
                    "slug": d.get("slug") or k,
                    "key": k,
                    "name": d.get("name") or k,
                    "description": d.get("description") or "",
                    "icon": d.get("icon") or "Globe",
                    "category": d.get("category") or "comercial",
                    "url": d.get("url") or "",
                    "status": d.get("status") or "online",
                    "sortOrder": d.get("sortOrder") or 0
                })
        except Exception as e:
            logger.info(f"[DB] schema_hub.apps não acessível diretamente no PostgreSQL ({e}). Tentando alternativas.")
        finally:
            conn.close()

    if not apps:
        try:
            local_store_path = os.path.abspath(
                os.path.join(os.path.dirname(__file__), "..", "gold-hub-apps", "server", "local-store.json")
            )
            if os.path.exists(local_store_path):
                with open(local_store_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    raw_apps = data.get("apps", [])
                    for a in raw_apps:
                        k = (a.get("slug") or "").strip() or str(a.get("id"))
                        apps.append({
                            "id": str(a.get("id")),
                            "slug": a.get("slug") or k,
                            "key": k,
                            "name": a.get("name") or k,
                            "description": a.get("description") or "",
                            "icon": a.get("icon") or "Globe",
                            "category": a.get("category") or "comercial",
                            "url": a.get("url") or "",
                            "status": a.get("status") or "online",
                            "sortOrder": a.get("sortOrder") or 0
                        })
        except Exception as e:
            logger.warning(f"[DB] Erro ao ler local-store.json do gold-hub-apps: {e}")

    if not apps:
        for a in DEFAULT_HUB_APPS:
            k = (a.get("slug") or "").strip() or str(a.get("id"))
            apps.append({
                "id": str(a.get("id")),
                "slug": a.get("slug") or k,
                "key": k,
                "name": a.get("name") or k,
                "description": a.get("description") or "",
                "icon": a.get("icon") or "Globe",
                "category": a.get("category") or "comercial",
                "url": a.get("url") or "",
                "status": a.get("status") or "online",
                "sortOrder": a.get("sortOrder") or 0
            })

    return apps
