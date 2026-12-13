"""仓储层 - 数据库连接与 Schema（唯一写库入口的一部分）。

DDL 与设计文档 §5 一致，含两处已标注的最小调整：
1. uq_invoice_code_no 增加 `AND status != 'DUPLICATE'`：
   设计的状态机要求 DUPLICATE 状态可存在且可人工恢复（§3.1），
   若按原索引，重复(代码,号码)记录根本无法落库，状态机中的
   DUPLICATE 将永远不可达。排除 DUPLICATE 后，不变量 I2 的意图
   （同一代码+号码只有一条"有效"发票）仍然成立。
2. MATCHED -> NORMAL 转移（见 states.py 注释）：删除报销单级联删除
   生效匹配（I8）后，发票必须能回到 NORMAL，否则永久卡死。
"""
import json
import sqlite3
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator

from app.config import settings
from app.infra.logger import get_logger

logger = get_logger(__name__)

# 活跃连接注册表（sqlite3.Connection 不支持弱引用，用普通集合 + 关闭时移除）：
# 供 dispose() 在数据恢复前强制断连
_open_conns: "set[sqlite3.Connection]" = set()
_open_conns_lock = threading.Lock()
_after_commit_callbacks: ContextVar = ContextVar("after_commit_callbacks", default=None)

# 数据恢复窗口：禁止新建连接。否则恢复流程把旧库改名后，并发请求的 connect()
# 会重新创建一个空库文件，导致新库改名失败、回滚也同样被竞态破坏。
_connections_suspended = threading.Event()


class DatabaseSuspendedError(sqlite3.ProgrammingError):
    """数据恢复期间拒绝新建连接（由全局异常处理器转 503）。"""


def suspend_connections() -> None:
    """进入恢复窗口：此后 connect() 一律失败，直到 resume_connections()。"""
    _connections_suspended.set()


def resume_connections() -> None:
    _connections_suspended.clear()


def active_connection_count() -> int:
    """当前残留连接数（恢复前用于等待在途请求自然结束）。"""
    with _open_conns_lock:
        return len(_open_conns)

