"""记工单：工位无电脑，先打印记工单，回来后凭单号补记实织线色。

规则：
- 领单时按当前进度快照每片的起始行与待织行（行号+字母），印在单上；
- 补记按入账时的实织记录逐片核对：已登记且同色的行跳过，
  接得上的新行一次记齐；线色冲突或跳行则整片退回并说明原因，另一片照常；
- 领单后某片确认拆过线（rip_logs 出现新记录），该片须重新领单，哪怕织回原色；
- 重置样例后所有旧单作废；提交中断可用原单重交，同色已登记行只记一次。
"""
import json

from .repository import load_active_rows, load_chart, load_pieces


def _next_no(rows):
    return max((r["row_no"] for r in rows), default=0) + 1


def current_rip_mark(db, piece_id):
    """该片最近一次拆线确认的日志 id（0 表示从未拆过）。"""
    return db.execute(
        "SELECT COALESCE(MAX(id), 0) AS m FROM rip_logs WHERE piece_id=?",
        (piece_id,)).fetchone()["m"]


def issue_ticket(db):
    """按当前进度开立记工单并快照两片，返回单号（调用方负责 commit）。"""
    chart = load_chart(db)
    active = load_active_rows(db)
    cur = db.execute("INSERT INTO tickets(code) VALUES ('')")
    ticket_id = cur.lastrowid
    code = f"D{ticket_id:05d}"
    db.execute("UPDATE tickets SET code=? WHERE id=?", (code, ticket_id))
    for piece in load_pieces(db):
        pid = piece["id"]
        start = _next_no(active.get(pid, []))
        todo = [{"row_no": no, "letter": letter}
                for no, letter in chart if no >= start]
        db.execute(
            """INSERT INTO ticket_pieces(ticket_id, piece_id, piece_name,
                                         start_row, rows_json, rip_mark)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (ticket_id, pid, piece["name"], start,
             json.dumps(todo, ensure_ascii=False), current_rip_mark(db, pid)))
    return code


def load_ticket(db, code):
    """按单号取出记工单及各片快照；不存在返回 None。"""
    row = db.execute("SELECT * FROM tickets WHERE code=?", (code,)).fetchone()
    if row is None:
        return None
    pieces = db.execute(
        "SELECT * FROM ticket_pieces WHERE ticket_id=? ORDER BY id",
        (row["id"],)).fetchall()
    return {
        "id": row["id"], "code": row["code"], "status": row["status"],
        "created_at": row["created_at"],
        "pieces": [dict(p, rows=json.loads(p["rows_json"])) for p in pieces],
    }


def recent_tickets(db, limit=10):
    return db.execute(
        "SELECT * FROM tickets ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def verify_run(active_colors, start_row, colors, chart_rows):
    """纯函数：核对一只袖片从起始行起连续补填的一段线色。

    active_colors: {row_no: color}，该片当前未拆的实织记录；
    start_row: 单上印的起始行；colors: 从起始行起逐行的补填线色；
    chart_rows: 字母图总行数。

    返回 (new_rows, skipped, error)：
      new_rows — 待入账的 [(row_no, color)...]；skipped — 跳过的同色已登记行数；
      error 非空表示整片退回（线色冲突 / 跳行 / 超出字母图）。
    """
    new_rows, skipped = [], 0
    next_no = max(active_colors, default=0) + 1
    for offset, color in enumerate(colors):
        row_no = start_row + offset
        known = active_colors.get(row_no)
        if known is not None:
            if known == color:
                skipped += 1          # 已登记且同色：跳过（重交幂等）
                continue
            return None, None, (
                f"第 {row_no} 行已登记为「{known}」，与补填的「{color}」线色冲突")
        if row_no > chart_rows:
            return None, None, f"第 {row_no} 行超出字母图（共 {chart_rows} 行）"
        if row_no != next_no:
            return None, None, (
                f"第 {row_no} 行接不上：该片实织到第 {next_no - 1} 行，补填跳行")
        new_rows.append((row_no, color))
        next_no += 1
    return new_rows, skipped, None


def fill_ticket(db, code, fills):
    """凭单补记。fills: {piece_id: [颜色, ...]}（只含本次提交的片）。

    逐片独立核对：成功片的实织行立即写入（调用方负责 commit），
    失败片整片退回、一行不写，互不影响。
    返回 (fatal, results)：fatal 为整单级错误（单号不存在/已作废），
    否则为 None；results 为 [(片名, ok, 消息)]，ok 为 True/False/None(未提交)。
    """
    ticket = load_ticket(db, code)
    if ticket is None:
        return f"记工单 {code} 不存在，请核对单号。", None
    if ticket["status"] != "open":
        return f"记工单 {code} 已作废（重置样例后旧单一律作废），请重新领单。", None

    chart = load_chart(db)
    chart_max = max((no for no, _ in chart), default=0)
    active = load_active_rows(db)
    results = []
    for tp in ticket["pieces"]:
        pid, name = tp["piece_id"], tp["piece_name"]
        colors = fills.get(pid)
        if not colors:
            results.append((name, None, "本次未提交该片，跳过。"))
            continue
        if current_rip_mark(db, pid) > tp["rip_mark"]:
            results.append((name, False,
                            "整片退回——领单后该片已确认拆线，本单对该片失效，"
                            "须重新领单（哪怕织回了原色）。"))
            continue
        active_colors = {r["row_no"]: r["color"] for r in active.get(pid, [])}
        new_rows, skipped, error = verify_run(
            active_colors, tp["start_row"], colors, chart_max)
        if error:
            results.append((name, False, f"整片退回——{error}。"))
            continue
        for row_no, color in new_rows:
            db.execute(
                "INSERT INTO rows(piece_id, row_no, color) VALUES (?, ?, ?)",
                (pid, row_no, color))
        if new_rows:
            msg = (f"已补记 {len(new_rows)} 行"
                   f"（第 {new_rows[0][0]}–{new_rows[-1][0]} 行）")
            if skipped:
                msg += f"，跳过已登记同色 {skipped} 行"
            results.append((name, True, msg + "。"))
        else:
            results.append((name, True,
                            f"补填的 {skipped} 行此前已登记且同色，无新行；"
                            "重复提交不会重复记账。"))
    return None, results
