"""全部网页路由。"""
import json

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import tickets as ticket_svc
from .db import get_db
from .repository import (insert_scheme, latest_scheme, load_active_rows,
                         load_chart, load_palette, load_pieces,
                         solve_current)
from .solver import MAX_COLORS, _rip_cost

bp = Blueprint("main", __name__)


def _parse_scheme(row):
    if row is None:
        return None
    data = dict(row)
    data["mapping"] = json.loads(row["mapping"])
    data["palette"] = json.loads(row["palette"])
    return data


def _costs_for_mapping(db, mapping):
    """用给定配色按当前有效进度重新计算两只袖片的拆行数。"""
    chart_letters = [letter for _, letter in load_chart(db)]
    active = load_active_rows(db)
    costs, knitted = {}, {}
    for piece in load_pieces(db):
        rows = active.get(piece["id"], [])
        colors = [r["color"] for r in rows]
        costs[piece["id"]] = _rip_cost(chart_letters, colors, mapping)
        knitted[piece["id"]] = colors
    return costs


@bp.route("/")
def index():
    db = get_db()
    chart = load_chart(db)
    pieces = load_pieces(db)
    active = load_active_rows(db)
    trial = _parse_scheme(latest_scheme(db, "trial"))
    adopted = _parse_scheme(latest_scheme(db, "adopted"))
    mapping = adopted["mapping"] if adopted else (trial["mapping"] if trial else None)

    piece_views = []
    for piece in pieces:
        rows = active.get(piece["id"], [])
        view_rows = []
        for r in rows:
            expected = mapping.get(r["letter"]) if mapping else None
            view_rows.append({**r, "expected": expected,
                              "mismatch": expected is not None and expected != r["color"]})
        next_no = (max((r["row_no"] for r in rows), default=0) + 1)
        piece_views.append({
            "id": piece["id"], "name": piece["name"], "rows": view_rows,
            "next_no": next_no,
            "next_letter": next(
                (letter for no, letter in chart if no == next_no), None),
        })

    ripped_history = db.execute(
        """SELECT rl.piece_id, p.name AS piece_name, rl.row_no, rl.color, rl.created_at
             FROM rip_logs rl JOIN pieces p ON p.id = rl.piece_id
            ORDER BY rl.id DESC LIMIT 20""").fetchall()
    adoption_logs = db.execute(
        "SELECT * FROM adoption_logs ORDER BY id DESC LIMIT 10").fetchall()
    parsed_logs = [dict(log, mapping=json.loads(log["mapping"]),
                        palette=json.loads(log["palette"])) for log in adoption_logs]

    return render_template(
        "index.html",
        chart=chart, palette=load_palette(db), max_colors=MAX_COLORS,
        pieces=piece_views, trial=trial, adopted=adopted,
        ripped_history=ripped_history, adoption_logs=parsed_logs,
        tickets=ticket_svc.recent_tickets(db),
    )


@bp.route("/palette", methods=["POST"])
def update_palette():
    raw = request.form.get("colors", "")
    colors = [c.strip() for c in raw.replace("，", ",").replace("、", ",")
              .replace(" ", ",").replace("\n", ",").split(",")]
    colors = list(dict.fromkeys(c for c in colors if c))
    if not colors:
        flash("至少填写一种可用色。", "error")
    elif len(colors) > MAX_COLORS:
        flash(f"最多只能给出 {MAX_COLORS} 种可用色。", "error")
    else:
        db = get_db()
        db.execute("DELETE FROM palette")
        db.executemany("INSERT INTO palette(color) VALUES (?)",
                       [(c,) for c in colors])
        db.commit()
        flash(f"可用色已更新为：{'、'.join(colors)}", "ok")
    return redirect(url_for("main.index"))


@bp.route("/rows", methods=["POST"])
def add_row():
    db = get_db()
    try:
        piece_id = int(request.form["piece_id"])
    except (KeyError, TypeError, ValueError):
        flash("袖片参数无效。", "error")
        return redirect(url_for("main.index"))
    color = request.form.get("color", "").strip()
    if not color:
        flash("请填写本行使用的线色。", "error")
        return redirect(url_for("main.index"))

    piece = db.execute("SELECT * FROM pieces WHERE id=?", (piece_id,)).fetchone()
    if piece is None:
        flash("袖片不存在。", "error")
        return redirect(url_for("main.index"))

    chart = load_chart(db)
    active = load_active_rows(db).get(piece_id, [])
    next_no = max((r["row_no"] for r in active), default=0) + 1
    if next_no > max((no for no, _ in chart), default=0):
        flash("该袖片已织完整张字母图，不能再登记新行。", "error")
        return redirect(url_for("main.index"))

    db.execute("INSERT INTO rows(piece_id, row_no, color) VALUES (?, ?, ?)",
               (piece_id, next_no, color))
    db.commit()
    letter = next(letter for no, letter in chart if no == next_no)
    flash(f"{piece['name']} 第 {next_no} 行（字母 {letter}）已登记：{color}", "ok")
    return redirect(url_for("main.index"))


