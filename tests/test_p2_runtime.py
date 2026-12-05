"""Runtime regressions for view-as navigation and SQLite transaction semantics.

This suite never imports or starts server.py. JavaScript function bodies are
extracted from app.js and run in a Node vm with a deliberately small fake DOM.
SQLite cases use only temporary databases.
"""

import ast
import json
import pathlib
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_JS = ROOT / "static" / "app.js"
SERVER_PY = ROOT / "server.py"
STYLE_CSS = ROOT / "static" / "style.css"


def production_read_tx_class():
    """Compile the real read_tx class node without importing server.py."""
    tree = ast.parse(SERVER_PY.read_text(encoding="utf-8"))
    node = next(
        item for item in tree.body
        if isinstance(item, ast.ClassDef) and item.name == "read_tx"
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    bindings = {"connection": None}
    namespace = {"db": lambda: bindings["connection"]}
    exec(compile(module, str(SERVER_PY), "exec"), namespace)
    return namespace["read_tx"], bindings


def production_study_credit_sources():
    """Return the real API method and study_credit DDL source strings."""
    source = SERVER_PY.read_text(encoding="utf-8")
    tree = ast.parse(source)
    handler = next(
        item for item in tree.body
        if isinstance(item, ast.ClassDef) and item.name == "Handler"
    )
    method = next(
        item for item in handler.body
        if isinstance(item, ast.FunctionDef) and item.name == "api_study_time"
    )
    method_source = ast.get_source_segment(source, method)
    ddl = next(
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and "CREATE TABLE IF NOT EXISTS study_credit" in node.value
    )
    return method_source, ddl


def extract_js_function(source, name):
    """Extract one top-level function using lexical brace balancing."""
    match = re.search(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", source)
    if not match:
        raise AssertionError("Function not found: " + name)
    start = match.start()
    brace_start = source.find("{", match.start())
    depth = 0
    state = "code"
    escaped = False
    i = brace_start
    while i < len(source):
        char = source[i]
        nxt = source[i + 1] if i + 1 < len(source) else ""
        if state == "code":
            if char == "'":
                state = "single"
            elif char == '"':
                state = "double"
            elif char == "`":
                state = "template"
            elif char == "/" and nxt == "/":
                state = "line_comment"
                i += 1
            elif char == "/" and nxt == "*":
                state = "block_comment"
                i += 1
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return source[start:i + 1]
        elif state in ("single", "double", "template"):
            quote = {"single": "'", "double": '"', "template": "`"}[state]
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                state = "code"
        elif state == "line_comment":
            if char == "\n":
                state = "code"
        elif state == "block_comment" and char == "*" and nxt == "/":
            state = "code"
            i += 1
        i += 1
    raise AssertionError("Unclosed function body: " + name)


def run_js(function_names, test_body):
    """Execute selected app functions in Node vm and return JSON results."""
    if not shutil.which("node"):
        raise unittest.SkipTest("Node.js is required for frontend runtime tests")
    source = APP_JS.read_text(encoding="utf-8")
    extracted = {name: extract_js_function(source, name) for name in set(function_names) | {"setViewAs"}}
    declarations = "\n".join([
        "const VIEWAS_KEY = 'kg_viewas';",
        "const VIEWAS_BLOCK = ['#/study', '#/review', '#/exam', '#/settings', '#/coach', '#/coach/encourage'];",
        "let VIEWAS = sessionStorage.getItem(VIEWAS_KEY) || '';",
        "let VIEWAS_NAME = sessionStorage.getItem(VIEWAS_KEY + '_n') || '';",
        "let VAS_TIMER = 17;",
        "function viewDashboard() { events.push(['dashboard', VIEWAS]); return Promise.resolve(); }",
        "function renderCoachShell() {}",
        "function renderNav() {}",
        *(extracted[name] for name in ["setViewAs"] + [n for n in function_names if n != "setViewAs"]),
    ])
    script = r"""
const vm = require('node:vm');
const session = new Map([['kg_viewas', 'student-1'], ['kg_viewas_n', 'Learner']]);
const events = [];
const store = {
  getItem: key => session.has(key) ? session.get(key) : null,
  setItem: (key, value) => session.set(key, String(value)),
  removeItem: key => session.delete(key)
};
const location = { hash: '#/', protocol: 'http:' };
const timerIds = new Set([17]);
const context = {
  console,
  sessionStorage: store,
  session,
  timerIds,
  location,
  URLSearchParams,
  state: { tpoll: null, gradeCtx: {} },
  window: { addEventListener() {} },
  document: {
    documentElement: { setAttribute() {} },
    querySelectorAll() { return []; }
  },
  navLinks: [],
  clearInterval(id) { timerIds.delete(id); events.push(['clearInterval', id]); },
  clearTimeout() {},
  viewDashboard() { events.push(['dashboard', this.VIEWAS]); return Promise.resolve(); },
  fatal(error) { events.push(['fatal', String(error)]); },
  route() { events.push(['route', this.VIEWAS]); },
  refreshSide() { events.push(['refreshSide']); return Promise.resolve(); },
  stSync() {}, pauseClock() {}, captureInk() {}, flushReportGrades() {}, toast(msg) { events.push(['toast', msg]); },
  document: {
    documentElement: { setAttribute() {} },
    querySelectorAll() { return []; }
  },
  URLSearchParams,
  events,
  timerIds
};
""" + "\nvm.createContext(context);\nvm.runInContext(" + json.dumps(declarations + "\n" + test_body) + ", context);\n"
    result = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise AssertionError("Node vm failed: " + result.stderr)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise AssertionError("Node vm returned invalid JSON: " + result.stdout) from error


class ViewAsRuntimeTest(unittest.TestCase):
    def test_clear_expired_on_root_clears_session_stops_timer_and_refreshes_self(self):
        result = run_js(["clearExpiredViewAs"], r"""
(async () => {
  location.hash = '#/';
  await clearExpiredViewAs();
  console.log(JSON.stringify({ session: Array.from(session.entries()), timer: Array.from(timerIds), events }));
})();
""")
        self.assertEqual(result["session"], [])
        self.assertEqual(result["timer"], [])
        self.assertIn(["dashboard", ""], result["events"])

    def test_clear_expired_off_root_routes_to_coach_without_dashboard(self):
        result = run_js(["clearExpiredViewAs"], r"""
location.hash = '#/stats?range=7';
clearExpiredViewAs();
console.log(JSON.stringify({ hash: location.hash, events }));
""")
        self.assertEqual(result["hash"], "#/coach")
        self.assertFalse(any(event[0] == "dashboard" for event in result["events"]))

    def test_route_blocks_study_review_and_settings_during_view_as(self):
        for blocked in ("#/study", "#/review", "#/settings"):
            with self.subTest(route=blocked):
                result = run_js(["route"], """
location.hash = %s;
route();
console.log(JSON.stringify({ hash: location.hash, events }));
""" % json.dumps(blocked))
                self.assertEqual(result["hash"], "#/")
                self.assertTrue(any(event[0] == "toast" for event in result["events"]))
                self.assertFalse(any(event[0] in ("dashboard", "route") for event in result["events"]))

    def test_exit_view_as_same_root_hash_refreshes_self_dashboard(self):
        result = run_js(["exitViewAs"], r"""
location.hash = '#/';
exitViewAs();
console.log(JSON.stringify({ session: Array.from(session.entries()), hash: location.hash, events }));
""")
        self.assertEqual(result["session"], [])
        self.assertEqual(result["hash"], "#/")
        self.assertIn(["dashboard", ""], result["events"])


class GradeConfirmationTest(unittest.TestCase):
    def test_failed_grade_stays_on_question_and_can_be_retried(self):
        source = APP_JS.read_text(encoding="utf-8")
        grade = extract_js_function(source, "doGrade")
        script = grade + r"""
const assert = require('node:assert/strict');
const card = { id: 42, qid: 'test-card' };
const S = { queue: [card], idx: 0, chosen: 'A', gid: 'test-group', times: [], rev: {} };
const state = { session: S };
const events = [];
let reply = new Error('offline');
const POST = async (_, body) => {
  events.push(['request', body.revise]);
  if (reply instanceof Error) throw reply;
  return reply;
};
const isRev = () => true;
const qElapsed = () => 123;
const stopLimitTimer = () => {};
const toast = text => events.push(['toast', text]);
// doGrade 评分成功后会顺手刷新顶栏的「下次复习」提示，这里给个最小 DOM 即可
const document = { getElementById: () => null };
// 「揭晓答案后 0.3 秒内不接评分」的防误触闸门由外层提供，这里放开以便测评分流程本身
const gradeReady = () => true;
const markPractice = () => events.push(['mark']);
const refreshSide = () => {};
const saveSession = () => {};
const syncRevGrade = () => {};
const gradeLabel = String;
const nextCard = () => events.push(['next']);
(async () => {
  for (const failure of [new Error('offline'), {}]) {
    reply = failure;
    events.length = 0;
    await doGrade(4);
    assert.equal(S._grading, false);
    assert.equal(S.rev[42].g, undefined);
    assert.deepEqual(S.times, []);
    assert.deepEqual(events, [['request', 0], ['toast', '评分未确认，请检查网络后重试']]);
  }
  events.length = 0;
  reply = {ok: true, interval: 1};
  await doGrade(4);
  assert.equal(S.rev[42].g, 4);
  assert.deepEqual(S.times, [123]);
  assert.deepEqual(events.map(event => event[0]), ['request', 'mark', 'toast', 'next']);
  events.length = 0;
  reply = new Error('offline');
  await doGrade(3);
  assert.equal(S.rev[42].g, 4);
  assert.equal(S.rev[42].iv, 1);
  assert.deepEqual(events, [['request', 1], ['toast', '评分未确认，请检查网络后重试']]);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        if not shutil.which("node"):
            self.skipTest("Node.js unavailable")
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)


class StudyCreditAndReadTransactionTest(unittest.TestCase):
    def setUp(self):
        self.ReadTx, self.read_tx_bindings = production_read_tx_class()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = pathlib.Path(self.temp_dir.name) / "runtime.sqlite3"
        self.writer = sqlite3.connect(self.db_path, timeout=5, check_same_thread=False)
        self.writer.execute("PRAGMA journal_mode=WAL")
        self.writer.execute("PRAGMA busy_timeout=5000")
        self.writer.executescript("""
            CREATE TABLE study_time(uid TEXT NOT NULL, day TEXT NOT NULL, ms INTEGER NOT NULL DEFAULT 0,
                                    PRIMARY KEY(uid, day));
            CREATE TABLE study_credit(uid TEXT NOT NULL, rid TEXT NOT NULL, day TEXT, ms INTEGER NOT NULL,
                                      ts TEXT, PRIMARY KEY(uid, rid));
            CREATE TABLE snapshot_state(gid TEXT PRIMARY KEY, status TEXT NOT NULL, answer TEXT NOT NULL);
            INSERT INTO snapshot_state VALUES('g1', 'open', 'pending');
        """)
        self.writer.commit()

    def tearDown(self):
        self.writer.close()
        self.temp_dir.cleanup()

    def connect(self):
        connection = sqlite3.connect(self.db_path, timeout=5, check_same_thread=False)
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def apply_study_credit_model(self, connection, uid, rid, day, milliseconds):
        """Model SQLite idempotency; this does not execute the production endpoint."""
        with connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO study_credit(uid,rid,day,ms,ts) VALUES(?,?,?,?,?)",
                (uid, rid, day, milliseconds, "2025-01-01T00:00:00"),
            )
            duplicate = cursor.rowcount == 0
            if not duplicate:
                connection.execute(
                    "INSERT INTO study_time(uid,day,ms) VALUES(?,?,?) "
                    "ON CONFLICT(uid,day) DO UPDATE SET ms=study_time.ms+excluded.ms",
                    (uid, day, milliseconds),
                )

    def test_study_credit_model_concurrent_replay_accumulates_once(self):
        """Exercise SQLite model concurrency, not Handler.api_study_time itself."""
        barrier = threading.Barrier(8)
        errors = []
        errors_lock = threading.Lock()

        def submit():
            connection = self.connect()
            try:
                barrier.wait(timeout=5)
                self.apply_study_credit_model(
                    connection, "u1", "rid-1", "2025-01-01", 1200
                )
            except Exception as error:
                with errors_lock:
                    errors.append(error)
            finally:
                connection.close()

        threads = [threading.Thread(target=submit) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertFalse(any(thread.is_alive() for thread in threads), "model workers did not finish")
        self.assertEqual(errors, [])
        self.assertEqual(
            self.writer.execute("SELECT ms FROM study_time WHERE uid='u1'").fetchone(),
            (1200,),
        )
        self.assertEqual(
            self.writer.execute("SELECT COUNT(*) FROM study_credit WHERE uid='u1'").fetchone(),
            (1,),
        )

    def test_study_credit_model_distinct_rids_and_uids_do_not_collide(self):
        """Check composite-key behavior in the isolated SQLite model."""
        for uid, rid, milliseconds in (
            ("u1", "same", 100),
            ("u1", "next", 250),
            ("u2", "same", 400),
        ):
            self.apply_study_credit_model(
                self.writer, uid, rid, "2025-01-01", milliseconds
            )

        totals = dict(self.writer.execute("SELECT uid, ms FROM study_time"))
        self.assertEqual(totals, {"u1": 350, "u2": 400})
        self.assertEqual(self.writer.execute("SELECT COUNT(*) FROM study_credit").fetchone(), (3,))

    def test_production_study_credit_path_declares_idempotency_and_updates_total(self):
        method, ddl = production_study_credit_sources()
        normalized_ddl = re.sub(r"\s+", "", ddl).lower()
        normalized_method = re.sub(r"\s+", "", method).lower()
        self.assertIn("primarykey(uid,rid)", normalized_ddl)
        self.assertIn(
            'insertorignoreintostudy_credit(uid,rid,day,ms,ts)values(?,?,?,?,?)',
            normalized_method,
        )
        self.assertIn("dup=(cur.rowcount==0)", normalized_method)
        self.assertRegex(
            normalized_method,
            r"ifnotdup:.*?db\(\)\.execute\(.*?study_time",
        )

    def test_read_transaction_keeps_two_selects_on_one_wal_snapshot(self):
        reader = self.connect()
        self.read_tx_bindings["connection"] = reader
        try:
            with self.ReadTx() as snapshot:
                first = snapshot.execute("SELECT status FROM snapshot_state WHERE gid='g1'").fetchone()[0]
                with self.writer:
                    self.writer.execute("UPDATE snapshot_state SET status='done', answer='graded' WHERE gid='g1'")
                second = snapshot.execute("SELECT answer FROM snapshot_state WHERE gid='g1'").fetchone()[0]
                self.assertEqual((first, second), ("open", "pending"))
            self.assertFalse(reader.in_transaction)
            after_commit = reader.execute(
                "SELECT status, answer FROM snapshot_state WHERE gid='g1'"
            ).fetchone()
            self.assertEqual(after_commit, ("done", "graded"))
        finally:
            if reader.in_transaction:
                reader.rollback()
            self.read_tx_bindings["connection"] = None
            reader.close()

    def test_exception_rolls_back_and_leaves_no_active_transaction(self):
        conn = self.connect()
        self.read_tx_bindings["connection"] = conn
        try:
            with self.assertRaisesRegex(RuntimeError, "forced failure"):
                with self.ReadTx() as transaction:
                    transaction.execute("UPDATE snapshot_state SET status='partial' WHERE gid='g1'")
                    raise RuntimeError("forced failure")
            self.assertFalse(conn.in_transaction)
            self.assertEqual(
                conn.execute("SELECT status FROM snapshot_state WHERE gid='g1'").fetchone(),
                ("open",),
            )
        finally:
            self.read_tx_bindings["connection"] = None
            conn.close()

    def test_production_read_tx_reuses_existing_transaction(self):
        conn = self.connect()
        self.read_tx_bindings["connection"] = conn
        try:
            conn.execute("BEGIN")
            with self.ReadTx() as transaction:
                self.assertIs(transaction, conn)
                transaction.execute("UPDATE snapshot_state SET status='outer' WHERE gid='g1'")
            self.assertTrue(conn.in_transaction)
            conn.rollback()
            self.assertEqual(
                conn.execute("SELECT status FROM snapshot_state WHERE gid='g1'").fetchone(),
                ("open",),
            )
        finally:
            if conn.in_transaction:
                conn.rollback()
            self.read_tx_bindings["connection"] = None
            conn.close()


def run_session_sync_js(function_names, store_init, test_body):
    """Run the cross-device progress functions in a Node vm with a fake localStorage.

    store_init is a dict of pre-seeded localStorage entries; test_body must end with
    console.log(JSON.stringify(...)) so the assertions can read the outcome back.
    """
    if not shutil.which("node"):
        raise unittest.SkipTest("Node.js is required for frontend runtime tests")
    source = APP_JS.read_text(encoding="utf-8")
    extracted = [extract_js_function(source, name) for name in function_names]
    prelude = "\n".join([
        "const store = new Map(Object.entries(" + json.dumps(store_init) + "));",
        "const localStorage = {",
        "  getItem: k => store.has(k) ? store.get(k) : null,",
        "  setItem: (k, v) => store.set(k, String(v)),",
        "  removeItem: k => store.delete(k)",
        "};",
        "const SS_KEY = 'kg_session_v1';",
        "const SSC_KEY = 'kg_session_v1:cloud';",
        "const SS_CLOUD = 'main';",
        "let SS_PUSH_TIMER = null;",
        "let SS_LAST_MERGE = 0;",
        "let VIEWAS = '';",
        "let ME = { id: 'u1' };",
        "function tok() { return 'test-token'; }",
        "const PUSHES = [];",
        "let REMOTE = null;",
        "let CARDS = [];",
        "let POST_BODY = null;",
        "function sessionPushSoon() { PUSHES.push('push'); }",
        "async function API() { return { ok: true, data: REMOTE, saved_at: '' }; }",
        "async function POST(p, b) { POST_BODY = b; return { ok: true, cards: CARDS }; }",
        "globalThis.setRemote = v => { REMOTE = v; };",
        "globalThis.setCards = v => { CARDS = v; };",
        "globalThis.dump = () => ({ store: Array.from(store.entries()), pushes: PUSHES, postBody: POST_BODY });",
    ] + extracted)
    script = (
        "const vm = require('node:vm');\n"
        "const context = { console, location: { hash: '#/' } };\n"
        "vm.createContext(context);\n"
        "vm.runInContext(" + json.dumps(prelude + "\n" + test_body) + ", context);\n"
    )
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
    if result.returncode:
        raise AssertionError("Node vm failed: " + result.stderr)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise AssertionError("Node vm returned invalid JSON: " + result.stdout) from error


LOCAL_SNAP = {
    "kind": "study", "mode": "new", "idx": 2, "savedAt": 1000,
    "queue": [{"id": 11}, {"id": 12}, {"id": 13}],
    "qids": [11, 12, 13], "qcount": 3,
}


def cloud_snap(saved_at, idx=4, ids=(21, 22, 23, 24, 25), counts=None):
    return {"kind": "study", "mode": "review", "idx": idx, "savedAt": saved_at,
            "qids": list(ids), "qcount": counts if counts is not None else len(ids)}


class CrossDeviceProgressTest(unittest.TestCase):
    """换设备续做：云端骨架与本地快照谁新听谁的，题号要能换回题干。"""

    def test_newer_cloud_skeleton_wins_over_stale_local(self):
        result = run_session_sync_js(["readSnap", "sessionCount", "ssKey", "loadSession"], {
            "kg_session_v1": json.dumps(LOCAL_SNAP),
            "kg_session_v1:cloud": json.dumps(cloud_snap(2000)),
        }, """
const saved = loadSession();
console.log(JSON.stringify({ mode: saved.mode, idx: saved.idx, count: sessionCount(saved), hasQueue: !!(saved.queue && saved.queue.length) }));
""")
        self.assertEqual(result["mode"], "review")       # 手机上做到第 5 题，PC 上的旧进度不作数
        self.assertEqual(result["idx"], 4)
        self.assertEqual(result["count"], 5)
        self.assertFalse(result["hasQueue"])

    def test_newer_local_snapshot_wins_over_old_cloud_skeleton(self):
        result = run_session_sync_js(["readSnap", "sessionCount", "ssKey", "loadSession"], {
            "kg_session_v1": json.dumps(LOCAL_SNAP),
            "kg_session_v1:cloud": json.dumps(cloud_snap(500)),
        }, """
const saved = loadSession();
console.log(JSON.stringify({ savedAt: saved.savedAt, count: sessionCount(saved) }));
""")
        self.assertEqual(result["savedAt"], 1000)
        self.assertEqual(result["count"], 3)

    def test_finished_group_is_not_resumable(self):
        done = dict(LOCAL_SNAP, idx=3)
        result = run_session_sync_js(["readSnap", "sessionCount", "ssKey", "loadSession"], {
            "kg_session_v1": json.dumps(done),
        }, """
console.log(JSON.stringify({ saved: loadSession() }));
""")
        self.assertIsNone(result["saved"])

    def test_uploaded_snapshot_carries_ids_but_no_question_bodies(self):
        result = run_session_sync_js(["sessionPortable"], {}, """
const port = sessionPortable({ kind: 'study', queue: [{ id: 1, stem: '题干' }], qids: [1], idx: 0 });
console.log(JSON.stringify({ port }));
""")
        self.assertNotIn("queue", result["port"])
        self.assertEqual(result["port"]["qids"], [1])

    def test_merge_stores_cloud_when_another_device_moved_on(self):
        result = run_session_sync_js(["readSnap", "sessionCount", "ssKey", "sessionMergeFromCloud"], {
            "kg_session_v1": json.dumps(LOCAL_SNAP),
        }, """
(async () => {
  setRemote(%s);
  const changed = await sessionMergeFromCloud();
  console.log(JSON.stringify({ changed, dump: dump() }));
})();
""" % json.dumps(cloud_snap(2000)))
        self.assertTrue(result["changed"])
        stored = dict(result["dump"]["store"])
        self.assertEqual(json.loads(stored["kg_session_v1:cloud"])["idx"], 4)
        self.assertEqual(result["dump"]["pushes"], [])   # 云端更新，不该反推上去

    def test_merge_pushes_when_local_is_newer(self):
        result = run_session_sync_js(["readSnap", "sessionCount", "ssKey", "sessionMergeFromCloud"], {
            "kg_session_v1": json.dumps(LOCAL_SNAP),
            "kg_session_v1:cloud": json.dumps(cloud_snap(500)),
        }, """
(async () => {
  const changed = await sessionMergeFromCloud();
  console.log(JSON.stringify({ changed, dump: dump() }));
})();
""")
        self.assertFalse(result["changed"])
        self.assertEqual(result["dump"]["pushes"], ["push"])

    def test_merge_drops_skeleton_when_account_has_no_progress(self):
        result = run_session_sync_js(["readSnap", "sessionCount", "ssKey", "sessionMergeFromCloud"], {
            "kg_session_v1:cloud": json.dumps(cloud_snap(2000)),
        }, """
(async () => {
  setRemote(null);
  const changed = await sessionMergeFromCloud();
  console.log(JSON.stringify({ changed, dump: dump() }));
})();
""")
        self.assertFalse(result["changed"])
        stored = dict(result["dump"]["store"])
        # 在别的设备上已经做完：本机这份骨架必须作废，否则会「续」到一组已交卷的题
        self.assertNotIn("kg_session_v1:cloud", stored)

    def test_hydrate_restores_queue_and_clamps_index_when_cards_are_missing(self):
        result = run_session_sync_js(["hydrateSession"], {}, """
(async () => {
  const cards = [{ id: 21 }, { id: 22 }];
  setCards(cards);
  const o = await hydrateSession({ mode: 'review', idx: 4, qids: [21, 22, 23, 24, 25], qcount: 5 });
  console.log(JSON.stringify({ idx: o.idx, count: o.qcount, queue: o.queue.map(c => c.id), postBody: dump().postBody }));
})();
""")
        self.assertEqual(result["idx"], 1)          # 题被删过：当前题号收进有效范围，别指到空位
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["queue"], [21, 22])
        self.assertEqual(result["postBody"]["ids"], [21, 22, 23, 24, 25])


class MaterialFormulaLayoutTest(unittest.TestCase):
    """资料分析材料里的行内公式图不能被排版规则拆成一行一个。"""

    def test_inline_formula_images_are_never_made_block(self):
        css = STYLE_CSS.read_text(encoding="utf-8")
        scoped = ".material:has(> p > img:not([flag=\"tex\"])) img:not([flag=\"tex\"]){"
        self.assertIn(scoped, css)
        # 图表要块级，公式图必须留在行内：scope 漏掉就变成「…环比下降」/「0.3%」/「，同比」碎成一片
        unscoped = re.search(r'\.material:has\(> p > img:not\(\[flag="tex"\]\)\)\s+img\s*\{', css)
        self.assertIsNone(unscoped, "display:block 又被套到了全部图片上")

    def test_dark_formula_images_render_at_full_contrast(self):
        css = STYLE_CSS.read_text(encoding="utf-8")
        # 公式图是「透明底 + 近黑字」，暗色下必须整块反相成纯白；偏灰的 brightness 会把数字压暗
        self.assertNotIn("invert(1) brightness(.92)", css)
        self.assertNotIn("filter:brightness(1.16)", css)
        self.assertIn("filter:brightness(0) invert(1)", css)
        # 全局 img 的白底/边框/内边距是给图表用的，套在行内公式上会凭空多出空隙
        self.assertIn('img[flag="tex"]{padding:0;border:0', css)


if __name__ == "__main__":
    unittest.main()
