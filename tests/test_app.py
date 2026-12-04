"""端到端自测：Flask 测试客户端 + 临时 SQLite 库。

覆盖交付要求中的两类重点：
1) 两片线色冲突时的最少拆行求解；
2) 试算之后补记进度，再采用时的核对逻辑（仍最少且不多拆才生效）。
另含：颜色不够无方案、采用核对失败出新方案且原配色照旧、拆线确认软删除。
记工单：领单快照、凭单补记（重叠跳过/冲突退回/另一片照常）、
拆线后须重新领单、重置作废旧单、中断重交幂等。
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app
from app.db import get_db
from app.repository import latest_scheme, solve_current
from app.seed import seed_db
from app.solver import find_best
from app.tickets import verify_run


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.app = create_app({"DATABASE": self.db_path, "TESTING": True,
                               "SECRET_KEY": "test"})
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.db = get_db()
        seed_db(self.db)
        self.db.commit()
        self.left_id = self.db.execute(
            "SELECT id FROM pieces ORDER BY id LIMIT 1 OFFSET 0").fetchone()["id"]
        self.right_id = self.db.execute(
            "SELECT id FROM pieces ORDER BY id LIMIT 1 OFFSET 1").fetchone()["id"]

    def tearDown(self):
        self.ctx.pop()
        self.tmp.cleanup()

    def trial_now(self):
        resp = self.client.post("/trial", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        return latest_scheme(get_db(), "trial")

    def adopt_now(self):
        return self.client.post("/adopt", follow_redirects=True)

    def add_row(self, piece_id, color):
        return self.client.post(
            "/rows", data={"piece_id": piece_id, "color": color},
            follow_redirects=True)

    def active_count(self, piece_id):
        return self.db.execute(
            "SELECT COUNT(*) c FROM rows WHERE piece_id=? AND ripped=0",
            (piece_id,)).fetchone()["c"]


class TestSolverUnit(unittest.TestCase):
    def test_prefix_rip_cost(self):
        # 第 2 行起不匹配：拆掉末尾 2 行。
        result = find_best(
            ["A", "B", "C"],
            {1: ["红", "黑", "米"]},
            ["红", "蓝", "绿"])
        self.assertEqual(result["costs"][1], 2)

    def test_no_solution_when_colors_insufficient(self):
        self.assertIsNone(find_best(["A", "B", "C"], {1: []}, ["红", "黑"]))

    def test_more_than_seven_colors_rejected(self):
        self.assertIsNone(find_best(["A"], {1: []}, list("一二三四五六七八")))


class TestColorConflict(BaseCase):
    """样例本身就是两片冲突：左袖第3行米、右袖第3行蓝，但字母同为 C。"""

    def test_min_total_rip_on_conflict(self):
        result = solve_current(self.db)
        self.assertIsNotNone(result)
        # 最优：A=红、B=黑、C=蓝 -> 左袖拆第3、4行(2行)，右袖全匹配(0行)，合计2
        self.assertEqual(result["mapping"], {"A": "红", "B": "黑", "C": "蓝"})
        self.assertEqual(result["costs"][self.left_id], 2)
        self.assertEqual(result["costs"][self.right_id], 0)
        self.assertEqual(result["total_cost"], 2)

    def test_trial_and_immediate_adopt_succeeds(self):
        self.trial_now()
        resp = self.adopt_now()
        self.assertIn("已采用", resp.get_data(as_text=True))
        adopted = latest_scheme(self.db, "adopted")
        self.assertIsNotNone(adopted)
        self.assertEqual(adopted["total_cost"], 2)

    def test_insufficient_palette_no_solution(self):
        resp = self.client.post(
            "/palette", data={"colors": "红,黑"}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        resp = self.client.post("/trial", follow_redirects=True)
        self.assertIn("无可行配色方案", resp.get_data(as_text=True))
        self.assertIsNone(latest_scheme(self.db, "trial"))


class TestProgressAfterTrial(BaseCase):
    """试算后补记进度：采用核对必须按当前进度重新判定。"""

    def test_new_knit_keeps_trial_optimal_adopt_ok(self):
        # 样例试算：C=蓝，左2/右0。
        trial = self.trial_now()
        self.assertEqual(trial["total_cost"], 2)
        # 仅给右袖补第6行（字母 C），按试算配色织蓝：右袖仍是全匹配，
        # 两片拆行数都不增加，方案也仍是最少 -> 核对通过并采用。
        self.add_row(self.right_id, "蓝")
        resp = self.adopt_now()
        self.assertIn("核对通过", resp.get_data(as_text=True))
        adopted = latest_scheme(self.db, "adopted")
        self.assertEqual(json.loads(adopted["mapping"]),
                         {"A": "红", "B": "黑", "C": "蓝"})
        self.assertEqual(adopted["cost_left"], 2)
        self.assertEqual(adopted["cost_right"], 0)

    def test_new_knit_makes_trial_worse_rejected_with_new_offer(self):
        # 试算时：C=蓝，左2/右0（C=米的方案总拆3行，更差）。
        self.trial_now()
        # 左袖补记第5行(B=黑)、第6行(C=米)。此后：
        #   C=蓝：左袖第3行起不匹配，拆4行；右袖0行 -> 总4，且左袖比试算时多拆；
        #   C=米：左袖6行全匹配拆0行；右袖第3行起不匹配拆3行 -> 总3（新最优）。
        self.add_row(self.left_id, "黑")
        self.add_row(self.left_id, "米")
        resp = self.adopt_now()
        text = resp.get_data(as_text=True)
        self.assertIn("原配色照旧", text)
        # 未产生采用方案；试算表被替换为新方案（配色翻转到 C=米）。
        self.assertIsNone(latest_scheme(self.db, "adopted"))
        new_trial = latest_scheme(self.db, "trial")
        self.assertEqual(json.loads(new_trial["mapping"])["C"], "米")
        self.assertEqual(new_trial["total_cost"], 3)
        # 核对日志同时记录“不再最少”和“某片多拆”两类原因。
        log = self.db.execute(
            "SELECT * FROM adoption_logs ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(log["result"], "rejected")
        self.assertIn("多拆", log["reason"])
        self.assertIn("不是最少", log["reason"])

    def test_shrink_palette_at_adopt_gives_no_solution_keeps_old(self):
        self.trial_now()
        # 先采用一套，再把可用色缩到 2 种（字母有 3 个）。
        self.adopt_now()
        self.client.post("/palette", data={"colors": "红,黑"},
                         follow_redirects=True)
        resp = self.adopt_now()
        self.assertIn("无可行方案", resp.get_data(as_text=True))
        # 原采用方案照旧。
        adopted = latest_scheme(self.db, "adopted")
        self.assertIsNotNone(adopted)
        self.assertEqual(len(json.loads(adopted["mapping"])), 3)


class TestRipConfirm(BaseCase):
    def test_rip_soft_deletes_tail_and_keeps_history(self):
        self.trial_now()
        self.adopt_now()
        before = self.active_count(self.left_id)
        total_before = self.db.execute(
            "SELECT COUNT(*) c FROM rows WHERE piece_id=?",
            (self.left_id,)).fetchone()["c"]
        resp = self.client.post(
            "/rip/confirm", data={"piece_id": self.left_id},
            follow_redirects=True)
        self.assertIn("已确认拆掉末尾 2 行", resp.get_data(as_text=True))
        self.assertEqual(self.active_count(self.left_id), before - 2)
        # 物理记录一条不少，只是 ripped=1；rip_logs 留痕。
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) c FROM rows WHERE piece_id=?",
                            (self.left_id,)).fetchone()["c"], total_before)
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) c FROM rip_logs WHERE piece_id=?",
                (self.left_id,)).fetchone()["c"], 2)
        # 拆掉后重新求解，左袖剩余两行与方案完全匹配，拆行归零。
        result = solve_current(self.db)
        self.assertEqual(result["costs"][self.left_id], 0)

    def test_rip_requires_adopted_scheme(self):
        resp = self.client.post(
            "/rip/confirm", data={"piece_id": self.left_id},
            follow_redirects=True)
        self.assertIn("还没有采用的配色方案", resp.get_data(as_text=True))

    def test_invalid_piece_param_does_not_crash(self):
        resp = self.client.post(
            "/rows", data={"piece_id": "abc", "color": "红"},
            follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("袖片参数无效", resp.get_data(as_text=True))
        resp = self.client.post(
            "/rip/confirm", data={"piece_id": "999"},
            follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("袖片不存在", resp.get_data(as_text=True))


class TestVerifyRun(unittest.TestCase):
    """补记核对纯函数：同色跳过、新行接齐、冲突/跳行/超图整片退回。"""

    def test_skip_same_color_and_append_new(self):
        new, skipped, err = verify_run({1: "红", 2: "黑"}, 2, ["黑", "米"], 6)
        self.assertIsNone(err)
        self.assertEqual(skipped, 1)            # 第2行同色跳过
        self.assertEqual(new, [(3, "米")])      # 第3行接上，一次记齐

    def test_same_color_resubmit_records_nothing(self):
        new, skipped, err = verify_run({1: "红", 2: "黑"}, 1, ["红", "黑"], 6)
        self.assertIsNone(err)
        self.assertEqual(skipped, 2)
        self.assertEqual(new, [])

    def test_conflict_reported(self):
        new, skipped, err = verify_run({1: "红", 2: "黑"}, 2, ["蓝"], 6)
        self.assertIsNone(new)
        self.assertIn("冲突", err)

    def test_gap_reported(self):
        # 只织到第1行，却从第3行补起：接不上，跳行。
        new, skipped, err = verify_run({1: "红"}, 3, ["米"], 6)
        self.assertIsNone(new)
        self.assertIn("跳行", err)

    def test_beyond_chart_reported(self):
        # 已织到第4行，从第5行补3色：第5、6行接得上，第7行越出字母图。
        active = {1: "红", 2: "黑", 3: "米", 4: "红"}
        new, skipped, err = verify_run(active, 5, ["黑", "米", "蓝"], 6)
        self.assertIsNone(new)
        self.assertIn("超出字母图", err)


class TestTickets(BaseCase):
    """记工单：领单打印、凭单补记、拆线重领、重置作废、重交幂等。"""

    def issue(self):
        resp = self.client.post("/tickets", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        return resp.headers["Location"].rstrip("/").split("/")[-1]

    def fill(self, code, left=None, right=None):
        data = {"code": code}
        if left is not None:
            data[f"colors_{self.left_id}"] = left
        if right is not None:
            data[f"colors_{self.right_id}"] = right
        return self.client.post("/tickets/fill", data=data,
                                follow_redirects=True)

    def test_issue_snapshots_next_rows_and_prints(self):
        code = self.issue()
        text = self.client.get(f"/tickets/{code}").get_data(as_text=True)
        self.assertIn(code, text)
        self.assertIn("从第 5 行起织", text)   # 左袖织了4行
        self.assertIn("从第 6 行起织", text)   # 右袖织了5行
        self.assertIn("打印本单", text)
        snap = self.db.execute(
            "SELECT * FROM ticket_pieces WHERE piece_id=?",
            (self.left_id,)).fetchone()
        self.assertEqual(snap["start_row"], 5)
        self.assertEqual(json.loads(snap["rows_json"]),
                         [{"row_no": 5, "letter": "B"},
                          {"row_no": 6, "letter": "C"}])
        # 首页能查到这张单
        self.assertIn(code, self.client.get("/").get_data(as_text=True))

    def test_fill_registers_contiguous_run(self):
        code = self.issue()
        resp = self.fill(code, left="黑,米")
        text = resp.get_data(as_text=True)
        self.assertIn("已补记 2 行（第 5–6 行）", text)
        self.assertEqual(self.active_count(self.left_id), 6)
        self.assertEqual(self.active_count(self.right_id), 5)  # 右袖没提交，不动

    def test_overlap_skip_and_interrupted_resubmit_idempotent(self):
        # 重叠补记：领单后第5行经单行登记先入账（同色），凭单补记时跳过。
        code = self.issue()
        self.add_row(self.left_id, "黑")
        resp = self.fill(code, left="黑，灰")
        text = resp.get_data(as_text=True)
        self.assertIn("跳过已登记同色 1 行", text)
        self.assertIn("已补记 1 行（第 6–6 行）", text)
        self.assertEqual(self.active_count(self.left_id), 6)
        total = self.db.execute(
            "SELECT COUNT(*) c FROM rows WHERE piece_id=?",
            (self.left_id,)).fetchone()["c"]
        # 提交中断后用原单原样重交：全部同色跳过，一行不多记。
        resp = self.fill(code, left="黑，灰")
        self.assertIn("无新行", resp.get_data(as_text=True))
        self.assertEqual(self.active_count(self.left_id), 6)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) c FROM rows WHERE piece_id=?",
                            (self.left_id,)).fetchone()["c"], total)

    def test_conflict_rejects_one_piece_other_proceeds(self):
        code = self.issue()
        self.add_row(self.left_id, "黑")       # 第5行已登记为黑
        resp = self.fill(code, left="灰", right="蓝")  # 左袖补灰冲突，右袖正常
        text = resp.get_data(as_text=True)
        self.assertIn("整片退回", text)
        self.assertIn("线色冲突", text)
        self.assertIn("已补记 1 行（第 6–6 行）", text)
        self.assertEqual(self.active_count(self.left_id), 5)   # 左袖一行未补
        self.assertEqual(self.active_count(self.right_id), 6)  # 右袖照常

    def test_beyond_chart_rejected(self):
        code = self.issue()
        resp = self.fill(code, left="黑,米,蓝")  # 左袖起始第5行，补3行越出6行图
        self.assertIn("超出字母图", resp.get_data(as_text=True))
        self.assertEqual(self.active_count(self.left_id), 4)

    def test_rip_after_issue_requires_new_ticket_even_same_colors(self):
        self.trial_now()
        self.adopt_now()
        code = self.issue()
        # 实际拆线后确认：左袖按采用配色拆掉末尾2行（第3、4行）。
        self.client.post("/rip/confirm", data={"piece_id": self.left_id},
                         follow_redirects=True)
        self.assertEqual(self.active_count(self.left_id), 2)
        # 哪怕织回了原色，旧单对左袖也失效；右袖照常。
        resp = self.fill(code, left="米,红", right="蓝")
        text = resp.get_data(as_text=True)
        self.assertIn("须重新领单", text)
        self.assertIn("已补记 1 行（第 6–6 行）", text)
        self.assertEqual(self.active_count(self.left_id), 2)
        self.assertEqual(self.active_count(self.right_id), 6)
        # 重新领单后按新起始行（第3行）补记，织回原色也照收。
        code2 = self.issue()
        resp = self.fill(code2, left="米,红")
        self.assertIn("已补记 2 行（第 3–4 行）", resp.get_data(as_text=True))
        self.assertEqual(self.active_count(self.left_id), 4)

    def test_reset_voids_old_ticket(self):
        code = self.issue()
        self.client.post("/reset", follow_redirects=True)
        resp = self.fill(code, left="黑")
        self.assertIn("已作废", resp.get_data(as_text=True))
        self.assertEqual(self.active_count(self.left_id), 4)  # 样例进度未变
        # 首页最近记工单里该单显示已作废
        text = self.client.get("/").get_data(as_text=True)
        self.assertIn(code, text)
        self.assertIn("已作废", text)

    def test_unknown_code_rejected(self):
        resp = self.fill("D99999", left="黑")
        self.assertIn("不存在", resp.get_data(as_text=True))
        self.assertEqual(self.active_count(self.left_id), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