def _split_colors(raw):
    """把补填输入拆成有序线色列表（不去重：相邻行本就可能同色）。"""
    tokens = [t.strip() for t in raw.replace("，", ",").replace("、", ",")
              .replace("　", ",").replace(" ", ",").replace("\n", ",")
              .split(",")]
    return [t for t in tokens if t]


@bp.route("/tickets", methods=["POST"])
def new_ticket():
    """领记工单：按当前进度快照两片待织行，转去打印页。"""
    db = get_db()
    code = ticket_svc.issue_ticket(db)
    db.commit()
    flash(f"记工单 {code} 已开立：打印后带到工位，回来后凭单号补记。", "ok")
    return redirect(url_for("main.show_ticket", code=code))


@bp.route("/tickets/<code>")
def show_ticket(code):
    """记工单打印页：单号 + 各片起始行与待织行号/字母，留空手写线色。"""
    db = get_db()
    ticket = ticket_svc.load_ticket(db, code)
    if ticket is None:
        flash(f"记工单 {code} 不存在。", "error")
        return redirect(url_for("main.index"))
    piece_states = []
    for tp in ticket["pieces"]:
        if ticket["status"] != "open":
            piece_states.append("作废")
        elif ticket_svc.current_rip_mark(db, tp["piece_id"]) > tp["rip_mark"]:
            piece_states.append("须重领")
        else:
            piece_states.append("有效")
    return render_template("ticket.html", ticket=ticket,
                           piece_states=piece_states,
                           chart=load_chart(db))


@bp.route("/tickets/fill", methods=["POST"])
def fill_ticket():
    """凭单补记：逐片核对入账，一片退回不影响另一片。"""
    db = get_db()
    code = request.form.get("code", "").strip()
    if not code:
        flash("请填写记工单号。", "error")
        return redirect(url_for("main.index"))
    fills = {}
    for key, raw in request.form.items():
        if not key.startswith("colors_"):
            continue
        try:
            piece_id = int(key[len("colors_"):])
        except ValueError:
            continue
        colors = _split_colors(raw)
        if colors:
            fills[piece_id] = colors
    if not fills:
        flash("至少为一只袖片填写实织线色。", "error")
        return redirect(url_for("main.index"))

    fatal, results = ticket_svc.fill_ticket(db, code, fills)
    if fatal:
        flash(fatal, "error")
        return redirect(url_for("main.index"))
    db.commit()
    for name, ok, msg in results:
        if ok is None:
            flash(f"{name}：{msg}", "warn")
        else:
            flash(f"{name}：{msg}", "ok" if ok else "error")
    return redirect(url_for("main.index"))


@bp.route("/trial", methods=["POST"])
def trial():
    db = get_db()
    palette = load_palette(db)
    result = solve_current(db, palette)
    if result is None:
        flash("可用色种类少于字母种类，无可行配色方案。", "error")
        return redirect(url_for("main.index"))
    insert_scheme(db, "trial", result)
    db.commit()
    names = result["piece_names"]
    detail = "；".join(
        f"{names[pid]} 拆 {cost} 行" for pid, cost in result["costs"].items())
    flash(f"试算完成：共拆 {result['total_cost']} 行（{detail}）。", "ok")
    return redirect(url_for("main.index"))