# 规则表 DDL（独立常量：旧库迁移重建时复用，避免两处定义漂移）
RULE_DDL = """CREATE TABLE IF NOT EXISTS rule (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    rule_type    TEXT NOT NULL CHECK(rule_type IN (
                     'buyer_tax_no','seller_blacklist','sensitive_words',
                     'period','amount','cross_period','red_flush','dedup','custom')),
    scope        TEXT NOT NULL DEFAULT 'invoice' CHECK(scope IN ('invoice','reimburse')),
    action       TEXT NOT NULL DEFAULT 'block' CHECK(action IN ('block','warn')),
    priority     INTEGER NOT NULL DEFAULT 100,
    stop_on_fail INTEGER NOT NULL DEFAULT 0,
    config       TEXT NOT NULL DEFAULT '{}',
    tags         TEXT NOT NULL DEFAULT '[]',
    is_core      INTEGER NOT NULL DEFAULT 0,
    enabled      INTEGER NOT NULL DEFAULT 1,
    effective_from TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
"""

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS invoice (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    file_hash        TEXT NOT NULL,
    source_path      TEXT,
    file_type        TEXT NOT NULL CHECK(file_type IN ('pdf','ofd','xml','jpg','jpeg','png')),
    invoice_code     TEXT NOT NULL DEFAULT '',
    invoice_no       TEXT NOT NULL DEFAULT '',
    invoice_date     TEXT,
    buyer_name       TEXT NOT NULL DEFAULT '',
    buyer_tax_no     TEXT NOT NULL DEFAULT '',
    seller_name      TEXT NOT NULL DEFAULT '',
    seller_tax_no    TEXT NOT NULL DEFAULT '',
    amount           TEXT,
    tax_amount       TEXT,
    total_amount     TEXT,
    tax_rate         TEXT NOT NULL DEFAULT '',
    item_summary     TEXT NOT NULL DEFAULT '',
    check_code       TEXT NOT NULL DEFAULT '',
    raw_json         TEXT NOT NULL DEFAULT '{}',
    parse_engine     TEXT NOT NULL CHECK(parse_engine IN ('xml','ofd','pdf_text','ocr','manual')),
    parse_confidence REAL NOT NULL DEFAULT 0.0 CHECK(parse_confidence BETWEEN 0 AND 1),
    status           TEXT NOT NULL DEFAULT 'PARSING'
                     CHECK(status IN ('PARSING','PARSED','NORMAL','ABNORMAL','DUPLICATE','MATCHED')),
    is_red_flush     INTEGER NOT NULL DEFAULT 0,
    -- 闭环标记：一旦匹配生效（无论是否部分报销），置 1 并永久退出候选池
    matched_amount   TEXT NOT NULL DEFAULT '0.00',
    is_closed        INTEGER NOT NULL DEFAULT 0,
    risk_note        TEXT NOT NULL DEFAULT '',
    -- 归属员工（数据隔离：员工只能看到自己上传的数据；财务/管理员不受限）
    owner_user_id    INTEGER,
    -- 软删除标记：常规删除只写 deleted_at，物理删除仅在回收站「彻底删除」/自动清理时发生
    deleted_at       TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at       TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 报销内容自定义词典：用户手动改名记忆（原始词 -> 新词）
CREATE TABLE IF NOT EXISTS item_alias (
    raw_text   TEXT PRIMARY KEY,
    alias      TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 人工费用分类决策：财务确认/修正后的发票分类（只记录人工决策，系统推测不落库）
-- source: manual = 财务在列表里确认或修改
CREATE TABLE IF NOT EXISTS invoice_category (
    invoice_id INTEGER PRIMARY KEY,
    category   TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'manual',
    version    INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY(invoice_id) REFERENCES invoice(id) ON DELETE CASCADE
);

-- 分类纠正记忆：kind=submitter 按提交人、kind=item 按发票明细
-- wrong_value 记录纠正前的值（员工误填的费用类型或系统推测值），为空表示"当时没填"
CREATE TABLE IF NOT EXISTS category_memory (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL CHECK(kind IN ('submitter','item')),
    key         TEXT NOT NULL,
    wrong_value TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_category_memory
    ON category_memory(kind, key);

-- 唯一索引在 _migrate 中创建（需先确保 deleted_at 列存在，且软删除数据不参与唯一约束）

CREATE INDEX IF NOT EXISTS idx_invoice_no        ON invoice(invoice_no);
CREATE INDEX IF NOT EXISTS idx_invoice_date      ON invoice(invoice_date);
CREATE INDEX IF NOT EXISTS idx_invoice_buyer_tax ON invoice(buyer_tax_no);
CREATE INDEX IF NOT EXISTS idx_invoice_status    ON invoice(status);

CREATE TABLE IF NOT EXISTS reimburse (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id       TEXT NOT NULL,
    template_id    INTEGER,
    source_file    TEXT NOT NULL DEFAULT '',
    -- 上传文件内容 MD5：同一文件（即使改了文件名）导入前即可拦截覆盖/放弃
    file_hash      TEXT NOT NULL DEFAULT '',
    reimburse_no   TEXT NOT NULL,
    submitter      TEXT NOT NULL DEFAULT '',
    reimburse_date TEXT,
    -- 核心业务日期（实际消费/发生日期）：多模板时间筛选的统一口径。
    -- 为空时查询层自动回退 reimburse_date（历史数据零影响）
    biz_date       TEXT,
    period_start   TEXT,
    period_end     TEXT,
    expense_type   TEXT NOT NULL DEFAULT '',
    amount         TEXT NOT NULL,
    invoice_no     TEXT NOT NULL DEFAULT '',
    invoice_date   TEXT,
    remark         TEXT NOT NULL DEFAULT '',
    extra_data     TEXT NOT NULL DEFAULT '{}',
    source_row     INTEGER,
    parent_id      INTEGER,
    split_type     TEXT NOT NULL DEFAULT 'none',
    raw_row        TEXT NOT NULL DEFAULT '{}',
    row_index      INTEGER NOT NULL,
    dup_flag       INTEGER NOT NULL DEFAULT 0,
    dup_source     TEXT NOT NULL DEFAULT '',
    -- 归属员工（数据隔离：员工只能看到自己提交的报销单）
    owner_user_id  INTEGER,
    -- 软删除标记：常规删除只写 deleted_at，物理删除仅在回收站「彻底删除」/自动清理时发生
    deleted_at     TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_reimburse_batch_no
    ON reimburse(batch_id, reimburse_no, row_index);

CREATE INDEX IF NOT EXISTS idx_reimburse_no     ON reimburse(reimburse_no);
CREATE INDEX IF NOT EXISTS idx_reimburse_amount ON reimburse(amount);

-- 报销单模板表（设计 §4.2）
CREATE TABLE IF NOT EXISTS reimburse_template (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    enterprise_id     INTEGER,
    user_id           INTEGER,
    name              TEXT NOT NULL,
    description       TEXT NOT NULL DEFAULT '',
    is_default        INTEGER NOT NULL DEFAULT 0,
    is_system         INTEGER NOT NULL DEFAULT 0,
    fields_config     TEXT NOT NULL DEFAULT '{}',
    rules_config      TEXT NOT NULL DEFAULT '[]',
    header_fingerprint TEXT,
    usage_count       INTEGER NOT NULL DEFAULT 0,
    deleted_at        TEXT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_template_enterprise ON reimburse_template(enterprise_id);
CREATE INDEX IF NOT EXISTS idx_template_fingerprint ON reimburse_template(header_fingerprint);

-- 映射缓存表（设计 §4.6）：记住"表头 → 字段"的映射关系，下次自动套用
CREATE TABLE IF NOT EXISTS mapping_cache (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    enterprise_id      INTEGER,
    user_id            INTEGER,
    header_fingerprint TEXT NOT NULL,
    template_id        INTEGER NOT NULL,
    headers            TEXT NOT NULL,
    mapping            TEXT NOT NULL DEFAULT '{}',
    last_used_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    use_count          INTEGER NOT NULL DEFAULT 1,
    UNIQUE(enterprise_id, header_fingerprint)
);

CREATE INDEX IF NOT EXISTS idx_mapping_fingerprint ON mapping_cache(header_fingerprint);

CREATE TABLE IF NOT EXISTS match_result (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id   INTEGER NOT NULL,
    reimburse_id INTEGER,
    match_type   TEXT NOT NULL
                 CHECK(match_type IN ('exact','composite','fuzzy','many_to_one','one_to_many','manual')),
    match_score  REAL NOT NULL DEFAULT 0.0 CHECK(match_score BETWEEN 0 AND 1),
    status       TEXT NOT NULL
                 CHECK(status IN ('PENDING','MATCHED','SUSPICIOUS','CONFLICT','UNMATCHED','CONFIRMED','REJECTED')),
    diff_fields  TEXT NOT NULL DEFAULT '[]',
    match_points TEXT NOT NULL DEFAULT '[]',
    message      TEXT NOT NULL DEFAULT '',
    warning_msg  TEXT NOT NULL DEFAULT '',
    detail       TEXT NOT NULL DEFAULT '{}',
    confirmed_by TEXT,
    confirmed_at TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY(invoice_id) REFERENCES invoice(id) ON DELETE CASCADE,
    FOREIGN KEY(reimburse_id) REFERENCES reimburse(id) ON DELETE CASCADE
);

-- 不变量 I3: 一张发票最多一条生效匹配
CREATE UNIQUE INDEX IF NOT EXISTS uq_match_invoice_active
    ON match_result(invoice_id)
    WHERE status IN ('MATCHED','CONFIRMED');

-- 不变量 I4: 一条报销单最多一条生效匹配（汇总匹配经 match_pair 关联，
-- 其 match_result.reimburse_id 为 NULL，天然不受此索引约束）
CREATE UNIQUE INDEX IF NOT EXISTS uq_match_reimburse_active
    ON match_result(reimburse_id)
    WHERE status IN ('MATCHED','CONFIRMED') AND reimburse_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS match_pair (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id     INTEGER NOT NULL,
    invoice_id   INTEGER NOT NULL,
    reimburse_id INTEGER NOT NULL,
    FOREIGN KEY(match_id) REFERENCES match_result(id) ON DELETE CASCADE,
    FOREIGN KEY(invoice_id) REFERENCES invoice(id) ON DELETE CASCADE,
    FOREIGN KEY(reimburse_id) REFERENCES reimburse(id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_match_pair ON match_pair(match_id, invoice_id, reimburse_id);

CREATE TABLE IF NOT EXISTS invoice_status_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id  INTEGER NOT NULL,
    from_status TEXT,
    to_status   TEXT NOT NULL,
    reason      TEXT NOT NULL DEFAULT '',
    operator    TEXT NOT NULL DEFAULT 'system',
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY(invoice_id) REFERENCES invoice(id) ON DELETE CASCADE
);

""" + RULE_DDL + """

CREATE INDEX IF NOT EXISTS idx_rule_priority ON rule(enabled, priority);

CREATE TABLE IF NOT EXISTS company_profile (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    tax_no     TEXT NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_company_tax_no ON company_profile(tax_no);

-- 费用分类字典：分类只能禁用、不能物理删除（禁用后新建时隐藏，历史数据正常显示）
CREATE TABLE IF NOT EXISTS category_dict (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    is_builtin INTEGER NOT NULL DEFAULT 0,
    enabled    INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 报销单侧分类决策：与发票侧相互独立（未匹配时互不影响）
CREATE TABLE IF NOT EXISTS reimburse_category (
    reimburse_id INTEGER PRIMARY KEY,
    category     TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT 'manual',
    version      INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY(reimburse_id) REFERENCES reimburse(id) ON DELETE CASCADE
);

-- 已匹配双方的分类冲突：resolution 为空 = 待处理，keep = 保留差异
CREATE TABLE IF NOT EXISTS category_conflict (
    reimburse_id       INTEGER PRIMARY KEY,
    invoice_category   TEXT NOT NULL DEFAULT '',
    reimburse_category TEXT NOT NULL DEFAULT '',
    detail             TEXT NOT NULL DEFAULT '',
    resolution         TEXT NOT NULL DEFAULT ''
                       CHECK(resolution IN ('','reimburse','invoice','keep')),
    detected_at        TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    resolved_at        TEXT,
    FOREIGN KEY(reimburse_id) REFERENCES reimburse(id) ON DELETE CASCADE
);

-- 全量审计日志：字典维护、单条/批量修改、冲突仲裁、解除匹配
CREATE TABLE IF NOT EXISTS audit_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    action       TEXT NOT NULL,
    target_type  TEXT NOT NULL,
    target_id    TEXT NOT NULL DEFAULT '',
    target_label TEXT NOT NULL DEFAULT '',
    old_value    TEXT NOT NULL DEFAULT '',
    new_value    TEXT NOT NULL DEFAULT '',
    operator     TEXT NOT NULL DEFAULT 'admin',
    detail       TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at);

-- 轻量 KV：存自增序列等全局状态（reimburse_service 的 BX-* 自增等）
CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 本地账号（多角色：管理员 / 财务 / 普通员工）
-- recovery_hash：16 位应急恢复码的 PBKDF2 哈希，明文只在生成时展示一次
CREATE TABLE IF NOT EXISTS app_user (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    username       TEXT NOT NULL,
    display_name   TEXT NOT NULL DEFAULT '',
    role           TEXT NOT NULL DEFAULT 'employee'
                   CHECK(role IN ('admin','finance','employee')),
    password_hash  TEXT NOT NULL,
    recovery_hash  TEXT NOT NULL DEFAULT '',
    is_active      INTEGER NOT NULL DEFAULT 1,
    -- 强制改密标记：管理员重置密码后置 1，用户改密成功后清零
    must_change_pwd INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    last_login_at  TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_app_user_username ON app_user(username);

-- 授权状态（单行，id 固定为 1）：套餐/授权码/激活时间/年限
-- 保留自旧版离线授权：数据交接与备份恢复时原样搬运，不影响云端授权流程
CREATE TABLE IF NOT EXISTS license_state (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    plan          TEXT NOT NULL DEFAULT 'free',
    license_code  TEXT NOT NULL DEFAULT '',
    activated_at  TEXT,
    years         INTEGER,
    extra_json    TEXT NOT NULL DEFAULT '{}'
);

-- 免费版月度额度（P2-2 防刷：与系统隐藏目录记录双写，校验取最大值）
CREATE TABLE IF NOT EXISTS quota_usage (
    month      TEXT PRIMARY KEY,
    used       INTEGER NOT NULL DEFAULT 0,
    sig        TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
"""


def connect() -> sqlite3.Connection:
    """打开数据库连接（每次独立连接，外键开启，行工厂 Row）。

    - timeout=30：SQLite 内部 busy_timeout，被其他连接锁库时最多等 30 秒；
    - PRAGMA busy_timeout = 30000：显式兜底（某些 Python/sqlite3 版本不会把 timeout 透传为 pragma）；
    - 同步级别默认 FULL（断电安全）；受限环境可经 FAPIAO_SYNC 降级（见 config.py 注释）。
    """
    if _connections_suspended.is_set():
        raise DatabaseSuspendedError("系统正在恢复数据，数据库连接已暂停")
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    if settings.db_synchronous in ("FULL", "NORMAL", "OFF"):
        conn.execute(f"PRAGMA synchronous = {settings.db_synchronous}")
    with _open_conns_lock:
        _open_conns.add(conn)
    return conn


def dispose() -> int:
    """强制关闭所有活跃数据库连接，返回关闭数量。

    数据恢复（覆盖 .db 文件）前必须调用：Windows 下打开的连接会锁定
    数据库文件，导致重命名/覆盖失败。本架构连接为按调用创建、用完即关，
    正常情况此处为 0；异常残留的连接在此被兜底强制释放。
    """
    with _open_conns_lock:
        conns = list(_open_conns)
    n = 0
    for conn in conns:
        try:
            conn.close()
            n += 1
        except Exception:
            pass
        finally:
            with _open_conns_lock:
                _open_conns.discard(conn)
    if n:
        logger.info("dispose: 强制关闭了 %s 个残留数据库连接", n)
    return n


def after_commit(callback: Callable[[], None]) -> None:
    """登记仅在当前事务成功提交后执行的回调；回滚时自动丢弃。"""
    callbacks = _after_commit_callbacks.get()
    if callbacks is None:
        raise RuntimeError("after_commit 只能在 db.tx() 内调用")
    callbacks.append(callback)


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    """事务上下文（不变量 I9）；提交回调在原连接提交并关闭后执行。"""
    conn = connect()
    callbacks = []
    token = _after_commit_callbacks.set(callbacks)
    committed = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
        committed = True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
        with _open_conns_lock:
            _open_conns.discard(conn)
        _after_commit_callbacks.reset(token)
    if committed:
        for callback in callbacks:
            callback()


@contextmanager
def read() -> Iterator[sqlite3.Connection]:
    """只读连接上下文。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()
        with _open_conns_lock:
            _open_conns.discard(conn)


def init_schema() -> None:
    """建表（幂等）。应用启动时调用。"""
    with tx() as conn:
        conn.executescript(SCHEMA_SQL)
        _migrate(conn)
    logger.info("数据库 schema 初始化完成: %s", settings.db_path)


def _migrate(conn: sqlite3.Connection) -> None:
    """幂等迁移：为旧库补充 reimburse 新列与内置经典模板。"""
    # 1. reimburse 表新增列（SQLite 不支持 ADD COLUMN IF NOT EXISTS，需手动检测）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(reimburse)").fetchall()}
    for col, ddl in [
        ("template_id", "ALTER TABLE reimburse ADD COLUMN template_id INTEGER"),
        ("source_file", "ALTER TABLE reimburse ADD COLUMN source_file TEXT NOT NULL DEFAULT ''"),
        ("file_hash",   "ALTER TABLE reimburse ADD COLUMN file_hash TEXT NOT NULL DEFAULT ''"),
        ("extra_data",  "ALTER TABLE reimburse ADD COLUMN extra_data TEXT NOT NULL DEFAULT '{}'"),
        ("source_row",  "ALTER TABLE reimburse ADD COLUMN source_row INTEGER"),
        ("parent_id",   "ALTER TABLE reimburse ADD COLUMN parent_id INTEGER"),
        ("split_type",  "ALTER TABLE reimburse ADD COLUMN split_type TEXT NOT NULL DEFAULT 'none'"),
        ("dup_flag",    "ALTER TABLE reimburse ADD COLUMN dup_flag INTEGER NOT NULL DEFAULT 0"),
        ("dup_source",  "ALTER TABLE reimburse ADD COLUMN dup_source TEXT NOT NULL DEFAULT ''"),
        # 核心业务日期：只增不改，历史行留空（查询层自动回退 reimburse_date）
        ("biz_date",    "ALTER TABLE reimburse ADD COLUMN biz_date TEXT"),
    ]:
        if col not in cols:
            conn.execute(ddl)
            logger.info("迁移: reimburse 表新增列 %s", col)

    # 1a00. biz_date 历史回填：有报销日期的行复制一份，避免筛选口径摇摆
    #      （仅回填空值，不覆盖导入时已识别的业务日期；幂等可重复执行）
    conn.execute(
        "UPDATE reimburse SET biz_date = reimburse_date "
        "WHERE biz_date IS NULL AND reimburse_date IS NOT NULL AND reimburse_date != ''"
    )

    # 1a0. 软删除：invoice / reimburse 增加 deleted_at（常规删除禁止物理删除）
    inv_cols = {r[1] for r in conn.execute("PRAGMA table_info(invoice)").fetchall()}
    if "deleted_at" not in inv_cols:
        conn.execute("ALTER TABLE invoice ADD COLUMN deleted_at TEXT")
        logger.info("迁移: invoice 表新增列 deleted_at")
    if "deleted_at" not in cols:
        conn.execute("ALTER TABLE reimburse ADD COLUMN deleted_at TEXT")
        logger.info("迁移: reimburse 表新增列 deleted_at")
    # 1a1. 仅清理原件标记：保留台账数据但原件已按需物理删除
    if "is_attachment_deleted" not in inv_cols:
        conn.execute("ALTER TABLE invoice ADD COLUMN is_attachment_deleted INTEGER NOT NULL DEFAULT 0")
        logger.info("迁移: invoice 表新增列 is_attachment_deleted")
    # 1a1a. 闭环字段：已报销金额 + 是否闭环（严禁一票多报/拆分报销）
    if "matched_amount" not in inv_cols:
        conn.execute("ALTER TABLE invoice ADD COLUMN matched_amount TEXT NOT NULL DEFAULT '0.00'")
        logger.info("迁移: invoice 表新增列 matched_amount")
    if "is_closed" not in inv_cols:
        conn.execute("ALTER TABLE invoice ADD COLUMN is_closed INTEGER NOT NULL DEFAULT 0")
        logger.info("迁移: invoice 表新增列 is_closed")
    if "risk_note" not in inv_cols:
        conn.execute("ALTER TABLE invoice ADD COLUMN risk_note TEXT NOT NULL DEFAULT ''")
        logger.info("迁移: invoice 表新增列 risk_note")
    # 历史数据补齐：已匹配发票一律视为闭环（金额缺失时按价税合计回填）
    conn.execute("UPDATE invoice SET is_closed = 1 WHERE status = 'MATCHED' AND is_closed = 0")
    conn.execute("UPDATE invoice SET matched_amount = COALESCE(total_amount, '0.00') "
                 "WHERE status = 'MATCHED' AND matched_amount = '0.00'")
    # 1a1b. 数据隔离：发票/报销单增加归属员工列
    if "owner_user_id" not in inv_cols:
        conn.execute("ALTER TABLE invoice ADD COLUMN owner_user_id INTEGER")
        logger.info("迁移: invoice 表新增列 owner_user_id")
    if "owner_user_id" not in cols:
        conn.execute("ALTER TABLE reimburse ADD COLUMN owner_user_id INTEGER")
        logger.info("迁移: reimburse 表新增列 owner_user_id")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_invoice_owner ON invoice(owner_user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reimburse_owner ON reimburse(owner_user_id)")
    # 审计日志 10 万级分页/联合筛选：按动作与对象类型补索引，避免全表扫描
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_log(target_type)")

    # 1a1d. 规则生效起始日：旧库补充列（空 = 不限，按发票开票日期判断）
    rcols = {r[1] for r in conn.execute("PRAGMA table_info(rule)").fetchall()}
    if "effective_from" not in rcols:
        conn.execute("ALTER TABLE rule ADD COLUMN effective_from TEXT NOT NULL DEFAULT ''")
        logger.info("迁移: rule 表新增列 effective_from")

    # 1a1d. 分类决策乐观锁：旧库补充 version 列（并发修改防护）
    for table in ("invoice_category", "reimburse_category"):
        tcols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if "version" not in tcols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN version INTEGER NOT NULL DEFAULT 0")
            logger.info("迁移: %s 表新增列 version", table)

    # 1a2. 账号表：强制改密标记（旧库补充列）
    ucols = {r[1] for r in conn.execute("PRAGMA table_info(app_user)").fetchall()}
    if "must_change_pwd" not in ucols:
        conn.execute("ALTER TABLE app_user ADD COLUMN must_change_pwd INTEGER NOT NULL DEFAULT 0")
        logger.info("迁移: app_user 表新增列 must_change_pwd")
    # 唯一约束排除软删除数据：删除后可重新导入同一文件/同号发票
    conn.execute("DROP INDEX IF EXISTS uq_invoice_file_hash")
    conn.execute("DROP INDEX IF EXISTS uq_invoice_code_no")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_invoice_file_hash "
                 "ON invoice(file_hash) WHERE deleted_at IS NULL")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_invoice_code_no "
                 "ON invoice(invoice_code, invoice_no) "
                 "WHERE invoice_code != '' AND invoice_no != '' "
                 "AND status != 'DUPLICATE' AND deleted_at IS NULL")

    # 1a. match_result 表新增 match_points（无票号场景的 ✅ 命中点，供并排比对展示）
    mcols = {r[1] for r in conn.execute("PRAGMA table_info(match_result)").fetchall()}
    if "match_points" not in mcols:
        conn.execute("ALTER TABLE match_result ADD COLUMN match_points TEXT NOT NULL DEFAULT '[]'")
        logger.info("迁移: match_result 表新增列 match_points")
    # 1a2. match_result 表新增 detail（人工干预依据 + 变更前后值，JSON；与 audit_log.detail 同源）
    if "detail" not in mcols:
        conn.execute("ALTER TABLE match_result ADD COLUMN detail TEXT NOT NULL DEFAULT '{}'")
        logger.info("迁移: match_result 表新增列 detail")
    # 1a3. match_result 表新增 warning_msg（规则仅警告时放行匹配，列表据此标黄）
    if "warning_msg" not in mcols:
        conn.execute("ALTER TABLE match_result ADD COLUMN warning_msg TEXT NOT NULL DEFAULT ''")
        logger.info("迁移: match_result 表新增列 warning_msg")

    # 1a4. rule 表升级：新增作用域/动作/标签/核心标记，并扩展规则类型
    _migrate_rule(conn)

    # 1b. invoice 表移除冗余列（items_detail 已合并为 item_summary）
    inv_cols = {r[1] for r in conn.execute("PRAGMA table_info(invoice)").fetchall()}
    for col, ddl in [
        ("items_detail", "ALTER TABLE invoice DROP COLUMN items_detail"),
    ]:
        if col in inv_cols:
            conn.execute(ddl)
            logger.info("迁移: invoice 表移除列 %s", col)

    # 2. 内置经典模板（个人版默认模板）
    from app.domain.field_registry import default_fields_config
    exists = conn.execute(
        "SELECT id FROM reimburse_template WHERE is_system = 1 AND name = ? LIMIT 1",
        ("经典模板",),
    ).fetchone()
    if not exists:
        conn.execute(
            """INSERT INTO reimburse_template
               (name, description, is_default, is_system, fields_config, rules_config)
               VALUES (?, ?, 1, 1, ?, '[]')""",
            ("经典模板", "系统内置经典模板，兼容原有导入格式",
             json.dumps(default_fields_config(), ensure_ascii=False)),
        )
        logger.info("迁移: 插入内置经典模板")

    # 3. 费用分类字典：首次启动写入内置六类（只初始化一次，之后由设置页维护）
    if conn.execute("SELECT COUNT(*) AS c FROM category_dict").fetchone()["c"] == 0:
        from app.domain.categorize import STANDARD_CATEGORIES
        for i, name in enumerate(STANDARD_CATEGORIES):
            conn.execute(
                "INSERT INTO category_dict (name, is_builtin, enabled, sort_order) VALUES (?, 1, 1, ?)",
                (name, i),
            )
        logger.info("迁移: 初始化费用分类字典 %s 项", len(STANDARD_CATEGORIES))


# 核心高频规则（设置页顶部 4 个开关，固定占据最高优先级 1~4）
CORE_RULES = [
    ("税号白名单", "buyer_tax_no", {"tax_nos": []}, 1),
    ("拦截红冲", "red_flush", {}, 2),
    ("拦截敏感词", "sensitive_words", {"words": []}, 3),
    ("限制跨期", "cross_period", {"mode": "year"}, 4),
]


def _migrate_rule(conn: sqlite3.Connection) -> None:
    """rule 表升级（幂等）：
    1. 旧库 CHECK 约束不含新类型 -> 重建表并补齐 scope/action/tags/is_core；
    2. 写入 4 条核心规则（默认开启，优先级 1~4）；未配置条件的规则本身不生效，
       即“默认打开 + 空条件=不拦截”，用户可在设置页单独关闭。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'rule'").fetchone()
    sql = (row["sql"] or "") if row else ""
    if "seller_blacklist" not in sql:
        old_cols = {r[1] for r in conn.execute("PRAGMA table_info(rule)").fetchall()}

        def pick(name: str, default: str) -> str:
            return name if name in old_cols else default

        conn.execute("ALTER TABLE rule RENAME TO rule_old")
        conn.execute(RULE_DDL.replace("IF NOT EXISTS ", ""))
        conn.execute(
            f"""INSERT INTO rule
                (id, name, rule_type, scope, action, priority, stop_on_fail,
                 config, tags, is_core, enabled, created_at)
                SELECT id, name, rule_type,
                       {pick('scope', "'invoice'")},
                       {pick('action', "'block'")},
                       priority, stop_on_fail, config,
                       {pick('tags', "'[]'")},
                       {pick('is_core', "0")},
                       enabled, created_at
                FROM rule_old"""
        )
        conn.execute("DROP TABLE rule_old")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rule_priority ON rule(enabled, priority)")
        logger.info("迁移: rule 表升级（新增作用域/动作/标签/核心标记）")

    for name, rule_type, cfg, priority in CORE_RULES:
        if conn.execute("SELECT id FROM rule WHERE is_core = 1 AND rule_type = ? LIMIT 1",
                        (rule_type,)).fetchone():
            continue
        conn.execute(
            """INSERT INTO rule
               (name, rule_type, scope, action, priority, stop_on_fail,
                config, tags, is_core, enabled)
               VALUES (?, ?, 'invoice', 'block', ?, 0, ?, '[]', 1, 1)""",
            (name, rule_type, priority, json.dumps(cfg, ensure_ascii=False)),
        )
        logger.info("迁移: 插入核心规则 %s", name)