@bp.route("/adopt", methods=["POST"])
def adopt():
    db = get_db()
    trial_row = latest_scheme(db, "trial")
    palette = load_palette(db)
    fresh = solve_current(db, palette)

    if trial_row is None:
        flash("还没有试算方案，请先试算。", "error")
        return redirect(url_for("main.index"))
    if fresh is None:
        reason = "当前可用色种类少于字母种类，无可行方案；原配色照旧。"
        _log_adoption(db, "rejected", reason,
                      json.loads(trial_row["mapping"]),
                      json.loads(trial_row["palette"]))
        db.commit()
        flash(reason, "error")
        return redirect(url_for("main.index"))

    trial_mapping = json.loads(trial_row["mapping"])
    current_costs = _costs_for_mapping(db, trial_mapping)
    current_total = sum(current_costs.values())
    pieces = load_pieces(db)
    left_id, right_id = pieces[0]["id"], pieces[1]["id"]
    old_costs = {left_id: trial_row["cost_left"], right_id: trial_row["cost_right"]}

    still_min = current_total == fresh["total_cost"]
    no_more_rip = all(current_costs[pid] <= old_costs[pid] for pid in old_costs)

    if still_min and no_more_rip:
        adopted_result = {
            "mapping": trial_mapping,
            "palette": json.loads(trial_row["palette"]),
            "costs": current_costs,
            "total_cost": current_total,
        }
        insert_scheme(db, "adopted", adopted_result)
        _log_adoption(db, "accepted", "核对通过并采用",
                      trial_mapping, json.loads(trial_row["palette"]))
        db.commit()
        flash("核对通过：试算配色仍是最少拆行，且两片均无需多拆，已采用。", "ok")
        return redirect(url_for("main.index"))

    # 核对失败：给出按当前进度重算的新方案，原采用配色保持不变。
    reasons = []
    if not still_min:
        reasons.append(
            f"试算配色现在共需拆 {current_total} 行，已不是最少（最少 {fresh['total_cost']} 行）")
    if not no_more_rip:
        worse = [f"{next(p['name'] for p in pieces if p['id'] == pid)}"
                 for pid in old_costs if current_costs[pid] > old_costs[pid]]
        reasons.append(f"{'、'.join(worse)} 需要比试算时多拆")
    reason = "；".join(reasons) + "。已给出新试算方案，原配色照旧。"
    insert_scheme(db, "trial", fresh)
    _log_adoption(db, "rejected", reason,
                  trial_mapping, json.loads(trial_row["palette"]))
    db.commit()
    flash(reason, "warn")
    return redirect(url_for("main.index"))


@bp.route("/rip/confirm", methods=["POST"])
def confirm_rip():
    db = get_db()
    try:
        piece_id = int(request.form["piece_id"])
    except (KeyError, TypeError, ValueError):
        flash("袖片参数无效。", "error")
        return redirect(url_for("main.index"))
    piece = db.execute("SELECT * FROM pieces WHERE id=?", (piece_id,)).fetchone()
    adopted = latest_scheme(db, "adopted")
    if piece is None:
        flash("袖片不存在。", "error")
        return redirect(url_for("main.index"))
    if adopted is None:
        flash("还没有采用的配色方案，无法核对拆线。", "error")
        return redirect(url_for("main.index"))

    mapping = json.loads(adopted["mapping"])
    costs = _costs_for_mapping(db, mapping)
    rip_count = costs[piece_id]
    if rip_count == 0:
        flash(f"{piece['name']} 当前无需拆线。", "ok")
        return redirect(url_for("main.index"))

    tail = db.execute(
        "SELECT * FROM rows WHERE piece_id=? AND ripped=0 ORDER BY row_no DESC LIMIT ?",
        (piece_id, rip_count)).fetchall()
    for row in tail:
        db.execute("UPDATE rows SET ripped=1 WHERE id=?", (row["id"],))
        db.execute(
            "INSERT INTO rip_logs(piece_id, row_no, color) VALUES (?, ?, ?)",
            (piece_id, row["row_no"], row["color"]))
    db.commit()
    nos = "、".join(str(r["row_no"]) for r in sorted(tail, key=lambda r: r["row_no"]))
    flash(f"{piece['name']} 已确认拆掉末尾 {rip_count} 行（行号 {nos}），实织记录已保留。", "ok")
    return redirect(url_for("main.index"))


@bp.route("/reset", methods=["POST"])
def reset():
    from .seed import seed_db
    db = get_db()
    # 重置后旧记工单整单作废（保留快照备查，不再接受补记）。
    db.execute("UPDATE tickets SET status='void' WHERE status='open'")
    for table in ("rip_logs", "adoption_logs", "schemes", "rows",
                  "palette", "pieces", "chart"):
        db.execute(f"DELETE FROM {table}")
    seed_db(db)
    db.commit()
    flash("已重置为网页样例数据；此前开立的记工单全部作废。", "ok")
    return redirect(url_for("main.index"))


def _log_adoption(db, result, reason, mapping, palette):
    db.execute(
        "INSERT INTO adoption_logs(result, reason, mapping, palette) "
        "VALUES (?, ?, ?, ?)",
        (result, reason, json.dumps(mapping, ensure_ascii=False),
         json.dumps(palette, ensure_ascii=False)))
